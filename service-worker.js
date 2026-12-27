
/**
 * ============================================================================
 * SERVICE WORKER — GST MARKET PRO
 * ============================================================================
 * Desenvolvido por: Dione Castro Alves — InNovaIdeia
 * Versão: 1.0.7
 *
 * Estratégias:
 * - Cache First: assets estáticos versionados.
 * - Cache First: recursos CDN, com cache isolado.
 * - Network First: API pública e recursos dinâmicos permitidos.
 * - Stale While Revalidate: documentos HTML.
 * - Network Only: requisições autenticadas.
 *
 * Segurança:
 * - Nunca armazena respostas autenticadas.
 * - Não armazena respostas não-GET.
 * - Não armazena respostas HTTP de erro.
 * - Limpa somente caches pertencentes ao GST Market.
 * - Não apaga IndexedDB nem localStorage.
 *
 * IMPORTANTE:
 * A sincronização dos dados de negócio permanece sob
 * responsabilidade do api-client.js.
 * ============================================================================
 */

'use strict';

// ============================================================================
// CONFIGURAÇÃO
// ============================================================================

const CACHE_VERSION = 'v1.0.14'; // Tela Loja (gerenciar nome da loja) + login tolerante a acentos

const CACHE_PREFIX = 'gst-';

const CACHE_STATIC  = `${CACHE_PREFIX}static-${CACHE_VERSION}`;
const CACHE_CDN     = `${CACHE_PREFIX}cdn-${CACHE_VERSION}`;
const CACHE_DYNAMIC = `${CACHE_PREFIX}dynamic-${CACHE_VERSION}`;
const CACHE_IMAGES  = `${CACHE_PREFIX}images-${CACHE_VERSION}`;

const VALID_CACHES = [
  CACHE_STATIC,
  CACHE_CDN,
  CACHE_DYNAMIC,
  CACHE_IMAGES
];

const MAX_CACHE_SIZE = {
  dynamic: 50,
  images: 30,
  cdn: 40
};

const BASE_URL = new URL('./', self.location.href);

const BASE = BASE_URL.href;

// ============================================================================
// ASSETS ESTÁTICOS
// ============================================================================

const STATIC_ASSETS = [
  BASE,
  `${BASE}index.html`,
  `${BASE}manifest.json`,

  // CSS
  `${BASE}css/style.css`,
  `${BASE}css/interface-polish.css`,
  `${BASE}css/admin-dark.css`,

  // Núcleo JavaScript
  `${BASE}js/storage.js`,
  `${BASE}js/idb-store.js`,
  `${BASE}js/app.js`,
  `${BASE}js/utils.js`,
  `${BASE}js/utils-mask-patch.js`,
  `${BASE}js/state.js`,
  `${BASE}js/api-config.js`,
  `${BASE}js/api-client.js`,
  `${BASE}js/theme.js`,
  `${BASE}js/commands.js`,
  `${BASE}js/init.js`,

  // Componentes
  `${BASE}js/modules/product-edit.js`,
  `${BASE}js/components/modals.js`,
  `${BASE}js/components/pagination.js`,

  // Autenticação
  `${BASE}js/modules/auth.js`,

  // Módulos
  `${BASE}js/modules/dashboard.js`,
  `${BASE}js/modules/admin-dashboard.js`,
  `${BASE}js/modules/pdv.js`,
  `${BASE}js/modules/estoque.js`,
  `${BASE}js/modules/clientes.js`,
  `${BASE}js/modules/fornecedores.js`,
  `${BASE}js/modules/relatorios.js`,
  `${BASE}js/modules/fidelidade.js`,
  `${BASE}js/modules/pedidos.js`,
  `${BASE}js/modules/users.js`,
  `${BASE}js/modules/loja.js`,
  `${BASE}js/modules/price-intelligence.js`,
  `${BASE}js/modules/price-monitor.js`,
  `${BASE}js/modules/price-survey.js`,

  // Ícones
  `${BASE}icons/gst-market.svg`
];

// ============================================================================
// ASSETS CDN
// ============================================================================

const CDN_ASSETS = [
  'https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css',

  'https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.3/font/bootstrap-icons.min.css',

  'https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/js/bootstrap.bundle.min.js',

  'https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap'
];

// ============================================================================
// HELPERS
// ============================================================================

function isHttpRequest(request) {
  return request.url.startsWith('http://') ||
         request.url.startsWith('https://');
}

function isSameOrigin(url) {
  return url.origin === self.location.origin;
}

function isCdnResource(url) {
  return [
    'cdn.jsdelivr.net',
    'fonts.googleapis.com',
    'fonts.gstatic.com',
    'cdnjs.cloudflare.com'
  ].includes(url.hostname);
}

