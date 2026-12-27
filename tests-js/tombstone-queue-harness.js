// Harness da fila de tombstones (Etapa 3): node tests-js/tombstone-queue-harness.js
// Carrega js/api-client.js com mocks de window/localStorage/fetch e
// exercita dedupe, envio, ack, servidor antigo sem ack, deleção
// rejeitada, 409 espúrio e compatibilidade sem o campo deletions.
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const store = new Map();
const localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
};
localStorage.setItem('supermercado_auth', JSON.stringify({
  token: 'token-teste', user: { store_id: 'loja-1', role: 'admin' },
}));
localStorage.setItem('gst_sync_confirmed_version', JSON.stringify({
  version: 3, storeId: 'loja-1', updatedAt: new Date().toISOString(),
}));

let responder = null;
const requests = [];
const windowObj = {
  localStorage,
  sessionStorage: localStorage,
  GST_API_BASE_URL: 'http://localhost:5000',
  addEventListener: () => {},
  state: { get: () => ({ products: [] }) },
};
const sandbox = {
  window: windowObj,
  document: { getElementById: () => null, createElement: () => ({ style: {} }) },
  navigator: { onLine: true },
  console,
  setTimeout, clearTimeout,
  AbortController,
  fetch: async (url, options) => {
    const body = options && options.body ? JSON.parse(options.body) : null;
    requests.push({ url, body });
    const r = responder(url, body);
    return {
      ok: r.status >= 200 && r.status < 300,
      status: r.status,
      text: async () => JSON.stringify(r.json),
    };
  },
};
windowObj.window = windowObj;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(
  path.join(__dirname, '..', 'js', 'api-client.js'), 'utf8'),
  sandbox);
const api = windowObj.gstApi;
assert(api && typeof api.queueDeletion === 'function', 'queueDeletion exposto');

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function saveAndWait(state) {
  const before = requests.length;
  assert.strictEqual(api.queueStateSave(state), true, 'queueStateSave');
  for (let i = 0; i < 50 && requests.length === before; i++) await sleep(100);
  await sleep(150);
  return requests[requests.length - 1];
}

(async () => {
  await api.restoreState({ offline: true });

  // A: dedupe + envio + ack limpa a fila
  api.queueDeletion('product', 'prod-1');
  api.queueDeletion('product', 'prod-1');
  assert.strictEqual(api.getSyncStatus().pendingDeletions, 1, 'dedupe');
  responder = () => ({ status: 200, json: {
    version: 4, pending_sections: [],
    deletions_applied: [{ entity: 'product', id: 'prod-1' }],
    deletions_rejected: [],
  }});
  let req = await saveAndWait({ products: [] });
  assert.deepStrictEqual(req.body.deletions.map(d => d.entity + ':' + d.id),
    ['product:prod-1'], 'deletions no corpo');
  assert(req.body.deletions[0].deleted_at, 'deleted_at presente');
  assert.strictEqual(api.getSyncStatus().pendingDeletions, 0, 'ack limpa');
  console.log('A ack ok');

  // B: servidor antigo sem ack mantém a fila
  api.queueDeletion('client', 'cli-1');
  responder = () => ({ status: 200, json: { version: 5, pending_sections: [] } });
  req = await saveAndWait({ products: [] });
  assert.strictEqual(req.body.deletions.length, 1);
  assert.strictEqual(api.getSyncStatus().pendingDeletions, 1, 'sem ack mantém');
  console.log('B servidor antigo ok');

  // C: ack parcial + rejeitada permanece
  api.queueDeletion('product', 'prod-2');
  responder = () => ({ status: 200, json: {
    version: 6, pending_sections: [],
    deletions_applied: [{ entity: 'client', id: 'cli-1' }],
    deletions_rejected: [{ entity: 'product', id: 'prod-2',
                           code: 'DELETION_FORBIDDEN' }],
  }});
  req = await saveAndWait({ products: [] });
  assert.strictEqual(req.body.deletions.length, 2, 'reenvia pendentes');
  assert.strictEqual(api.getSyncStatus().pendingDeletions, 1, 'rejeitada fica');
  console.log('C rejeitada ok');

  // D: 409 espúrio (estado idêntico) confirma e limpa o que foi enviado
  api.queueDeletion('client', 'cli-9');
  const snapshot = { products: [], marker: 1 };
  responder = () => ({ status: 409, json: {
    code: 'VERSION_CONFLICT', version: 9, state: snapshot,
    error: 'conflito',
  }});
  req = await saveAndWait(snapshot);
  assert.strictEqual(req.body.deletions.length, 2);
  assert.strictEqual(api.getSyncStatus().pendingDeletions, 0,
    '409 espúrio limpa enviadas');
  console.log('D 409 espúrio ok');

  // E: sem deleções, campo não vai no corpo (compat cliente antigo)
  responder = () => ({ status: 200, json: {
    version: 10, pending_sections: [], deletions_applied: [],
    deletions_rejected: [],
  }});
  req = await saveAndWait({ products: [] });
  assert(!('deletions' in req.body), 'sem campo deletions');
  console.log('E compat ok');

  console.log('HARNESS ETAPA3: 5 cenários OK');
})().catch((e) => { console.error('FALHA', e); process.exit(1); });
