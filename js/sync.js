// sync.js — offline-first para o GST Market
// Estratégia: o PDV sempre salva no localStorage primeiro (funciona sem internet).
// Quando há conexão, envia o snapshot para /api/sync/snapshot com controle de versão.
// Conflito (409): mescla vendas por id, reaplica só as vendas novas locais no estoque remoto.

const API = window.GST_API_URL || '';          // ex.: 'https://seu-backend.vercel.app'
const STATE_KEY = 'gst_state';                 // AJUSTE: chave que o state.js já usa
const META_KEY = 'gst_sync_meta';
const DEBOUNCE_MS = 3000;
const PERIODIC_MS = 60000;
const MAX_BACKOFF_MS = 5 * 60000;

let timer = null;
let running = false;
let failures = 0;

// ---------- utilitários ----------
const readJSON = (k, d) => { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } };
const getToken = () => (window.GST_GET_TOKEN ? window.GST_GET_TOKEN() : localStorage.getItem('gst_token'));
const meta = () => readJSON(META_KEY, { version: 0, dirty: false, lastSync: null, error: null });

function saveMeta(patch) {
  localStorage.setItem(META_KEY, JSON.stringify({ ...meta(), ...patch }));
  window.dispatchEvent(new CustomEvent('gst:sync-status', { detail: getStatus() }));
}

export function getStatus() {
  const m = meta();
  if (m.error?.fatal) return { state: 'error', ...m };
  if (!navigator.onLine) return { state: 'offline', ...m };
  return { state: m.dirty ? 'pending' : 'synced', ...m };
}

// Chame isto sempre que o estado local for salvo (1 linha no seu saveState).
export function markDirty() {
  saveMeta({ dirty: true, error: null });
  schedule(DEBOUNCE_MS);
}

function schedule(ms) {
  clearTimeout(timer);
  timer = setTimeout(syncNow, ms);
}

// ---------- merge em caso de conflito ----------
const byId = (arr = []) => new Map(arr.map((x) => [x.id, x]));

export function mergeStates(local, remote) {
  if (!remote) return local;

  const remoteSales = byId(remote.sales);
  const newSales = (local.sales || []).filter((s) => !remoteSales.has(s.id));

  // Produtos: base remota + produtos criados offline.
  const products = (remote.products || []).map((p) => ({ ...p }));
  const productById = byId(products);
  for (const p of local.products || []) if (!productById.has(p.id)) products.push(p);
  // Reaplica no estoque remoto apenas as vendas novas deste dispositivo.
  for (const s of newSales) {
    for (const it of s.items || []) {
      const p = productById.get(it.id);
      if (p) { p.qtd -= it.qty; p.sold = (p.sold || 0) + it.qty; }
    }
  }

  // Clientes: base remota + novos; pontos/compras das vendas novas.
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

  const union = (a = [], b = []) => { const m = byId(a); for (const x of b) if (!m.has(x.id)) m.set(x.id, x); return [...m.values()]; };

  // saldo: AJUSTE se o saldo do caixa tiver outra regra.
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
export async function syncNow() {
  if (running || !navigator.onLine || !meta().dirty) return;
  if (!getToken()) return window.dispatchEvent(new Event('gst:auth-required'));

  let raw = localStorage.getItem(STATE_KEY);
  if (!raw) return;
  running = true;

  try {
    let state = JSON.parse(raw);
    for (let attempt = 0; attempt < 2; attempt++) {
      const res = await fetch(`${API}/api/sync/snapshot`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${getToken()}` },
        body: JSON.stringify({ state, version: meta().version }),
      });
      const data = await res.json().catch(() => ({}));

      if (res.ok) {
        failures = 0;
        // Se o usuário vendeu durante o envio, continua pendente.
        const changed = localStorage.getItem(STATE_KEY) !== raw;
        saveMeta({ version: data.version, lastSync: data.updated_at, dirty: changed, error: null });
        if (changed) schedule(DEBOUNCE_MS);
        return;
      }

      if (res.status === 409 && data.code === 'VERSION_CONFLICT') {
        state = mergeStates(state, data.state);
        raw = JSON.stringify(state);
        localStorage.setItem(STATE_KEY, raw);
        saveMeta({ version: data.version });
        continue;                                // tenta de novo com a versão atual
      }

      if (res.status === 401) {
        window.dispatchEvent(new Event('gst:auth-required'));   // mantém tudo pendente
        return;
      }

      if (res.status >= 500) throw new Error('server');          // transitório → backoff

      // 400/403/409 (ex.: código de barras duplicado): não adianta repetir.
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

// Novo dispositivo / cache limpo: baixa o estado do servidor.
export async function pullIfEmpty() {
  if (localStorage.getItem(STATE_KEY) || !navigator.onLine || !getToken()) return;
  try {
    const res = await fetch(`${API}/api/state`, { headers: { Authorization: `Bearer ${getToken()}` } });
    const data = await res.json();
    if (res.ok && data.state) {
      localStorage.setItem(STATE_KEY, JSON.stringify(data.state));
      saveMeta({ version: data.version, dirty: false, error: null });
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

export function initSync() {
  window.addEventListener('online', () => { saveMeta({}); syncNow(); });
  window.addEventListener('offline', () => saveMeta({}));
  window.addEventListener('gst:logged-in', () => { pullIfEmpty().then(syncNow); });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) syncNow(); });
  setInterval(syncNow, PERIODIC_MS);
  navigator.storage?.persist?.();                // pede ao navegador não apagar o cache offline
  pullIfEmpty().then(syncNow);
}
