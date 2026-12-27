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

  // Última versão confirmada pelo servidor, persistida entre sessões.
  // Sem isto, abrir o app offline e editar congelava base-version=0
  // (versão só existia em memória) e o primeiro sync ao reconectar
  // recebia 409 garantido. Valor: JSON {version, storeId, updatedAt}
  // — o storeId evita reaproveitar a versão de outra loja no mesmo
  // dispositivo. Atualizada a cada sync confirmado e a cada restore.
  const CONFIRMED_VERSION_KEY = 'gst_sync_confirmed_version';

  // Fila local de deleções (tombstones, Etapa 3): exclusão feita
  // offline precisa sobreviver a fechar o app e só sai da fila com o
  // ack do servidor (deletions_applied na resposta do sync). Valor:
  // JSON [{entity, id, deleted_at, storeId}]. Servidor antigo ignora
  // o campo deletions e não manda ack — a fila é mantida e reenviada,
  // por isso o deploy é backend primeiro, frontend depois.
  const DELETIONS_KEY = 'gst-market-sync-deletions-pending';

  const SAVE_DEBOUNCE_MS = 700;

  // Timeout do envio do snapshot e da leitura de estado: sem ele, uma
  // requisição pendurada bloqueava a fila de sync para sempre.
  const SYNC_TIMEOUT_MS = 20000;
  const STATE_TIMEOUT_MS = 20000;

  // Retry do envio: só erro de rede/timeout/5xx (nunca 4xx/409),
  // até 5 tentativas por ciclo com backoff exponencial + jitter
  // (esperas de ~1s, 2s, 4s, 8s entre tentativas). Esgotado o ciclo,
  // o dirty permanece e um novo ciclo começa no próximo evento
  // online ou na próxima edição.
  const RETRY_MAX_ATTEMPTS = 5;
  const RETRY_BASE_DELAYS_MS = [1000, 2000, 4000, 8000];

  let version = 0;
  // Distingue "versão 0 confirmada" de "versão ainda desconhecida"
  // (boot sem restore e sem versão persistida).
  let versionKnown = false;
  let sessionGeneration = 0;
  let saveTimer = null;
  let saveChain = Promise.resolve();
  let saveInFlight = 0;
  let restoreInFlight = false;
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
  // VERSÃO CONFIRMADA PERSISTIDA
  // ============================================================

  function readPersistedConfirmedVersion() {
    const raw = storageGet(
      window.localStorage,
      CONFIRMED_VERSION_KEY
    );

    if (raw === null || raw.trim() === '') {
      return null;
    }

    try {
      const parsed = JSON.parse(raw);

      if (
        parsed &&
        Number.isInteger(parsed.version) &&
        parsed.version >= 0
      ) {
        return {
          version: parsed.version,
          storeId: parsed.storeId
            ? String(parsed.storeId)
            : null
        };
      }
    } catch (_) {
      // Formato legado/defensivo: inteiro puro em texto.
      const asInt = Number(raw);

      if (Number.isInteger(asInt) && asInt >= 0) {
        return { version: asInt, storeId: null };
      }
    }

    return null;
  }

  // Restaura a versão confirmada para a memória (boot, antes de
  // qualquer dirty). Só adota se pertencer à loja da sessão atual
  // (ou, sem sessão, à loja dona do backup local).
  function loadPersistedConfirmedVersion() {
    if (versionKnown) {
      return version;
    }

    const persisted = readPersistedConfirmedVersion();

    if (!persisted) {
      return version;
    }

    const storeId = currentStoreId();
    const owner = storageGet(window.localStorage, OWNER_KEY);

    if (
      persisted.storeId &&
      storeId &&
      persisted.storeId !== storeId
    ) {
      return version;
    }

    if (
      persisted.storeId &&
      !storeId &&
      owner &&
      persisted.storeId !== owner
    ) {
      return version;
    }

    version = persisted.version;
    versionKnown = true;

    return version;
  }

  function persistConfirmedVersion(confirmedVersion, storeId) {
    if (
      !Number.isInteger(confirmedVersion) ||
      confirmedVersion < 0
    ) {
      return false;
    }

    version = confirmedVersion;
    versionKnown = true;

    return storageSet(
      window.localStorage,
      CONFIRMED_VERSION_KEY,
      JSON.stringify({
        version: confirmedVersion,
        storeId:
          storeId ||
          currentStoreId() ||
          storageGet(window.localStorage, OWNER_KEY) ||
          null,
        updatedAt: new Date().toISOString()
      })
    );
  }

  // ============================================================
  // FILA DE DELEÇÕES (TOMBSTONES — ETAPA 3)
  // ============================================================

  function readDeletionQueue() {
    try {
      const parsed = JSON.parse(
        storageGet(window.localStorage, DELETIONS_KEY) || '[]'
      );
      return Array.isArray(parsed) ? parsed : [];
    } catch (e) {
      return [];
    }
  }

  function writeDeletionQueue(queue) {
    storageSet(
      window.localStorage,
      DELETIONS_KEY,
      JSON.stringify(queue)
    );
  }

  // Registra uma exclusão local para propagar no próximo sync.
  // Chamado pelos delete* do state.js ANTES de remover do estado;
  // o persist() seguinte enfileira o snapshot que carrega a fila.
  // Deduplica por (entity, id): deletar de novo não duplica.
  function queueDeletion(entity, id) {
    const externalId = String(id || '').trim();
    if (!entity || !externalId) return false;
    const queue = readDeletionQueue();
    const exists = queue.some(
      (entry) => entry.entity === entity && entry.id === externalId
    );
    if (!exists) {
      queue.push({
        entity,
        id: externalId,
        deleted_at: new Date().toISOString(),
        storeId: currentStoreId() || null
      });
      writeDeletionQueue(queue.slice(-10000));
    }
    return true;
  }

  // Deleções da loja atual, no formato do campo `deletions` do sync.
  function pendingDeletions(storeId) {
    return readDeletionQueue()
      .filter((entry) => !entry.storeId || entry.storeId === storeId)
      .map((entry) => ({
        entity: entry.entity,
        id: entry.id,
        deleted_at: entry.deleted_at || null
      }));
  }

  // Remove da fila só o que o servidor confirmou (ack). Deleção
  // recusada (ex.: operador excluindo produto) ou sem ack (servidor
  // antigo) permanece e é reenviada no próximo sync.
  function clearAckedDeletions(acked) {
    if (!Array.isArray(acked) || acked.length === 0) return;
    const ackedKeys = new Set(
      acked.map((entry) => entry.entity + ':' + entry.id)
    );
    writeDeletionQueue(
      readDeletionQueue().filter(
        (entry) => !ackedKeys.has(entry.entity + ':' + entry.id)
      )
    );
  }

  // Boot: a versão confirmada entra em memória já na carga do
  // script, antes de qualquer edição poder gerar dirty. Assim,
  // boot offline + edição usa a versão persistida como base.
  loadPersistedConfirmedVersion();

  // ============================================================
  // COMPARAÇÃO DE SNAPSHOTS (409 espúrio)
  // ============================================================

  // JSON canônico (chaves ordenadas) para comparar o estado remoto
  // de um 409 com o snapshot enviado, sem depender da ordem das
  // chaves que o JSONB devolve. Só roda em conflito, então o custo
  // de serializar os dois lados é aceitável mesmo com snapshot
  // grande; no caminho feliz nada é comparado.
  function canonicalStringify(value) {
    if (value === null || typeof value !== 'object') {
      return JSON.stringify(value);
    }

    if (Array.isArray(value)) {
      return '[' + value.map(canonicalStringify).join(',') + ']';
    }

    const parts = [];

    for (const key of Object.keys(value).sort()) {
      if (value[key] === undefined) continue;
      parts.push(
        JSON.stringify(key) + ':' + canonicalStringify(value[key])
      );
    }

    return '{' + parts.join(',') + '}';
  }

  function snapshotsEqual(a, b) {
    if (!a || !b) return false;

    try {
      return canonicalStringify(a) === canonicalStringify(b);
    } catch (_) {
      return false;
    }
  }

  function sleep(ms) {
    return new Promise(resolve => setTimeout(resolve, ms));
  }

  function isRetryableSyncError(error) {
    // Nunca repetir 4xx (inclui 409/401/403): a resposta do servidor
    // é definitiva e repetir só geraria o mesmo erro.
    return (
      error?.code === 'NETWORK_ERROR' ||
      error?.code === 'TIMEOUT' ||
      (Number.isInteger(error?.status) && error.status >= 500)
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

    // Timeout opcional por chamada (options.timeoutMs, removido das
    // opções do fetch). Um signal externo continua sendo respeitado
    // e distinguido do timeout: abort externo propaga como está,
    // timeout vira erro TIMEOUT (repetível no sync).
    const { timeoutMs, signal: externalSignal, ...fetchOptions } =
      options;

    let controller = null;
    let timeoutTimer = null;
    let timedOut = false;
    let onExternalAbort = null;

    if (timeoutMs > 0 || externalSignal) {
      controller = new AbortController();

      if (externalSignal) {
        if (externalSignal.aborted) {
          controller.abort();
        } else {
          onExternalAbort = () => controller.abort();
          externalSignal.addEventListener(
            'abort',
            onExternalAbort,
            { once: true }
          );
        }
      }

      if (timeoutMs > 0) {
        timeoutTimer = setTimeout(() => {
          timedOut = true;
          controller.abort();
        }, timeoutMs);
      }
    }

    function timeoutError() {
      const error = new Error(
        'A API demorou demais para responder. A sincronização será tentada novamente.'
      );

      error.code = 'TIMEOUT';
      error.status = null;

      return error;
    }

    let response;
    let body = {};

    try {
      response = await fetch(base + path, {
        ...fetchOptions,
        headers,
        ...(controller ? { signal: controller.signal } : {})
      });

      // A leitura do corpo também fica sob o timeout: uma resposta
      // que começa e trava no meio não pode pendurar a fila.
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
        if (timedOut) {
          throw timeoutError();
        }

        if (externalSignal?.aborted) {
          throw error;
        }

        console.warn('[GST API] Erro ao interpretar resposta:', error);
      }
    } catch (error) {
      if (error?.code === 'TIMEOUT') {
        throw error;
      }

      if (timedOut) {
        throw timeoutError();
      }

      if (externalSignal?.aborted) {
        throw error;
      }

      const networkError = new Error(
        'Não foi possível conectar à API. Verifique a conexão e tente novamente.'
      );

      networkError.code = 'NETWORK_ERROR';
      networkError.status = null;
      networkError.originalError = error;

      throw networkError;
    } finally {
      if (timeoutTimer) {
        clearTimeout(timeoutTimer);
      }

      if (externalSignal && onExternalAbort) {
        externalSignal.removeEventListener(
          'abort',
          onExternalAbort
        );
      }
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

  async function login(username, password, store) {
    // store é opcional: nome da loja que desambigua o mesmo
    // username em mais de uma loja (MVP usuários). Sem ele, a
    // senha desambigua; a API pede a loja (409 STORE_REQUIRED)
    // só se a mesma senha existir em mais de uma loja.
    const body = { username, password };
    if (store) body.store = store;
    return request('/auth/login', {
      method: 'POST',
      body: JSON.stringify(body)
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

      // Versões para exibição na UI de conflito: base sobre a qual
      // o snapshot local foi montado e última versão confirmada.
      baseVersion: (() => {
        const stored = storageGet(
          window.localStorage,
          BASE_VERSION_KEY
        );
        return stored !== null &&
          Number.isInteger(Number(stored))
          ? Number(stored)
          : null;
      })(),

      localVersion: versionKnown ? version : null,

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

    // UI mínima de resolução: banner persistente para qualquer
    // conflito; modal imediato só no VERSION_CONFLICT (o caso do
    // sync), para não interromper o boot nos demais motivos, que
    // já exibem toast explicativo de quem chamou.
    showConflictUI(conflict);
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
  // UI DE CONFLITO (banner persistente + modal de resolução)
  //
  // Decisão de comportamento: o conflito exige escolha, mas o modal
  // é dispensável ("Fechar e continuar trabalhando") para não
  // travar o caixa — inclusive offline. Enquanto o conflito não é
  // resolvido, um banner fixo avisa e oferece o botão para reabrir
  // a resolução, e nenhum envio é feito (queueStateSave bloqueia).
  // Edições feitas durante o conflito ficam no estado local
  // (memória + IndexedDB) e entram na resolução por "local", que
  // envia o estado atual, não o snapshot guardado no conflito.
  // Sem merge: a escolha é baixar o servidor ou sobrescrevê-lo.
  // DOM programático com classes Bootstrap do próprio app, sem
  // depender de módulo de UI nem de innerHTML com dados.
  // ============================================================

  const CONFLICT_BANNER_ID = 'gst-sync-conflict-banner';
  const CONFLICT_MODAL_ID = 'gst-sync-conflict-modal';
  let resolvingConflict = false;

  function conflictReasonText(conflict) {
    switch (conflict?.reason) {
      case 'VERSION_CONFLICT':
        return 'Há uma versão mais nova dos dados no servidor, ' +
          'provavelmente salva por outro dispositivo ou sessão.';
      case 'STORE_OWNER_MISMATCH':
        return 'Os dados locais pendentes pertencem a outra loja. ' +
          'O envio foi bloqueado para não misturar as lojas.';
      case 'UNKNOWN_BASE_VERSION':
        return 'Não foi possível identificar de qual versão do ' +
          'servidor os dados locais partiram.';
      case 'SERVER_STATE_MISSING_WITH_LOCAL_PENDING':
      case 'SERVER_STATE_MISSING_WITH_LOCAL_BACKUP':
        return 'O servidor ainda não possui dados desta loja, mas ' +
          'este dispositivo possui dados locais.';
      case 'LOCAL_SNAPSHOT_UNAVAILABLE':
        return 'Há uma pendência local marcada, mas seu conteúdo ' +
          'não pôde ser recuperado neste dispositivo.';
      default:
        return 'A sincronização foi pausada para proteger os dados.';
    }
  }

  function ensureConflictBanner() {
    if (!hasConflict()) {
      hideConflictBanner();
      return;
    }

    if (!document.body) {
      document.addEventListener(
        'DOMContentLoaded',
        ensureConflictBanner,
        { once: true }
      );
      return;
    }

    let banner = document.getElementById(CONFLICT_BANNER_ID);

    if (!banner) {
      banner = document.createElement('div');
      banner.id = CONFLICT_BANNER_ID;
      banner.className =
        'alert alert-warning shadow d-flex flex-wrap ' +
        'align-items-center gap-2 mb-0';
      banner.setAttribute('role', 'alert');
      banner.style.cssText =
        'position:fixed;left:12px;right:12px;bottom:12px;' +
        'z-index:1090;';

      const text = document.createElement('span');
      text.className = 'flex-grow-1';
      text.textContent =
        'Sincronização pausada: há um conflito de dados ' +
        'aguardando sua escolha. Você pode continuar trabalhando; ' +
        'nada será enviado até resolver.';
      banner.appendChild(text);

      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'btn btn-warning btn-sm fw-semibold';
      button.textContent = 'Resolver conflito';
      button.addEventListener('click', openConflictModal);
      banner.appendChild(button);

      document.body.appendChild(banner);
    }
  }

  function hideConflictBanner() {
    document.getElementById(CONFLICT_BANNER_ID)?.remove();
  }

  function closeConflictModal() {
    document.getElementById(CONFLICT_MODAL_ID)?.remove();
    // Fechar não resolve: o banner continua até a escolha ser feita.
    ensureConflictBanner();
  }

  function openConflictModal() {
    const conflict = getConflict();

    if (!conflict) {
      hideConflictBanner();
      return;
    }

    if (!document.body) {
      document.addEventListener(
        'DOMContentLoaded',
        openConflictModal,
        { once: true }
      );
      return;
    }

    document.getElementById(CONFLICT_MODAL_ID)?.remove();

    const storeId = currentStoreId();
    const localBlocked =
      !storeId ||
      conflict.storeId !== storeId ||
      (conflict.localOwner &&
        conflict.localOwner !== storeId);
    const remoteBlocked = !conflict.remoteSnapshot;

    const overlay = document.createElement('div');
    overlay.id = CONFLICT_MODAL_ID;
    overlay.setAttribute('role', 'dialog');
    overlay.setAttribute('aria-modal', 'true');
    overlay.setAttribute(
      'aria-label',
      'Conflito de sincronização'
    );
    overlay.style.cssText =
      'position:fixed;inset:0;z-index:1100;' +
      'background:rgba(0,0,0,.55);display:flex;' +
      'align-items:center;justify-content:center;padding:16px;';

    const card = document.createElement('div');
    card.className = 'card shadow-lg';
    card.style.cssText =
      'max-width:560px;width:100%;max-height:90vh;overflow:auto;';

    const body = document.createElement('div');
    body.className = 'card-body p-4';

    const title = document.createElement('h5');
    title.className = 'card-title mb-3';
    title.textContent = 'Conflito de sincronização';
    body.appendChild(title);

    const intro = document.createElement('p');
    intro.textContent = conflictReasonText(conflict);
    body.appendChild(intro);

    const versions = document.createElement('p');
    versions.className = 'text-muted small mb-3';
    const versionParts = [];

    if (Number.isInteger(conflict.baseVersion)) {
      versionParts.push(
        'Versão base deste dispositivo: ' + conflict.baseVersion
      );
    } else if (Number.isInteger(conflict.localVersion)) {
      versionParts.push(
        'Última versão conhecida neste dispositivo: ' +
        conflict.localVersion
      );
    }

    if (Number.isInteger(conflict.remoteVersion)) {
      versionParts.push(
        'Versão no servidor: ' + conflict.remoteVersion
      );
    }

    if (conflict.createdAt) {
      const when = new Date(conflict.createdAt);
      if (!Number.isNaN(when.getTime())) {
        versionParts.push(
          'Conflito detectado em ' +
          when.toLocaleString('pt-BR')
        );
      }
    }

    versions.textContent = versionParts.join(' · ');
    if (versionParts.length > 0) {
      body.appendChild(versions);
    }

    const warning = document.createElement('p');
    warning.className = 'small';
    warning.textContent =
      'Escolha como resolver. Não há mesclagem automática: ' +
      'baixar a versão do servidor descarta as alterações deste ' +
      'dispositivo (inclusive as feitas durante o conflito); ' +
      'manter a sua versão sobrescreve o servidor com o estado ' +
      'atual deste dispositivo.';
    body.appendChild(warning);

    if (localBlocked || remoteBlocked) {
      const blocked = document.createElement('p');
      blocked.className = 'small text-danger';

      if (localBlocked && remoteBlocked) {
        blocked.textContent =
          'Nenhuma das opções está disponível com segurança ' +
          'nesta sessão. Entre com a loja correta e tente de novo.';
      } else if (localBlocked) {
        blocked.textContent =
          'Manter a versão local está bloqueado nesta sessão ' +
          '(loja diferente da dona dos dados locais).';
      } else {
        blocked.textContent =
          'Não há cópia da versão do servidor guardada neste ' +
          'dispositivo para baixar.';
      }

      body.appendChild(blocked);
    }

    const status = document.createElement('p');
    status.className = 'small text-muted mb-3';
    status.setAttribute('aria-live', 'polite');
    body.appendChild(status);

    const actions = document.createElement('div');
    actions.className = 'd-grid gap-2';

    const remoteButton = document.createElement('button');
    remoteButton.type = 'button';
    remoteButton.className = 'btn btn-primary';
    remoteButton.textContent =
      'Baixar a versão do servidor (descarta alterações locais)';
    remoteButton.disabled = remoteBlocked;

    const localButton = document.createElement('button');
    localButton.type = 'button';
    localButton.className = 'btn btn-warning';
    localButton.textContent =
      'Manter a minha versão (sobrescreve o servidor)';
    localButton.disabled = localBlocked;

    const closeButton = document.createElement('button');
    closeButton.type = 'button';
    closeButton.className = 'btn btn-outline-secondary';
    closeButton.textContent = 'Fechar e continuar trabalhando';

    async function choose(choice) {
      if (resolvingConflict) return;
      resolvingConflict = true;

      remoteButton.disabled = true;
      localButton.disabled = true;
      closeButton.disabled = true;
      status.textContent = choice === 'remote'
        ? 'Baixando a versão do servidor…'
        : 'Enviando a versão deste dispositivo…';

      try {
        const resolved = await resolveConflict(choice);

        if (resolved) {
          closeConflictModal();
          return;
        }

        // Falhou (rede, sessão ou novo conflito): reabre com os
        // dados atualizados se o conflito continuar existindo.
        if (hasConflict()) {
          openConflictModal();
          const freshStatus = document.querySelector(
            '#' + CONFLICT_MODAL_ID + ' [aria-live]'
          );
          if (freshStatus) {
            freshStatus.textContent =
              'Não foi possível concluir. Verifique a conexão ' +
              'e tente novamente; seus dados locais foram ' +
              'preservados.';
          }
        } else {
          closeConflictModal();
        }
      } finally {
        resolvingConflict = false;
      }
    }

    remoteButton.addEventListener('click', () => choose('remote'));
    localButton.addEventListener('click', () => choose('local'));
    closeButton.addEventListener('click', closeConflictModal);
    overlay.addEventListener('click', event => {
      if (event.target === overlay && !resolvingConflict) {
        closeConflictModal();
      }
    });
    overlay.addEventListener('keydown', event => {
      if (event.key === 'Escape' && !resolvingConflict) {
        closeConflictModal();
      }
    });

    actions.appendChild(remoteButton);
    actions.appendChild(localButton);
    actions.appendChild(closeButton);
    body.appendChild(actions);
    card.appendChild(body);
    overlay.appendChild(card);
    document.body.appendChild(overlay);

    (remoteBlocked ? localButton : remoteButton).focus();
  }

  function showConflictUI(conflict) {
    ensureConflictBanner();

    if (conflict?.reason === 'VERSION_CONFLICT') {
      openConflictModal();
    }
  }

  // Conflito herdado de uma sessão anterior: banner ao abrir o app
  // (sem modal automático no boot), para o usuário resolver quando
  // quiser pelo botão do banner.
  if (hasConflict()) {
    if (document.readyState === 'loading') {
      document.addEventListener(
        'DOMContentLoaded',
        ensureConflictBanner,
        { once: true }
      );
    } else {
      ensureConflictBanner();
    }
  }

  // ============================================================
  // RESTAURAÇÃO DO ESTADO
  // ============================================================

  async function restoreState(options = {}) {
    // Um restore por vez: o evento online pode disparar durante o
    // restore do boot/login, que já está reconciliando.
    if (restoreInFlight) {
      return false;
    }

    restoreInFlight = true;

    try {
      return await restoreStateInternal(options);
    } finally {
      restoreInFlight = false;
    }
  }

  async function restoreStateInternal(options = {}) {
    // O IndexedDB precisa terminar a hidratação antes de qualquer leitura do snapshot.
    if (window.state?.ready && typeof window.state.ready.then === 'function') {
      await window.state.ready;
    }

    // O modo offline não deve repetir chamadas de rede nem iniciar reconciliação remota.
    if (options.offline === true) {
      // Boot offline: a base das edições é a última versão
      // confirmada persistida, nunca 0 por desconhecimento.
      loadPersistedConfirmedVersion();
      bootRestoreCompleted = true;
      console.warn('[GST API] Inicialização offline: snapshot local preservado; sincronização remota adiada.');
      return false;
    }

    if (!isConfigured()) {
      console.warn(
        '[GST API] API não configurada. Aplicação continuará local.'
      );

      loadPersistedConfirmedVersion();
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
      let localPending =
        storageGet(window.localStorage, DIRTY_KEY) === '1';

      let localSnapshot = getLocalSnapshot();

      let localOwner = storageGet(
        window.localStorage,
        OWNER_KEY
      );

      // Primeiro consulta o servidor.
      const result = await request('/state', {
        timeoutMs: STATE_TIMEOUT_MS
      });

      version = Number.isInteger(result.version)
        ? result.version
        : 0;
      versionKnown = Number.isInteger(result.version);

      // Edição feita enquanto o GET estava em andamento (ex.:
      // reconciliação no evento online): ela marcou dirty com a
      // base anterior e não pode ser sobrescrita pela adoção do
      // estado do servidor. Passa a valer o caminho de pendência
      // local, que envia com a base congelada (409 se o servidor
      // tiver avançado, caindo na UI de conflito).
      if (
        !localPending &&
        storageGet(window.localStorage, DIRTY_KEY) === '1'
      ) {
        localPending = true;
        localSnapshot = getLocalSnapshot();
        localOwner = storageGet(window.localStorage, OWNER_KEY);
      }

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

      // Restore confirmou a versão do servidor: persiste para o
      // próximo boot offline partir dela. Se há pendência local,
      // a base do envio continua sendo BASE_VERSION_KEY, então
      // isto não mascara um conflito real.
      if (versionKnown) {
        persistConfirmedVersion(version, storeId);
      }

      // --------------------------------------------------------
      // CONFLITO JÁ EXISTENTE
      // --------------------------------------------------------

      if (hasConflict()) {
        // Atualiza a cópia remota do conflito com o estado recém-
        // lido, para a resolução não trabalhar com versão velha.
        const existing = getConflict();

        if (
          existing &&
          existing.storeId === storeId &&
          result.state
        ) {
          existing.remoteSnapshot = result.state;
          existing.remoteVersion = version;
          storageSet(
            window.localStorage,
            CONFLICT_KEY,
            JSON.stringify(existing)
          );
        }

        bootRestoreCompleted = true;
        ensureConflictBanner();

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
        // Sem resposta do servidor, a base das edições offline é a
        // última versão confirmada persistida.
        loadPersistedConfirmedVersion();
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
      // A edição fica no estado local (memória + IndexedDB) e
      // entra na resolução por "local", que envia o estado atual.
      // O banner lembra que há uma escolha pendente, sem abrir o
      // modal a cada edição.
      console.warn(
        '[GST API] Save bloqueado: conflito requer reconciliação.'
      );
      ensureConflictBanner();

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
    // Sem pendência, a base é a última versão confirmada — vinda
    // do servidor nesta sessão ou da persistência (boot offline),
    // nunca 0 só porque o app abriu sem rede.
    if (
      storageGet(window.localStorage, DIRTY_KEY) !== '1'
    ) {
      loadPersistedConfirmedVersion();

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

  // Aplica uma confirmação do servidor (200 ou 409 espúrio com
  // estado idêntico): persiste a versão confirmada e só limpa o
  // dirty se nenhuma edição mais nova tiver entrado durante o
  // envio; havendo edição mais nova, ela passa a usar a versão
  // recém-confirmada como base e continua pendente.
  function notifySnapshotSynced(confirmedVersion, generation) {
    // O snapshot só é considerado confirmado depois do ACK transacional
    // do backend. O ledger usa este evento para liberar a fila dependente.
    try {
      window.dispatchEvent(new CustomEvent('gst:snapshot-synced', {
        detail: {
          version: confirmedVersion,
          generation,
          dirty: storageGet(window.localStorage, DIRTY_KEY) === '1'
        }
      }));
    } catch (error) {
      console.warn('[GST API] Não foi possível notificar o ACK do snapshot:', error);
    }
  }

  function applyConfirmedVersion(confirmedVersion, generation) {
    persistConfirmedVersion(confirmedVersion);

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
      storageSet(
        window.localStorage,
        BASE_VERSION_KEY,
        confirmedVersion
      );
    }
  }

  async function performSave(
    snapshot,
    generation,
    requestSessionGeneration,
    fallbackBaseVersion
  ) {
    saveInFlight += 1;

    try {
      return await performSaveInternal(
        snapshot,
        generation,
        requestSessionGeneration,
        fallbackBaseVersion
      );
    } finally {
      saveInFlight -= 1;
    }
  }

  async function performSaveInternal(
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
      ensureConflictBanner();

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

    // Retry com backoff + timeout. Repetir o mesmo snapshot com a
    // mesma base é seguro: a barreira de versão do servidor impede
    // aplicar duas vezes — se a resposta de um envio confirmado se
    // perder (rede/timeout/5xx após o commit), a repetição recebe
    // 409 e o estado remoto idêntico ao enviado é tratado como
    // confirmação (ver abaixo), sem travar em conflito falso.
    // Deleções pendentes capturadas uma única vez por envio: as
    // tentativas de retry mandam exatamente a mesma lista, e uma
    // exclusão feita durante o envio entra no próximo snapshot —
    // nunca é limpa da fila por um ack que não a incluía.
    const sentDeletions = pendingDeletions(currentStoreId());

    for (
      let attempt = 1;
      attempt <= RETRY_MAX_ATTEMPTS;
      attempt += 1
    ) {
      try {
        const result = await request('/sync/snapshot', {
          method: 'PUT',
          timeoutMs: SYNC_TIMEOUT_MS,

          body: JSON.stringify({
            state: snapshot,
            version: baseVersion,
            // Campo novo opcional (Etapa 3): servidor antigo ignora,
            // cliente antigo não envia. Só vai quando há deleção.
            ...(sentDeletions.length > 0
              ? { deletions: sentDeletions }
              : {})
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

        const pendingSections = Array.isArray(
          result.pending_sections
        )
          ? result.pending_sections
          : [];

        applyConfirmedVersion(result.version, generation);

        // Ack das deleções: sem deletions_applied na resposta
        // (servidor pré-Etapa 3), a fila é mantida integralmente.
        if (Array.isArray(result.deletions_applied)) {
          clearAckedDeletions(result.deletions_applied);
        }
        if (
          Array.isArray(result.deletions_rejected) &&
          result.deletions_rejected.length > 0
        ) {
          console.warn(
            '[GST API] Deleções recusadas pelo servidor ' +
            '(permanecem na fila):',
            result.deletions_rejected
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
            version: result.version,
            generation,
            attempt,
            pendingSections
          }
        );
        notifySnapshotSynced(result.version, generation);

        return true;

      } catch (error) {
        if (requestSessionGeneration !== sessionGeneration) {
          return false;
        }

        // ------------------------------------------------------
        // CONFLITO DE VERSÃO
        // --------------------------------------------------------

        if (
          error.status === 409 &&
          error.code === 'VERSION_CONFLICT'
        ) {
          // 409 espúrio: a resposta de um envio já confirmado se
          // perdeu e a repetição esbarrou na versão nova — mas o
          // estado no servidor é exatamente o snapshot enviado.
          // Nesse caso já está confirmado: adota a versão do
          // servidor sem pedir escolha ao usuário. A comparação é
          // por JSON canônico (ordem de chaves do JSONB não
          // importa) e só acontece neste caminho de conflito.
          if (
            Number.isInteger(error.version) &&
            snapshotsEqual(error.remoteState, snapshot)
          ) {
            applyConfirmedVersion(error.version, generation);
            // O envio confirmado cuja resposta se perdeu carregava
            // exatamente sentDeletions: elas foram aplicadas na
            // mesma transação do snapshot.
            clearAckedDeletions(sentDeletions);
            lastConflictToast = false;

            console.info(
              '[GST API] Envio já estava confirmado no servidor ' +
              '(resposta anterior perdida). Versão adotada:',
              error.version
            );
            notifySnapshotSynced(error.version, generation);

            return true;
          }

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

        // ------------------------------------------------------
        // RETRY: só rede/timeout/5xx, com backoff + jitter.
        // Se o navegador já sabe que está offline, não queima as
        // tentativas: o próximo evento online inicia novo ciclo.
        // --------------------------------------------------------

        if (
          isRetryableSyncError(error) &&
          attempt < RETRY_MAX_ATTEMPTS &&
          navigator.onLine !== false
        ) {
          const baseDelay =
            RETRY_BASE_DELAYS_MS[attempt - 1] || 8000;
          const delay = Math.round(
            baseDelay * (0.75 + Math.random() * 0.5)
          );

          console.warn(
            '[GST API] Falha temporária na sincronização ' +
            `(tentativa ${attempt}/${RETRY_MAX_ATTEMPTS}). ` +
            `Nova tentativa em ${delay}ms.`,
            {
              message: error.message,
              status: error.status ?? null,
              code: error.code ?? null
            }
          );

          await sleep(delay);

          if (
            requestSessionGeneration !== sessionGeneration ||
            hasConflict() ||
            !readAuth()
          ) {
            return false;
          }

          continue;
        }

        // ------------------------------------------------------
        // DEMAIS ERROS (inclui retry esgotado)
        // --------------------------------------------------------

        console.error(
          '[GST API] Falha na sincronização:',
          {
            message: error.message,
            status: error.status ?? null,
            code: error.code ?? null,
            version: error.version ?? null,
            details: error.details ?? null,
            response: error.responseBody ?? null,
            attempts: attempt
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
            'Erro interno no servidor. O backup local foi preservado e o envio será tentado novamente ao reconectar ou na próxima alteração.',
            'warning'
          );

        } else {
          console.warn(
            '[GST API] Sincronização pendente. Aguardando reconexão.'
          );
        }

        // DIRTY_KEY permanece ativo.
        // BASE_VERSION_KEY permanece preservado.
        // Nenhum snapshot é descartado. Um novo ciclo de retry
        // começa no próximo evento online ou na próxima edição.

        return false;
      }
    }

    return false;
  }

  // ============================================================
  // RECONCILIAÇÃO DE CONFLITOS
  // ============================================================

  // Resolve o conflito pendente. Assíncrona: resolve true somente
  // quando a escolha foi aplicada (remote: estado adotado; local:
  // servidor confirmou o envio). Sem merge.
  //
  // Correção em relação à versão anterior: resolver por "local"
  // envia o estado ATUAL deste dispositivo — incluindo edições
  // feitas durante o conflito — e não o snapshot guardado quando o
  // conflito foi detectado; e o dirty só é limpo pela confirmação
  // do servidor (applyConfirmedVersion), nunca pela escolha em si.
  async function resolveConflict(choice) {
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
      showToast(
        'A resolução está bloqueada nesta sessão: os dados em ' +
        'conflito pertencem a outra loja.',
        'warning'
      );

      return false;
    }

    // ----------------------------------------------------------
    // ESCOLHA DO SERVIDOR (descarta alterações locais)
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

      let selected = conflict.remoteSnapshot;
      let remoteVersion = conflict.remoteVersion;

      // Busca a versão mais recente do servidor: a cópia guardada
      // no conflito pode ter ficado velha se outro dispositivo
      // salvou de novo. Sem rede, usa a cópia guardada (a próxima
      // sincronização detectaria qualquer avanço com um novo 409,
      // sem perda além do descarte já escolhido pelo usuário).
      try {
        const result = await request('/state', {
          timeoutMs: STATE_TIMEOUT_MS
        });

        if (result.state) {
          selected = result.state;
          remoteVersion = Number.isInteger(result.version)
            ? result.version
            : remoteVersion;
        } else {
          // Servidor ficou sem estado depois do conflito: adotar a
          // cópia velha ressuscitaria dados. Atualiza o conflito e
          // deixa o usuário escolher manter a versão local.
          conflict.remoteSnapshot = null;
          conflict.remoteVersion = Number.isInteger(result.version)
            ? result.version
            : remoteVersion;
          storageSet(
            window.localStorage,
            CONFLICT_KEY,
            JSON.stringify(conflict)
          );
          showToast(
            'O servidor não possui mais dados desta loja. ' +
            'Mantenha a versão deste dispositivo ou feche e ' +
            'revise antes de decidir.',
            'warning'
          );

          return false;
        }
      } catch (error) {
        if (error.status === 401 || error.status === 403) {
          showToast(
            'Sessão expirada ou não autorizada. Faça login ' +
            'novamente para resolver o conflito.',
            'warning'
          );

          return false;
        }

        if (!selected) {
          showToast(
            'Sem conexão e sem cópia da versão do servidor neste ' +
            'dispositivo. Reconecte para baixar a versão do ' +
            'servidor.',
            'warning'
          );

          return false;
        }

        showToast(
          'Sem conexão: usando a cópia da versão do servidor do ' +
          'momento do conflito.',
          'warning'
        );
      }

      if (!selected) {
        console.error(
          '[GST API] Snapshot remoto não está disponível.'
        );

        return false;
      }

      // Atualiza o estado primeiro; só depois limpa as marcas.
      window.state.replaceFromServer(selected);

      storageRemove(window.localStorage, CONFLICT_KEY);
      storageRemove(window.localStorage, DIRTY_KEY);
      storageRemove(window.localStorage, BASE_VERSION_KEY);

      if (Number.isInteger(remoteVersion)) {
        persistConfirmedVersion(remoteVersion, storeId);
      }

      storageSet(
        window.localStorage,
        OWNER_KEY,
        storeId
      );

      lastConflictToast = false;
      hideConflictBanner();

      showToast(
        'Conflito resolvido: versão do servidor baixada.',
        'success'
      );

      console.info(
        '[GST API] Conflito resolvido usando estado remoto.'
      );

      return true;
    }

    // ----------------------------------------------------------
    // ESCOLHA DO ESTADO LOCAL (sobrescreve o servidor)
    // ----------------------------------------------------------

    if (
      conflict.localOwner &&
      conflict.localOwner !== storeId
    ) {
      console.error(
        '[GST API] Snapshot local pertence a outra loja.'
      );
      showToast(
        'Manter a versão local está bloqueado: os dados locais ' +
        'pertencem a outra loja.',
        'warning'
      );

      return false;
    }

    // Estado atual, com as edições feitas durante o conflito.
    const currentSnapshot =
      getLocalSnapshot() || conflict.localSnapshot;

    if (!currentSnapshot) {
      console.error(
        '[GST API] Snapshot local não está disponível.'
      );
      showToast(
        'Não foi possível recuperar os dados locais para enviar.',
        'warning'
      );

      return false;
    }

    const remoteVersion = Number.isInteger(
      conflict.remoteVersion
    )
      ? conflict.remoteVersion
      : (versionKnown ? version : null);

    if (!Number.isInteger(remoteVersion)) {
      console.error(
        '[GST API] Versão do servidor desconhecida. ' +
        'Sobrescrita bloqueada.'
      );
      showToast(
        'A versão atual do servidor é desconhecida. Reconecte ' +
        'para verificar antes de sobrescrever.',
        'warning'
      );

      return false;
    }

    // A intenção de resolução fica registrada em dirty + base
    // (versão do servidor): se o envio falhar por rede, o próximo
    // online/boot reenvia com a mesma base; se o servidor tiver
    // avançado de novo, um novo 409 recria o conflito e a UI.
    // Por isso o marcador de conflito pode sair antes da
    // confirmação — mas o dirty, não: ele só limpa quando o
    // servidor confirma (applyConfirmedVersion).
    storageRemove(window.localStorage, CONFLICT_KEY);
    hideConflictBanner();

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

    const generation =
      Number(
        storageGet(window.localStorage, GENERATION_KEY) || 0
      ) + 1;

    storageSet(
      window.localStorage,
      GENERATION_KEY,
      generation
    );

    version = remoteVersion;
    versionKnown = true;
    lastConflictToast = false;
    bootRestoreCompleted = true;

    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }

    // Envia já (sem debounce) e aguarda a confirmação. Edições
    // feitas durante o envio incrementam a generation e mantêm o
    // dirty; o laço reenvia o estado atual até confirmar tudo
    // (limitado: se o usuário não parar de editar, o restante
    // segue pelo fluxo normal de sync).
    const requestSessionGeneration = sessionGeneration;

    for (let round = 0; round < 5; round += 1) {
      const snapshotToSend =
        getLocalSnapshot() || currentSnapshot;
      const generationToSend = Number(
        storageGet(window.localStorage, GENERATION_KEY) || 0
      );
      const baseToSend = Number(
        storageGet(window.localStorage, BASE_VERSION_KEY)
      );

      if (saveTimer) {
        clearTimeout(saveTimer);
        saveTimer = null;
      }

      const confirmed = await saveSnapshot(
        snapshotToSend,
        generationToSend,
        requestSessionGeneration,
        Number.isInteger(baseToSend)
          ? baseToSend
          : remoteVersion
      );

      if (!confirmed) {
        // Rede (dirty/base preservados para o próximo ciclo) ou
        // novo conflito (UI já reaberta pelo markConflict).
        return false;
      }

      if (
        storageGet(window.localStorage, DIRTY_KEY) !== '1'
      ) {
        showToast(
          'Conflito resolvido: sua versão foi enviada ao servidor.',
          'success'
        );

        console.info(
          '[GST API] Conflito resolvido usando estado local atual.'
        );

        return true;
      }

      if (hasConflict()) {
        return false;
      }
    }

    console.info(
      '[GST API] Resolução local confirmada; alterações recentes ' +
      'seguem pendentes pelo fluxo normal de sincronização.'
    );

    return true;
  }

  // ============================================================
  // SESSÃO
  // ============================================================

  function clearSession() {
    sessionGeneration += 1;

    version = 0;
    versionKnown = false;

    bootRestoreCompleted = false;

    if (saveTimer) {
      clearTimeout(saveTimer);
    }

    saveTimer = null;
    lastConflictToast = false;

    // Fecha a UI de conflito da sessão que saiu; o marcador
    // persistido é preservado e o banner volta no próximo login
    // (restoreState). Não remover DIRTY_KEY, BASE_VERSION_KEY,
    // CONFIRMED_VERSION_KEY, DELETIONS_KEY ou snapshot: o backup
    // offline, a última versão confirmada e as deleções pendentes
    // devem sobreviver à sessão (a fila é filtrada por loja).
    document.getElementById(CONFLICT_MODAL_ID)?.remove();
    hideConflictBanner();
  }

  // ============================================================
  // RECONEXÃO
  //
  // Ao reconectar:
  // - com conflito: só garante o banner (nada é enviado);
  // - com dirty: reenvia o estado atual (novo ciclo de retry);
  // - sem dirty: re-restore — busca GET /api/state e adota
  //   versão/estado do servidor, SEM criar dirty. Antes, o
  //   handler enfileirava um save sempre, criando dirty (com
  //   base 0 no boot offline) mesmo sem nenhuma edição.
  // ============================================================

  async function reconcileOnReconnect() {
    if (
      !isConfigured() ||
      !readAuth() ||
      !bootRestoreCompleted
    ) {
      return;
    }

    if (hasConflict()) {
      ensureConflictBanner();
      return;
    }

    // Restore ou envio já em andamento já está reconciliando
    // (o envio tem seu próprio ciclo de retry com backoff).
    if (restoreInFlight || saveInFlight > 0) {
      return;
    }

    const dirty =
      storageGet(window.localStorage, DIRTY_KEY) === '1';

    if (dirty) {
      const localSnapshot = getLocalSnapshot();

      if (localSnapshot) {
        console.info(
          '[GST API] Conexão restabelecida. ' +
          'Reenviando alterações pendentes.'
        );

        queueStateSave(localSnapshot);
      }

      return;
    }

    console.info(
      '[GST API] Conexão restabelecida. ' +
      'Verificando versão do servidor.'
    );

    try {
      await restoreState();
    } catch (error) {
      // Erro HTTP no re-restore (ex.: sessão expirada): mantém o
      // estado local e avisa, sem derrubar o handler do evento.
      console.warn(
        '[GST API] Reconciliação ao reconectar falhou:',
        {
          message: error.message,
          status: error.status ?? null,
          code: error.code ?? null
        }
      );

      if (error.status === 401) {
        showToast(
          'Sessão expirada ou não autorizada. Faça login novamente.',
          'warning'
        );
      }
    }
  }

  window.addEventListener('online', function () {
    reconcileOnReconnect();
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
      versionKnown,
      confirmedVersion: versionKnown ? version : null,
      persistedConfirmedVersion:
        readPersistedConfirmedVersion(),
      saveInFlight,
      restoreInFlight,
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
      ),
      pendingDeletions: readDeletionQueue().length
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
    queueDeletion,
    clearSession,
    getConflict,
    resolveConflict,
    // Abre o modal de resolução (o banner também oferece o botão).
    showConflictResolution: openConflictModal,
    reconcileOnReconnect,
    isBootRestored,
    getSyncStatus
  };

})();
