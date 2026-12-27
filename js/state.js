/**
 * ============================================================================
 * ESTADO CENTRALIZADO — VERSÃO 2.3.0 (2026-12-12)
 * ============================================================================
 *
 * Novidades 2.2.0:
 * - Persistência local em IndexedDB (window.gstIDB, js/idb-store.js — carregar ANTES deste arquivo).
 * - state.ready: Promise resolvida quando o estado foi lido do IndexedDB.
 *   Nada é gravado antes disso (evita sobrescrever o banco com estado vazio).
 * - Migração automática do localStorage ('supermarket-state') na 1ª execução,
 *   com conferência da gravação antes de apagar a cópia antiga.
 * - Fallback para localStorage (com LZString) se o IndexedDB não estiver disponível.
 * - O envio ao servidor só é enfileirado depois que o backup local foi gravado.
 *
 * Novidades 2.1.0:
 * - Métodos setPdvSession, setSuspendedSales, setFavorites para o módulo PDV.
 * - Migração automática de dados legados (pdv-cashier-session, pdv-suspended-sales,
 *   pdv-favorite-products) para dentro do estado central.
 *
 * @author Dione Castro Alves - InNovaIdeia
 * @version 2.3.0
 */

window.state = (function() {
    'use strict';

    // =========================================================================
    // ESTADO INICIAL
    // =========================================================================
    var initialState = {
        products: [],
        clients: [],
        suppliers: [],
        sales: [],
        saldo: 0,
        fidelity: {
            rate: 1,
            bonus: 0,
            discountPoints: 100,
            discountValue: 5,
            enabled: true,
            expiryDays: 365,
            birthdayBonus: false,
            firstPurchaseBonus: false
        },
        config: {
            companyName: 'Supermercado Pro',
            currency: 'BRL',
            lowStockThreshold: 5
        },
        backup: {
            lastBackup: null,
            autoBackup: true
        },
        // Dados do PDV que antes ficavam em localStorage separado
        pdvSession: null,          // sessão do caixa aberto
        suspendedSales: [],         // vendas suspensas
        favorites: {},              // produtos favoritos (F1-F12)
        priceHistory: []             // histórico de preços (price-intelligence)
    };

    // =========================================================================
    // CARREGAR ESTADO LEGADO (localStorage) — usado na migração e como fallback
    // O estado "oficial" é lido do IndexedDB em hydrate(), mais abaixo.
    // =========================================================================

    var STATE_KEY = 'supermarket-state';

    var savedRaw = localStorage.getItem(STATE_KEY);
    var savedState = null;

    if (savedRaw) {
        try {
            if (typeof LZString !== 'undefined' && !savedRaw.startsWith('{')) {
                savedState = JSON.parse(LZString.decompress(savedRaw));
            } else {
                savedState = JSON.parse(savedRaw);
            }
        } catch (e) {
            console.warn('[State] Falha ao carregar estado salvo — iniciando com estado inicial.', e);
            savedState = null;
        }
    }

    // Mescla com initialState para garantir todas as propriedades
    var state = {
        ...JSON.parse(JSON.stringify(initialState)),
        ...(savedState || {}),
        suppliers: (savedState && savedState.suppliers) ? savedState.suppliers : []
    };

    // Migração: campos inteligentes de produto
    var defaultProductFields = {
        leadTime: 3,
        safetyStock: 5,
        maxStock: 100,
        supplierId: null,
        holdingCost: 0.1,
        orderCost: 10.0
    };
    state.products = (state.products || []).map(function(p) {
        return { ...defaultProductFields, ...p };
    });

    // =========================================================================
    // CONTROLE DE PERSISTÊNCIA (IndexedDB)
    // =========================================================================
    var hydrated = false;          // true depois de ler o IndexedDB
    var idbOk = false;             // false => fallback em localStorage
    var persistRequested = false;  // persist() pedido antes do hydrate

    // =========================================================================
    // MIGRAÇÃO DE DADOS LEGADOS DO PDV (LOCALSTORAGE PARA O STATE)
    // =========================================================================
    function migrateLegacyPDV() {
        // Sessão do caixa
        var oldSession = localStorage.getItem('pdv-cashier-session');
        if (oldSession && !state.pdvSession) {
            try {
                state.pdvSession = JSON.parse(oldSession);
                localStorage.removeItem('pdv-cashier-session');
                console.log('[State] Sessão de caixa migrada.');
            } catch (e) {
                console.warn('[State] Falha ao migrar sessão de caixa:', e);
            }
        }

        // Vendas suspensas
        var oldSuspended = localStorage.getItem('pdv-suspended-sales');
        if (oldSuspended && state.suspendedSales.length === 0) {
            try {
                state.suspendedSales = JSON.parse(oldSuspended);
                localStorage.removeItem('pdv-suspended-sales');
                console.log('[State] Vendas suspensas migradas.');
            } catch (e) {
                console.warn('[State] Falha ao migrar vendas suspensas:', e);
            }
        }

        // Produtos favoritos
        var oldFavs = localStorage.getItem('pdv-favorite-products');
        if (oldFavs && Object.keys(state.favorites).length === 0) {
            try {
                state.favorites = JSON.parse(oldFavs);
                localStorage.removeItem('pdv-favorite-products');
                console.log('[State] Favoritos migrados.');
            } catch (e) {
                console.warn('[State] Falha ao migrar favoritos:', e);
            }
        }

        // Se qualquer migração ocorreu, força persistência
        // (antes do hydrate, o pedido fica na fila e é atendido logo depois dele)
        if (oldSession || oldSuspended || oldFavs) {
            persist();
        }
    }

    // =========================================================================
    // PERSISTÊNCIA, CACHE E LISTENERS
    // =========================================================================

    var listeners = [];
    var cachedReadOnlyState = null;

    function invalidateCache() {
        cachedReadOnlyState = null;
    }

    function getReadOnlyState() {
        if (cachedReadOnlyState) return cachedReadOnlyState;
        var copy = JSON.parse(JSON.stringify(state));
        cachedReadOnlyState = Object.freeze(copy);
        return cachedReadOnlyState;
    }

    var saveTimeout = null;
    var PERSIST_DELAY = 200;

    /** Fallback: grava no localStorage com compressão LZString. */
    function writeLS() {
        var toStore = JSON.stringify(state);
        if (typeof LZString !== 'undefined') {
            toStore = LZString.compress(toStore);
        }
        localStorage.setItem(STATE_KEY, toStore);
    }

    /**
     * Grava o estado no armazenamento local.
     * Retorna uma Promise que só resolve depois de gravar de verdade.
     */
    function writeLocal() {
        if (!idbOk) {
            try {
                writeLS();
                return Promise.resolve();
            } catch (e) {
                return Promise.reject(e);
            }
        }
        // put() clona o objeto no momento da chamada: edições posteriores não interferem.
        return window.gstIDB.set(STATE_KEY, state);
    }

    function persist() {
        // Antes do hydrate, gravar sobrescreveria o IndexedDB com estado vazio.
        if (!hydrated) {
            persistRequested = true;
            return;
        }
        if (saveTimeout) clearTimeout(saveTimeout);
        saveTimeout = setTimeout(function() {
            saveTimeout = null;
            writeLocal().then(function() {
                invalidateCache();
                notifyListeners();
                autoBackup();
                // Só enfileira o envio depois que o backup local está no disco.
                if (window.gstApi?.isConfigured() && window.auth?.isAuthenticated()) {
                    window.gstApi.queueStateSave(state);
                }
            }).catch(function(e) {
                console.error('[State] Erro ao persistir estado:', e);
                window.utils?.showToast?.('Não foi possível salvar localmente (armazenamento cheio?).', 'danger');
            });
        }, PERSIST_DELAY);
    }

    function notifyListeners() {
        var readOnly = getReadOnlyState();
        for (var i = 0; i < listeners.length; i++) {
            try {
                listeners[i](readOnly);
            } catch (e) {
                console.error('[State] Erro em listener:', e);
            }
        }
    }

    // =========================================================================
    // HYDRATE — lê o estado do IndexedDB (ou migra do localStorage)
    // =========================================================================

    async function hydrate() {
        try {
            var stored = await window.gstIDB.get(STATE_KEY);
            idbOk = true;

            if (stored && typeof stored === 'object') {
                // Caso normal: o IndexedDB é a fonte do estado local.
                state = Object.assign(JSON.parse(JSON.stringify(initialState)), stored);
                state.products = (state.products || []).map(function(p) {
                    return { ...defaultProductFields, ...p };
                });
                invalidateCache();
            } else {
                // 1ª execução: migra o que foi lido do localStorage no início deste arquivo.
                await window.gstIDB.set(STATE_KEY, state);
                var back = await window.gstIDB.get(STATE_KEY);
                if (back && (back.sales || []).length === (state.sales || []).length) {
                    // Só apaga as cópias antigas depois de conferir a gravação.
                    localStorage.removeItem(STATE_KEY);
                    localStorage.removeItem('gst::' + STATE_KEY); // cópia criada pelo StorageService
                    console.log('[State] Estado migrado para o IndexedDB.');
                }
            }
            window.gstIDB.persist();
        } catch (e) {
            console.warn('[State] IndexedDB indisponível, usando localStorage:', e);
            idbOk = false;
        }

        hydrated = true;
        if (persistRequested) {
            persistRequested = false;
            persist();
        }
        notifyListeners();
    }

    // =========================================================================
    // BACKUP AUTOMÁTICO
    // =========================================================================

    var MAX_BACKUPS = 7;

    function performBackup() {
        // (implementação futura)
    }

    function autoBackup() {
        // (implementação futura)
    }

    // =========================================================================
    // GERADORES DE ID
    // =========================================================================

    function generateId(prefix) {
        if (window.utils?.generateId) {
            return window.utils.generateId(prefix);
        }
        // Fallback sem utils.js: mesmo formato do generateId principal
        // (UUID, máx. 36 chars — PKs do backend são String(36);
        // com prefixo, prefixo truncado a 3 chars + '-' + 32 hex).
        var hex = '';
        try {
            if (typeof crypto !== 'undefined' && crypto.randomUUID) {
                hex = crypto.randomUUID().replace(/-/g, '');
            } else if (typeof crypto !== 'undefined' && crypto.getRandomValues) {
                var bytes = new Uint8Array(16);
                crypto.getRandomValues(bytes);
                bytes[6] = (bytes[6] & 0x0f) | 0x40;
                bytes[8] = (bytes[8] & 0x3f) | 0x80;
                for (var i = 0; i < 16; i++) {
                    hex += bytes[i].toString(16).padStart(2, '0');
                }
            }
        } catch (e) {
            hex = '';
        }
        if (!hex) {
            for (var j = 0; j < 32; j++) {
                hex += Math.floor(Math.random() * 16).toString(16);
            }
            hex = hex.substring(0, 12) + '4' + hex.substring(13, 16) +
                (8 + Math.floor(Math.random() * 4)).toString(16) +
                hex.substring(17);
        }
        var cleanPrefix = prefix
            ? String(prefix).replace(/[^A-Za-z0-9]/g, '').slice(0, 3)
            : '';
        if (cleanPrefix) {
            return cleanPrefix + '-' + hex;
        }
        return hex.slice(0, 8) + '-' + hex.slice(8, 12) + '-' +
            hex.slice(12, 16) + '-' + hex.slice(16, 20) + '-' +
            hex.slice(20);
    }

    function generateFidelityCode() {
        return window.utils?.generateFidelityCode?.() || 'FID-' + Math.random().toString(36).substr(2, 6).toUpperCase();
    }

    // =========================================================================
    // MÉTODOS DE LEITURA
    // =========================================================================

    function get() {
        return getReadOnlyState();
    }

    function getProducts() {
        return getReadOnlyState().products.slice();
    }

    function getClients() {
        return getReadOnlyState().clients.slice();
    }

    function getSuppliers() {
        return getReadOnlyState().suppliers.slice();
    }

    function getSales() {
        return getReadOnlyState().sales.slice();
    }

    function getFidelity() {
        return JSON.parse(JSON.stringify(getReadOnlyState().fidelity || {}));
    }

    function getSaldo() {
        return getReadOnlyState().saldo || 0;
    }

    function getPriceHistory() {
        return getReadOnlyState().priceHistory ? getReadOnlyState().priceHistory.slice() : [];
    }

    // =========================================================================
    // MÉTODOS DE MODIFICAÇÃO — PRODUTOS
    // =========================================================================

    function addProduct(product) {
        var newProduct = {
            ...defaultProductFields,
            ...product,
            id: generateId(),
            sold: product.sold || 0,
            createdAt: new Date().toISOString()
        };
        state.products.push(newProduct);
        invalidateCache();
        persist();
        return newProduct.id;
    }

    function updateProduct(id, updates) {
        var index = state.products.findIndex(function(p) { return p.id === id; });
        if (index !== -1) {
            state.products[index] = { ...state.products[index], ...updates };
            invalidateCache();
            persist();
            return true;
        }
        return false;
    }

    function deleteProduct(id) {
        // Tombstone (Etapa 3): registra a exclusão na fila do
        // api-client antes de remover, para propagar no sync e o
        // registro não ressuscitar de outro dispositivo.
        if (state.products.some(function(p) { return p.id === id; })) {
            window.gstApi?.queueDeletion?.('product', id);
        }
        state.products = state.products.filter(function(p) { return p.id !== id; });
        invalidateCache();
        persist();
    }

    // =========================================================================
    // MÉTODOS DE MODIFICAÇÃO — CLIENTES
    // =========================================================================

    function addClient(client) {
        client.id = generateId();
        client.fid = generateFidelityCode();
        client.points = client.points !== undefined ? client.points : (state.fidelity.bonus || 0);
        client.createdAt = new Date().toISOString();
        client.totalPurchases = 0;
        state.clients.push(client);
        invalidateCache();
        persist();
        return client.id;
    }

    function updateClient(id, updates) {
        var index = state.clients.findIndex(function(c) { return c.id === id; });
        if (index !== -1) {
            state.clients[index] = { ...state.clients[index], ...updates };
            invalidateCache();
            persist();
            return true;
        }
        return false;
    }

    function deleteClient(id) {
        if (state.clients.some(function(c) { return c.id === id; })) {
            window.gstApi?.queueDeletion?.('client', id);
        }
        state.clients = state.clients.filter(function(c) { return c.id !== id; });
        invalidateCache();
        persist();
    }

    // =========================================================================
    // MÉTODOS DE MODIFICAÇÃO — FORNECEDORES
    // =========================================================================

    function addSupplier(supplier) {
        if (!state.suppliers) state.suppliers = [];
        supplier.id = generateId();
        supplier.createdAt = new Date().toISOString();
        state.suppliers.push(supplier);
        invalidateCache();
        persist();
        return supplier.id;
    }

    function updateSupplier(id, updates) {
        var index = state.suppliers.findIndex(function(s) { return s.id === id; });
        if (index !== -1) {
            state.suppliers[index] = { ...state.suppliers[index], ...updates };
            invalidateCache();
            persist();
            return true;
        }
        return false;
    }

    function deleteSupplier(id) {
        if ((state.suppliers || []).some(function(s) { return s.id === id; })) {
            window.gstApi?.queueDeletion?.('supplier', id);
        }
        state.suppliers = state.suppliers.filter(function(s) { return s.id !== id; });
        invalidateCache();
        persist();
    }

    // =========================================================================
    // MÉTODOS DE MODIFICAÇÃO — VENDAS E FIDELIDADE
    // =========================================================================

    function addSale(sale) {
        sale.id = generateId();
        sale.date = sale.date || new Date().toISOString();
        state.sales.push(sale);
        state.saldo += sale.total;
        invalidateCache();
        persist();
        return sale.id;
    }

    function updateFidelity(rules) {
        state.fidelity = { ...state.fidelity, ...rules };
        invalidateCache();
        persist();
    }

    // =========================================================================
    // MÉTODOS DE MODIFICAÇÃO — PDV (NOVOS)
    // =========================================================================

    function setPdvSession(session) {
        state.pdvSession = session ? { ...session } : null;
        invalidateCache();
        persist();
    }

    function setSuspendedSales(list) {
        state.suspendedSales = Array.isArray(list) ? list : [];
        invalidateCache();
        persist();
    }

    function setFavorites(favs) {
        state.favorites = favs ? { ...favs } : {};
        invalidateCache();
        persist();
    }

    // =========================================================================
    // MÉTODOS DE MODIFICAÇÃO — HISTÓRICO DE PREÇOS
    // =========================================================================

    function setPriceHistory(history) {
        state.priceHistory = Array.isArray(history) ? history : [];
        invalidateCache();
        persist();
    }


    // =========================================================================
    // MÉTODOS DE MODIFICAÇÃO — PEDIDOS DE COMPRA
    // =========================================================================

    function getPedidos() {
        return (getReadOnlyState().pedidos || []).slice();
    }

    function savePedido(pedido) {
        if (!Array.isArray(state.pedidos)) state.pedidos = [];
        state.pedidos.push({ ...pedido });
        invalidateCache();
        persist();
        return true;
    }

    function updatePedido(id, changes) {
        if (!Array.isArray(state.pedidos)) return false;
        var index = state.pedidos.findIndex(function(p) { return p.id === id; });
        if (index !== -1) {
            state.pedidos[index] = { ...state.pedidos[index], ...changes };
            invalidateCache();
            persist();
            return true;
        }
        return false;
    }

    function deletePedido(id) {
        if (!Array.isArray(state.pedidos)) return;
        if (state.pedidos.some(function(p) { return p.id === id; })) {
            window.gstApi?.queueDeletion?.('purchase_order', id);
        }
        state.pedidos = state.pedidos.filter(function(p) { return p.id !== id; });
        invalidateCache();
        persist();
    }

    function getNextPedidoNumero() {
        var year = new Date().getFullYear();
        var pedidos = state.pedidos || [];
        var seq = pedidos.filter(function(p) {
            return p.numero && p.numero.startsWith('PC-' + year + '-');
        }).length + 1;
        return 'PC-' + year + '-' + String(seq).padStart(4, '0');
    }

    function receberPedidoItens(pedidoId, itensRecebidos) {
        if (!Array.isArray(state.pedidos)) return false;
        var pedidoIdx = state.pedidos.findIndex(function(p) { return p.id === pedidoId; });
        if (pedidoIdx === -1) return false;
        var pedido = state.pedidos[pedidoIdx];
        var itensAtualizados = (pedido.itens || []).map(function(item) {
            var recv = itensRecebidos.find(function(r) { return r.produtoId === item.produtoId; });
            return recv ? { ...item, qtdRecebida: recv.qtdRecebida, precoUnitario: recv.precoUnitario } : item;
        });
        var parcial = itensAtualizados.some(function(i) {
            return (i.qtdRecebida || 0) < (i.qtdSolicitada || 0);
        });
        itensRecebidos.forEach(function(recv) {
            if (!recv.qtdRecebida) return;
            var prodIdx = state.products.findIndex(function(p) { return p.id === recv.produtoId; });
            if (prodIdx !== -1) {
                state.products[prodIdx] = {
                    ...state.products[prodIdx],
                    qtd:  (state.products[prodIdx].qtd || 0) + recv.qtdRecebida,
                    cost: recv.precoUnitario || state.products[prodIdx].cost
                };
            }
        });
        state.pedidos[pedidoIdx] = {
            ...pedido,
            itens:           itensAtualizados,
            status:          parcial ? 'recebido_parcial' : 'recebido',
            dataRecebimento: new Date().toISOString()
        };
        invalidateCache();
        persist();
        return true;
    }

    // Alias: pedidos.js usa getFornecedores, state tem getSuppliers
    function getFornecedores() { return getSuppliers(); }

    // Substitui o cache local após recuperar o snapshot autenticado do servidor.
    function replaceFromServer(remoteState) {
        if (!remoteState || typeof remoteState !== 'object' || Array.isArray(remoteState)) return false;
        if (saveTimeout) {
            clearTimeout(saveTimeout);
            saveTimeout = null;
        }
        state = {
            ...JSON.parse(JSON.stringify(initialState)),
            ...JSON.parse(JSON.stringify(remoteState))
        };
        state.products = (state.products || []).map(function(p) {
            return { ...defaultProductFields, ...p };
        });
        invalidateCache();
        writeLocal().catch(function(e) {
            console.error('[State] Falha ao salvar snapshot local:', e);
        });
        notifyListeners();
        return true;
    }

    // =========================================================================
    // RESET E SEED
    // =========================================================================

    function resetToInitial() {
        if (confirm('Isso apagará todos os dados. Deseja continuar?')) {
            if (saveTimeout) {
                clearTimeout(saveTimeout);
                saveTimeout = null;
            }
            state = JSON.parse(JSON.stringify(initialState));
            invalidateCache();
            // Recarrega só depois de gravar (o debounce antigo perdia o reset).
            writeLocal().finally(function() {
                window.location.reload();
            });
        }
    }

    function seedInitialData() {
        // Função vazia para evitar erro de chamada. Pode ser implementada futuramente.
    }

    // =========================================================================
    // SUBSCRIÇÃO
    // =========================================================================

    function subscribe(listener) {
        listeners.push(listener);
        return function() {
            var idx = listeners.indexOf(listener);
            if (idx !== -1) listeners.splice(idx, 1);
        };
    }

    // =========================================================================
    // API PÚBLICA
    // =========================================================================
    var api = {
        // Leitura
        get: get,
        replaceFromServer: replaceFromServer,
        getProducts: getProducts,
        getClients: getClients,
        getSuppliers: getSuppliers,
        getSales: getSales,
        getFidelity: getFidelity,
        getSaldo: getSaldo,
        getPriceHistory: getPriceHistory,

        // Produtos
        addProduct: addProduct,
        updateProduct: updateProduct,
        deleteProduct: deleteProduct,

        // Clientes
        addClient: addClient,
        updateClient: updateClient,
        deleteClient: deleteClient,

        // Fornecedores
        addSupplier: addSupplier,
        updateSupplier: updateSupplier,
        deleteSupplier: deleteSupplier,

        // Vendas e fidelidade
        addSale: addSale,
        updateFidelity: updateFidelity,

        // PDV (novos)
        setPdvSession: setPdvSession,
        setSuspendedSales: setSuspendedSales,
        setFavorites: setFavorites,

        // Preços
        setPriceHistory: setPriceHistory,

        // Pedidos de compra
        getPedidos:           getPedidos,
        savePedido:           savePedido,
        updatePedido:         updatePedido,
        deletePedido:         deletePedido,
        getNextPedidoNumero:  getNextPedidoNumero,
        receberPedidoItens:   receberPedidoItens,
        getFornecedores:      getFornecedores,

        // Utilitários
        resetToInitial: resetToInitial,
        subscribe: subscribe,
        seedInitialData: seedInitialData
    };

    // Executa migração de dados legados do PDV antes de qualquer outra coisa
    migrateLegacyPDV();

    // Promise resolvida quando o estado foi lido do IndexedDB.
    // app.js e api-client.js fazem "await window.state.ready" antes de usar o estado.
    api.ready = hydrate();

    return api;
})();

// Seed inicial (executa apenas se não houver dados)
if (window.state && typeof window.state.seedInitialData === 'function') {
    window.state.seedInitialData();
}
