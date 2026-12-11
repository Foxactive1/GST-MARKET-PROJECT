window.gstApi = (function () {
  'use strict';

  const AUTH_KEY = 'supermercado_auth';
  const DIRTY_KEY = 'gst-market-relational-sync-pending';
  const CONFLICT_KEY = 'gst-market-relational-sync-conflict';
  let version = 0;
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

  // ← ALTERADO: marca bootRestoreCompleted=true em TODOS os caminhos de saída,
  // não só no sucesso. Se o servidor estiver offline, o app precisa continuar
  // salvando (offline-first) e sincronizar quando a conexão voltar.
  async function restoreState() {
    try {
      const localPending = localStorage.getItem(DIRTY_KEY) === '1';
      const localSnapshot = window.state?.get?.();
      const result = await request('/state');
      version = Number.isInteger(result.version) ? result.version : 0;

      // Um conflito entre dispositivos exige reconciliação explícita. Nunca
      // use a versão remota recém-lida para forçar um snapshot local antigo.
      if (localStorage.getItem(CONFLICT_KEY) === '1') {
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
        await saveSnapshot(localSnapshot);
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
    if (localStorage.getItem(CONFLICT_KEY) === '1') {
      console.warn('[GST API] Save bloqueado — conflito requer reconciliação.');
      return;
    }

    // O localStorage continua sendo o backup offline. A marca só é removida
    // após confirmação do endpoint relacional no servidor.
    localStorage.setItem(DIRTY_KEY, '1');
    const snapshot = JSON.parse(JSON.stringify(state));
    if (saveTimer) clearTimeout(saveTimer);
    saveTimer = setTimeout(() => {
      saveTimer = null;
      saveSnapshot(snapshot);
    }, 700);
  }

  async function saveSnapshot(snapshot) {
    try {
      const result = await request('/sync/snapshot', {
        method: 'PUT',
        body: JSON.stringify({ state: snapshot, version })
      });
      version = Number.isInteger(result.version) ? result.version : version;
      const pendingSections = Array.isArray(result.pending_sections) ? result.pending_sections : [];
      if (pendingSections.length === 0) {
        localStorage.removeItem(DIRTY_KEY);
      } else {
        localStorage.setItem(DIRTY_KEY, '1');
        window.utils?.showToast?.(
          'Backup sincronizado, mas há módulos aguardando integração relacional: ' + pendingSections.join(', '),
          'warning'
        );
      }
      lastConflictToast = false;
    } catch (error) {
      if (error.status === 409 && error.code === 'VERSION_CONFLICT') {
        localStorage.setItem(CONFLICT_KEY, '1');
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
    isBootRestored // ← NOVO
  };
})();