function isStaticAsset(url) {
  return /\.(css|js|woff2?|ttf|eot|svg|ico)$/i.test(url.pathname);
}

function isImage(url) {
  return /\.(jpe?g|png|gif|webp|avif)$/i.test(url.pathname);
}

function isApiRequest(url) {
  const basePath = BASE_URL.pathname.replace(/\/$/, '');

  return (
    url.pathname.startsWith(`${basePath}/api/`) ||
    url.pathname.startsWith(`${basePath}/data/`) ||
    url.pathname.startsWith('/api/') ||
    url.pathname.startsWith('/data/')
  );
}

function isCacheableResponse(response) {
  if (!response || response.status !== 200) {
    return false;
  }

  if (response.type === 'opaque') {
    return false;
  }

  if (response.headers.has('Set-Cookie')) {
    return false;
  }

  const cacheControl = (
    response.headers.get('Cache-Control') || ''
  ).toLowerCase();

  if (
    cacheControl.includes('no-store') ||
    cacheControl.includes('private')
  ) {
    return false;
  }

  return true;
}

function hasSensitiveRequest(request) {
  return (
    request.headers.has('Authorization') ||
    request.headers.has('Cookie')
  );
}

// ============================================================================
// INSTALL
// ============================================================================

self.addEventListener('install', event => {
  console.log(`[SW] Instalando ${CACHE_VERSION}`);

  event.waitUntil(
    Promise.all([
      cacheStaticAssets(),
      cacheCdnAssets()
    ])
    .then(() => {
      console.log('[SW] Instalação concluída.');

      return self.skipWaiting();
    })
    .catch(error => {
      console.error('[SW] Erro na instalação:', error);

      // A falha de um asset individual não impede o SW
      // de ser instalado, mas falhas estruturais são registradas.
      return self.skipWaiting();
    })
  );
});

async function cacheStaticAssets() {
  const cache = await caches.open(CACHE_STATIC);

  const results = await Promise.allSettled(
    STATIC_ASSETS.map(async url => {
      try {
        const response = await fetch(url, {
          cache: 'reload'
        });

        if (!isCacheableResponse(response)) {
          throw new Error(
            `Resposta não armazenável: ${response.status} — ${url}`
          );
        }

        await cache.put(url, response);

        return url;

      } catch (error) {
        console.warn(
          '[SW] Asset não armazenado:',
          url,
          error.message
        );

        throw error;
      }
    })
  );

  const failed = results.filter(
    result => result.status === 'rejected'
  ).length;

  console.log(
    `[SW] Assets estáticos: ${STATIC_ASSETS.length - failed}/${STATIC_ASSETS.length}`
  );
}

async function cacheCdnAssets() {
  const cache = await caches.open(CACHE_CDN);

  const results = await Promise.allSettled(
    CDN_ASSETS.map(async url => {
      try {
        const response = await fetch(url);

        if (!isCacheableResponse(response)) {
          throw new Error(
            `CDN retornou resposta não armazenável: ${url}`
          );
        }

        await cache.put(url, response);

        return url;

      } catch (error) {
        console.warn(
          '[SW] CDN indisponível:',
          url,
          error.message
        );

        throw error;
      }
    })
  );

  const failed = results.filter(
    result => result.status === 'rejected'
  ).length;

  console.log(
    `[SW] CDN: ${CDN_ASSETS.length - failed}/${CDN_ASSETS.length}`
  );
}

// ============================================================================
// ACTIVATE
// ============================================================================

self.addEventListener('activate', event => {
  console.log(`[SW] Ativando ${CACHE_VERSION}`);

  event.waitUntil(
    Promise.all([
      removeObsoleteCaches(),
      enableNavigationPreload()
    ])
    .then(() => self.clients.claim())
    .then(() => {
      console.log('[SW] Ativação concluída.');
    })
  );
});

async function removeObsoleteCaches() {
  const keys = await caches.keys();

  const obsolete = keys.filter(key =>
    key.startsWith(CACHE_PREFIX) &&
    !VALID_CACHES.includes(key)
  );

  await Promise.all(
    obsolete.map(async key => {
      console.log('[SW] Removendo cache antigo:', key);

      return caches.delete(key);
    })
  );

  console.log(
    `[SW] Caches antigos removidos: ${obsolete.length}`
  );
}

async function enableNavigationPreload() {
  try {
    if (self.registration.navigationPreload) {
      await self.registration.navigationPreload.enable();
    }
  } catch (error) {
    console.warn(
      '[SW] Navigation Preload indisponível:',
      error
    );
  }
}

// ============================================================================
// FETCH
// ============================================================================

