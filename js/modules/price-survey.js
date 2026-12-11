/**
 * Módulo: Coleta de Preço em Campo
 *
 * Renderiza em #view-price-survey (index.html).
 * Duas abas:
 *   - Registrar: cria cotações com observedCity + sourceType
 *   - Médias:    consulta /api/prices/average-by-region
 *
 * Depende de:
 *   - window.api (js/api-client.js) — fallback para fetch puro
 *   - window.app.switchView('price-survey')
 *   - Bootstrap (form-control, btn, alert, spinner-border, datalist)
 */
(function () {
  'use strict';

  // -------------------------------------------------------------------------
  // Configuração
  // -------------------------------------------------------------------------
  const API_URL =
    (window.API_CONFIG && window.API_CONFIG.baseUrl) ||
    'https://gst-market-api.onrender.com';
  const TOKEN_KEY =
    (window.API_CONFIG && window.API_CONFIG.tokenKey) || 'gst_token';
  const REGIONS = ['Franca', 'Ribeirão Preto'];

  const state = {
    tab: 'register',
    selectedRegions: new Set(REGIONS),
    productSuggestions: [],
    establishmentSuggestions: [],
  };

  // -------------------------------------------------------------------------
  // HTTP — usa window.api se existir; senão fetch direto
  // -------------------------------------------------------------------------
  async function apiFetch(path, options = {}) {
    if (window.api && typeof window.api.request === 'function') {
      return window.api.request(path, options);
    }
    const token = localStorage.getItem(TOKEN_KEY);
    const res = await fetch(API_URL + path, {
      ...options,
      headers: {
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(options.headers || {}),
      },
    });
    let data = {};
    try { data = await res.json(); } catch {}
    if (!res.ok) {
      const err = new Error(data.error || `HTTP ${res.status}`);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  // -------------------------------------------------------------------------
  // Helpers
  // -------------------------------------------------------------------------
  const fmtBRL = (v) =>
    new Intl.NumberFormat('pt-BR', { style: 'currency', currency: 'BRL' })
      .format(Number(v) || 0);

  const escapeHtml = (s) =>
    String(s).replace(/[&<>"']/g, (c) =>
      ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  function showToast(msg, kind = 'success') {
    if (window.Swal) {
      return Swal.fire({
        toast: true, position: 'top-end', icon: kind,
        title: msg, showConfirmButton: false, timer: 3200,
      });
    }
    if (kind === 'error') console.error(msg);
    else console.log(msg);
  }

  function debounce(fn, ms) {
    let t;
    return function (...args) {
      clearTimeout(t);
      t = setTimeout(() => fn.apply(this, args), ms);
    };
  }

  // -------------------------------------------------------------------------
  // RENDER PRINCIPAL — chamado pelo app.switchView
  // -------------------------------------------------------------------------
  function render() {
    const root = document.getElementById('view-price-survey');
    if (!root) return;

    root.innerHTML = `
      <div class="container-fluid py-2">
        <div class="mb-3">
          <h4 class="mb-0 fw-bold">
            <i class="bi bi-geo-alt text-primary me-2"></i>Coleta de Preço
          </h4>
          <small class="text-muted">Registre preços observados em Franca e Ribeirão Preto</small>
        </div>

        <div class="price-survey-tabs" role="tablist">
          <button type="button" data-tab="register" class="active">
            <i class="bi bi-pencil-square me-1"></i>Registrar
          </button>
          <button type="button" data-tab="average">
            <i class="bi bi-bar-chart-line me-1"></i>Médias por região
          </button>
        </div>

        <div id="survey-pane-register"></div>
        <div id="survey-pane-average" style="display:none"></div>
      </div>
    `;

    renderRegisterPane();
    renderAveragePane();
    bindTabs();
    loadSuggestions();
  }

  function bindTabs() {
    document.querySelectorAll('.price-survey-tabs button').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.tab = btn.dataset.tab;
        document.querySelectorAll('.price-survey-tabs button')
          .forEach((b) => b.classList.toggle('active', b === btn));
        document.getElementById('survey-pane-register').style.display =
          state.tab === 'register' ? '' : 'none';
        document.getElementById('survey-pane-average').style.display =
          state.tab === 'average' ? '' : 'none';
        if (state.tab === 'average') consultAverage();
      });
    });
  }

  // -------------------------------------------------------------------------
  // Aba: REGISTRAR
  // -------------------------------------------------------------------------
  function renderRegisterPane() {
    const pane = document.getElementById('survey-pane-register');
    pane.innerHTML = `
      <div class="row g-3">
        <div class="col-lg-7">
          <div class="card-modern">
            <form id="survey-form" novalidate>
              <div class="row g-3">
                <div class="col-md-6">
                  <label class="form-label fw-semibold small">Cidade <span class="text-danger">*</span></label>
                  <select id="survey-city" class="form-select" required>
                    <option value="">Selecione…</option>
                    ${REGIONS.map((r) => `<option value="${r}">${r}</option>`).join('')}
                    <option value="__other__">Outra cidade…</option>
                  </select>
                  <input type="text" id="survey-city-other" class="form-control mt-2"
                         placeholder="Digite a cidade" hidden maxlength="80">
                </div>
                <div class="col-md-6">
                  <label class="form-label fw-semibold small">Origem <span class="text-danger">*</span></label>
                  <select id="survey-source-type" class="form-select" required>
                    <option value="competitor">🏪 Concorrente (gôndola)</option>
                    <option value="own_store">🏬 Minha loja (PDV)</option>
                    <option value="supplier">🚚 Fornecedor / atacado</option>
                    <option value="market_survey">📋 Pesquisa de mercado</option>
                  </select>
                </div>
                <div class="col-12">
                  <label class="form-label fw-semibold small">Estabelecimento</label>
                  <input type="text" id="survey-establishment" class="form-control"
                         placeholder="Ex.: Assaí, Mercado do Zé, Atacadão"
                         list="survey-establishment-list" maxlength="160" autocomplete="off">
                  <datalist id="survey-establishment-list"></datalist>
                </div>
                <div class="col-12">
                  <label class="form-label fw-semibold small">Produto <span class="text-danger">*</span></label>
                  <input type="text" id="survey-product" class="form-control"
                         placeholder="Ex.: Arroz Tio João 5kg"
                         list="survey-product-list" maxlength="200" autocomplete="off" required>
                  <datalist id="survey-product-list"></datalist>
                </div>
                <div class="col-md-6">
                  <label class="form-label fw-semibold small">Preço (R$) <span class="text-danger">*</span></label>
                  <input type="number" id="survey-price" class="form-control"
                         inputmode="decimal" step="0.01" min="0.01"
                         placeholder="0,00" required>
                </div>
                <div class="col-md-6">
                  <label class="form-label fw-semibold small">Qtd / peso (opcional)</label>
                  <input type="text" id="survey-quantity" class="form-control"
                         placeholder="Ex.: 5kg, 1L, 900g" maxlength="40">
                </div>
                <div class="col-12 d-grid">
                  <button type="submit" class="btn btn-primary btn-lg" id="survey-submit">
                    <i class="bi bi-check2-circle me-1"></i>Registrar cotação
                  </button>
                </div>
              </div>
            </form>
          </div>
        </div>

        <div class="col-lg-5">
          <div class="card-modern">
            <h6 class="fw-semibold mb-3">
              <i class="bi bi-link-45deg me-1 text-primary"></i>Consultar em outras fontes
            </h6>
            <div class="d-grid gap-2">
              <a id="survey-link-ml" href="#" target="_blank" rel="noopener"
                 class="btn btn-outline-primary">
                <i class="bi bi-box-arrow-up-right me-1"></i>Mercado Livre
              </a>
              <a id="survey-link-google" href="#" target="_blank" rel="noopener"
                 class="btn btn-outline-primary">
                <i class="bi bi-box-arrow-up-right me-1"></i>Google Shopping
              </a>
            </div>
            <hr class="my-3">
            <div class="small text-muted">
              <i class="bi bi-info-circle me-1"></i>
              Digite o produto para gerar os links. Confirme o preço no site
              e registre aqui manualmente — mais confiável que scraping.
            </div>
          </div>
        </div>
      </div>
    `;

    // Cidade "Outra" toggle
    const citySel = document.getElementById('survey-city');
    const cityOther = document.getElementById('survey-city-other');
    citySel.addEventListener('change', () => {
      const isOther = citySel.value === '__other__';
      cityOther.hidden = !isOther;
      if (isOther) cityOther.focus();
    });

    // Atualiza quick links ao digitar produto
    document.getElementById('survey-product')
      .addEventListener('input', debounce(updateQuickLinks, 250));

    // Submit
    document.getElementById('survey-form')
      .addEventListener('submit', handleSubmit);

    updateQuickLinks();
  }

  function updateQuickLinks() {
    const q = encodeURIComponent(
      (document.getElementById('survey-product')?.value || '').trim() || 'arroz'
    );
    const ml = document.getElementById('survey-link-ml');
    const gg = document.getElementById('survey-link-google');
    if (ml) ml.href = `https://lista.mercadolivre.com.br/${q}`;
    if (gg) gg.href = `https://www.google.com/search?tbm=shop&q=${q}`;
  }

  async function handleSubmit(ev) {
    ev.preventDefault();

    const productName = document.getElementById('survey-product').value.trim();
    const priceRaw    = document.getElementById('survey-price').value;
    const source      = document.getElementById('survey-establishment').value.trim();
    const sourceType  = document.getElementById('survey-source-type').value;
    const quantity    = document.getElementById('survey-quantity').value.trim();

    let observedCity = document.getElementById('survey-city').value;
    if (observedCity === '__other__') {
      observedCity = document.getElementById('survey-city-other').value.trim();
    }

    if (!productName || productName.length < 2) {
      return showToast('Informe o nome do produto.', 'warning');
    }
    const price = Number(priceRaw);
    if (!Number.isFinite(price) || price <= 0) {
      return showToast('Preço inválido.', 'warning');
    }
    if (!observedCity) {
      return showToast('Selecione a cidade.', 'warning');
    }

    const btn = document.getElementById('survey-submit');
    const original = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Registrando…';

    try {
      await apiFetch('/api/prices/history', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          items: [{
            productName,
            price,
            source: source || '—',
            sourceType,
            observedCity,
            observed_at: new Date().toISOString(),
            raw: { quantity: quantity || null, capturedVia: 'price-survey' },
          }],
        }),
      });

      showToast('Cotação registrada com sucesso.', 'success');

      // Limpa campos de entrada, mantém cidade/origem para o próximo item
      document.getElementById('survey-product').value = '';
      document.getElementById('survey-price').value = '';
      document.getElementById('survey-quantity').value = '';
      document.getElementById('survey-establishment').value = '';
      document.getElementById('survey-product').focus();

      loadSuggestions();
    } catch (err) {
      showToast(
        err.status === 401
          ? 'Sessão expirada. Faça login novamente.'
          : (err.message || 'Falha ao registrar.'),
        'error'
      );
    } finally {
      btn.disabled = false;
      btn.innerHTML = original;
    }
  }

  // -------------------------------------------------------------------------
  // Aba: MÉDIAS
  // -------------------------------------------------------------------------
  function renderAveragePane() {
    const pane = document.getElementById('survey-pane-average');
    pane.innerHTML = `
      <div class="row g-3">
        <div class="col-lg-4">
          <div class="card-modern">
            <div class="mb-3">
              <label class="form-label fw-semibold small">Produto</label>
              <input type="text" id="avg-product" class="form-control"
                     placeholder="Ex.: arroz" list="avg-product-list" maxlength="200">
              <datalist id="avg-product-list"></datalist>
            </div>

            <div class="mb-3">
              <label class="form-label fw-semibold small">Período</label>
              <select id="avg-days" class="form-select">
                <option value="7">Últimos 7 dias</option>
                <option value="30" selected>Últimos 30 dias</option>
                <option value="90">Últimos 90 dias</option>
                <option value="365">Último ano</option>
              </select>
            </div>

            <div class="mb-3">
              <label class="form-label fw-semibold small">Regiões</label>
              <div class="d-flex flex-wrap gap-2">
                ${REGIONS.map((r) => `
                  <button type="button" class="chip-region active" data-region="${r}">
                    ${r}
                  </button>
                `).join('')}
              </div>
            </div>

            <div class="mb-3">
              <label class="form-label fw-semibold small">Filtrar por origem</label>
              <select id="avg-source-type" class="form-select">
                <option value="">Todos os tipos</option>
                <option value="competitor">Concorrentes</option>
                <option value="own_store">Minha loja</option>
                <option value="supplier">Fornecedores</option>
                <option value="market_survey">Pesquisa de mercado</option>
              </select>
            </div>

            <button type="button" class="btn btn-primary w-100" id="btn-avg">
              <i class="bi bi-bar-chart-line me-1"></i>Consultar médias
            </button>
          </div>
        </div>

        <div class="col-lg-8">
          <div id="avg-results">
            <div class="card-modern text-center text-muted py-5">
              <i class="bi bi-search fs-1 mb-2 d-block opacity-50"></i>
              Digite um produto e clique em <strong>Consultar médias</strong>
            </div>
          </div>
        </div>
      </div>
    `;

    document.getElementById('avg-product')
      .addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); consultAverage(); }
      });
    document.getElementById('btn-avg')
      .addEventListener('click', consultAverage);

    document.querySelectorAll('.chip-region').forEach((chip) => {
      chip.addEventListener('click', () => {
        const r = chip.dataset.region;
        if (state.selectedRegions.has(r)) {
          state.selectedRegions.delete(r);
          chip.classList.remove('active');
        } else {
          state.selectedRegions.add(r);
          chip.classList.add('active');
        }
      });
    });
  }

  async function consultAverage() {
    const product    = document.getElementById('avg-product')?.value.trim();
    const days       = document.getElementById('avg-days')?.value || '30';
    const sourceType = document.getElementById('avg-source-type')?.value || '';
    const regions    = Array.from(state.selectedRegions);

    if (!product || product.length < 2) return renderEmpty('Digite ao menos 2 caracteres do produto.');
    if (!regions.length)               return renderEmpty('Selecione ao menos uma região.');

    const resultsEl = document.getElementById('avg-results');
    resultsEl.innerHTML = `
      <div class="card-modern text-center py-5">
        <div class="spinner-border text-primary mb-3"></div>
        <p class="text-muted mb-0">Consultando…</p>
      </div>
    `;

    try {
      const params = new URLSearchParams({ product, days, regions: regions.join(',') });
      if (sourceType) params.set('source_type', sourceType);

      const data = await apiFetch(`/api/prices/average-by-region?${params}`);
      renderAverageResults(data);
    } catch (err) {
      renderEmpty(
        err.status === 401
          ? 'Sessão expirada. Faça login novamente.'
          : (err.message || 'Falha ao consultar.')
      );
    }
  }

  function renderEmpty(msg) {
    document.getElementById('avg-results').innerHTML = `
      <div class="card-modern text-center text-muted py-5">
        <i class="bi bi-info-circle fs-1 mb-2 d-block opacity-50"></i>
        ${escapeHtml(msg)}
      </div>
    `;
  }

  function renderAverageResults(data) {
    const regions = data.regions || [];
    const container = document.getElementById('avg-results');

    if (!regions.length) {
      return renderEmpty(data.hint || 'Nenhuma cotação encontrada para esse filtro.');
    }

    let html = '';

    if (data.spread && data.spread.diff_pct != null) {
      html += `
        <div class="alert alert-warning d-flex align-items-start gap-2 mb-3">
          <i class="bi bi-graph-up-arrow mt-1"></i>
          <div>
            <strong>Variação entre regiões:</strong>
            ${fmtBRL(data.spread.diff_abs)} (${data.spread.diff_pct}%)
            do mais barato ao mais caro.
          </div>
        </div>
      `;
    }

    regions.forEach((r) => {
      html += `
        <div class="card-modern mb-3">
          <div class="d-flex justify-content-between align-items-center mb-3">
            <h6 class="mb-0 fw-bold">
              <i class="bi bi-geo-alt-fill text-primary me-1"></i>
              ${escapeHtml(r.region)}
            </h6>
            <span class="badge bg-light text-dark">
              ${r.samples} cotação${r.samples === 1 ? '' : 'ões'}
            </span>
          </div>
          <div class="region-stats">
            <div class="region-stat">
              <div class="region-stat-label">Média</div>
              <div class="region-stat-value avg">${fmtBRL(r.avgPrice)}</div>
            </div>
            <div class="region-stat">
              <div class="region-stat-label">Mínimo</div>
              <div class="region-stat-value">${fmtBRL(r.minPrice)}</div>
            </div>
            <div class="region-stat">
              <div class="region-stat-label">Máximo</div>
              <div class="region-stat-value">${fmtBRL(r.maxPrice)}</div>
            </div>
          </div>
        </div>
      `;
    });

    html += `<div class="text-center small text-muted mt-2">
      Janela: últimos ${data.period_days} dias
    </div>`;

    container.innerHTML = html;
  }

  // -------------------------------------------------------------------------
  // Autocomplete (produtos e estabelecimentos já registrados)
  // -------------------------------------------------------------------------
  async function loadSuggestions() {
    try {
      const data = await apiFetch('/api/prices/history?limit=200');
      const items = data.items || [];

      const products = new Set();
      const establishments = new Set();
      items.forEach((it) => {
        if (it.productName) products.add(it.productName);
        if (it.source) establishments.add(it.source);
      });

      state.productSuggestions = Array.from(products);
      state.establishmentSuggestions = Array.from(establishments);

      fillDatalist('survey-product-list', state.productSuggestions);
      fillDatalist('survey-establishment-list', state.establishmentSuggestions);
      fillDatalist('avg-product-list', state.productSuggestions);
    } catch (err) {
      console.warn('[price-survey] autocomplete indisponível:', err.message);
    }
  }

  function fillDatalist(id, values) {
    const el = document.getElementById(id);
    if (!el) return;
    el.innerHTML = '';
    values.forEach((v) => el.appendChild(new Option(v, v)));
  }

  // -------------------------------------------------------------------------
  // Registro global
  // -------------------------------------------------------------------------
  const module = {
    render,
    refresh: () => {
      loadSuggestions();
      if (state.tab === 'average') consultAverage();
    },
    // alias para caso o app.js chame init() em vez de render()
    init: render,
  };

  window.priceSurvey = module;
  // Alias com hífen: cobre switchView que faça window[viewName]?.render()
  window['price-survey'] = module;
})();