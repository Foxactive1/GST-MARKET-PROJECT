/**
 * product-edit.js — lógica pura de edição de produto (Estoque).
 *
 * Sem DOM e sem estado: validação do formulário, duplicação,
 * cálculo de movimentação de estoque e regras de papel espelhando
 * o enforcement do backend no sync do snapshot
 * (backend/__init__.py, seção products):
 * - operador não cadastra produto nem altera cadastro/preço/
 *   ativação (403 PRODUCT_WRITE_FORBIDDEN);
 * - operador pode alterar quantidade (qtd/sold não são protegidos);
 * - código de barras duplicado na loja é recusado no sync (409
 *   DUPLICATE_PRODUCT_CODE) — aqui a duplicidade é apontada antes,
 *   com o nome do produto conflitante.
 *
 * Testado por tests-js/estoque-edit-harness.js.
 */
window.productEdit = (function () {
    'use strict';

    function escapeHtml(value) {
        return String(value == null ? '' : value)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    // Quantidade aceita vírgula decimal (KG/L) e devolve número com
    // até 3 casas, como o Numeric(14,3) do backend. '' -> null.
    function parseQuantity(value) {
        if (value === null || value === undefined) return null;
        if (typeof value === 'number') {
            return Number.isFinite(value) ? round3(value) : null;
        }
        const text = String(value).trim().replace(/\s+/g, '');
        if (!text) return null;
        const normalized = text.includes(',')
            ? text.replace(/\./g, '').replace(',', '.')
            : text;
        const parsed = Number(normalized);
        return Number.isFinite(parsed) ? round3(parsed) : null;
    }

    function round3(value) {
        return Math.round(value * 1000) / 1000;
    }

    function isValidDateString(value) {
        if (!/^\d{4}-\d{2}-\d{2}$/.test(value || '')) return false;
        const date = new Date(value + 'T00:00:00Z');
        return !Number.isNaN(date.getTime()) &&
            date.toISOString().slice(0, 10) === value;
    }

    /**
     * Valida os dados do formulário de produto.
     * Retorna { errors: [...], warnings: [...] } em pt-BR.
     * Erro bloqueia salvar; aviso (ex.: venda abaixo do custo)
     * não bloqueia — nenhuma regra do backend proíbe margem
     * negativa.
     */
    function validateProductData(data, products, editingId) {
        const errors = [];
        const warnings = [];
        const list = Array.isArray(products) ? products : [];

        const nome = String(data.nome || '').trim();
        if (!nome) errors.push('Informe o nome do produto.');
        if (nome.length > 200) {
            errors.push('O nome do produto deve ter no máximo 200 caracteres.');
        }

        const code = String(data.code || '').trim();
        if (code.length > 80) {
            errors.push('O código/EAN deve ter no máximo 80 caracteres.');
        }
        if (code) {
            const conflict = list.find(function (p) {
                return p.id !== editingId &&
                    String(p.code || '').trim().toLowerCase() ===
                        code.toLowerCase();
            });
            if (conflict) {
                errors.push(
                    'Código/EAN ' + code + ' já está em uso por "' +
                    conflict.nome + '". Corrija a duplicidade antes de salvar.');
            }
        }

        if (String(data.categoria || '').trim().length > 120) {
            errors.push('A categoria deve ter no máximo 120 caracteres.');
        }
        if (String(data.unit || '').trim().length > 20) {
            errors.push('A unidade deve ter no máximo 20 caracteres.');
        }

        if (data.qtd === null || data.qtd === undefined ||
                !Number.isFinite(Number(data.qtd))) {
            errors.push('Informe a quantidade em estoque.');
        } else if (Number(data.qtd) < 0) {
            errors.push('A quantidade em estoque não pode ser negativa.');
        }

        if (!Number.isFinite(Number(data.preco)) || Number(data.preco) <= 0) {
            errors.push('Informe um preço de venda maior que zero.');
        }
        if (data.cost !== null && data.cost !== undefined &&
                (!Number.isFinite(Number(data.cost)) || Number(data.cost) < 0)) {
            errors.push('O preço de custo não pode ser negativo.');
        }
        if (Number.isFinite(Number(data.preco)) &&
                data.cost !== null && data.cost !== undefined &&
                Number(data.cost) > Number(data.preco)) {
            warnings.push(
                'Preço de venda abaixo do custo: a margem fica negativa.');
        }

        if (data.minStock === null || data.minStock === undefined ||
                !Number.isFinite(Number(data.minStock)) ||
                Number(data.minStock) < 0) {
            errors.push('O estoque mínimo deve ser zero ou maior.');
        }
        if (data.maxStock !== null && data.maxStock !== undefined) {
            if (!Number.isFinite(Number(data.maxStock)) ||
                    Number(data.maxStock) < 0) {
                errors.push('O estoque máximo deve ser zero ou maior.');
            } else if (Number.isFinite(Number(data.minStock)) &&
                    Number(data.maxStock) < Number(data.minStock)) {
                errors.push(
                    'O estoque máximo não pode ser menor que o estoque mínimo.');
            } else if (Number.isFinite(Number(data.qtd)) &&
                    Number(data.qtd) > Number(data.maxStock)) {
                warnings.push('A quantidade atual está acima do estoque máximo.');
            }
        }

        if (data.expiryDate) {
            if (!isValidDateString(data.expiryDate)) {
                errors.push('Informe uma data de validade válida.');
            } else if (data.expiryDate <
                    new Date().toISOString().slice(0, 10)) {
                warnings.push('A data de validade já passou.');
            }
        }

        return { errors: errors, warnings: warnings };
    }

    /**
     * Dados para duplicar um produto: novo cadastro a partir do
     * original, sem código/EAN (evita duplicidade), quantidade e
     * vendidos zerados. O id novo é gerado por state.addProduct.
     */
    function duplicateProductData(product) {
        return {
            nome: String(product.nome || '').trim() + ' (cópia)',
            code: '',
            categoria: product.categoria || 'Outros',
            qtd: 0,
            preco: Number(product.preco) || 0,
            cost: product.cost == null ? null : Number(product.cost),
            minStock: product.minStock == null ? 5 : Number(product.minStock),
            maxStock: product.maxStock == null ? null : Number(product.maxStock),
            unit: product.unit || 'UN',
            supplierId: product.supplierId || null,
            expiryDate: product.expiryDate || null,
            active: product.active !== false,
            sold: 0
        };
    }

    /**
     * Calcula a nova quantidade de uma movimentação.
     * Saída/perda maior que o estoque é erro explícito (antes era
     * truncada em silêncio para zero); ajuste aceita definir zero.
     */
    function computeStockMovement(currentQty, type, qty) {
        const current = Number(currentQty) || 0;
        const amount = parseQuantity(qty);
        if (amount === null) {
            return { ok: false, error: 'Informe uma quantidade válida.' };
        }
        if (type === 'adjust') {
            if (amount < 0) {
                return { ok: false, error: 'A quantidade não pode ser negativa.' };
            }
            return { ok: true, newQty: amount };
        }
        if (amount <= 0) {
            return { ok: false, error: 'Informe uma quantidade maior que zero.' };
        }
        if (type === 'add' || type === 'return') {
            return { ok: true, newQty: round3(current + amount) };
        }
        if (type === 'remove' || type === 'loss') {
            if (amount > current) {
                return {
                    ok: false,
                    error: 'Quantidade indisponível. Estoque atual: ' + current + '.'
                };
            }
            return { ok: true, newQty: round3(current - amount) };
        }
        return { ok: false, error: 'Tipo de movimentação inválido.' };
    }

    // Papel conhecido de operador restringe; papel desconhecido
    // (sessão legada/offline) não bloqueia na tela — quem decide
    // é o backend no sync.
    function canEditCatalog(role) {
        return role !== 'operador';
    }

    function canAdjustStock(role) {
        return role === 'admin' || role === 'operador' || !role;
    }

    // Produto legado sem o campo active é ativo (ausência não é
    // inativação); só active === false tira o produto da venda.
    function isSellable(product) {
        return !!product && product.active !== false;
    }

    // Limiar de estoque mínimo: ausência usa o padrão 5, mas
    // mínimo 0 é escolha válida e não vira 5 (nada de || 5).
    function minStockOf(product) {
        return !product || product.minStock == null
            ? 5
            : Number(product.minStock);
    }

    // Mesmo critério do status exibido no estoque, para os
    // filtros não divergirem dele (mínimo 0 inclusive).
    function matchesStockStatus(product, status) {
        const minStock = minStockOf(product);
        const qty = product ? product.qtd : 0;
        switch (status) {
            case 'critical': return qty === 0;
            case 'low':      return qty > 0 && qty <= minStock;
            case 'ok':       return qty > minStock && qty <= minStock * 3;
            case 'excess':   return qty > minStock * 3;
            default:         return true;
        }
    }

    // Assinatura dos campos exibidos/vendáveis: qualquer mutação
    // (alternar ativo, quantidade, mínimo, cadastro) muda a
    // assinatura e invalida caches de listagem que a incluam.
    function productListSignature(products) {
        return (Array.isArray(products) ? products : [])
            .map(function (p) {
                return [p.id, p.active === false ? 0 : 1, p.qtd,
                    p.minStock, p.nome, p.code, p.categoria, p.preco]
                    .join(':');
            })
            .join('|');
    }

    function currentRole() {
        try {
            return window.auth?.getUser?.()?.role || null;
        } catch (error) {
            return null;
        }
    }

    return {
        escapeHtml: escapeHtml,
        parseQuantity: parseQuantity,
        validateProductData: validateProductData,
        duplicateProductData: duplicateProductData,
        computeStockMovement: computeStockMovement,
        canEditCatalog: canEditCatalog,
        canAdjustStock: canAdjustStock,
        isSellable: isSellable,
        minStockOf: minStockOf,
        matchesStockStatus: matchesStockStatus,
        productListSignature: productListSignature,
        currentRole: currentRole
    };
})();