self.addEventListener('fetch', event => {
  const request = event.request;

  if (request.method !== 'GET') {
    return;
  }

  if (!isHttpRequest(request)) {
    return;
  }

  const url = new URL(request.url);

  // Não interceptar extensões de navegador ou origens não previstas.
  if (
    !isSameOrigin(url) &&
    !isCdnResource(url)
  ) {
    return;
  }

  // Documentos HTML
  if (request.mode === 'navigate') {
    event.respondWith(
      staleWhileRevalidate(request, CACHE_DYNAMIC)
    );

    return;
  }

  // CDN
  if (isCdnResource(url)) {
    event.respondWith(
      cacheFirst(request, CACHE_CDN)
    );

    return;
  }

  // API
  if (isApiRequest(url)) {

    // Nunca armazenar dados autenticados.
    if (hasSensitiveRequest(request)) {
      event.respondWith(fetch(request));
      return;
    }

    event.respondWith(
      networkFirst(request, CACHE_DYNAMIC)
    );

    return;
  }

  // Arquivos estáticos
  if (isStaticAsset(url)) {
    event.respondWith(
      cacheFirst(request, CACHE_STATIC)
    );

    return;
  }

  // Imagens
  if (isImage(url)) {
    event.respondWith(
      cacheFirst(request, CACHE_IMAGES)
    );

    return;
  }

  // Demais recursos da aplicação.
  event.respondWith(
    staleWhileRevalidate(request, CACHE_DYNAMIC)
  );
});

// ============================================================================
// CACHE FIRST
// ============================================================================

async function cacheFirst(request, cacheName) {
  const cache = await caches.open(cacheName);

  try {
    const cached = await cache.match(request);

    if (cached) {
      return cached;
    }

    const response = await fetch(request);

    if (isCacheableResponse(response)) {
      await cache.put(request, response.clone());

      await trimCache(
        cacheName,
        cacheName === CACHE_IMAGES
          ? MAX_CACHE_SIZE.images
          : cacheName === CACHE_CDN
            ? MAX_CACHE_SIZE.cdn
            : MAX_CACHE_SIZE.dynamic
      );
    }

    return response;

  } catch (error) {
    console.warn('[SW] Cache First:', error);

    const cached = await cache.match(request);

    if (cached) {
      return cached;
    }

    return offlinePage();
  }
}

// ============================================================================
// NETWORK FIRST
// ============================================================================

async function networkFirst(request, cacheName) {
  try {
    const response = await fetch(request);

    if (!isCacheableResponse(response)) {
      return response;
    }

    const cache = await caches.open(cacheName);

    await cache.put(
      request,
      response.clone()
    );

    await trimCache(
      cacheName,
      MAX_CACHE_SIZE.dynamic
    );

    return response;

  } catch (error) {
    console.warn(
      '[SW] Network First: rede indisponível.'
    );

    const cache = await caches.open(cacheName);

    const cached = await cache.match(request);

    if (cached) {
      return cached;
    }

    return offlineApiResponse();
  }
}

// ============================================================================
// STALE WHILE REVALIDATE
// ============================================================================

async function staleWhileRevalidate(request, cacheName) {
  const cache = await caches.open(cacheName);

  const cached = await cache.match(request);

  const networkFetch = fetch(request)
    .then(async response => {
      if (isCacheableResponse(response)) {
        await cache.put(
          request,
          response.clone()
        );

        await trimCache(
          cacheName,
          MAX_CACHE_SIZE.dynamic
        );
      }

      return response;
    })
    .catch(error => {
      console.warn(
        '[SW] Revalidação indisponível:',
        error
      );

      return null;
    });

  if (cached) {
    // Atualização em segundo plano.
    return cached;
  }

  return (
    await networkFetch
  ) || offlinePage();
}

// ============================================================================
// CACHE SIZE
// ============================================================================

async function trimCache(cacheName, maxSize) {
  try {
    const cache = await caches.open(cacheName);

    const keys = await cache.keys();

    if (keys.length <= maxSize) {
      return;
    }

    const excess = keys.slice(
      0,
      keys.length - maxSize
    );

    await Promise.all(
      excess.map(request =>
        cache.delete(request)
      )
    );

  } catch (error) {
    console.warn(
      '[SW] Erro ao limitar cache:',
      error
    );
  }
}

// ============================================================================
// OFFLINE RESPONSES
// ============================================================================

function offlinePage() {
  return new Response(
    `<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Offline — GST Market</title>
  <style>
    body {
      font-family: system-ui, sans-serif;
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 100vh;
      margin: 0;
      padding: 24px;
      box-sizing: border-box;
      background: #0d6efd;
      color: white;
      text-align: center;
    }
    .card { max-width: 460px; }
    .icon { font-size: 4rem; }
    button {
      padding: 12px 24px;
      border: 0;
      border-radius: 8px;
      background: white;
      color: #0d6efd;
      font-weight: 600;
      cursor: pointer;
    }
  </style>
</head>
<body>
  <main class="card">
    <div class="icon">📡</div>
    <h1>Você está offline</h1>
    <p>Seus dados locais continuam preservados. Verifique sua conexão e tente novamente.</p>
    <button onclick="location.reload()">Tentar novamente</button>
  </main>
</body>
</html>`,
    {
      status: 503,
      statusText: 'Service Unavailable',
      headers: {
        'Content-Type': 'text/html;charset=utf-8',
        'Cache-Control': 'no-store'
      }
    }
  );
}

