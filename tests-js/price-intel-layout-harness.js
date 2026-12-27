// Regressão: layout da Inteligência de Preços sem sobreposição.
// Causa original: .metric-card global com height:100% aplicado a três
// cards empilhados na mesma coluna, transbordando sobre gráficos e
// histórico; análise antiga visível após busca sem resultados.
const fs = require('fs');
const path = require('path');
const root = path.join(__dirname, '..');
const js = fs.readFileSync(path.join(root, 'js/modules/price-intelligence.js'), 'utf8');
const css = fs.readFileSync(path.join(root, 'css/interface-polish.css'), 'utf8');
let n = 0;
function check(name, cond) {
  n += 1;
  if (!cond) { console.error('FAIL', name); process.exit(1); }
  console.log('ok', name);
}
check('metric-card da view sem height 100%', css.includes('#view-price-monitor .metric-card { height: auto; }'));
check('análise empilha abaixo de lg', (js.match(/col-12 col-lg-6/g) || []).length === 2 && !js.includes('col-md-6'));
check('gráficos com wrapper de altura definida', (js.match(/price-chart-wrap/g) || []).length === 2 && css.includes('height: 250px') && css.includes('height: 220px'));
check('sem altura inline nos gráficos', !js.includes('style="height: 250px;"'));
check('histórico com scroll contido e largura mínima', js.includes('price-history-scroll') && css.includes('.price-history-table { min-width: 640px; }'));
check('header quebra de linha e botões flexíveis', js.includes('price-intel-header') && css.includes('.price-intel-actions .btn { flex: 1; }'));
check('busca sem resultados esconde análise antiga', js.includes('function hideAnalysis()') && /resultsCount\.textContent = '0';\s*\n\s*hideAnalysis\(\);/.test(js));
check('erro de busca esconde análise antiga', js.includes("showToast(msg, 'danger');\n            hideAnalysis();"));
check('análise mostra proveniência', js.includes('id="analysis-context"') && js.includes('cotação comparada:'));
console.log(`price-intel-layout-harness: ${n}/${n} OK`);
