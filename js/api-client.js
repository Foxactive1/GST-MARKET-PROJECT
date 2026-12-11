window.gstApi = (function () {
  'use strict';

  const AUTH_KEY = 'supermercado_auth';
  const DIRTY_KEY = 'gst-market-relational-sync-pending';
  const CONFLICT_KEY = 'gst-market-relational-sync-conflict';
  const OWNER_KEY = 'gst-market-relational-sync-owner';
  const BASE_VERSION_KEY = 'gst-market-relational-sync-base-version';
  const GENERATION_KEY = 'gst-market-relational-sync-generation';
  const NORMALIZATION_KEY = 'gst-market-relational-sync-normalization-pending';
  let version = 0;
  let sessionGeneration = 0;
  let saveTimer = null;
  let lastConflictToast = false;

  // ← NOVO: bloqueia saves até restoreState concluir.
  // Evita que migrações do state.js (ex.: pdv-cashier-session) sobrescrevam
  // o servidor com um state parcialmente vazio antes do GET /state rodar.
  let bootRestoreCompleted = false;

  function baseUrl() {
    const configured = String(window.GST_API_BASE_URL || '').trim().replace(/\/+$/, '');
    if (!configured) return '';
    return configured.endsWith('/api') ? configured : configured + '/api';
  }

  function isConfigured() {
    return !!baseUrl();
  }

  function readAuth() {
    for (const store of [localStorage, sessionStorage]) {
      try {
        const value = JSON.parse(store.getItem(AUTH_KEY) || 'null');
        if (value && value.token && !String(value.token).startsWith('fake-')) return value;
      } catch (_) {}
    }
    return null;
  }

  async function request(path, options = {}) {
    const base = baseUrl();
    if (!base) throw new Error('GST_API_BASE_URL não está configurada.');
    const auth = readAuth();
    const headers = { Accept: 'application/json', ...(options.headers || {}) };
    if (options.body !== undefined) headers['Content-Type'] = 'application/json';
    if (auth?.token) headers.Authorization = 'Bearer ' + auth.token;

    let response;
    try {
      response = await fetch(base + path, { ...options, headers });
    } catch (error) {
      if (options.signal?.aborted) throw error;
      throw new Error('Não foi possível conectar à API. Verifique a conexão e tente novamente.');
    }
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(body.error || 'Falha na comunicação com a API.');
      error.status = response.status;
      error.code = body.code;
      error.version = body.version;
      error.remoteState = body.state;
      throw error;
    }
    return body;
  }

  async function login(username, password) {
    return request('/auth/login', { method: 'POST', body: JSON.stringify({ username, password }) });
  }

  function currentStoreId() {
    const auth = readAuth();
    return auth?.user?.store_id ? String(auth.user.store_id) : null;
  }

  function hasConflict() {
    return !!localStorage.getItem(CONFLICT_KEY);
  }

  function markConflict(localSnapshot, remoteSnapshot, remoteVersion, reason, localOwner) {
    localStorage.setItem(CONFLICT_KEY, JSON.stringify({
      localSnapshot: localSnapshot || null,
      remoteSnapshot: remoteSnapshot || null,
      remoteVersion: Number.isInteger(remoteVersion) ? remoteVersion : null,
      storeId: currentStoreId(),
      localOwner: localOwner || localStorage.getItem(OWNER_KEY) || null,
      reason: reason || 'VERSION_CONFLICT',
      createdAt: new Date().toISOString()
    }));
  }

  // ← ALTERADO: marca bootRestoreCompleted=true em TODOS os caminhos de saída,
  // não só no sucesso. Se o servidor estiver offline, o app precisa continuar
  // salvando (offline-first) e sincronizar quando a conexão voltar.
  async function restoreState() {
    try {
      const localPending = localStorage.getItem(DIRTY_KEY) === '1';
      const localSnapshot = window.state?.get?.();
      const storeId = currentStoreId();
      const localOwner = localStorage.getItem(OWNER_KEY);
      const result = await request('/state');
      version = Number.isInteger(result.version) ? result.version : 0;

      if (!storeId) throw new Error('A sessão não contém o identificador da loja.');
      if (localPending && localOwner !== storeId) {
        markConflict(localSnapshot, result.state, version, 'STORE_OWNER_MISMATCH', localOwner);
        bootRestoreCompleted = true;
        window.utils?.showToast?.(
          'Há dados locais pendentes vinculados a outra loja ou sem proprietário identificado. O envio foi bloqueado para proteger os dados.',
          'warning'
        );
        return false;
      }
      if (localPending && (localStorage.getItem(BASE_VERSION_KEY) === null || !Number.isInteger(Number(localStorage.getItem(BASE_VERSION_KEY))))) {
        markConflict(localSnapshot, result.state, version, 'UNKNOWN_BASE_VERSION');
        bootRestoreCompleted = true;
        window.utils?.showToast?.(
          'A versão de origem do backup local é desconhecida. Os dados foram preservados e precisam de reconciliação.',
          'warning'
        );
        return false;
      }
      localStorage.setItem(OWNER_KEY, storeId);

      // Um conflito entre dispositivos exige reconciliação explícita. Nunca
      // use a versão remota recém-lida para forçar um snapshot local antigo.
      if (hasConflict()) {
        bootRestoreCompleted = true;
        window.utils?.showToast?.(
          'Sincronização pausada por conflito entre dispositivos. O backup local foi preservado; reconcilie antes de reenviar.',
          'warning'
        );
        return false;
      }

      // Se há alterações locais ainda não confirmadas, não descarte o backup
      // sobrescrevendo-o com um snapshot remoto mais antigo.
      if (localPending && localSnapshot) {
        bootRestoreCompleted = true;
        await saveSnapshot(localSnapshot, Number(localStorage.getItem(GENERATION_KEY) || 0), sessionGeneration, Number(localStorage.getItem(BASE_VERSION_KEY)));
        return true;
      }

      if (result.state && window.state?.replaceFromServer) {
        window.state.replaceFromServer(result.state);
        bootRestoreCompleted = true;
        console.log('[GST API] Estado restaurado do servidor. Versão:', version);
        return true;
      }

      // Servidor vazio → envia o state local como baseline inicial.
      // Liberar a fila antes de enfileirar; caso contrário o próprio guard
      // bloqueia o primeiro envio.
      bootRestoreCompleted = true;
      queueStateSave(window.state?.get?.());
      console.log('[GST API] Servidor sem estado — enviando baseline local.');
      return false;
    } catch (error) {
      if (!error.status) {
        // Erro de rede: app segue offline-first com o localStorage
        console.warn('[GST API] Servidor indisponível, usando dados locais até reconectar.');
        bootRestoreCompleted = true;
        return false;
      }
      // Erro HTTP (401, 500 etc.) → propaga para o chamador decidir
      throw error;
    }
  }

  function queueStateSave(state) {
    if (!isConfigured() || !readAuth() || !state) return;

    // ← NOVO: sem restore, sem save. Evita sobrescrever o servidor.
    if (!bootRestoreCompleted) {
      console.warn('[GST API] Save bloqueado — restoreState ainda não concluiu.');
      return;
    }
    if (hasConflict()) {
      console.warn('[GST API] Save bloqueado — conflito requer reconciliação.');
      return;
    }

    // O localStorage continua sendo o backup offline. A marca só é removida
    // após confirmação do endpoint relacional no servidor.
    const storeId = currentStoreId();
    if (!storeId) return;
    const owner = localStorage.getItem(OWNER_KEY);
    if (owner && owner !== storeId) {
      markConflict(state, null, null, 'STORE_OWNER_MISMATCH');
      return;
    }
    localStorage.setItem(OWNER_KEY, storeId);
    if (localStorage.getItem(DIRTY_KEY) !== '1') {
      localStorage.setItem(BASE_VERSION_KEY, String(version));
    }
    const generation = Number(localStorage.getItem(GENERATION_KEY) || 0) + 1;
    localStorage.setItem(GENERATION_KEY, String(generation));
    localStorage.setItem(DIRTY_KEY, '1');
    const snapshot = JSON.parse(JSON.stringify(state));
    if (saveTimer) clearTimeout(saveTimer);
    const requestSessionGeneration = sessionGeneration;
    const baseVersion = Number(localStorage.getItem(BASE_VERSION_KEY));
    saveTimer = setTimeout(() => {
      saveTimer = null;
      saveSnapshot(snapshot, generation, requestSessionGeneration, baseVersion);
    }, 700);
  }

  async function saveSnapshot(snapshot, generation, requestSessionGeneration, baseVersion) {
    try {
      const result = await request('/sync/snapshot', {
        method: 'PUT',
        body: JSON.stringify({ state: snapshot, version: baseVersion })
      });
      if (requestSessionGeneration !== sessionGeneration) return;
      version = Number.isInteger(result.version) ? result.version : version;
      const pendingSections = Array.isArray(result.pending_sections) ? result.pending_sections : [];
      if (Number(localStorage.getItem(GENERATION_KEY) || 0) === generation) {
        localStorage.removeItem(DIRTY_KEY);
        localStorage.removeItem(BASE_VERSION_KEY);
      } else if (localStorage.getItem(DIRTY_KEY) === '1') {
        // A geração mais nova foi editada enquanto esta versão era enviada;
        // ela agora parte da versão que acabou de ser confirmada pelo servidor.
        localStorage.setItem(BASE_VERSION_KEY, String(version));
      }
      if (pendingSections.length > 0) {
        localStorage.setItem(NORMALIZATION_KEY, JSON.stringify(pendingSections));
        window.utils?.showToast?.(
          'Backup confirmado. Normalização relacional pendente: ' + pendingSections.join(', '),
          'warning'
        );
      } else {
        localStorage.removeItem(NORMALIZATION_KEY);
      }
      lastConflictToast = false;
    } catch (error) {
      if (requestSessionGeneration !== sessionGeneration) return;
      if (error.status === 409 && error.code === 'VERSION_CONFLICT') {
        markConflict(snapshot, error.remoteState, error.version, 'VERSION_CONFLICT');
        if (!lastConflictToast) {
          window.utils?.showToast?.(
            'Há alterações locais pendentes e o servidor foi atualizado em outra sessão. O backup local foi preservado; sincronização requer reconciliação.',
            'warning'
          );
          lastConflictToast = true;
        }
        return;
      }
      console.warn('[GST API] Sincronização pendente:', error.message);
      if (error.status === 409 && error.code !== 'VERSION_CONFLICT') {
        window.utils?.showToast?.(error.message, 'warning');
      }
    }
  }

  function clearSession() {
    sessionGeneration += 1;
    version = 0;
    bootRestoreCompleted = false; // próximo login precisa restaurar de novo
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = null;
    lastConflictToast = false;
  }

  window.addEventListener('online', () => {
    if (isConfigured() && readAuth() && bootRestoreCompleted) {
      queueStateSave(window.state?.get?.());
    }
  });

  function getConflict() {
    try { return JSON.parse(localStorage.getItem(CONFLICT_KEY) || 'null'); }
    catch (_) { return null; }
  }

  // Só permite retomar após uma escolha explícita, preservando a cópia concorrente.
  function resolveConflict(choice) {
    const conflict = getConflict();
    if (!conflict || !['local', 'remote'].includes(choice)) return false;
    const selected = choice === 'local' ? conflict.localSnapshot : conflict.remoteSnapshot;
    if (!selected || !currentStoreId() || conflict.storeId !== currentStoreId()) return false;
    if (choice === 'local' && conflict.localOwner !== currentStoreId()) return false;
    localStorage.removeItem(CONFLICT_KEY);
    localStorage.setItem(OWNER_KEY, currentStoreId());
    if (choice === 'remote') {
      localStorage.removeItem(DIRTY_KEY);
      localStorage.removeItem(BASE_VERSION_KEY);
      if (window.state?.replaceFromServer) window.state.replaceFromServer(selected);
      version = Number.isInteger(conflict.remoteVersion) ? conflict.remoteVersion : version;
      return true;
    }
    localStorage.setItem(BASE_VERSION_KEY, String(Number.isInteger(conflict.remoteVersion) ? conflict.remoteVersion : version));
    localStorage.setItem(DIRTY_KEY, '1');
    queueStateSave(selected);
    return true;
  }

  // ← NOVO: expõe o flag para debug
  function isBootRestored() {
    return bootRestoreCompleted;
  }

  return {
    isConfigured,
    request,
    login,
    restoreState,
    queueStateSave,
    clearSession,
    getConflict,
    resolveConflict,
    isBootRestored // ← NOVO
  };
})();