function offlineApiResponse() {
  return new Response(
    JSON.stringify({
      success: false,
      offline: true,
      message: 'API indisponível. Verifique sua conexão.'
    }),
    {
      status: 503,
      statusText: 'Service Unavailable',
      headers: {
        'Content-Type': 'application/json',
        'Cache-Control': 'no-store'
      }
    }
  );
}

// ============================================================================
// MESSAGE EVENTS
// ============================================================================

self.addEventListener('message', event => {
  const message = event.data || {};

  switch (message.type) {

    case 'SKIP_WAITING':
      event.waitUntil(
        self.skipWaiting()
      );
      break;

    case 'CACHE_URLS':
      event.waitUntil(
        cacheAdditionalUrls(message.urls || [])
      );
      break;

    case 'CLEAR_CACHE':
      event.waitUntil(
        clearGstCaches()
      );
      break;

    case 'GET_VERSION':
      if (event.ports && event.ports[0]) {
        event.ports[0].postMessage({
          version: CACHE_VERSION,
          scope: self.registration.scope
        });
      }
      break;

    default:
      console.warn(
        '[SW] Mensagem desconhecida:',
        message.type
      );
  }
});

async function cacheAdditionalUrls(urls) {
  const cache = await caches.open(CACHE_DYNAMIC);

  const validUrls = urls.filter(value => {
    try {
      const url = new URL(value, BASE);

      return (
        isSameOrigin(url) &&
        !isApiRequest(url)
      );
    } catch {
      return false;
    }
  });

  await Promise.allSettled(
    validUrls.map(async value => {
      const url = new URL(value, BASE);

      const response = await fetch(url.href);

      if (isCacheableResponse(response)) {
        await cache.put(
          url.href,
          response.clone()
        );
      }
    })
  );
}

async function clearGstCaches() {
  const keys = await caches.keys();

  await Promise.all(
    keys
      .filter(key => key.startsWith(CACHE_PREFIX))
      .map(key => caches.delete(key))
  );

  console.log('[SW] Caches GST removidos.');

  // Atenção:
  // Esta operação não remove IndexedDB ou localStorage.
}

// ============================================================================
// BACKGROUND SYNC
// ============================================================================

self.addEventListener('sync', event => {
  if (event.tag === 'sync-data') {
    event.waitUntil(syncOfflineData());
  }
});

async function syncOfflineData() {
  console.log(
    '[SW] Evento de sincronização recebido.'
  );

  /*
   * A sincronização de negócio é responsabilidade
   * do js/api-client.js.
   *
   * Não implementar envio direto de snapshots aqui:
   * isso poderia gerar duplicações, conflitos de versão
   * e sobrescrita de dados.
   *
   * Próxima integração:
   * - Ler operações pendentes do IndexedDB.
   * - Notificar ou acionar mecanismo centralizado.
   * - Preservar controle de idempotência.
   */
}

// ============================================================================
// PUSH NOTIFICATIONS
// ============================================================================

self.addEventListener('push', event => {
  if (!event.data) {
    return;
  }

  let payload;

  try {
    payload = event.data.json();
  } catch (error) {
    console.error(
      '[SW] Payload push inválido:',
      error
    );

    return;
  }

  const {
    title = 'GST Market',
    body = 'Você tem uma nova notificação.',
    data = {},
    actions = []
  } = payload;

  const iconUrl = new URL(
    'icons/gst-market.svg',
    BASE
  ).href;

  event.waitUntil(
    self.registration.showNotification(title, {
      body,
      icon: iconUrl,
      data,
      actions,
      vibrate: [200, 100, 200]
    })
  );
});

self.addEventListener('notificationclick', event => {
  event.notification.close();

  const target = event.notification.data?.url;

  let destination = BASE;

  if (target) {
    try {
      const parsed = new URL(target, BASE);

      if (parsed.origin === self.location.origin) {
        destination = parsed.href;
      }
    } catch {
      destination = BASE;
    }
  }

  event.waitUntil(
    self.clients.openWindow(destination)
  );
});

// ============================================================================
// DIAGNÓSTICO
// ============================================================================

console.log(
  `[SW] GST Market ${CACHE_VERSION} carregado.`,
  `Scope: ${self.registration?.scope || 'desconhecido'}`
);
