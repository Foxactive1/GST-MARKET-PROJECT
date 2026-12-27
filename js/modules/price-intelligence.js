/**
 * Módulo de Inteligência de Preços
 *
 * Melhorias aplicadas (v3.0.0 → v3.2.0):
 * - [SEGURANÇA]  XSS corrigido: ações nos resultados passam índice em vez de JSON inline.
 * - [SEGURANÇA]  Sanitização de dados externos da API (escapeHtml) em todo innerHTML.
 * - [BUG FIX]    Proxies CORS públicos substituídos por rota Flask local (/api/price-search).
 * - [BUG FIX]    searchDebounce movido do escopo global (window) para variável privada.
 * - [BUG FIX]    saveResult não chama mais search(); usa renderResults com currentResults.
 * - [BUG FIX]    getMarketAverage retornando 0 agora exibe aviso e usa fallback.
 * - [QUALIDADE]  Histórico limitado a MAX_HISTORY entradas (evita estourar localStorage).
 * - [QUALIDADE]  AbortSignal.timeout() substituído por AbortController (maior compatibilidade).
 * - [QUALIDADE]  saveToHistory() centraliza gravação no localStorage.
 * - [QUALIDADE]  Timeout elevado para 10s (adequado para rede móvel/Termux).
 *
 * Correções aplicadas (v3.2.0 → v3.3.0):
 * - [BUG FIX 1]  renderHistoryRows() protegida com try/catch: localStorage corrompido
 *                agora reseta a chave e exibe estado vazio em vez de quebrar render().
 * - [BUG FIX 2]  analyzeProduct() no histórico migrado de onclick inline com string
 *                para event delegation via data-id (evita quebra com IDs especiais).
 *                Adicionada initHistoryEvents() com flag _delegationAttached.
 * - [BUG FIX 3]  clearHistory() agora invalida searchCache (memória) e sessionStorage.
 *                Antes, dados antigos permaneciam visíveis após limpar o histórico.
 * - [BUG FIX 4]  Adicionada destroyCharts() chamada no início de render().
 *                Elimina memory leak e erro "Canvas is already in use" do Chart.js
 *                ao navegar entre módulos e retornar ao painel de preços.
 *
 * A pesquisa usa a rota autenticada /api/price-search do backend configurado.
 * O histórico sincroniza pelo estado local e pelo snapshot autenticado da PWA.
 *
 * @author Dione Castro Alves - InNovaIdeia
 * @version 3.3.0
 * @date 2026-04-27
 */

