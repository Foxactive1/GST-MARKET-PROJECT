// Harness da edição de produto do Estoque:
// node tests-js/estoque-edit-harness.js
// Exercita a lógica pura de js/modules/product-edit.js: validação
// (duplicidade de EAN nomeando o conflito, negativos, máximo <
// mínimo, margem negativa como aviso), duplicação sem código,
// movimentação decimal com saída/perda validada e ajuste para
// zero, e regras de papel espelhando o backend.
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const windowObj = {};
const sandbox = { window: windowObj, console };
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(
  fs.readFileSync(
    path.join(__dirname, '..', 'js', 'modules', 'product-edit.js'),
    'utf8'),
  sandbox);

const pe = windowObj.productEdit;
assert.ok(pe, 'window.productEdit carregou');

const products = [
  { id: 'p1', nome: 'Arroz 5kg', code: '7891001', qtd: 10, preco: 25 },
  { id: 'p2', nome: 'Feijão 1kg', code: '7891002', qtd: 3, preco: 8 },
];
const base = {
  nome: 'Açúcar 1kg', code: '7891003', categoria: 'Alimentos',
  qtd: 5, preco: 6, cost: 4, minStock: 2, maxStock: 50,
  unit: 'UN', expiryDate: null, active: true,
};

// A: dados válidos passam sem erro nem aviso.
let result = pe.validateProductData(base, products, null);
assert.strictEqual(result.errors.length, 0, result.errors.join(' | '));
assert.strictEqual(result.warnings.length, 0);
console.log('A válido ok');

// B: EAN duplicado aponta o produto conflitante; editar o
// próprio produto mantendo o código não acusa duplicidade.
result = pe.validateProductData(
  { ...base, code: '7891001' }, products, null);
assert.strictEqual(result.errors.length, 1);
assert.ok(result.errors[0].includes('Arroz 5kg'), result.errors[0]);
result = pe.validateProductData(
  { ...base, nome: 'Arroz 5kg', code: '7891001' }, products, 'p1');
assert.strictEqual(result.errors.length, 0, result.errors.join(' | '));
console.log('B duplicidade de EAN ok');

// C: negativos e máximo < mínimo bloqueiam; venda abaixo do
// custo e validade vencida são aviso, não bloqueio.
result = pe.validateProductData(
  { ...base, qtd: -1, preco: 0, cost: -2, minStock: 10, maxStock: 5 },
  products, null);
assert.ok(result.errors.length >= 4, result.errors.join(' | '));
result = pe.validateProductData(
  { ...base, preco: 3, cost: 4, expiryDate: '2020-01-01' },
  products, null);
assert.strictEqual(result.errors.length, 0, result.errors.join(' | '));
assert.strictEqual(result.warnings.length, 2);
result = pe.validateProductData(
  { ...base, expiryDate: '2026-02-30' }, products, null);
assert.ok(result.errors.some((e) => e.includes('validade')));
console.log('C validações e avisos ok');

// D: duplicar limpa código, zera quantidade/vendidos e mantém
// cadastro (categoria, fornecedor, custo, mínimo/máximo).
const copy = pe.duplicateProductData({
  ...products[0], categoria: 'Alimentos', cost: 18, minStock: 4,
  maxStock: 80, unit: 'PCT', supplierId: 's1', sold: 42,
  expiryDate: '2027-01-01', active: false,
});
assert.strictEqual(copy.nome, 'Arroz 5kg (cópia)');
assert.strictEqual(copy.code, '');
assert.strictEqual(copy.qtd, 0);
assert.strictEqual(copy.sold, 0);
assert.strictEqual(copy.supplierId, 's1');
assert.strictEqual(copy.maxStock, 80);
assert.strictEqual(copy.active, false);
assert.ok(!('id' in copy));
console.log('D duplicar ok');

// E: movimentação decimal (KG), perda maior que o estoque é
// erro (não trunca), ajuste aceita zero.
assert.strictEqual(pe.parseQuantity('1,5'), 1.5);
assert.strictEqual(pe.parseQuantity(''), null);
assert.strictEqual(
  pe.computeStockMovement(2.5, 'add', '1,25').newQty, 3.75);
assert.strictEqual(pe.computeStockMovement(3, 'loss', 4).ok, false);
assert.strictEqual(pe.computeStockMovement(3, 'remove', 4).ok, false);
assert.strictEqual(pe.computeStockMovement(3, 'adjust', 0).newQty, 0);
assert.strictEqual(pe.computeStockMovement(3, 'add', 0).ok, false);
console.log('E movimentação ok');

// F: papel — operador ajusta quantidade, não edita cadastro;
// papel desconhecido não bloqueia na tela (backend decide).
assert.strictEqual(pe.canEditCatalog('admin'), true);
assert.strictEqual(pe.canEditCatalog('operador'), false);
assert.strictEqual(pe.canAdjustStock('operador'), true);
assert.strictEqual(pe.canEditCatalog(null), true);
console.log('F papel ok');

// G: escape de HTML em nome/código vindos do cadastro.
assert.strictEqual(
  pe.escapeHtml('A "B" <script>'),
  'A &quot;B&quot; &lt;script&gt;');
console.log('G escape ok');

console.log('HARNESS ESTOQUE-EDIT: 7 cenários OK');
