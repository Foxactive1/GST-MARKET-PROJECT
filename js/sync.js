// sync.js — GST Market: offline-first com IndexedDB
// - O estado vive em memória (acesso síncrono para o app) e é gravado no IndexedDB a cada saveState().
// - Quando há conexão, envia o snapshot para /api/sync/snapshot com controle de versão.
// - Conflito (409): mescla vendas por id e reaplica só as vendas novas locais no estoque remoto.
//
// Uso:
//   import { initSync, getState, saveState, bindBadge } from './sync.js';
//   const state = await initSync();          // 1x na inicialização, ANTES de desenhar a tela
//   ... saveState(state);                    // em vez de localStorage.setItem(...)

const API = window.GST_API_URL || '';          // ex.: 'https://seu-backend.vercel.app'
const LEGACY_STATE_KEY = 'gst_state';          // AJUSTE: chave antiga do localStorage (migração)
const LEGACY_META_KEY = 'gst_sync_meta';
const DB_NAME = 'gst-market';
const STORE = 'kv';
const DEBOUNCE_MS = 3000;
const PERIODIC_MS = 60000;
const MAX_BACKOFF_MS = 5 * 60000;
const DEFAULT_META = { version: 0, dirty: false, lastSync: null, error: null };

let db = null;                                 // null => fallback em localStorage
let cache = { state: null, meta: { ...DEFAULT_META } };
let rev = 0;                                   // contador de alterações locais
let timer = null;
let running = false;
let failures = 0;

// ---------- IndexedDB (sem bibliotecas) ----------
const openDB = () => new Promise((resolve, reject) => {
  const req = indexedDB.open(DB_NAME, 1);
  req.onupgradeneeded = () => req.result.createObjectStore(STORE);
  req.onsuccess = () => resolve(req.result);
  req.onerror = () => reject(req.error);
});

const idbGet = (key) => new Promise((resolve, reject) => {
  const r = db.transaction(STORE).objectStore(STORE).get(key);
  r.onsuccess = () => resolve(r.result);
  r.onerror = () => reject(r.error);
});

const idbSet = (key, value) => new Promise((resolve, reject) => {
  const tx = db.transaction(STORE, 'readwrite');
  tx.objectStore(STORE).put(value, key);
  tx.oncomplete = resolve;
  tx.onerror = tx.onabort = () => reject(tx.error);
});

const readLS = (k) => { try { return JSON.parse(localStorage.getItem(k)); } catch { return null; } };

function persist(key, value) {
  if (db) {
    // A transação é aberta de forma síncrona, então conclui mesmo se a aba fechar logo depois.
    idbSet(key, value).catch((err) => {
      const full = err?.name === 'QuotaExceededError';
      cache.meta.error = { fatal: true, message: full ? 'Armazenamento do aparelho cheio.' : 'Falha ao salvar localmente.' };
      emit();
    });
  } else {
    try { localStorage.setItem(key === 'state' ? LEGACY_STATE_KEY : LEGACY_META_KEY, JSON.stringify(value)); } catch { /* cheio */ }
  }
}

// ---------- estado e metadados ----------
export const getState = () => cache.state;

export function saveState(state) {
  cache.state = state;
  rev++;
  persist('state', state);
  markDirty();
}

function saveMeta(patch) {
  cache.meta = { ...cache.meta, ...patch };
  persist('meta', cache.meta);
  emit();
}

function emit() {
  window.dispatchEvent(new CustomEvent('gst:sync-status', { detail: getStatus() }));
}

export function getStatus() {
  const m = cache.meta;
  if (m.error?.fatal) return { state: 'error', ...m };
  if (!navigator.onLine) return { state: 'offline', ...m };
  return { state: m.dirty ? 'pending' : 'synced', ...m };
}

function markDirty() {
  saveMeta({ dirty: true, error: null });
  schedule(DEBOUNCE_MS);
}

function schedule(ms) {
  clearTimeout(timer);
  timer = setTimeout(syncNow, ms);
}

// ---------- inicialização + migração do localStorage ----------
async function initStore() {
  try { db = await openDB(); } catch { db = null; }

  if (db) {
    cache.state = (await idbGet('state')) ?? null;
    cache.meta = { ...DEFAULT_META, ...((await idbGet('meta')) ?? {}) };
    if (!cache.state) await migrateLegacy();
  } else {
    cache.state = readLS(LEGACY_STATE_KEY);
    cache.meta = { ...DEFAULT_META, ...(readLS(LEGACY_META_KEY) ?? {}) };
  }
  navigator.storage?.persist?.();               // pede ao navegador para não apagar o cache offline
  return cache.state;
}

async function migrateLegacy() {
  const old = readLS(LEGACY_STATE_KEY);
  if (!old) return;
  const oldMeta = readLS(LEGACY_META_KEY);
  cache.state = old;
  cache.meta = { ...DEFAULT_META, ...(oldMeta ?? {}), dirty: true };   // garante o 1º envio ao Neon
  await idbSet('state', cache.state);
  await idbSet('meta', cache.meta);
  // A cópia antiga do localStorage é mantida por segurança; apague depois de validar.
}

// ---------- merge em caso de conflito ----------
const byId = (arr = []) => new Map(arr.map((x) => [x.id, x]));
const union = (a = [], b = []) => { const m = byId(a); for (const x of b) if (!m.has(x.id)) m.set(x.id, x); return [...m.values()]; };

