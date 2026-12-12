window.gstApi = (function () {
  'use strict';

  // ============================================================
  // CONFIGURAÇÕES
  // ============================================================

  const AUTH_KEY = 'supermercado_auth';
  const DIRTY_KEY = 'gst-market-relational-sync-pending';
  const CONFLICT_KEY = 'gst-market-relational-sync-conflict';
  const OWNER_KEY = 'gst-market-relational-sync-owner';
  const BASE_VERSION_KEY = 'gst-market-relational-sync-base-version';
  const GENERATION_KEY = 'gst-market-relational-sync-generation';
  const NORMALIZATION_KEY = 'gst-market-relational-sync-normalization-pending';

  const SAVE_DEBOUNCE_MS = 700;

  let version = 0;
  let sessionGeneration = 0;
  let saveTimer = null;
  let saveChain = Promise.resolve();
  let lastConflictToast = false;

  // Nenhuma gravação é permitida antes da tentativa de restauração.
  let bootRestoreCompleted = false;

  // ============================================================
  // UTILITÁRIOS
  // ============================================================

  function baseUrl() {
    const configured = String(
      window.GST_API_BASE_URL || ''
    ).trim().replace(/\/+$/, '');

    if (!configured) return '';

    return configured.endsWith('/api')
      ? configured
      : configured + '/api';
  }

  function isConfigured() {
    return !!baseUrl();
  }

  function storageGet(storage, key) {
    try {
      return storage?.getItem(key) ?? null;
    } catch (_) {
      return null;
    }
  }

  function storageSet(storage, key, value) {
    try {
      storage?.setItem(key, String(value));
      return true;
    } catch (error) {
      console.error('[GST API] Erro ao gravar armazenamento:', error);
      return false;
    }
  }

  function storageRemove(storage, key) {
    try {
      storage?.removeItem(key);
      return true;
    } catch (error) {
      console.error('[GST API] Erro ao remover armazenamento:', error);
      return false;
    }
  }

  function readAuth() {
    const stores = [];

    try {
      stores.push(window.localStorage);
    } catch (_) {}

    try {
      stores.push(window.sessionStorage);
    } catch (_) {}

    for (const store of stores) {
      try {
        const value = JSON.parse(
          store.getItem(AUTH_KEY) || 'null'
        );

        if (
          value &&
          value.token &&
          !String(value.token).startsWith('fake-')
        ) {
          return value;
        }
      } catch (_) {}
    }

    return null;
  }

  function currentStoreId() {
    const auth = readAuth();

    return auth?.user?.store_id
      ? String(auth.user.store_id)
      : null;
  }

  function cloneSnapshot(state) {
    if (!state || typeof state !== 'object') {
      return null;
    }

    try {
      return JSON.parse(JSON.stringify(state));
    } catch (error) {
      console.error('[GST API] Não foi possível copiar o snapshot:', error);
      return null;
    }
  }

  function getLocalSnapshot() {
    try {
      return cloneSnapshot(window.state?.get?.());
    } catch (error) {
      console.error('[GST API] Erro ao recuperar estado local:', error);
      return null;
    }
  }

  function hasConflict() {
    return !!storageGet(window.localStorage, CONFLICT_KEY);
  }

  function showToast(message, type = 'warning') {
    try {
      window.utils?.showToast?.(message, type);
    } catch (error) {
      console.warn('[GST API] Não foi possível exibir notificação:', error);
    }
  }

  function getErrorMessage(body, status) {
    if (typeof body === 'string' && body.trim()) {
      return body;
    }

    return (
      body?.error ||
      body?.message ||
      body?.detail ||
      `Falha na comunicação com a API (${status}).`
    );
  }

  // ============================================================
  // CLIENTE HTTP
  // ============================================================

  async function request(path, options = {}) {
    const base = baseUrl();

    if (!base) {
      const error = new Error(
        'GST_API_BASE_URL não está configurada.'
      );

      error.code = 'API_NOT_CONFIGURED';
      throw error;
    }

    const auth = readAuth();

    const headers = {
      Accept: 'application/json',
      ...(options.headers || {})
    };

    if (options.body !== undefined) {
      headers['Content-Type'] = 'application/json';
    }

    if (auth?.token) {
      headers.Authorization = 'Bearer ' + auth.token;
    }

    let response;

    try {
      response = await fetch(base + path, {
        ...options,
        headers
      });
    } catch (error) {
      if (options.signal?.aborted) {
        throw error;
      }

      const networkError = new Error(
        'Não foi possível conectar à API. Verifique a conexão e tente novamente.'
      );

      networkError.code = 'NETWORK_ERROR';
      networkError.status = null;
      networkError.originalError = error;

      throw networkError;
    }

    let body = {};

    try {
      const responseText = await response.text();

      if (responseText) {
        try {
          body = JSON.parse(responseText);
        } catch (_) {
          body = responseText;
        }
      }
    } catch (error) {
      console.warn('[GST API] Erro ao interpretar resposta:', error);
    }

    if (!response.ok) {
      const error = new Error(
        getErrorMessage(body, response.status)
      );

      error.status = response.status;
      error.code = body?.code || null;
      error.version = body?.version;
      error.remoteState = body?.state || null;
      error.details = body?.details || body?.errors || null;
      error.responseBody = body;

      throw error;
    }

    return body;
  }

  // ============================================================
  // AUTENTICAÇÃO
  // ============================================================

  async function login(username, password) {
    return request('/auth/login', {
      method: 'POST',
      body: JSON.stringify({
        username,
        password
      })
    });
  }

  // ============================================================
  // CONFLITOS
  // ============================================================

  function markConflict(
    localSnapshot,
    remoteSnapshot,
    remoteVersion,
    reason,
    localOwner
  ) {
    const conflict = {
      localSnapshot: localSnapshot || null,
      remoteSnapshot: remoteSnapshot || null,

      remoteVersion: Number.isInteger(remoteVersion)
        ? remoteVersion
        : null,

      storeId: currentStoreId(),

      localOwner:
        localOwner ||
        storageGet(window.localStorage, OWNER_KEY) ||
        null,

      reason: reason || 'VERSION_CONFLICT',

      createdAt: new Date().toISOString()
    };

    storageSet(
      window.localStorage,
      CONFLICT_KEY,
      JSON.stringify(conflict)
    );

    console.error(
      '[GST API] Conflito de sincronização. Dados preservados:',
      {
        reason: conflict.reason,
        storeId: conflict.storeId,
        remoteVersion: conflict.remoteVersion
      }
    );
  }

  function getConflict() {
    try {
      return JSON.parse(
        storageGet(window.localStorage, CONFLICT_KEY) || 'null'
      );
    } catch (_) {
      return null;
    }
  }

  // ============================================================
  // RESTAURAÇÃO DO ESTADO
  // ============================================================

  async function restoreState(options = {}) {
    // O IndexedDB precisa terminar a hidratação antes de qualquer leitura do snapshot.
    if (window.state?.ready && typeof window.state.ready.then === 'function') {
      await window.state.ready;
    }

    // O modo offline não deve repetir chamadas de rede nem iniciar reconciliação remota.
    if (options.offline === true) {
      bootRestoreCompleted = true;
      console.warn('[GST API] Inicialização offline: snapshot local preservado; sincronização remota adiada.');
      return false;
    }

    if (!isConfigured()) {
      console.warn(
        '[GST API] API não configurada. Aplicação continuará local.'
      );

      bootRestoreCompleted = true;
      return false;
    }

    const storeId = currentStoreId();

    if (!storeId) {
      console.warn(
        '[GST API] Sessão sem identificador da loja.'
      );

      return false;
    }

    try {
      const localPending =
        storageGet(window.localStorage, DIRTY_KEY) === '1';

      const localSnapshot = getLocalSnapshot();

      const localOwner = storageGet(
        window.localStorage,
        OWNER_KEY
      );

      // Primeiro consulta o servidor.
      const result = await request('/state');

      version = Number.isInteger(result.version)
        ? result.version
        : 0;

      // --------------------------------------------------------
      // PROTEÇÃO CONTRA MISTURA DE LOJAS
      // --------------------------------------------------------

      if (localPending && localOwner !== storeId) {
        markConflict(
          localSnapshot,
          result.state,
          version,
          'STORE_OWNER_MISMATCH',
          localOwner
        );

        bootRestoreCompleted = true;

        showToast(
          'Existem dados locais vinculados a outra loja. O envio foi bloqueado para proteger os dados.',
          'warning'
        );

        return false;
      }

      // --------------------------------------------------------
      // PROTEÇÃO CONTRA VERSÃO DESCONHECIDA
      // --------------------------------------------------------

      const storedBaseVersion = storageGet(
        window.localStorage,
        BASE_VERSION_KEY
      );

      if (
        localPending &&
        (
          storedBaseVersion === null ||
          storedBaseVersion.trim() === '' ||
          !Number.isInteger(Number(storedBaseVersion))
        )
      ) {
        markConflict(
          localSnapshot,
          result.state,
          version,
          'UNKNOWN_BASE_VERSION',
          localOwner
        );

        bootRestoreCompleted = true;

        showToast(
          'A versão de origem do backup local é desconhecida. Os dados foram preservados e precisam de reconciliação.',
          'warning'
        );

        return false;
      }

      storageSet(
        window.localStorage,
        OWNER_KEY,
        storeId
      );

      // --------------------------------------------------------
      // CONFLITO JÁ EXISTENTE
      // --------------------------------------------------------

      if (hasConflict()) {
        bootRestoreCompleted = true;

        showToast(
          'Sincronização pausada por conflito. O backup local foi preservado.',
          'warning'
        );

        return false;
      }

      // --------------------------------------------------------
      // SERVIDOR SEM ESTADO + BACKUP LOCAL
      // Nunca enviar automaticamente dados antigos para uma loja remota vazia.
      // O backup permanece intacto e exige reconciliação explícita.
      // --------------------------------------------------------

      if (!result.state && localPending) {
        markConflict(
          localSnapshot,
          null,
          version,
          'SERVER_STATE_MISSING_WITH_LOCAL_PENDING',
          localOwner
        );
        bootRestoreCompleted = true;
        showToast(
          'A loja ainda não possui estado no servidor, mas há um backup local pendente. O envio automático foi bloqueado para evitar restaurar dados antigos.',
          'warning'
        );
        return false;
      }

      // --------------------------------------------------------
      // EXISTEM ALTERAÇÕES LOCAIS PENDENTES
      // --------------------------------------------------------

      if (localPending) {
        if (!localSnapshot) {
          markConflict(
            null,
            result.state,
            version,
            'LOCAL_SNAPSHOT_UNAVAILABLE',
            localOwner
          );

          bootRestoreCompleted = true;

          showToast(
            'O backup está marcado como pendente, mas não foi possível recuperar seu conteúdo. Nenhum dado remoto foi sobrescrito.',
            'warning'
          );

          return false;
        }

        bootRestoreCompleted = true;

        return await saveSnapshot(
          localSnapshot,
          Number(
            storageGet(window.localStorage, GENERATION_KEY) || 0
          ),
          sessionGeneration,
          Number(storedBaseVersion)
        );
      }

      // --------------------------------------------------------
      // SERVIDOR POSSUI ESTADO
      // --------------------------------------------------------

      if (result.state) {
        if (typeof window.state?.replaceFromServer !== 'function') {
          throw new Error(
            'A função state.replaceFromServer não está disponível.'
          );
        }

        window.state.replaceFromServer(result.state);

        bootRestoreCompleted = true;

        console.log(
          '[GST API] Estado restaurado do servidor. Versão:',
          version
        );

        return true;
      }

      // --------------------------------------------------------
      // SERVIDOR SEM ESTADO
      // --------------------------------------------------------

      bootRestoreCompleted = true;

      const initialSnapshot = getLocalSnapshot();
      const hasLocalData = !!initialSnapshot && (
        ['products', 'clients', 'suppliers', 'sales', 'suspendedSales', 'priceHistory']
          .some(key => Array.isArray(initialSnapshot[key]) && initialSnapshot[key].length > 0) ||
        !!initialSnapshot.pdvSession ||
        (initialSnapshot.favorites && Object.keys(initialSnapshot.favorites).length > 0)
      );

      if (hasLocalData) {
        markConflict(
          initialSnapshot,
          null,
          version,
          'SERVER_STATE_MISSING_WITH_LOCAL_BACKUP',
          localOwner
        );
        showToast(
          'O servidor está sem estado e este dispositivo possui dados locais. O backup foi preservado; sincronize somente após revisar a origem dos dados.',
          'warning'
        );
        console.warn('[GST API] Bootstrap bloqueado: backup local requer reconciliação explícita.');
      } else {
        console.warn('[GST API] Servidor sem estado e snapshot local vazio. Aguardando a primeira gravação normal.');
      }

      return false;

    } catch (error) {
      console.error('[GST API] Falha ao restaurar estado:', {
        message: error.message,
        status: error.status ?? null,
        code: error.code ?? null
      });

      // Falha de rede: manter funcionamento offline.
      if (!error.status) {
        bootRestoreCompleted = true;

        console.warn(
          '[GST API] Servidor indisponível. Mantendo dados locais.'
        );

        return false;
      }

      // Erros HTTP não liberam gravações.
      // Isso evita sobrescrever o servidor sem autenticação
      // ou sem uma restauração válida.
      bootRestoreCompleted = false;

      throw error;
    }
  }

  // ============================================================
  // FILA DE SINCRONIZAÇÃO
  // ============================================================

  function queueStateSave(state) {
    if (!isConfigured()) return false;

    if (!readAuth()) return false;

    if (!state || typeof state !== 'object') {
      console.warn(
        '[GST API] Snapshot inválido. Salvamento ignorado.'
      );

      return false;
    }

    if (!bootRestoreCompleted) {
      console.warn(
        '[GST API] Save bloqueado: restoreState ainda não concluiu.'
      );

      return false;
    }

    if (hasConflict()) {
      console.warn(
        '[GST API] Save bloqueado: conflito requer reconciliação.'
      );

      return false;
    }

    const storeId = currentStoreId();

    if (!storeId) return false;

    const owner = storageGet(
      window.localStorage,
      OWNER_KEY
    );

    if (owner && owner !== storeId) {
      markConflict(
        state,
        null,
        null,
        'STORE_OWNER_MISMATCH',
        owner
      );

      return false;
    }

    storageSet(
      window.localStorage,
      OWNER_KEY,
      storeId
    );

    // A versão inicial é preservada enquanto houver pendência.
    if (
      storageGet(window.localStorage, DIRTY_KEY) !== '1'
    ) {
      storageSet(
        window.localStorage,
        BASE_VERSION_KEY,
        version
      );
    }

    const generation =
      Number(
        storageGet(window.localStorage, GENERATION_KEY) || 0
      ) + 1;

    storageSet(
      window.localStorage,
      GENERATION_KEY,
      generation
    );

    storageSet(
      window.localStorage,
      DIRTY_KEY,
      '1'
    );

    const snapshot = cloneSnapshot(state);

    if (!snapshot) {
      console.error(
        '[GST API] Não foi possível gerar snapshot.'
      );

      return false;
    }

    if (saveTimer) {
      clearTimeout(saveTimer);
    }

    const requestSessionGeneration = sessionGeneration;

    const baseVersion = Number(
      storageGet(window.localStorage, BASE_VERSION_KEY)
    );

    saveTimer = setTimeout(() => {
      saveTimer = null;

      saveSnapshot(
        snapshot,
        generation,
        requestSessionGeneration,
        baseVersion
      );
    }, SAVE_DEBOUNCE_MS);

    return true;
  }

  // ============================================================
  // ENVIO SERIALIZADO
  // ============================================================

  function saveSnapshot(
    snapshot,
    generation,
    requestSessionGeneration,
    fallbackBaseVersion
  ) {
    // Evita duas gravações concorrentes.
    // A próxima execução aguardará a anterior terminar.
    saveChain = saveChain
      .catch(() => false)
      .then(() => performSave(
        snapshot,
        generation,
        requestSessionGeneration,
        fallbackBaseVersion
      ));

    return saveChain;
  }

  async function performSave(
    snapshot,
    generation,
    requestSessionGeneration,
    fallbackBaseVersion
  ) {
    if (requestSessionGeneration !== sessionGeneration) {
      return false;
    }

    if (hasConflict()) {
      console.warn(
        '[GST API] Envio cancelado: existe conflito pendente.'
      );

      return false;
    }

    if (!readAuth() || !currentStoreId()) {
      console.warn(
        '[GST API] Envio cancelado: sessão não autenticada.'
      );

      return false;
    }

    // IMPORTANTE:
    // A versão é lida no momento do envio.
    // Se uma gravação anterior foi confirmada, a próxima
    // utilizará a versão atualizada.
    const storedBaseVersion = storageGet(
      window.localStorage,
      BASE_VERSION_KEY
    );

    const baseVersion = (
      storedBaseVersion !== null &&
      Number.isInteger(Number(storedBaseVersion))
    )
      ? Number(storedBaseVersion)
      : fallbackBaseVersion;

    if (!Number.isInteger(baseVersion)) {
      console.error(
        '[GST API] Versão base inválida. Envio bloqueado.'
      );

      return false;
    }

    try {
      const result = await request('/sync/snapshot', {
        method: 'PUT',

        body: JSON.stringify({
          state: snapshot,
          version: baseVersion
        })
      });

      if (requestSessionGeneration !== sessionGeneration) {
        return false;
      }

      if (!Number.isInteger(result.version)) {
        throw new Error(
          'O servidor não retornou uma versão válida do snapshot.'
        );
      }

      version = result.version;

      const pendingSections = Array.isArray(
        result.pending_sections
      )
        ? result.pending_sections
        : [];

      const currentGeneration = Number(
        storageGet(window.localStorage, GENERATION_KEY) || 0
      );

      if (currentGeneration === generation) {
        // Somente uma confirmação do servidor pode limpar
        // a marca de sincronização pendente.
        storageRemove(window.localStorage, DIRTY_KEY);
        storageRemove(window.localStorage, BASE_VERSION_KEY);

      } else if (
        storageGet(window.localStorage, DIRTY_KEY) === '1'
      ) {
        // Existem alterações mais novas.
        // Elas passam a usar a versão recém-confirmada.
        storageSet(
          window.localStorage,
          BASE_VERSION_KEY,
          version
        );
      }

      if (pendingSections.length > 0) {
        storageSet(
          window.localStorage,
          NORMALIZATION_KEY,
          JSON.stringify(pendingSections)
        );

        showToast(
          'Backup confirmado. Normalização relacional pendente: ' +
          pendingSections.join(', '),
          'warning'
        );

      } else {
        storageRemove(
          window.localStorage,
          NORMALIZATION_KEY
        );
      }

      lastConflictToast = false;

      console.info(
        '[GST API] Snapshot confirmado:',
        {
          version,
          generation,
          pendingSections
        }
      );

      return true;

    } catch (error) {
      if (requestSessionGeneration !== sessionGeneration) {
        return false;
      }

      // --------------------------------------------------------
      // CONFLITO DE VERSÃO
      // --------------------------------------------------------

      if (
        error.status === 409 &&
        error.code === 'VERSION_CONFLICT'
      ) {
        markConflict(
          snapshot,
          error.remoteState,
          error.version,
          'VERSION_CONFLICT'
        );

        if (!lastConflictToast) {
          showToast(
            'O servidor foi atualizado em outra sessão. O backup local foi preservado. Reconcilie antes de reenviar.',
            'warning'
          );

          lastConflictToast = true;
        }

        return false;
      }

      // --------------------------------------------------------
      // DEMAIS ERROS
      // --------------------------------------------------------

      console.error(
        '[GST API] Falha na sincronização:',
        {
          message: error.message,
          status: error.status ?? null,
          code: error.code ?? null,
          version: error.version ?? null,
          details: error.details ?? null,
          response: error.responseBody ?? null
        }
      );

      if (error.status === 401) {
        showToast(
          'Sessão expirada ou não autorizada. Faça login novamente. O backup local foi preservado.',
          'warning'
        );

      } else if (error.status === 403) {
        showToast(
          'A API não autorizou a sincronização desta loja. O backup local foi preservado.',
          'warning'
        );

      } else if (error.status === 409) {
        showToast(
          'Conflito de dados: ' + error.message,
          'warning'
        );

      } else if (error.status >= 400 && error.status < 500) {
        showToast(
          `Erro de validação (${error.status}): ${error.message}`,
          'warning'
        );

      } else if (error.status >= 500) {
        showToast(
          'Erro interno no servidor. O backup local foi preservado.',
          'warning'
        );

      } else {
        console.warn(
          '[GST API] Sincronização pendente. Aguardando reconexão.'
        );
      }

      // DIRTY_KEY permanece ativo.
      // BASE_VERSION_KEY permanece preservado.
      // Nenhum snapshot é descartado.

      return false;
    }
  }

  // ============================================================
  // RECONCILIAÇÃO DE CONFLITOS
  // ============================================================

  function resolveConflict(choice) {
    const conflict = getConflict();

    if (
      !conflict ||
      !['local', 'remote'].includes(choice)
    ) {
      return false;
    }

    const storeId = currentStoreId();

    if (!storeId || conflict.storeId !== storeId) {
      console.error(
        '[GST API] Reconciliação bloqueada: loja diferente.'
      );

      return false;
    }

    const selected = choice === 'local'
      ? conflict.localSnapshot
      : conflict.remoteSnapshot;

    if (!selected) {
      console.error(
        '[GST API] Snapshot escolhido não está disponível.'
      );

      return false;
    }

    if (
      choice === 'local' &&
      conflict.localOwner !== storeId
    ) {
      console.error(
        '[GST API] Snapshot local pertence a outra loja.'
      );

      return false;
    }

    // ----------------------------------------------------------
    // ESCOLHA DO SERVIDOR
    // ----------------------------------------------------------

    if (choice === 'remote') {
      if (
        typeof window.state?.replaceFromServer !== 'function'
      ) {
        console.error(
          '[GST API] replaceFromServer não está disponível.'
        );

        return false;
      }

      // Atualiza o estado primeiro.
      window.state.replaceFromServer(selected);

      storageRemove(window.localStorage, CONFLICT_KEY);
      storageRemove(window.localStorage, DIRTY_KEY);
      storageRemove(window.localStorage, BASE_VERSION_KEY);

      version = Number.isInteger(conflict.remoteVersion)
        ? conflict.remoteVersion
        : version;

      storageSet(
        window.localStorage,
        OWNER_KEY,
        storeId
      );

      lastConflictToast = false;

      console.info(
        '[GST API] Conflito resolvido usando estado remoto.'
      );

      return true;
    }

    // ----------------------------------------------------------
    // ESCOLHA DO BACKUP LOCAL
    // ----------------------------------------------------------

    const remoteVersion = Number.isInteger(
      conflict.remoteVersion
    )
      ? conflict.remoteVersion
      : version;

    storageRemove(window.localStorage, CONFLICT_KEY);

    storageSet(
      window.localStorage,
      OWNER_KEY,
      storeId
    );

    storageSet(
      window.localStorage,
      BASE_VERSION_KEY,
      remoteVersion
    );

    storageSet(
      window.localStorage,
      DIRTY_KEY,
      '1'
    );

    version = remoteVersion;
    lastConflictToast = false;

    queueStateSave(selected);

    console.info(
      '[GST API] Conflito resolvido usando backup local.'
    );

    return true;
  }

  // ============================================================
  // SESSÃO
  // ============================================================

  function clearSession() {
    sessionGeneration += 1;

    version = 0;

    bootRestoreCompleted = false;

    if (saveTimer) {
      clearTimeout(saveTimer);
    }

    saveTimer = null;
    lastConflictToast = false;

    // Não remover DIRTY_KEY, BASE_VERSION_KEY ou snapshot.
    // O backup offline deve sobreviver ao encerramento da sessão.
  }

  // ============================================================
  // RECONEXÃO
  // ============================================================

  window.addEventListener('online', function () {
    if (
      !isConfigured() ||
      !readAuth() ||
      !bootRestoreCompleted ||
      hasConflict()
    ) {
      return;
    }

    const localSnapshot = getLocalSnapshot();

    if (localSnapshot) {
      console.info(
        '[GST API] Conexão restabelecida. Verificando sincronização.'
      );

      queueStateSave(localSnapshot);
    }
  });

  // ============================================================
  // DIAGNÓSTICO
  // ============================================================

  function isBootRestored() {
    return bootRestoreCompleted;
  }

  function getSyncStatus() {
    return {
      configured: isConfigured(),
      authenticated: !!readAuth(),
      storeId: currentStoreId(),
      version,
      bootRestoreCompleted,
      dirty: storageGet(window.localStorage, DIRTY_KEY) === '1',
      conflict: hasConflict(),
      conflictData: getConflict(),
      owner: storageGet(window.localStorage, OWNER_KEY),
      baseVersion: storageGet(
        window.localStorage,
        BASE_VERSION_KEY
      ),
      generation: Number(
        storageGet(window.localStorage, GENERATION_KEY) || 0
      ),
      normalizationPending: storageGet(
        window.localStorage,
        NORMALIZATION_KEY
      )
    };
  }

  // ============================================================
  // INTERFACE PÚBLICA
  // ============================================================

  return {
    isConfigured,
    request,
    login,
    restoreState,
    queueStateSave,
    clearSession,
    getConflict,
    resolveConflict,
    isBootRestored,
    getSyncStatus
  };

})();
