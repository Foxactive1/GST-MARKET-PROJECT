/**
 * Pesquisa de Preço — GST Market
 * Dois fluxos:
 *   - Registrar cotação em /api/prices/history (com observedCity + sourceType)
 *   - Consultar médias por região em /api/prices/average-by-region
 *
 * Assume que o token JWT já está no localStorage como "gst_token"
 * (o mesmo token do login que você já usa no restante do app).
 */

(function () {
  'use strict';

  // -------------------------------------------------------------------------
  // Configuração
  // -------------------------------------------------------------------------
  const API = window.GST_API_URL || 'https://gst-market-api.onrender.com';
  const TOKEN_KEY = 'gst_token';
  const CITIES = ['Franca', 'Ribeirão Preto'];
  const LOCAL_CACHE_KEY = 'gst_price_survey_cache_v1';
  const LOCAL_CACHE_MAX_AGE_MS = 1000 * 60 * 60 * 24; // 1 dia

  function getToken() {
    return localStorage.getItem(TOKEN_KEY);
  }

  function authHeaders(extra = {}) {
    const token = getToken();
    return {
      ...extra,
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    };
  }

  async function apiFetch(path, options = {}) {
    const res = await fetch(API + path, {
      ...options,
      headers: authHeaders(options.headers || {}),
    });
    let data = null;
    try { data = await res.json(); } catch { data = {}; }
    if (!res.ok) {
      const err = new Error(data.error || `HTTP ${res.status}`);
      err.data = data;
      err.status = res.status;
      throw err;
    }
    return data;
  }

  // -------------------------------------------------------------------------
  // Feedback visual
  // -------------------------------------------------------------------------
  function setFeedback(text, kind = '') {
    const el = document.getElementById('form-feedback');
    el.textContent = text;
    el.className = 'feedback' + (kind ? ' ' + kind : '');
  }

  function setSubmitting(loading) {
    const btn = document.getElementById('btn-submit');
    btn.disabled = loading;
    if (loading) {
      btn.innerHTML = '<span class="spinner"></span>Registrando…';
    } else {
      btn.innerHTML = '✓ Registrar cotação';
    }
  }

  // -------------------------------------------------------------------------
  // Formatação
  // -------------------------------------------------------------------------
  const fmtBRL = (value) =>
    new Intl.NumberFormat('pt-BR', { style: 'currency', currency: 'BRL' })
      .format(Number(value) || 0);

  // -------------------------------------------------------------------------
  // Tabs (Registrar / Médias)
  // -------------------------------------------------------------------------
  function setupTabs() {
    const tabs = document.querySelectorAll('.tab-btn');
    const contents = document.querySelectorAll('.tab-content');
    tabs.forEach((btn) => {
      btn.addEventListener('click', () => {
        const target = btn.dataset.tab;
        tabs.forEach((b) => b.classList.toggle('active', b === btn));
        contents.forEach((c) =>
          c.classList.toggle('active', c.id === `tab-${target}`)
        );
      });
    });
  }

  // -------------------------------------------------------------------------
  // Cidade — lida com a opção "Outra"
  // -------------------------------------------------------------------------
  function resolveCity() {
    const sel = document.getElementById('city');
    if (sel.value === '__other__') {
      const other = document.getElementById('city-other').value.trim();
      return other || null;
    }
    return sel.value || null;
  }

  function setupCitySelector() {
    const sel = document.getElementById('city');
    const other = document.getElementById('city-other');
    sel.addEventListener('change', () => {
      const isOther = sel.value === '__other__';
      other.hidden = !isOther;
      if (isOther) other.focus();
    });
  }

  // -------------------------------------------------------------------------
  // Autocomplete: produtos e estabelecimentos já registrados
  // -------------------------------------------------------------------------
  async function refreshAutocomplete() {
    try {
      const data = await apiFetch('/api/prices/history?limit=200');
      const items = data.items || [];

      const productSet = new Set();
      const establishmentSet = new Set();

      items.forEach((it) => {
        if (it.productName) productSet.add(it.productName);
        if (it.source) establishmentSet.add(it.source);
      });

      const pList = document.getElementById('product-suggestions');
      const aList = document.getElementById('avg-product-suggestions');
      const eList = document.getElementById('establishment-suggestions');

      pList.innerHTML = '';
      aList.innerHTML = '';
      eList.innerHTML = '';

      productSet.forEach((name) => {
        pList.appendChild(new Option(name, name));
        aList.appendChild(new Option(name, name));
      });
      establishmentSet.forEach((name) => {
        eList.appendChild(new Option(name, name));
      });

      // Cache local para uso offline/futuro
      localStorage.setItem(
        LOCAL_CACHE_KEY,
        JSON.stringify({
          ts: Date.now(),
          products: Array.from(productSet),
          establishments: Array.from(establishmentSet),
        })
      );
    } catch (err) {
      // Não bloqueia o formulário — só não preenche as sugestões.
      console.warn('Autocomplete indisponível:', err.message);
    }
  }

  // -------------------------------------------------------------------------
  // Links rápidos (ML / Google)
  // -------------------------------------------------------------------------
  function updateQuickLinks() {
    const product = document.getElementById('product').value.trim();
    const ml = document.getElementById('link-ml');
    const gg = document.getElementById('link-google');
    const q = encodeURIComponent(product || 'arroz');
    ml.href = `https://lista.mercadolivre.com.br/${q}`;
    gg.href = `https://www.google.com/search?tbm=shop&q=${q}`;
  }

  // -------------------------------------------------------------------------
  // SUBMIT — registrar cotação
  // -------------------------------------------------------------------------
  async function handleSubmit(ev) {
    ev.preventDefault();
    setFeedback('');

    const productName = document.getElementById('product').value.trim();
    const priceRaw = document.getElementById('price').value;
    const source = document.getElementById('establishment').value.trim();
    const sourceType = document.getElementById('source-type').value;
    const observedCity = resolveCity();
    const quantity = document.getElementById('quantity').value.trim();

    if (!productName || productName.length < 2) {
      setFeedback('Informe o nome do produto.', 'error');
      return;
    }
    const price = Number(priceRaw);
    if (!Number.isFinite(price) || price <= 0) {
      setFeedback('Preço inválido.', 'error');
      return;
    }
    if (!observedCity) {
      setFeedback('Selecione a cidade.', 'error');
      return;
    }

    setSubmitting(true);
    try {
      const payload = {
        items: [
          {
            productName,
            price,
            source: source || '—',
            sourceType,
            observedCity,
            observed_at: new Date().toISOString(),
            raw: {
              quantity: quantity || null,
              capturedVia: 'price-survey',
            },
          },
        ],
      };
      const res = await apiFetch('/api/prices/history', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });

      setFeedback(
        `✓ Cotação registrada (${res.created || 0} de ${res.received || 1}).`,
        'success'
      );

      // Limpa campos de entrada mantendo cidade e tipo
      document.getElementById('product').value = '';
      document.getElementById('price').value = '';
      document.getElementById('quantity').value = '';
      document.getElementById('establishment').value = '';
      document.getElementById('product').focus();

      // Atualiza autocomplete e, se o usuário estiver na aba de médias, reconsulta
      refreshAutocomplete();
      if (document.getElementById('tab-average').classList.contains('active')) {
        consultAverage();
      }
    } catch (err) {
      if (err.status === 401) {
        setFeedback('Sessão expirada. Faça login novamente.', 'error');
      } else {
        setFeedback(err.message || 'Falha ao registrar.', 'error');
      }
    } finally {
      setSubmitting(false);
    }
  }

  // -------------------------------------------------------------------------
  // CONSULTAR MÉDIAS por região
  // -------------------------------------------------------------------------
  function getSelectedRegions() {
    const chips = document.querySelectorAll('.chip.active');
    return Array.from(chips).map((c) => c.dataset.region);
  }

  async function consultAverage() {
    const product = document.getElementById('avg-product').value.trim();
    const days = document.getElementById('avg-days').value;
    const sourceType = document.getElementById('avg-source-type').value;
    const regions = getSelectedRegions();

    if (!product || product.length < 2) {
      renderEmpty('Digite pelo menos 2 caracteres do produto.');
      return;
    }
    if (regions.length === 0) {
      renderEmpty('Selecione ao menos uma região.');
      return;
    }

    const btn = document.getElementById('btn-average');
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner"></span>Consultando…';
    renderEmpty('Consultando…');

    try {
      const params = new URLSearchParams({
        product,
        days,
        regions: regions.join(','),
      });
      if (sourceType) params.set('source_type', sourceType);

      const data = await apiFetch(`/api/prices/average-by-region?${params}`);
      renderAverage(data);
    } catch (err) {
      renderEmpty(
        err.status === 401
          ? 'Sessão expirada. Faça login novamente.'
          : err.message || 'Falha ao consultar.'
      );
    } finally {
      btn.disabled = false;
      btn.innerHTML = '📊 Consultar médias';
    }
  }

  function renderEmpty(message) {
    const el = document.getElementById('average-results');
    el.innerHTML = `<div class="empty-state">${message}</div>`;
  }

  function renderAverage(data) {
    const el = document.getElementById('average-results');
    const regions = data.regions || [];

    if (!regions.length) {
      el.innerHTML = `<div class="empty-state">
        ${data.hint || 'Nenhuma cotação encontrada para esse filtro.'}
      </div>`;
      return;
    }

    let html = '';

    if (data.spread && data.spread.diff_pct != null) {
      html += `<div class="spread-banner">
        <strong>Variação entre regiões:</strong>
        ${fmtBRL(data.spread.diff_abs)} (${data.spread.diff_pct}%) do mais barato ao mais caro.
      </div>`;
    }

    regions.forEach((r) => {
      html += `
        <div class="region-card">
          <h3>📍 ${escapeHtml(r.region)}</h3>
          <div class="stats">
            <div class="stat">
              <div class="stat-label">Média</div>
              <div class="stat-value avg">${fmtBRL(r.avgPrice)}</div>
            </div>
            <div class="stat">
              <div class="stat-label">Mínimo</div>
              <div class="stat-value">${fmtBRL(r.minPrice)}</div>
            </div>
            <div class="stat">
              <div class="stat-label">Máximo</div>
              <div class="stat-value">${fmtBRL(r.maxPrice)}</div>
            </div>
          </div>
          <div style="text-align:center; font-size:0.8rem; color:var(--text-muted);">
            Baseado em ${r.samples} cotação${r.samples === 1 ? '' : 'ões'}
            nos últimos ${data.period_days} dias
          </div>
        </div>
      `;
    });

    el.innerHTML = html;
  }

  function escapeHtml(str) {
    return String(str).replace(/[&<>"']/g, (c) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
    }[c]));
  }

  // -------------------------------------------------------------------------
  // Debounce (para autocomplete futuro, se quiser buscar durante digitação)
  // -------------------------------------------------------------------------
  function debounce(fn, ms) {
    let timer = null;
    return function (...args) {
      clearTimeout(timer);
      timer = setTimeout(() => fn.apply(this, args), ms);
    };
  }

  // -------------------------------------------------------------------------
  // Inicialização
  // -------------------------------------------------------------------------
  function init() {
    // Se não há token, redireciona para login
    if (!getToken()) {
      window.location.href = '/login.html';
      return;
    }

    // Nome do usuário (do localStorage, se você guarda a sessão completa)
    try {
      const user = JSON.parse(localStorage.getItem('gst_user') || '{}');
      if (user.nome) {
        document.getElementById('user-label').textContent = user.nome;
      }
    } catch {}

    setupTabs();
    setupCitySelector();

    document
      .getElementById('price-form')
      .addEventListener('submit', handleSubmit);

    document
      .getElementById('product')
      .addEventListener('input', debounce(updateQuickLinks, 300));

    document
      .getElementById('btn-average')
      .addEventListener('click', consultAverage);

    document.querySelectorAll('.chip').forEach((chip) => {
      chip.addEventListener('click', () =>
        chip.classList.toggle('active')
      );
    });

    // Enter na aba de médias dispara consulta
    document
      .getElementById('avg-product')
      .addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); consultAverage(); }
      });

    updateQuickLinks();
    refreshAutocomplete();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();