export function mergeStates(local, remote) {
  if (!remote) return local;

  const remoteSales = byId(remote.sales);
  const newSales = (local.sales || []).filter((s) => !remoteSales.has(s.id));

  const products = (remote.products || []).map((p) => ({ ...p }));
  const productById = byId(products);
  for (const p of local.products || []) if (!productById.has(p.id)) products.push(p);
  for (const s of newSales) {
    for (const it of s.items || []) {
      const p = productById.get(it.id);
      if (p) { p.qtd -= it.qty; p.sold = (p.sold || 0) + it.qty; }
    }
  }

  const clients = (remote.clients || []).map((c) => ({ ...c }));
  const clientById = byId(clients);
  for (const c of local.clients || []) if (!clientById.has(c.id)) clients.push(c);
  const rate = remote.fidelity?.rate ?? 1;
  for (const s of newSales) {
    const c = clientById.get(s.clientId);
    if (c) {
      c.totalPurchases = (c.totalPurchases || 0) + s.total;
      c.points = (c.points || 0) + Math.floor(s.total * rate);
    }
  }

  // AJUSTE se o saldo do caixa tiver outra regra.
  const cashDelta = newSales.filter((s) => s.payment === 'dinheiro').reduce((a, s) => a + s.total, 0);

  return {
    ...local,
    ...remote,                                   // config/fidelidade: vale o remoto (admin)
    sales: [...(remote.sales || []), ...newSales],
    products,
    clients,
    suppliers: union(remote.suppliers, local.suppliers),
    priceHistory: union(remote.priceHistory, local.priceHistory),
    saldo: (remote.saldo || 0) + cashDelta,
    pdvSession: local.pdvSession,                // sessão de caixa é do dispositivo
    suspendedSales: local.suspendedSales,
    favorites: local.favorites,
  };
}

// ---------- sincronização ----------
const getToken = () => (window.GST_GET_TOKEN ? window.GST_GET_TOKEN() : localStorage.getItem('gst_token'));

export async function syncNow() {
  if (running || !navigator.onLine || !cache.meta.dirty || !cache.state) return;
  if (!getToken()) return window.dispatchEvent(new Event('gst:auth-required'));

  running = true;
  let sentRev = rev;
  try {
    let state = JSON.parse(JSON.stringify(cache.state));   // cópia: o app pode editar durante o envio

    for (let attempt = 0; attempt < 2; attempt++) {
      const res = await fetch(`${API}/api/sync/snapshot`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${getToken()}` },
        body: JSON.stringify({ state, version: cache.meta.version }),
      });
      const data = await res.json().catch(() => ({}));

      if (res.ok) {
        failures = 0;
        const changed = rev !== sentRev;                   // vendeu durante o envio => segue pendente
        saveMeta({ version: data.version, lastSync: data.updated_at, dirty: changed, error: null });
        if (changed) schedule(DEBOUNCE_MS);
        return;
      }

      if (res.status === 409 && data.code === 'VERSION_CONFLICT') {
        state = mergeStates(state, data.state);
        cache.state = state;
        persist('state', state);
        sentRev = ++rev;
        saveMeta({ version: data.version });
        continue;                                          // tenta de novo com a versão atual
      }

      if (res.status === 401) {
        window.dispatchEvent(new Event('gst:auth-required'));   // mantém tudo pendente
        return;
      }

      if (res.status >= 500) throw new Error('server');         // transitório => backoff

      // 400/403/409 de regra de negócio (ex.: código de barras duplicado): não repete.
      saveMeta({ error: { fatal: true, code: data.code, message: data.error || `HTTP ${res.status}` } });
      return;
    }
  } catch {
    failures++;
    schedule(Math.min(2 ** failures * 2000, MAX_BACKOFF_MS));
    saveMeta({ error: { fatal: false, message: 'Sem conexão com o servidor.' } });
  } finally {
    running = false;
  }
}

// Aparelho novo ou cache limpo: baixa o estado do servidor.
async function pullIfEmpty() {
  if (cache.state || !navigator.onLine || !getToken()) return;
  try {
    const res = await fetch(`${API}/api/state`, { headers: { Authorization: `Bearer ${getToken()}` } });
    const data = await res.json();
    if (res.ok && data.state) {
      cache.state = data.state;
      persist('state', data.state);
      saveMeta({ version: data.version, dirty: false, error: null });
      window.dispatchEvent(new Event('gst:state-restored'));   // o app pode redesenhar a tela
    }
  } catch { /* offline: segue vazio */ }
}

// Indicador opcional: <span id="syncBadge"></span>
export function bindBadge(el) {
  const labels = { synced: '✅ Sincronizado', pending: '🕓 Pendente', offline: '📴 Offline', error: '⚠️ Erro de sync' };
  const render = () => { const s = getStatus(); el.textContent = labels[s.state]; el.title = s.error?.message || ''; };
  window.addEventListener('gst:sync-status', render);
  render();
}

export async function initSync() {
  const state = await initStore();
  window.addEventListener('online', () => { emit(); syncNow(); });
  window.addEventListener('offline', emit);
  window.addEventListener('gst:logged-in', () => { pullIfEmpty().then(syncNow); });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) syncNow(); });
  setInterval(syncNow, PERIODIC_MS);
  pullIfEmpty().then(syncNow);
  return state;
}
