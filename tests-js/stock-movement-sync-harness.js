// Integration harness for the stock movement sync queue.
// Run: node tests-js/stock-movement-sync-harness.js
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const values = new Map();
const listeners = {};
const calls = [];
let failFirstPost = true;
let snapshotDirty = true;
let product = {
  id: 'product-1', nome: 'Arroz 5kg', qtd: 10,
  unit: 'UN', minStock: 0, code: '7891001'
};
const localStorage = {
  getItem(key) { return values.has(key) ? values.get(key) : null; },
  setItem(key, value) { values.set(key, String(value)); },
  removeItem(key) { values.delete(key); }
};

const windowObj = {
  state: {
    getProducts: () => [product],
    updateProduct: (_id, next) => { product = next; },
    get: () => ({ products: [product] })
  },
  utils: {
    debounce: fn => fn,
    showToast: () => {}
  },
  productEdit: {
    currentRole: () => 'admin',
    canEditCatalog: () => true,
    escapeHtml: value => String(value ?? ''),
    minStockOf: item => Number(item.minStock ?? 5),
    parseQuantity: value => Number(String(value).replace(',', '.')),
    computeStockMovement: (oldQty, type, quantity) => {
      const qty = Number(quantity);
      if (!Number.isFinite(qty) || qty <= 0) return { ok: false, error: 'Quantidade inválida.' };
      if (type === 'add' || type === 'return') return { ok: true, newQty: oldQty + qty };
      if (type === 'remove' || type === 'loss') {
        return qty > oldQty ? { ok: false, error: 'Estoque insuficiente.' } : { ok: true, newQty: oldQty - qty };
      }
      return { ok: true, newQty: qty };
    }
  },
  gstApi: {
    configured: false,
    isConfigured() { return this.configured; },
    getSyncStatus() { return { authenticated: true, dirty: snapshotDirty, conflict: false }; },
    async request(url, options = {}) {
      calls.push({ url, options });
      if (url === '/stock-movements' && options.method === 'POST') {
        if (failFirstPost) {
          failFirstPost = false;
          const error = new Error('simulated offline');
          error.code = 'NETWORK_ERROR';
          throw error;
        }
        return { item: JSON.parse(options.body) };
      }
      if (url.startsWith('/stock-movements?')) {
        const posted = calls.find(call => call.options.method === 'POST' && call.url === '/stock-movements');
        const payload = posted ? JSON.parse(posted.options.body) : null;
        return { items: payload ? [{ ...payload, date: payload.date }] : [], total: payload ? 1 : 0 };
      }
      throw new Error('Unexpected API request: ' + url);
    }
  },
  addEventListener(name, callback) { listeners[name] = callback; }
};

const document = {
  getElementById(id) {
    const fields = {
      'movement-type': { value: 'add' },
      'movement-qty': { value: '2' },
      'movement-obs': { value: 'Reposição teste' }
    };
    return fields[id] || null;
  }
};

let dialog;
const Swal = {
  fire(config) {
    dialog = config;
    return {
      then(callback) {
        const value = config.preConfirm();
        callback({ isConfirmed: value !== false, value });
      }
    };
  },
  showValidationMessage(message) { throw new Error(message); }
};

const sandbox = {
  window: windowObj, document, localStorage, Swal, console,
  setInterval: () => 1, clearInterval: () => {},
  setTimeout, clearTimeout, Date, Math, Map, JSON, Number, String,
  Notification: undefined
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync(path.join(__dirname, '..', 'js', 'modules', 'estoque.js'), 'utf8'),
  sandbox
);

// Replace rendering: this test targets the real dialog -> movement -> queue path.
windowObj.estoque.render = () => {};
windowObj.gstApi.configured = true;

async function flush() {
  await new Promise(resolve => setImmediate(resolve));
}

(async () => {
  windowObj.estoque.adjustStock('product-1');
  assert.strictEqual(product.qtd, 12, 'saldo local deve ser atualizado uma vez');
  const history = JSON.parse(localStorage.getItem('stock-movements') || '[]');
  assert.strictEqual(history.length, 1, 'evento deve entrar no histórico local');
  assert.ok(history[0].id, 'evento deve receber ID estável');
  assert.strictEqual(history[0].type, 'entrada');

  await flush();
  let queue = JSON.parse(localStorage.getItem('gst-stock-movements-pending') || '[]');
  assert.strictEqual(queue.length, 1, 'evento deve aguardar o snapshot relacional');
  assert.strictEqual(
    calls.filter(call => call.options.method === 'POST').length,
    0,
    'ledger não pode ser enviado enquanto snapshot estiver dirty'
  );
  const firstId = queue[0].id;

  // Simula o ACK do PUT /sync/snapshot: a API limpa dirty e emite o evento.
  snapshotDirty = false;
  await listeners['gst:snapshot-synced']();
  queue = JSON.parse(localStorage.getItem('gst-stock-movements-pending') || '[]');
  assert.strictEqual(queue.length, 1, 'falha de rede após ACK mantém evento pendente');

  await listeners.online();
  queue = JSON.parse(localStorage.getItem('gst-stock-movements-pending') || '[]');
  assert.strictEqual(queue.length, 0, 'ACK deve retirar evento da fila');
  const posts = calls.filter(call => call.options.method === 'POST');
  assert.strictEqual(posts.length, 2, 'retry deve reenviar após falha');
  assert.strictEqual(
    JSON.parse(posts[0].options.body).id,
    JSON.parse(posts[1].options.body).id,
    'retry deve preservar o mesmo ID para idempotência'
  );
  assert.strictEqual(JSON.parse(posts[1].options.body).id, firstId);
  assert.strictEqual(product.qtd, 12, 'sincronização não pode aplicar saldo novamente');

  const merged = JSON.parse(localStorage.getItem('stock-movements') || '[]');
  assert.strictEqual(merged.length, 1, 'mesclagem remota não deve duplicar evento');
  console.log('HARNESS STOCK-MOVEMENT-SYNC: snapshot ACK, retry, idempotência e saldo append-only OK');
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
