// Regressão: Coleta de Campo dentro do menu Gestão (mobile + desktop),
// sem item solto/duplicado, na paleta de comandos e admin-only.
const fs = require('fs');
const path = require('path');
const root = path.join(__dirname, '..');
const index = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
const app = fs.readFileSync(path.join(root, 'js/app.js'), 'utf8');
const commands = fs.readFileSync(path.join(root, 'js/commands.js'), 'utf8');
let n = 0;
function check(name, cond) {
  n += 1;
  if (!cond) { console.error('FAIL', name); process.exit(1); }
  console.log('ok', name);
}
const count = (s, re) => (s.match(re) || []).length;
// Dropdown Gestão mobile: trecho entre o toggle Gestão e o fim do dropdown
const mobile = index.slice(index.indexOf('dropdown d-lg-none'), index.indexOf('fim dropdown mobile'));
check('mobile Gestão tem 1 Coleta de Campo', count(mobile, /data-view="price-survey"/g) === 1 && mobile.includes('Coleta de Campo'));
// Subnav desktop
const desktop = index.slice(index.indexOf('subnavDesktop'), index.indexOf('fim subnav desktop'));
check('desktop subnav tem 1 Coleta de Campo', count(desktop, /data-view="price-survey"/g) === 1 && desktop.includes('Coleta de Campo'));
// Nenhum item solto/duplicado no total e rótulo antigo fora dos menus
check('total data-view price-survey = 2', count(index, /data-view="price-survey"/g) === 2);
check('sem rótulo Coleta de Preços no index/app', !index.includes('Coleta de Preços') && !app.includes('Coleta de Preços'));
// Paleta de comandos e permissão
check('paleta tem nav-price-survey', commands.includes('id:"nav-price-survey"') && commands.includes('switchView("price-survey")'));
check('price-survey admin-only', app.includes("'price-survey': ['admin']"));
console.log(`menu-coleta-harness: ${n}/${n} OK`);
