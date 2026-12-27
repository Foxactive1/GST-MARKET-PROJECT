// Harness do MVP de usuários: node tests-js/users-harness.js
// Carrega js/modules/auth.js com mocks e exercita: login com campo
// loja, login com senha temporária (sem restoreState, troca
// obrigatória sinalizada) e troca de senha limpando a pendência.
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

function makeStorage() {
  const store = new Map();
  return {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  };
}

const localStorage = makeStorage();
const sessionStorage = makeStorage();

let loginArgs = null;
let loginResult = null;
let restoreCalls = 0;
let changeResult = null;

const windowObj = {
  localStorage,
  sessionStorage,
  gstApi: {
    isConfigured: () => true,
    login: async (username, password, store) => {
      loginArgs = { username, password, store };
      return loginResult;
    },
    restoreState: async () => { restoreCalls += 1; },
    clearSession: () => {},
    request: async (pathName, options) => {
      assert.strictEqual(pathName, '/auth/change-password');
      const body = JSON.parse(options.body);
      assert.ok(body.current_password && body.new_password);
      return changeResult;
    },
  },
  utils: { showToast: () => {} },
  app: { switchView: () => {} },
};

const sandbox = {
  window: windowObj,
  localStorage,
  sessionStorage,
  document: {
    getElementById: () => null,
    createElement: () => ({ style: {} }),
    querySelectorAll: () => [],
  },
  navigator: { onLine: true },
  confirm: () => true,
  console,
  setTimeout,
  clearTimeout,
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync(
    path.join(__dirname, '..', 'js', 'modules', 'auth.js'), 'utf8'),
  sandbox);

const auth = windowObj.auth;
assert.ok(auth, 'window.auth carregou');

(async () => {
  // A: login normal com loja informada repassa a loja e restaura.
  loginResult = {
    access_token: 'token-de-teste-com-mais-de-vinte-chars',
    user: { id: 'u1', username: 'admin', nome: 'Admin', role: 'admin',
            store_id: 'loja-b', store_name: 'Mercado Beta',
            must_change_password: false },
  };
  let result = await auth.login('admin', 'senha', true, 'Mercado Beta');
  assert.deepStrictEqual(loginArgs,
    { username: 'admin', password: 'senha', store: 'Mercado Beta' });
  assert.strictEqual(result.mustChangePassword, undefined);
  assert.strictEqual(restoreCalls, 1);
  assert.strictEqual(auth.mustChangePassword(), false);
  console.log('A login com loja ok');

  // B: senha temporária não restaura estado e sinaliza a troca.
  loginResult = {
    access_token: 'token-de-teste-com-mais-de-vinte-chars',
    user: { id: 'u2', username: 'caixa2', nome: 'Caixa', role: 'operador',
            store_id: 'loja-a', store_name: 'Mercado Alfa',
            must_change_password: true },
  };
  result = await auth.login('caixa2', 'TEMP-1234', true, '');
  assert.strictEqual(result.mustChangePassword, true);
  assert.strictEqual(restoreCalls, 1, 'restoreState não roda com temporária');
  assert.strictEqual(auth.mustChangePassword(), true);
  console.log('B troca obrigatória sem restore ok');

  // C: troca de senha limpa a pendência na sessão guardada.
  changeResult = {
    ok: true,
    user: { ...loginResult.user, must_change_password: false },
  };
  await auth.changePassword('TEMP-1234', 'nova-senha-12345');
  assert.strictEqual(auth.mustChangePassword(), false);
  console.log('C troca limpa pendência ok');

  console.log('HARNESS USUARIOS: 3 cenários OK');
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