window.priceIntelligence = (function () {
    'use strict';

    // ========================================
    // DEPENDÊNCIAS
    // ========================================
    function checkDependencies() {
        if (!window.state) {
            console.error('Erro no módulo priceIntelligence: window.state não definido');
            return false;
        }
        if (!window.utils) {
            console.error('Erro no módulo priceIntelligence: window.utils não definido');
            return false;
        }
        if (typeof Chart === 'undefined') {
            console.error('Erro no módulo priceIntelligence: Chart.js não encontrado');
            return false;
        }
        return true;
    }

    /**
     * [FIX 4] Destrói todas as instâncias Chart.js ativas antes de re-renderizar.
     * Sem isso, cada chamada a render() cria instâncias orphaned que vazam memória
     * e causam o aviso "Canvas is already in use" do Chart.js.
     */
    function destroyCharts() {
        Object.values(charts).forEach(chart => {
            try { chart?.destroy(); } catch (e) {}
        });
        charts = {};
    }

    // ========================================
    // CONSTANTES
    // ========================================

    // A busca sempre passa pelo cliente autenticado GST API.
    const STORAGE_KEY    = 'price_intelligence_history';
    const MAX_RESULTS    = 10;
    const MAX_HISTORY    = 200;    // limite de entradas no localStorage
    const DEFAULT_MIN_MARGIN = 0.20; // protege margem mínima quando há custo cadastrado
    const COMPETITIVE_UNDERCUT = 0.05; // pequena vantagem sobre o menor preço comparável
    const CACHE_DURATION = 10 * 60 * 1000; // 10 minutos em ms

    // ========================================
    // ESTADO INTERNO
    // ========================================
    let searchCache    = {};   // { termo: { timestamp, results[] } }
    let currentResults = [];   // referência segura para ações por índice (evita XSS)
    let charts         = {};   // instâncias ativas do Chart.js
    let searchDebounce = null; // era window.searchDebounce — agora privado ao módulo

    // ========================================
    // UTILITÁRIO: SANITIZAÇÃO DE HTML
    // ========================================
    /**
     * Escapa caracteres especiais para evitar injeção de HTML/XSS.
     * Aplicado em todos os dados externos antes de inserir no DOM.
     * @param {*} str
     * @returns {string}
     */
    function escapeHtml(str) {
        return String(str ?? '')
            .replace(/&/g,  '&amp;')
            .replace(/</g,  '&lt;')
            .replace(/>/g,  '&gt;')
            .replace(/"/g,  '&quot;')
            .replace(/'/g,  '&#39;');
    }

    // ========================================
    // INICIALIZAÇÃO
    // ========================================
    function init() {
        // Garante que o histórico existe no localStorage
        if (!localStorage.getItem(STORAGE_KEY)) {
            localStorage.setItem(STORAGE_KEY, JSON.stringify([]));
        }
        // Migra o histórico legado para o estado sincronizado quando o servidor ainda não o possui.
        try {
            const syncedHistory = window.state?.getPriceHistory?.() || [];
            const legacyHistory = JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]');
            if (!syncedHistory.length && Array.isArray(legacyHistory) && legacyHistory.length) {
                window.state?.setPriceHistory?.(legacyHistory.slice(-MAX_HISTORY));
            }
        } catch (e) {
            console.warn('Não foi possível migrar o histórico de preços:', e);
        }
        // Restaura cache da sessão (válido apenas enquanto a aba estiver aberta)
        try {
            const cached = sessionStorage.getItem('price_search_cache');
            if (cached) searchCache = JSON.parse(cached);
        } catch (e) {
            console.warn('Erro ao carregar cache da sessão:', e);
        }
    }

    // ========================================
    // RENDERIZAÇÃO PRINCIPAL
    // ========================================
    function render() {
        // [FIX 4] Destrói gráficos órfãos antes de reescrever o DOM.
        // Evita memory leak e o erro "Canvas is already in use" do Chart.js.
        destroyCharts();

        const container = document.getElementById('view-price-monitor');
        if (!container) {
            console.error('[priceIntelligence] Container #view-price-monitor não encontrado.');
            return;
        }
        if (!checkDependencies()) {
            container.innerHTML = `
                <div class="alert alert-danger">
                    <i class="bi bi-exclamation-triangle"></i>
                    Erro ao carregar módulo de Inteligência de Preços. Dependências não encontradas.
                </div>
            `;
            return;
        }

        container.innerHTML = `
            <div class="fade-in">
                <!-- Header -->
                <div class="d-flex justify-content-between align-items-center mb-4 price-intel-header">
                    <div>
                        <h2 class="mb-1">
                            <i class="bi bi-graph-up-arrow text-primary"></i>
                            Inteligência de Preços
                        </h2>
                        <p class="text-muted mb-0">
                            Pesquise preços da concorrência, compare e otimize sua precificação
                        </p>
                    </div>
                    <div class="price-intel-actions">
                        <button class="btn btn-outline-secondary" onclick="window.priceIntelligence.exportHistory()">
                            <i class="bi bi-download"></i> Exportar Histórico
                        </button>
                        <button class="btn btn-outline-danger" onclick="window.priceIntelligence.clearHistory()">
                            <i class="bi bi-trash"></i> Limpar Histórico
                        </button>
                    </div>
                </div>

                <!-- Área de Pesquisa -->
                <div class="card-modern mb-4">
                    <div class="row g-3 align-items-end">
                        <div class="col-md-8">
                            <label class="form-label small-muted">Produto / Palavra-chave</label>
                            <div class="input-group">
                                <span class="input-group-text"><i class="bi bi-search"></i></span>
                                <input type="text"
                                       id="price-search-input"
                                       class="form-control form-control-lg"
                                       placeholder="Ex: Arroz Tio João 5kg"
                                       autocomplete="off">
                            </div>
                        </div>
                        <div class="col-md-4">
                            <button class="btn btn-primary w-100 btn-lg" onclick="window.priceIntelligence.search()">
                                <i class="bi bi-search"></i> Pesquisar
                            </button>
                        </div>
                    </div>
                    <small class="text-muted mt-2 d-block">
                        <i class="bi bi-info-circle"></i>
                        A pesquisa é feita na API do Mercado Livre. Resultados em cache por 10 minutos.
                    </small>
                </div>

                <!-- Resultados da Pesquisa -->
                <div class="card-modern mb-4" id="results-card" style="display: none;">
                    <div class="d-flex justify-content-between align-items-center mb-3">
                        <h5 class="card-title mb-0">
                            <i class="bi bi-list-ul"></i> Resultados
                        </h5>
                        <span class="badge bg-primary" id="results-count">0</span>
                    </div>
                    <div class="table-responsive">
                        <table class="table-modern" id="results-table">
                            <thead>
                                <tr>
                                    <th>Produto</th>
                                    <th>Preço</th>
                                    <th>Vendedor</th>
                                    <th style="width: 200px;">Ações</th>
                                </tr>
                            </thead>
                            <tbody id="results-body">
                                <tr><td colspan="4" class="text-center text-muted py-4">
                                    Faça uma pesquisa para ver resultados
                                </td></tr>
                            </tbody>
                        </table>
                    </div>
                </div>

                <!-- Área de Análise e Gráficos (aparece ao comparar/analisar) -->
                <div class="card-modern mt-4" id="analysis-card" style="display: none;">
                    <h5 class="card-title mb-1">
                        <i class="bi bi-bar-chart-steps"></i> Análise de Preços
                    </h5>
                    <p class="text-muted small mb-3" id="analysis-context"></p>
                    <!-- Aviso exibido quando não há histórico suficiente para média -->
                    <div class="alert alert-warning d-none" id="analysis-no-history">
                        <i class="bi bi-exclamation-circle"></i>
                        Ainda há poucos registros para formar um histórico. A sugestão usa a cotação escolhida e respeita o custo cadastrado quando disponível.
                    </div>
                    <div class="row g-4">
                        <div class="col-12 col-lg-6 price-analysis-metrics">
                            <div class="metric-card">
                                <div class="metric-label">Nosso Preço</div>
                                <div class="metric-value" id="analysis-our-price">R$ 0,00</div>
                            </div>
                            <div class="metric-card mt-2">
                                <div class="metric-label">Média dos preços comparáveis</div>
                                <div class="metric-value text-primary" id="analysis-market-avg">R$ 0,00</div>
                            </div>
                            <div class="metric-card mt-2">
                                <div class="metric-label">Preço sugerido (competitividade e margem)</div>
                                <div class="metric-value text-success" id="analysis-suggested">R$ 0,00</div>
                            </div>
                        </div>
                        <div class="col-12 col-lg-6">
                            <div class="price-chart-wrap">
                                <canvas id="comparisonChart"></canvas>
                            </div>
                        </div>
                    </div>
                    <div class="row mt-4">
                        <div class="col-12">
                            <div class="price-chart-wrap">
                                <canvas id="trendChart"></canvas>
                            </div>
                        </div>
                    </div>
                </div>

                <!-- Histórico de Preços -->
                <div class="card-modern mt-4">
                    <h5 class="card-title mb-3">
                        <i class="bi bi-clock-history"></i> Histórico de Preços Pesquisados
                    </h5>
                    <div class="table-responsive price-history-scroll">
                        <table class="table-modern price-history-table">
                            <thead>
                                <tr>
                                    <th>Produto</th>
                                    <th>Preço</th>
                                    <th>Loja</th>
                                    <th>Data</th>
                                    <th>Vínculo</th>
                                    <th>Ações</th>
                                </tr>
                            </thead>
                            <tbody id="history-body">
                                ${renderHistoryRows()}
                            </tbody>
                        </table>
                    </div>
                </div>
            </div>
        `;

        initSearchEvents();
        loadHistory();
    }

    // ========================================
    // RENDERIZAÇÃO DO HISTÓRICO
    // ========================================
    function renderHistoryRows() {
        // [FIX 1] Protege contra localStorage corrompido — se getHistory() lançar,
        // reseta a chave e exibe estado vazio em vez de quebrar o render() inteiro.
        let history = [];
        try {
            history = getHistory();
        } catch (e) {
            console.error('[priceIntelligence] Histórico corrompido, resetando:', e);
            try { localStorage.removeItem(STORAGE_KEY); } catch (_) {}
        }

        if (history.length === 0) {
            return `<tr><td colspan="6" class="text-center text-muted py-4">Nenhum preço pesquisado ainda</td></tr>`;
        }

        // Exibe os 50 mais recentes (localStorage preserva até MAX_HISTORY)
        const sorted = [...history]
            .sort((a, b) => new Date(b.date) - new Date(a.date))
            .slice(0, 50);

        return sorted.map(item => {
            const safeName  = escapeHtml(item.productName);
            const safeStore = escapeHtml(item.store || 'Mercado Livre');
            const safeId    = escapeHtml(item.id);

            const productLink = item.productId
                ? `<span class="badge bg-success" title="Vinculado a produto do sistema">${safeName}</span>`
                : `<button class="btn btn-sm btn-outline-warning btn-link-history-product" data-id="${safeId}">
                       <i class="bi bi-link-45deg"></i> Vincular produto
                   </button>`;

            // [FIX 2] onclick com string removido — usa data-id + event delegation
            // (evita quebra quando item.id contém aspas mesmo após escapeHtml)
            return `
                <tr>
                    <td>${safeName}</td>
                    <td class="text-primary fw-bold">R$ ${window.utils.formatCurrency(item.price)}</td>
                    <td>${safeStore}</td>
                    <td>${window.utils.formatDate(item.date)}</td>
                    <td>${productLink}</td>
                    <td>
                        <button class="btn btn-sm btn-outline-primary btn-analyze-history"
                                data-id="${safeId}">
                            <i class="bi bi-graph-up"></i> Analisar
                        </button>
                    </td>
                </tr>
            `;
        }).join('');
    }

    /**
     * [FIX 2] Registra event delegation no history-body após inserir as linhas.
     * Chamado em loadHistory() — substitui onclick inline para analyzeProduct.
     */
    function initHistoryEvents() {
        const historyBody = document.getElementById('history-body');
        if (!historyBody || historyBody._delegationAttached) return;
        historyBody.addEventListener('click', (e) => {
            const linkBtn = e.target.closest('.btn-link-history-product');
            if (linkBtn) {
                linkHistoryRecord(linkBtn.dataset.id);
                return;
            }
            const btn = e.target.closest('.btn-analyze-history');
            if (btn) analyzeProduct(btn.dataset.id);
        });
        // Marca para não registrar o listener mais de uma vez por render()
        historyBody._delegationAttached = true;
    }

    // ========================================
    // EVENTOS DE PESQUISA
    // ========================================
    function initSearchEvents() {
        const input = document.getElementById('price-search-input');
        if (!input) return;

        input.addEventListener('input', () => {
            clearTimeout(searchDebounce);
            searchDebounce = setTimeout(() => {
                if (input.value.trim().length >= 3) search();
            }, 500);
        });

        input.addEventListener('keypress', (e) => {
            if (e.key === 'Enter') {
                e.preventDefault();
                search();
            }
        });
    }

    // ========================================
    // PESQUISA VIA PROXY FLASK LOCAL
    // ========================================
    /**
     * Realiza a pesquisa via rota Flask local (/api/price-search).
     * Elimina dependência de proxies CORS públicos e funciona corretamente
     * em ambiente localhost (Termux/Android/Dcoder).
     */
    async function search() {
        const input = document.getElementById('price-search-input');
        const query = input?.value.trim();
        if (!query) {
            window.utils.showToast('Digite um produto para pesquisar', 'warning');
            return;
        }

        // Verifica cache antes de chamar o backend
        const cached = searchCache[query];
        if (cached && (Date.now() - cached.timestamp) < CACHE_DURATION) {
            currentResults = cached.results;
            renderResults(cached.results, query);
            return;
        }

        // Exibe spinner de carregamento
        const resultsCard = document.getElementById('results-card');
        const resultsBody = document.getElementById('results-body');
        if (resultsCard) resultsCard.style.display = 'block';
        if (resultsBody) {
            resultsBody.innerHTML = `
                <tr><td colspan="4" class="text-center py-4">
                    <div class="spinner-border text-primary" role="status">
                        <span class="visually-hidden">Pesquisando...</span>
                    </div>
                    <div class="text-muted mt-2 small">Consultando Mercado Livre...</div>
                </td></tr>
            `;
        }

        let timeoutId;
        try {
            // AbortController para timeout — compatível com Chrome/Android antigo
            const controller = new AbortController();
            timeoutId = setTimeout(() => controller.abort(), 15000); // 15s

            if (!window.gstApi?.isConfigured()) {
                throw new Error('Configure a URL do backend em js/api-config.js para ativar a pesquisa.');
            }
            const data = await window.gstApi.request(
                '/price-search?q=' + encodeURIComponent(query),
                { method: 'GET', signal: controller.signal }
            );
            clearTimeout(timeoutId);

            const results = (data.results || []).slice(0, MAX_RESULTS);

            // Persiste cache na sessão
            searchCache[query] = { timestamp: Date.now(), results };
            try {
                sessionStorage.setItem('price_search_cache', JSON.stringify(searchCache));
            } catch (e) {
                console.warn('Cache da sessão cheio, ignorando:', e);
            }

            currentResults = results;
            renderResults(results, query);
            if (data.warning) renderProviderWarning(data);

        } catch (error) {
            clearTimeout(timeoutId);
            console.error('Erro na pesquisa de preços:', error);

            const isTimeout = error.name === 'AbortError';
            const msg = isTimeout
                ? 'Tempo limite excedido. Verifique sua conexão e tente novamente.'
                : `Falha ao pesquisar: ${error.message || 'erro desconhecido'}`;

            window.utils.showToast(msg, 'danger');
            hideAnalysis();

            if (resultsBody) {
                resultsBody.innerHTML = `
                    <tr><td colspan="4" class="text-center text-danger py-4">
                        <i class="bi bi-wifi-off"></i> ${escapeHtml(msg)}
                    </td></tr>
                `;
            }
        }
    }

    // Exibe bloqueios/indisponibilidade do provedor sem tratar HTTP 200 como sucesso.
    function renderProviderWarning(data) {
        const resultsBody = document.getElementById('results-body');
        if (!resultsBody) return;
        const links = data.manual_links && typeof data.manual_links === 'object'
            ? Object.entries(data.manual_links)
            : [];
        const safeLinks = links.map(([key, value]) => {
            const url = String(value || '');
            if (!/^https:\/\//i.test(url)) return '';
            const label = key === 'google_shopping' ? 'Google Shopping' : 'Mercado Livre';
            return `<a class="btn btn-sm btn-outline-primary me-2 mt-2" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
        }).filter(Boolean).join('');
        const details = [
            data.code ? `Código: ${escapeHtml(data.code)}` : '',
            data.provider_status ? `HTTP do provedor: ${Number(data.provider_status)}` : '',
            data.blocked_by ? `Bloqueio: ${escapeHtml(data.blocked_by)}` : ''
        ].filter(Boolean).join(' · ');
        resultsBody.insertAdjacentHTML('afterbegin', `
            <tr class="table-warning">
                <td colspan="4">
                    <div class="fw-semibold"><i class="bi bi-exclamation-triangle me-1"></i>${escapeHtml(data.warning)}</div>
                    ${details ? `<small class="text-muted">${details}</small>` : ''}
                    <div>${safeLinks}</div>
                </td>
            </tr>
        `);
        window.utils?.showToast?.(data.warning, 'warning');
    }

    /**
     * Esconde a análise de uma comparação anterior. Sem isso, uma busca
     * nova sem resultados (ou com erro) mantinha números antigos na tela
     * como se fossem da busca atual.
     */
    function hideAnalysis() {
        const analysisCard = document.getElementById('analysis-card');
        if (analysisCard) analysisCard.style.display = 'none';
        ['comparison', 'trend'].forEach(key => {
            try { charts[key]?.destroy(); } catch (e) {}
            delete charts[key];
        });
    }

    // ========================================
    // RENDERIZAÇÃO DOS RESULTADOS
    // ========================================
    function renderResults(results, query) {
        const resultsBody  = document.getElementById('results-body');
        const resultsCount = document.getElementById('results-count');
        if (!resultsBody) return;

        if (results.length === 0) {
            resultsBody.innerHTML = `
                <tr><td colspan="4" class="text-center text-muted py-4">
                    Nenhum resultado encontrado para "${escapeHtml(query)}"
                </td></tr>
            `;
            if (resultsCount) resultsCount.textContent = '0';
            hideAnalysis();
            return;
        }

        if (resultsCount) resultsCount.textContent = results.length;

        // [FIX XSS] onclick usa índice numérico — objeto recuperado de currentResults[index]
        resultsBody.innerHTML = results.map((item, index) => {
            const price  = item.price || 0;
            const title  = escapeHtml(item.title);
            const store  = escapeHtml(item.seller?.nickname || 'Mercado Livre');
            const exists = checkIfExistsInHistory(item.title, price);

            return `
                <tr>
                    <td>${title}</td>
                    <td class="text-primary fw-bold">R$ ${window.utils.formatCurrency(price)}</td>
                    <td>${store}</td>
                    <td>
                        <div class="btn-group btn-group-sm">
                            ${exists
                                ? '<span class="badge bg-secondary">Já salvo</span>'
                                : `<button class="btn btn-outline-success"
                                           onclick="window.priceIntelligence.saveResult(${index})">
                                       <i class="bi bi-save"></i> Salvar
                                   </button>`
                            }
                            <button class="btn btn-outline-primary"
                                    onclick="window.priceIntelligence.linkToProduct(${index})">
                                <i class="bi bi-link"></i>
                            </button>
                            <button class="btn btn-outline-info"
                                    onclick="window.priceIntelligence.compareWithProduct(${index})">
                                <i class="bi bi-graph-up"></i> Comparar
                            </button>
                        </div>
                    </td>
                </tr>
            `;
        }).join('');
    }

    // ========================================
    // COMPARAÇÃO E GRÁFICOS
    // ========================================

    /**
     * Abre modal para comparar item dos resultados com produto do sistema.
     * @param {number} index - índice em currentResults
     */
    function compareWithProduct(index) {
        const item = currentResults[index];
        if (!item) return;

        const products = window.state.getProducts();
        if (products.length === 0) {
            window.utils.showToast('Nenhum produto cadastrado para comparar', 'warning');
            return;
        }

        let options = '<option value="">Selecione um produto...</option>';
        products.forEach(p => {
            options += `<option value="${escapeHtml(p.id)}">${escapeHtml(p.nome)} (R$ ${window.utils.formatCurrency(p.preco)})</option>`;
        });

        Swal.fire({
            title: 'Comparar Preços',
            html: `
                <div class="text-start">
                    <p><strong>Produto pesquisado:</strong> ${escapeHtml(item.title)}</p>
                    <p><strong>Preço:</strong> R$ ${window.utils.formatCurrency(item.price)}</p>
                    <hr>
                    <label class="form-label">Selecione o produto do sistema</label>
                    <select id="compare-product-select" class="form-select">${options}</select>
                </div>
            `,
            showCancelButton:  true,
            confirmButtonText: 'Comparar',
            cancelButtonText:  'Cancelar',
            preConfirm: () => {
                const productId = document.getElementById('compare-product-select').value;
                if (!productId) {
                    Swal.showValidationMessage('Selecione um produto');
                    return false;
                }
                return productId;
            }
        }).then((result) => {
            if (result.isConfirmed) {
                const product = products.find(p => p.id === result.value);
                if (product) showComparisonGraph(product, item);
            }
        });
    }

    async function showComparisonGraph(product, marketItem) {
        const analysisCard = document.getElementById('analysis-card');
        if (!analysisCard) return;
        analysisCard.style.display = 'block';
        const contextEl = document.getElementById('analysis-context');
        if (contextEl) {
            const quoteName = marketItem?.title || marketItem?.productName || '';
            contextEl.textContent = quoteName
                ? `Produto: ${product.nome || ''} · cotação comparada: ${quoteName}`
                : `Produto: ${product.nome || ''}`;
        }
        const ourPrice = Number(product.preco) || 0;
        document.getElementById('analysis-our-price').textContent =
            `R$ ${window.utils.formatCurrency(ourPrice)}`;

        const marketPrices = getComparablePrices(product, marketItem);
        const marketAvg = marketPrices.length
            ? marketPrices.reduce((sum, value) => sum + value, 0) / marketPrices.length
            : 0;
        const lowestMarketPrice = marketPrices.length ? Math.min(...marketPrices) : 0;
        const cost = Number(product.cost) || 0;
        let marginFloor = cost > 0 ? cost / (1 - DEFAULT_MIN_MARGIN) : 0;
        let suggested = Math.max(marginFloor, lowestMarketPrice > 0
            ? Math.max(0, lowestMarketPrice - COMPETITIVE_UNDERCUT)
            : 0);
        if (!suggested) suggested = ourPrice;
        if (window.gstApi?.isConfigured()) {
            try {
                const pricing = await window.gstApi.request('/prices/suggestion', {
                    method: 'POST',
                    body: JSON.stringify({
                        cost,
                        current_price: ourPrice,
                        target_margin: DEFAULT_MIN_MARGIN,
                        competitor_prices: marketPrices
                    })
                });
                suggested = Number(pricing.suggested_price) || suggested;
                marginFloor = Number(pricing.minimum_price) || marginFloor;
            } catch (error) {
                console.warn('[priceIntelligence] Pricing Engine indisponível; usando cálculo local:', error);
            }
        }
        const noHistoryWarning = marketPrices.length < 2;

        const warningEl = document.getElementById('analysis-no-history');
        if (warningEl) warningEl.classList.toggle('d-none', !noHistoryWarning);

        document.getElementById('analysis-market-avg').textContent =
            marketAvg > 0 ? `R$ ${window.utils.formatCurrency(marketAvg)}` : 'Sem cotação';
        document.getElementById('analysis-suggested').textContent =
            `R$ ${window.utils.formatCurrency(suggested)}`;

        // Gráfico de barras comparativo
        const ctxBar = document.getElementById('comparisonChart').getContext('2d');
        if (charts.comparison) charts.comparison.destroy();

        charts.comparison = new Chart(ctxBar, {
            type: 'bar',
            data: {
                labels: ['Nosso Preço', 'Média do Mercado', 'Preço Sugerido'],
                datasets: [{
                    label: 'Preço (R$)',
                    data: [product.preco, marketAvg, suggested],
                    backgroundColor: ['#10b981', '#3b82f6', '#f59e0b'],
                    borderWidth: 0
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: { display: false },
                    tooltip: {
                        callbacks: {
                            label: ctx => `R$ ${window.utils.formatCurrency(ctx.raw)}`
                        }
                    }
                },
                scales: {
                    y: {
                        beginAtZero: true,
                        ticks: { callback: val => 'R$ ' + val.toFixed(2) }
                    }
                }
            }
        });

        // Gráfico de linha — tendência dos últimos 90 dias
        const trendData = getPriceTrend(product, marketItem);
        const ctxLine   = document.getElementById('trendChart').getContext('2d');
        if (charts.trend) charts.trend.destroy();

        charts.trend = new Chart(ctxLine, {
            type: 'line',
            data: {
                labels: trendData.dates,
                datasets: [{
                    label: 'Preço de Mercado (R$)',
                    data: trendData.prices,
                    borderColor: '#ef4444',
                    backgroundColor: 'rgba(239, 68, 68, 0.1)',
                    borderWidth: 2,
                    pointRadius: 3,
                    tension: 0.3,
                    fill: true
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    tooltip: {
                        callbacks: {
                            label: ctx => `R$ ${window.utils.formatCurrency(ctx.raw)}`
                        }
                    }
                },
                scales: {
                    y: {
                        beginAtZero: true,
                        ticks: { callback: val => 'R$ ' + val.toFixed(2) }
                    }
                }
            }
        });
    }

    /**
     * Média dos preços de um produto nos últimos 30 dias.
     * Retorna 0 quando não há histórico suficiente.
     * @param {string} productName
     * @returns {number}
     */
    function getComparablePrices(product, marketItem) {
        const cutoff = Date.now() - 30 * 24 * 60 * 60 * 1000;
        const productName = String(product?.nome || '').trim().toLocaleLowerCase();
        const historyPrices = getHistory()
            .filter(item => {
                const observedAt = Date.parse(item.date);
                if (!Number.isFinite(observedAt) || observedAt < cutoff || !(Number(item.price) > 0)) return false;
                if (item.productId && item.productId === product.id) return true;
                return !item.productId &&
                    String(item.productName || '').trim().toLocaleLowerCase() === productName;
            })
            .map(item => Number(item.price))
            .filter(Number.isFinite);

        const selectedPrice = Number(marketItem?.price) || 0;
        if (selectedPrice > 0) historyPrices.push(selectedPrice);
        return historyPrices;
    }

    /**
     * Dados para gráfico de tendência (datas + preços, últimos 90 dias).
     * @param {string} productName
     * @returns {{ dates: string[], prices: number[] }}
     */
    function getPriceTrend(product, marketItem) {
        const cutoff = Date.now() - 90 * 24 * 60 * 60 * 1000;
        const productName = String(product?.nome || '').trim().toLocaleLowerCase();
        const filtered = getHistory()
            .filter(item => {
                const observedAt = Date.parse(item.date);
                if (!Number.isFinite(observedAt) || observedAt < cutoff || !(Number(item.price) > 0)) return false;
                if (item.productId && item.productId === product.id) return true;
                return !item.productId &&
                    String(item.productName || '').trim().toLocaleLowerCase() === productName;
            })
            .sort((a, b) => new Date(a.date) - new Date(b.date));

        const points = filtered.map(item => ({ date: item.date, price: Number(item.price) }));
        if (Number(marketItem?.price) > 0) {
            points.push({ date: new Date().toISOString(), price: Number(marketItem.price) });
        }
        return {
            dates: points.map(item => window.utils.formatDate(item.date)),
            prices: points.map(item => item.price)
        };
    }

    // ========================================
    // HISTÓRICO E VÍNCULO
    // ========================================

    /**
     * Verifica se produto com mesmo preço foi salvo nas últimas 24h.
     */
    function checkIfExistsInHistory(productName, price) {
        const history   = getHistory();
        const oneDayAgo = new Date();
        oneDayAgo.setDate(oneDayAgo.getDate() - 1);
        return history.some(item =>
            item.productName === productName &&
            Math.abs(item.price - price) < 0.01 &&
            new Date(item.date) > oneDayAgo
        );
    }

    /**
     * Salva resultado no histórico pelo índice de currentResults.
     * @param {number} index
     */
    async function saveResult(index) {
        const item = currentResults[index];
        if (!item) return;

        const history = getHistory();
        history.push({
            id:          window.utils.generateId(),
            productName: item.title,
            price:       item.price,
            store:       item.seller?.nickname || 'Mercado Livre',
            date:        new Date().toISOString(),
            productId:   null
        });

        const synced = await saveToHistory(history);
        window.utils.showToast(synced ? 'Preço salvo e sincronizado no banco' : 'Preço salvo localmente; sincronização pendente', synced ? 'success' : 'warning');
        loadHistory();

        // [FIX] Re-renderiza sem chamar search() — evita nova requisição à API
        const query = document.getElementById('price-search-input')?.value.trim() || '';
        renderResults(currentResults, query);
    }

    /**
     * Vincula item dos resultados a um produto do sistema.
     * @param {number} index
     */
    function linkToProduct(index) {
        const item     = currentResults[index];
        if (!item) return;

        const products = window.state.getProducts();
        if (products.length === 0) {
            window.utils.showToast('Nenhum produto cadastrado para vincular', 'warning');
            return;
        }

        let options = '<option value="">Selecione um produto...</option>';
        products.forEach(p => {
            options += `<option value="${escapeHtml(p.id)}">${escapeHtml(p.nome)} (R$ ${window.utils.formatCurrency(p.preco)})</option>`;
        });

        Swal.fire({
            title: 'Vincular a Produto',
            html: `
                <div class="text-start">
                    <p><strong>Produto pesquisado:</strong> ${escapeHtml(item.title)}</p>
                    <p><strong>Preço:</strong> R$ ${window.utils.formatCurrency(item.price)}</p>
                    <hr>
                    <label class="form-label">Selecione o produto do sistema</label>
                    <select id="link-product-select" class="form-select">${options}</select>
                </div>
            `,
            showCancelButton:  true,
            confirmButtonText: 'Vincular',
            cancelButtonText:  'Cancelar',
            preConfirm: () => {
                const productId = document.getElementById('link-product-select').value;
                if (!productId) {
                    Swal.showValidationMessage('Selecione um produto');
                    return false;
                }
                return productId;
            }
        }).then(async (result) => {
            if (!result.isConfirmed) return;

            const productId = result.value;
            const history   = getHistory();
            history.push({
                id:          window.utils.generateId(),
                productName: item.title,
                price:       item.price,
                store:       item.seller?.nickname || 'Mercado Livre',
                date:        new Date().toISOString(),
                productId:   productId
            });

            const synced = await saveToHistory(history);
            window.utils.showToast(synced ? 'Preço vinculado e sincronizado!' : 'Preço vinculado localmente; sincronização pendente', synced ? 'success' : 'warning');
            loadHistory();

            const product = products.find(p => p.id === productId);
            if (product) {
                Swal.fire({
                    title: 'Atualizar preço do produto?',
                    text:  `O preço atual é R$ ${window.utils.formatCurrency(product.preco)}. Deseja alterar para R$ ${window.utils.formatCurrency(item.price)}?`,
                    icon:  'question',
                    showCancelButton:  true,
                    confirmButtonText: 'Sim, atualizar',
                    cancelButtonText:  'Não'
                }).then((updateResult) => {
                    if (updateResult.isConfirmed) {
                        window.state.updateProduct(productId, { preco: item.price });
                        window.utils.showToast('Preço do produto atualizado!', 'success');
                    }
                });
            }
        });
    }

    async function loadHistory() {
        const historyBody = document.getElementById('history-body');
        if (!historyBody) return;
        try {
            if (window.gstApi?.isConfigured()) {
                let response = await window.gstApi.request('/prices/history?limit=' + MAX_HISTORY);
                let remote = Array.isArray(response.items) ? response.items : [];
                let local = [];
                try { local = JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]'); } catch (_) {}
                if (!Array.isArray(local) || !local.length) {
                    local = window.state?.getPriceHistory?.() || [];
                }
                const remoteIds = new Set(remote.map(item => String(item.id)));
                const pending = local.filter(item => item?.id && !remoteIds.has(String(item.id)));
                if (pending.length) {
                    await window.gstApi.request('/prices/history', {
                        method: 'POST',
                        body: JSON.stringify({ items: pending.slice(-MAX_HISTORY) })
                    });
                    response = await window.gstApi.request('/prices/history?limit=' + MAX_HISTORY);
                    remote = Array.isArray(response.items) ? response.items : [];
                }
                localStorage.setItem(STORAGE_KEY, JSON.stringify(remote));
                window.state?.setPriceHistory?.(remote);
            }
        } catch (error) {
            console.warn('[priceIntelligence] Histórico remoto indisponível; mantendo cache local:', error);
        }
        historyBody._delegationAttached = false;
        historyBody.innerHTML = renderHistoryRows();
        initHistoryEvents();
    }

    /**
     * Lê o histórico do localStorage com tratamento de erro.
     * @returns {Array}
     */
    function getHistory() {
        try {
            const synced = window.state?.getPriceHistory?.();
            if (Array.isArray(synced) && synced.length) return synced;
            const local = JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]');
            return Array.isArray(local) ? local : [];
        } catch (e) {
            console.error('Erro ao ler histórico:', e);
            return [];
        }
    }

    /**
     * Centraliza gravação no localStorage com limite MAX_HISTORY.
     * Mantém sempre as entradas mais recentes.
     * @param {Array} history
     */
    async function saveToHistory(history) {
        const trimmed = history.length > MAX_HISTORY
            ? history.slice(-MAX_HISTORY)
            : history;
        localStorage.setItem(STORAGE_KEY, JSON.stringify(trimmed));
        window.state?.setPriceHistory?.(trimmed);
        if (!window.gstApi?.isConfigured()) return false;
        try {
            await window.gstApi.request('/prices/history', {
                method: 'POST',
                body: JSON.stringify({ items: trimmed.slice(-MAX_HISTORY) })
            });
            return true;
        } catch (error) {
            console.warn('[priceIntelligence] Cotação mantida localmente; sincronização pendente:', error);
            return false;
        }
    }

    function exportHistory() {
        const history = getHistory();
        if (history.length === 0) {
            window.utils.showToast('Nenhum histórico para exportar', 'warning');
            return;
        }

        const data = history.map(item => ({
            'Produto':     item.productName,
            'Preço':       window.utils.formatCurrency(item.price),
            'Loja':        item.store,
            'Data':        window.utils.formatDate(item.date),
            'Vinculado a': item.productId
                ? window.state.getProducts().find(p => p.id === item.productId)?.nome || 'Sim'
                : 'Não'
        }));

        window.utils.exportToCSV(data, `historico-precos-${new Date().toISOString().split('T')[0]}.csv`);
        window.utils.showToast('Histórico exportado!', 'success');
    }

    function clearHistory() {
        window.utils.showConfirm('Limpar histórico?', 'Todos os preços salvos serão apagados permanentemente.')
            .then(async (result) => {
                if (!result.isConfirmed) return;
                if (window.gstApi?.isConfigured()) {
                    try {
                        await window.gstApi.request('/prices/history', { method: 'DELETE' });
                    } catch (error) {
                        window.utils.showToast('Não foi possível limpar o histórico no servidor. Nenhum dado local foi removido.', 'danger');
                        return;
                    }
                }
                localStorage.setItem(STORAGE_KEY, JSON.stringify([]));
                window.state?.setPriceHistory?.([]);
                searchCache = {};
                try { sessionStorage.removeItem('price_search_cache'); } catch (e) {}
                loadHistory();
                window.utils.showToast('Histórico sincronizado e limpo', 'info');
            });
    }

    function normalizeProductName(value) {
        return String(value || '')
            .normalize('NFD').replace(/[\\u0300-\\u036f]/g, '')
            .toLocaleLowerCase()
            .replace(/\\b(kg|g|ml|l|un|und|unidade|pct|pack)\\b/gi, ' ')
            .replace(/[^a-z0-9]+/g, ' ')
            .trim()
            .replace(/\\s+/g, ' ');
    }

    function rankProductsForHistory(item, products) {
        const target = normalizeProductName(item.productName);
        const targetTokens = new Set(target.split(' ').filter(token => token.length > 1));
        return products.map(product => {
            const candidate = normalizeProductName(product.nome);
            const candidateTokens = new Set(candidate.split(' ').filter(token => token.length > 1));
            const intersection = [...targetTokens].filter(token => candidateTokens.has(token)).length;
            const union = new Set([...targetTokens, ...candidateTokens]).size || 1;
            const similarity = intersection / union;
            const exact = target && candidate === target;
            const contains = target && (target.includes(candidate) || candidate.includes(target));
            return { product, score: exact ? 1 : contains ? Math.max(similarity, 0.9) : similarity };
        }).sort((a, b) => b.score - a.score || Number(a.product.preco || 0) - Number(b.product.preco || 0));
    }

    async function analyzeProduct(historyId) {
        const history = getHistory();
        const item = history.find(h => String(h.id) === String(historyId));
        if (!item) {
            window.utils.showToast('Cotação não encontrada no histórico.', 'warning');
            return;
        }
        let product = (window.state?.getProducts?.() || []).find(p => p.id === item.productId);
        if (!product) {
            const linked = await linkHistoryRecord(historyId, { analyzeAfterLink: true });
            if (!linked) return;
            const refreshed = getHistory().find(h => String(h.id) === String(historyId));
            product = (window.state?.getProducts?.() || []).find(p => p.id === refreshed?.productId);
            if (!product) return;
            showComparisonGraph(product, { ...item, ...refreshed });
            return;
        }
        showComparisonGraph(product, item);
    }

    async function linkHistoryRecord(historyId, options = {}) {
        const history = getHistory();
        const item = history.find(entry => String(entry.id) === String(historyId));
        if (!item) {
            window.utils.showToast('Cotação não encontrada no histórico.', 'warning');
            return;
        }
        const products = window.state?.getProducts?.() || [];
        if (!products.length) {
            window.utils.showToast('Cadastre ou sincronize os produtos antes de vincular.', 'warning');
            return;
        }
        if (!window.gstApi?.isConfigured()) {
            window.utils.showToast('Conecte ao servidor para salvar o vínculo com segurança.', 'warning');
            return;
        }

        const ranked = rankProductsForHistory(item, products);
        const best = ranked[0];
        const optionsHtml = ranked.map(({ product, score }) =>
            `<option value="${escapeHtml(product.id)}" ${score >= 0.99 ? 'selected' : ''}>${score >= 0.99 ? '✓ Correspondência exata' : score >= 0.65 ? 'Possível correspondência' : 'Revisar'} — ${escapeHtml(product.nome)} · Cadastro R$ ${window.utils.formatCurrency(product.preco)}</option>`
        ).join('');
        const bestPrice = best ? Number(best.product.preco) || 0 : 0;
        const observedPrice = Number(item.price) || 0;
        const saving = bestPrice > 0 ? bestPrice - observedPrice : 0;
        const result = await Swal.fire({
            title: 'Associar cotação ao produto',
            width: 650,
            html: `<div class="text-start">
                <p><strong>Produto pesquisado:</strong> ${escapeHtml(item.productName)}</p>
                <p><strong>Preço encontrado:</strong> <span class="text-success fw-bold">R$ ${window.utils.formatCurrency(observedPrice)}</span></p>
                ${best ? `<div class="alert alert-info py-2">
                    <strong>Melhor correspondência sugerida:</strong> ${escapeHtml(best.product.nome)}
                    <div class="small">Preço atual no seu cadastro: R$ ${window.utils.formatCurrency(bestPrice)}</div>
                    ${saving > 0 ? `<div class="text-success small fw-semibold">Diferença: R$ ${window.utils.formatCurrency(saving)} abaixo do seu preço cadastrado.</div>` : ''}
                    <div class="small text-muted">Sugestão automática; confirme se marca, tamanho e unidade são equivalentes.</div>
                </div>` : ''}
                <label class="form-label" for="history-link-product-select">Confirme o produto correspondente</label>
                <select id="history-link-product-select" class="form-select">
                    <option value="">Selecione um produto...</option>${optionsHtml}
                </select>
            </div>`,
            showCancelButton: true,
            confirmButtonText: 'Salvar vínculo',
            cancelButtonText: 'Cancelar',
            preConfirm: () => {
                const selected = document.getElementById('history-link-product-select')?.value;
                if (!selected) {
                    Swal.showValidationMessage('Selecione um produto.');
                    return false;
                }
                return selected;
            }
        });
        if (!result.isConfirmed) return false;

        try {
            const response = await window.gstApi.request(
                '/prices/history/' + encodeURIComponent(historyId),
                { method: 'PUT', body: JSON.stringify({ productId: result.value }) }
            );
            const updated = response.item;
            const nextHistory = history.map(entry =>
                String(entry.id) === String(historyId) ? { ...entry, ...updated } : entry
            );
            localStorage.setItem(STORAGE_KEY, JSON.stringify(nextHistory));
            window.state?.setPriceHistory?.(nextHistory);
            await loadHistory();
            window.utils.showToast('Cotação vinculada ao produto com sucesso!', 'success');
            return true;
        } catch (error) {
            console.error('[priceIntelligence] Falha ao vincular cotação:', error);
            window.utils.showToast(error.message || 'Não foi possível vincular a cotação.', 'danger');
            return false;
        }
    }

    // Inicialização do módulo
    init();

    // ========================================
    // API PÚBLICA
    // ========================================
    return {
        render,
        search,
        saveResult,
        linkToProduct,
        compareWithProduct,
        analyzeProduct,
        exportHistory,
        clearHistory,
        getHistory,
        loadHistory
    };

})();
