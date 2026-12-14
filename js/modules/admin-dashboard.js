/**
 * GST Market — Dashboard Administrativo Dark
 * Camada de apresentação. Não grava dados nem altera contratos da API.
 * Fonte de dados: snapshot autenticado carregado por window.state.
 */
window.dashboard = (function () {
  'use strict';

  var charts = {};
  var period = 'week';
  var health = { status: 'checking', label: 'Verificando API' };

  function escapeHtml(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (char) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[char];
    });
  }

  function money(value) {
    var number = Number(value);
    if (!Number.isFinite(number)) number = 0;
    return new Intl.NumberFormat('pt-BR', { style: 'currency', currency: 'BRL' }).format(number);
  }

  function amount(value) {
    var number = Number(value);
    return Number.isFinite(number) ? number : 0;
  }

  function dateOf(sale) {
    var raw = sale && (sale.date || sale.sold_at || sale.soldAt || sale.created_at || sale.createdAt || sale.data);
    if (!raw) return null;
    var date = new Date(raw);
    return Number.isNaN(date.getTime()) ? null : date;
  }

  function isValidSale(sale) {
    var status = String((sale && (sale.status || sale.status_pagamento || sale.paymentStatus)) || '').toLowerCase();
    return !['cancelled', 'canceled', 'cancelado', 'estornado', 'refunded', 'rejected', 'recusado', 'pending', 'pendente', 'aguardando', 'processing', 'em_processamento', 'aberta', 'open'].includes(status);
  }

  function saleTotal(sale) {
    return amount(sale && (sale.total != null ? sale.total : sale.valor_total != null ? sale.valor_total : sale.amount));
  }

  function getSales(state) {
    return (Array.isArray(state.sales) ? state.sales : []).filter(isValidSale);
  }

  function rangeDays() {
    return period === 'year' ? 365 : period === 'month' ? 30 : 7;
  }

  function periodSales(sales) {
    var start = new Date();
    start.setHours(0, 0, 0, 0);
    start.setDate(start.getDate() - (rangeDays() - 1));
    return sales.filter(function (sale) {
      var date = dateOf(sale);
      return date && date >= start;
    });
  }

  function metrics(state) {
    var sales = getSales(state);
    var scoped = periodSales(sales);
    var today = new Date();
    var todayTotal = 0;
    var todayCount = 0;
    sales.forEach(function (sale) {
      var date = dateOf(sale);
      if (date && date.toDateString() === today.toDateString()) {
        todayTotal += saleTotal(sale);
        todayCount += 1;
      }
    });
    var total = scoped.reduce(function (sum, sale) { return sum + saleTotal(sale); }, 0);
    var products = Array.isArray(state.products) ? state.products : [];
    var threshold = amount(state.config && state.config.lowStockThreshold) || 5;
    var critical = products.filter(function (product) {
      return amount(product.qtd != null ? product.qtd : product.quantity) <= amount(product.minStock) || amount(product.qtd != null ? product.qtd : product.quantity) <= threshold;
    }).length;
    return {
      total: total,
      count: scoped.length,
      todayTotal: todayTotal,
      todayCount: todayCount,
      average: scoped.length ? total / scoped.length : 0,
      critical: critical,
      products: products.length,
      clients: Array.isArray(state.clients) ? state.clients.length : 0,
      sales: sales
    };
  }

  function metricCard(label, value, detail, icon, tone) {
    return '<article class="gst-kpi-card">' +
      '<div class="gst-kpi-top"><span class="gst-kpi-icon ' + tone + '"><i class="bi ' + icon + '"></i></span><span class="gst-kpi-label">' + label + '</span></div>' +
      '<div class="gst-kpi-value">' + value + '</div><div class="gst-kpi-detail">' + detail + '</div></article>';
  }

  function renderHeader(user) {
    var name = user && (user.nome || user.name || user.username) || 'Administrador';
    var date = new Intl.DateTimeFormat('pt-BR', { dateStyle: 'full' }).format(new Date());
    return '<section class="gst-dashboard-header">' +
      '<div><div class="gst-eyebrow">CENTRAL DE OPERAÇÕES</div><h1>Visão geral</h1><p>' + escapeHtml(date) + ' <span class="gst-header-dot"></span> Olá, ' + escapeHtml(name) + '</p></div>' +
      '<div class="gst-header-actions"><button class="gst-btn gst-btn-quiet" type="button" onclick="window.dashboard.refresh()"><i class="bi bi-arrow-clockwise"></i> Atualizar</button>' +
      '<button class="gst-btn gst-btn-primary" type="button" onclick="window.app.switchView(\'pdv\')"><i class="bi bi-plus-lg"></i> Nova venda</button></div></section>';
  }

  function render(state) {
    var container = document.getElementById('view-dashboard');
    if (!container) return;
    var user = window.auth && window.auth.getUser ? window.auth.getUser() : null;
    var m = metrics(state);
    var label = period === 'year' ? 'Últimos 12 meses' : period === 'month' ? 'Últimos 30 dias' : 'Últimos 7 dias';
    var sync = window.gstApi && window.gstApi.getSyncStatus ? window.gstApi.getSyncStatus() : {};
    container.innerHTML = '<div class="gst-admin-dashboard">' +
      renderHeader(user) +
      '<section class="gst-kpi-grid">' +
        metricCard('Faturamento no período', money(m.total), m.count + ' vendas válidas · ' + label, 'bi-currency-dollar', 'gst-tone-cyan') +
        metricCard('Vendas hoje', money(m.todayTotal), m.todayCount + ' transações registradas', 'bi-bag-check', 'gst-tone-green') +
        metricCard('Ticket médio', money(m.average), 'Média por venda no período', 'bi-receipt', 'gst-tone-violet') +
        metricCard('Estoque em atenção', String(m.critical), m.products + ' produtos cadastrados', 'bi-box-seam', m.critical ? 'gst-tone-amber' : 'gst-tone-green') +
      '</section>' +
      '<section class="gst-dashboard-grid">' +
        '<article class="gst-panel gst-panel-chart"><div class="gst-panel-heading"><div><span class="gst-eyebrow">DESEMPENHO</span><h2>Faturamento ao longo do tempo</h2><p>Valores calculados sobre vendas válidas do estado sincronizado.</p></div>' +
        '<div class="gst-period-switch" role="group" aria-label="Período do gráfico">' +
          '<button type="button" data-period="week" class="' + (period === 'week' ? 'active' : '') + '" onclick="window.dashboard.changePeriod(\'week\')">7D</button>' +
          '<button type="button" data-period="month" class="' + (period === 'month' ? 'active' : '') + '" onclick="window.dashboard.changePeriod(\'month\')">30D</button>' +
          '<button type="button" data-period="year" class="' + (period === 'year' ? 'active' : '') + '" onclick="window.dashboard.changePeriod(\'year\')">12M</button>' +
        '</div></div><div class="gst-chart-wrap"><canvas id="gstSalesChart" aria-label="Gráfico de faturamento" role="img"></canvas></div></article>' +
        '<article class="gst-panel gst-panel-side"><div class="gst-panel-heading"><div><span class="gst-eyebrow">OPERAÇÃO</span><h2>Saúde do ambiente</h2><p>Conectividade e sincronização do dispositivo.</p></div></div>' +
          '<div class="gst-status-row"><span class="gst-status-label"><i class="bi bi-cloud-check"></i> API / Backend</span><span id="gstApiHealth" class="gst-status-pill is-checking">' + escapeHtml(health.label) + '</span></div>' +
          '<div class="gst-status-row"><span class="gst-status-label"><i class="bi bi-arrow-repeat"></i> Sincronização</span><span class="gst-status-pill ' + (sync.conflict ? 'is-danger' : sync.dirty ? 'is-warning' : 'is-ok') + '">' + (sync.conflict ? 'Conflito pendente' : sync.dirty ? 'Envio pendente' : sync.bootRestoreCompleted ? 'Sincronizado' : 'Aguardando sessão') + '</span></div>' +
          '<div class="gst-status-row"><span class="gst-status-label"><i class="bi bi-database-check"></i> Banco de dados</span><span class="gst-status-pill ' + (navigator.onLine ? 'is-ok' : 'is-warning') + '">' + (navigator.onLine ? 'Rede disponível' : 'Modo offline') + '</span></div>' +
          '<div class="gst-health-note">Os dados locais são preservados em caso de falha de rede. Conflitos de versão exigem reconciliação antes de novo envio.</div>' +
          '<button type="button" class="gst-btn gst-btn-quiet gst-btn-wide" onclick="window.dashboard.checkHealth()"><i class="bi bi-activity"></i> Testar conexão</button>' +
        '</article>' +
      '</section>' +
      '<section class="gst-lower-grid">' +
        '<article class="gst-panel"><div class="gst-panel-heading"><div><span class="gst-eyebrow">CATÁLOGO</span><h2>Produtos mais vendidos</h2></div><button class="gst-text-link" onclick="window.app.switchView(\'estoque\')">Ver estoque <i class="bi bi-arrow-up-right"></i></button></div>' + renderTopProducts(state) + '</article>' +
        '<article class="gst-panel"><div class="gst-panel-heading"><div><span class="gst-eyebrow">RELACIONAMENTO</span><h2>Clientes em destaque</h2></div><button class="gst-text-link" onclick="window.app.switchView(\'clientes\')">Ver clientes <i class="bi bi-arrow-up-right"></i></button></div>' + renderTopClients(state) + '</article>' +
        '<article class="gst-panel"><div class="gst-panel-heading"><div><span class="gst-eyebrow">PREVENÇÃO</span><h2>Alertas de estoque</h2></div><span class="gst-count-badge">' + m.critical + '</span></div>' + renderStockAlerts(state) + '</article>' +
      '</section>' +
      '<footer class="gst-dashboard-foot"><span><i class="bi bi-shield-check"></i> Área administrativa protegida</span><span>Atualizado em ' + new Intl.DateTimeFormat('pt-BR', { hour: '2-digit', minute: '2-digit' }).format(new Date()) + '</span></footer>' +
      '</div>';
    renderSalesChart(m.sales);
    checkHealth();
  }

  function renderTopProducts(state) {
    var products = (Array.isArray(state.products) ? state.products : []).slice().sort(function (a, b) { return amount(b.sold) - amount(a.sold); }).slice(0, 5);
    if (!products.length || !products.some(function (p) { return amount(p.sold) > 0; })) return '<div class="gst-empty-state"><i class="bi bi-box"></i><span>Sem dados de vendas por produto.</span></div>';
    return '<div class="gst-data-list">' + products.map(function (p, i) {
      return '<div class="gst-data-row"><span class="gst-rank">' + (i + 1) + '</span><span class="gst-data-main"><strong>' + escapeHtml(p.nome || p.name || 'Produto') + '</strong><small>' + amount(p.sold) + ' unidades</small></span><strong class="gst-data-value">' + money(p.preco != null ? p.preco : p.price) + '</strong></div>';
    }).join('') + '</div>';
  }

  function renderTopClients(state) {
    var clients = (Array.isArray(state.clients) ? state.clients : []).slice().sort(function (a, b) { return amount(b.points) - amount(a.points); }).slice(0, 5);
    if (!clients.length) return '<div class="gst-empty-state"><i class="bi bi-people"></i><span>Nenhum cliente cadastrado.</span></div>';
    return '<div class="gst-data-list">' + clients.map(function (c) {
      return '<div class="gst-data-row"><span class="gst-avatar">' + escapeHtml(String(c.nome || c.name || 'C').trim().charAt(0).toUpperCase()) + '</span><span class="gst-data-main"><strong>' + escapeHtml(c.nome || c.name || 'Cliente') + '</strong><small>' + escapeHtml(c.fid || c.fidelity_code || 'Cliente cadastrado') + '</small></span><strong class="gst-data-value">' + amount(c.points) + ' pts</strong></div>';
    }).join('') + '</div>';
  }

  function renderStockAlerts(state) {
    var threshold = amount(state.config && state.config.lowStockThreshold) || 5;
    var low = (Array.isArray(state.products) ? state.products : []).filter(function (p) {
      var qty = amount(p.qtd != null ? p.qtd : p.quantity);
      var min = amount(p.minStock) || threshold;
      return qty <= min;
    }).sort(function (a, b) { return amount(a.qtd != null ? a.qtd : a.quantity) - amount(b.qtd != null ? b.qtd : b.quantity); }).slice(0, 5);
    if (!low.length) return '<div class="gst-empty-state gst-empty-success"><i class="bi bi-check-circle"></i><span>Nenhum produto abaixo do estoque mínimo.</span></div>';
    return '<div class="gst-alert-list">' + low.map(function (p) {
      var qty = amount(p.qtd != null ? p.qtd : p.quantity);
      return '<div class="gst-alert-row ' + (qty <= 0 ? 'is-critical' : '') + '"><span><strong>' + escapeHtml(p.nome || p.name || 'Produto') + '</strong><small>Mínimo: ' + (amount(p.minStock) || threshold) + '</small></span><b>' + qty + ' un.</b></div>';
    }).join('') + '</div>';
  }

  function renderSalesChart(sales) {
    var canvas = document.getElementById('gstSalesChart');
    if (!canvas || typeof Chart === 'undefined') return;
    if (charts.sales) charts.sales.destroy();
    var days = rangeDays();
    var labels = [];
    var values = [];
    var now = new Date();
    if (period === 'year') {
      for (var m = 11; m >= 0; m--) {
        var monthDate = new Date(now.getFullYear(), now.getMonth() - m, 1);
        labels.push(monthDate.toLocaleDateString('pt-BR', { month: 'short' }));
        values.push(sales.filter(function (sale) {
          var d = dateOf(sale);
          return d && d.getFullYear() === monthDate.getFullYear() && d.getMonth() === monthDate.getMonth();
        }).reduce(function (sum, sale) { return sum + saleTotal(sale); }, 0));
      }
    } else {
      for (var i = days - 1; i >= 0; i--) {
        var date = new Date(now);
        date.setHours(0, 0, 0, 0);
        date.setDate(date.getDate() - i);
        labels.push(date.toLocaleDateString('pt-BR', { day: '2-digit', month: '2-digit' }));
        values.push(sales.filter(function (sale) {
          var d = dateOf(sale);
          return d && d.toDateString() === date.toDateString();
        }).reduce(function (sum, sale) { return sum + saleTotal(sale); }, 0));
      }
    }
    charts.sales = new Chart(canvas.getContext('2d'), {
      type: 'line',
      data: { labels: labels, datasets: [{ label: 'Faturamento', data: values, borderColor: '#35d4e8', backgroundColor: 'rgba(53,212,232,.12)', borderWidth: 2.5, pointRadius: period === 'year' ? 2 : 3, pointHoverRadius: 5, fill: true, tension: .35 }] },
      options: {
        responsive: true, maintainAspectRatio: false,
        interaction: { intersect: false, mode: 'index' },
        plugins: { legend: { display: false }, tooltip: { callbacks: { label: function (context) { return money(context.parsed.y); } } } },
        scales: {
          x: { grid: { display: false }, ticks: { color: '#8996a8', maxTicksLimit: 12 } },
          y: { beginAtZero: true, grid: { color: 'rgba(148,163,184,.12)' }, ticks: { color: '#8996a8', callback: function (v) { return money(v); } } }
        }
      }
    });
  }

  async function checkHealth() {
    var badge = document.getElementById('gstApiHealth');
    if (badge) { badge.className = 'gst-status-pill is-checking'; badge.textContent = 'Verificando...'; }
    if (!window.gstApi || !window.gstApi.isConfigured || !window.gstApi.isConfigured()) {
      health = { status: 'warning', label: 'API não configurada' };
    } else {
      try {
        await window.gstApi.request('/health');
        health = { status: 'ok', label: 'API operacional' };
      } catch (error) {
        health = { status: 'error', label: error && error.status === 401 ? 'Sessão inválida' : 'Indisponível' };
      }
    }
    if (badge) {
      badge.className = 'gst-status-pill ' + (health.status === 'ok' ? 'is-ok' : health.status === 'warning' ? 'is-warning' : 'is-danger');
      badge.textContent = health.label;
    }
    return health;
  }

  function refresh() {
    try {
      var state = window.state && window.state.get ? window.state.get() : {};
      render(state || {});
    } catch (error) {
      console.error('[Dashboard] Falha ao atualizar painel:', error);
      window.utils && window.utils.showToast && window.utils.showToast('Não foi possível atualizar o dashboard.', 'warning');
    }
  }

  function changePeriod(next) {
    if (!['week', 'month', 'year'].includes(next)) return;
    period = next;
    refresh();
  }

  function renderInitial() {
    if (!window.state || !window.state.get) return;
    refresh();
  }

  return { render: renderInitial, refresh: refresh, changePeriod: changePeriod, checkHealth: checkHealth };
})();