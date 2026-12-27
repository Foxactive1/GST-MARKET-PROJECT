/**
 * Componentes de Modais
 * Responsável por gerenciar todos os modais do sistema
 * Versão integrada com utils aprimorados (máscaras, validações, formatação)
 * AGORA COM CAMPO DE FORNECEDOR NO MODAL DE PRODUTO
 */

window.modals = (function() {
    'use strict';

    // Verifica dependências
    function checkDependencies() {
        if (!window.state) {
            console.error('Erro no módulo Modals: window.state não definido');
            return false;
        }
        if (!window.utils) {
            console.error('Erro no módulo Modals: window.utils não definido');
            return false;
        }
        return true;
    }

    let currentProductId = null;
    let currentClientId = null;
    let currentSupplierId = null;

    // ========================================
    // MODAL DE PRODUTO (com fornecedor)
    // ========================================
    function openProductModal(productId = null) {
        if (!checkDependencies()) return;

        currentProductId = productId;

        if (productId) {
            const product = window.state.getProducts().find(p => p.id === productId);
            if (product) {
                showProductModal(product);
                return;
            }
        }

        showProductModal(null);
    }

    function showProductModal(product) {
        const isEditing = !!product;
        const pe = window.productEdit;

        // Backend: operador não cadastra nem altera cadastro/preço
        // de produto (403 no sync). Em vez de deixar salvar e o
        // sync recusar depois, explica aqui e aponta o caminho
        // permitido (ajustar quantidade no Estoque).
        if (pe && !pe.canEditCatalog(pe.currentRole())) {
            Swal.fire({
                icon: 'info',
                title: 'Cadastro somente para administradores',
                text: 'Seu usuário pode ajustar a quantidade em estoque ' +
                      'pelo botão "Ajustar" na lista de produtos. ' +
                      'Cadastro, preços e ativação são do administrador.',
                confirmButtonText: 'Entendi'
            });
            return;
        }

        const esc = pe ? pe.escapeHtml : (v) => String(v == null ? '' : v);
        const suppliers = window.state.getSuppliers() || [];
        const products = window.state.getProducts() || [];

        // Categoria é texto livre no modelo: preserva categorias
        // fora da lista padrão (antes o select voltava para
        // "Alimentos" e salvar trocava a categoria em silêncio).
        const defaultCategories = ['Alimentos', 'Bebidas', 'Higiene', 'Limpeza', 'Outros'];
        const categories = [...new Set([
            ...defaultCategories,
            ...products.map(p => p.categoria).filter(Boolean)
        ])].sort((a, b) => a.localeCompare(b, 'pt-BR'));

        const defaultUnits = [
            ['UN', 'Unidade (UN)'], ['KG', 'Quilograma (KG)'],
            ['L', 'Litro (L)'], ['CX', 'Caixa (CX)'], ['PCT', 'Pacote (PCT)']
        ];
        const currentUnit = product?.unit || 'UN';
        const units = defaultUnits.some(([value]) => value === currentUnit)
            ? defaultUnits
            : [...defaultUnits, [currentUnit, currentUnit]];

        const minStockValue = product?.minStock == null ? 5 : product.minStock;
        const maxStockValue = product?.maxStock == null ? '' : product.maxStock;
        const expiryValue = product?.expiryDate || product?.expires_on || '';

        Swal.fire({
            title: isEditing ? 'Editar Produto' : 'Novo Produto',
            width: 'min(720px, 94vw)',
            html: `
                <div class="text-start">
                    <div class="mb-3">
                        <label class="form-label" for="prod-nome">Nome do Produto *</label>
                        <input id="prod-nome" class="form-control" maxlength="200"
                               value="${esc(product?.nome || '')}" placeholder="Ex: Arroz Tipo 1 5kg">
                    </div>

                    <div class="row g-3 mb-3">
                        <div class="col-12 col-md-6">
                            <label class="form-label" for="prod-code">Código/EAN</label>
                            <input id="prod-code" class="form-control" maxlength="80"
                                   inputmode="numeric" autocomplete="off"
                                   value="${esc(product?.code || '')}" placeholder="789...">
                            <div id="prod-code-feedback" class="small mt-1"></div>
                        </div>
                        <div class="col-12 col-md-6">
                            <label class="form-label" for="prod-categoria">Categoria</label>
                            <input id="prod-categoria" class="form-control" maxlength="120"
                                   list="prod-categorias" autocomplete="off"
                                   value="${esc(product?.categoria || '')}"
                                   placeholder="Ex: Alimentos">
                            <datalist id="prod-categorias">
                                ${categories.map(c => `<option value="${esc(c)}"></option>`).join('')}
                            </datalist>
                        </div>
                    </div>

                    <div class="row g-3">
                        <div class="col-6 col-md-4">
                            <label class="form-label" for="prod-qtd">Quantidade *</label>
                            <input type="text" id="prod-qtd" class="form-control"
                                   inputmode="decimal" autocomplete="off"
                                   value="${product?.qtd == null ? '' : esc(product.qtd)}"
                                   placeholder="0">
                        </div>
                        <div class="col-6 col-md-4">
                            <label class="form-label" for="prod-unit">Unidade</label>
                            <select id="prod-unit" class="form-select">
                                ${units.map(([value, label]) =>
                                    `<option value="${esc(value)}" ${currentUnit === value ? 'selected' : ''}>${esc(label)}</option>`
                                ).join('')}
                            </select>
                        </div>
                        <div class="col-6 col-md-4">
                            <label class="form-label" for="prod-active">Situação</label>
                            <select id="prod-active" class="form-select">
                                <option value="true" ${product?.active !== false ? 'selected' : ''}>Ativo</option>
                                <option value="false" ${product?.active === false ? 'selected' : ''}>Inativo</option>
                            </select>
                        </div>
                    </div>

                    <div class="row g-3 mt-1">
                        <div class="col-6 col-md-4">
                            <label class="form-label" for="prod-preco">Preço de Venda (R$) *</label>
                            <input type="text" id="prod-preco" class="form-control"
                                   inputmode="decimal" autocomplete="off"
                                   value="${product?.preco ? window.utils.formatCurrency(product.preco) : ''}"
                                   placeholder="0,00"
                                   oninput="this.value = window.utils.maskCurrencyInput(this.value)">
                        </div>
                        <div class="col-6 col-md-4">
                            <label class="form-label" for="prod-cost">Preço de Custo (R$)</label>
                            <input type="text" id="prod-cost" class="form-control"
                                   inputmode="decimal" autocomplete="off"
                                   value="${product?.cost ? window.utils.formatCurrency(product.cost) : ''}"
                                   placeholder="0,00"
                                   oninput="this.value = window.utils.maskCurrencyInput(this.value)">
                        </div>
                        <div class="col-12 col-md-4 d-flex align-items-end">
                            <div id="prod-margin" class="small pb-2"></div>
                        </div>
                    </div>

                    <div class="row g-3 mt-1">
                        <div class="col-6 col-md-4">
                            <label class="form-label" for="prod-min">Estoque Mínimo</label>
                            <input type="text" id="prod-min" class="form-control"
                                   inputmode="decimal" autocomplete="off"
                                   value="${esc(minStockValue)}" placeholder="0">
                        </div>
                        <div class="col-6 col-md-4">
                            <label class="form-label" for="prod-max">Estoque Máximo</label>
                            <input type="text" id="prod-max" class="form-control"
                                   inputmode="decimal" autocomplete="off"
                                   value="${esc(maxStockValue)}" placeholder="Sem limite">
                        </div>
                        <div class="col-12 col-md-4">
                            <label class="form-label" for="prod-expiry">Validade</label>
                            <input type="date" id="prod-expiry" class="form-control"
                                   value="${esc(expiryValue)}">
                        </div>
                    </div>

                    <div class="row g-3 mt-1">
                        <div class="col-md-12">
                            <label class="form-label" for="prod-supplier">Fornecedor</label>
                            <select id="prod-supplier" class="form-select">
                                <option value="">Nenhum</option>
                                ${suppliers.map(s =>
                                    `<option value="${esc(s.id)}" ${product?.supplierId === s.id ? 'selected' : ''}>${esc(s.nome)}${s.active === false ? ' (inativo)' : ''}</option>`
                                ).join('')}
                            </select>
                            <small class="text-muted">Fornecedor alimenta a reposição inteligente e os pedidos de compra.</small>
                        </div>
                    </div>
                    <div id="prod-warnings" class="small mt-2"></div>
                </div>
            `,
            showCancelButton: true,
            confirmButtonText: isEditing ? 'Salvar alterações' : 'Cadastrar produto',
            cancelButtonText: 'Cancelar',
            didOpen: () => {
                const codeInput = document.getElementById('prod-code');
                const codeFeedback = document.getElementById('prod-code-feedback');
                const precoInput = document.getElementById('prod-preco');
                const costInput = document.getElementById('prod-cost');
                const marginBox = document.getElementById('prod-margin');

                function checkCode() {
                    const code = codeInput.value.trim();
                    const conflict = code && products.find(p =>
                        p.id !== product?.id &&
                        String(p.code || '').trim().toLowerCase() === code.toLowerCase());
                    codeInput.classList.toggle('is-invalid', !!conflict);
                    codeFeedback.className = 'small mt-1 ' +
                        (conflict ? 'text-danger' : 'text-muted');
                    codeFeedback.textContent = conflict
                        ? `Este código já é usado por "${conflict.nome}".`
                        : '';
                }

                function checkMargin() {
                    const preco = window.utils.parseMonetaryValue(precoInput.value);
                    const cost = costInput.value
                        ? window.utils.parseMonetaryValue(costInput.value) : null;
                    if (!preco || cost === null || cost === undefined) {
                        marginBox.textContent = '';
                        return;
                    }
                    const margin = preco - cost;
                    const percent = preco > 0 ? (margin / preco) * 100 : 0;
                    marginBox.className = 'small pb-2 ' +
                        (margin < 0 ? 'text-danger fw-bold' : 'text-success');
                    marginBox.textContent = margin < 0
                        ? `Margem negativa: R$ ${window.utils.formatCurrency(margin)} por unidade.`
                        : `Margem: R$ ${window.utils.formatCurrency(margin)} (${percent.toFixed(1).replace('.', ',')}%) por unidade.`;
                }

                codeInput.addEventListener('input', checkCode);
                precoInput.addEventListener('input', checkMargin);
                costInput.addEventListener('input', checkMargin);
                checkCode();
                checkMargin();
                document.getElementById('prod-nome').focus();
            },
            preConfirm: () => {
                const parseQty = pe
                    ? pe.parseQuantity
                    : (v) => (v === '' ? null : Number(String(v).replace(',', '.')));
                const costStr = document.getElementById('prod-cost').value;
                const maxStr = document.getElementById('prod-max').value.trim();

                const data = {
                    nome: document.getElementById('prod-nome').value.trim(),
                    code: document.getElementById('prod-code').value.trim(),
                    categoria: document.getElementById('prod-categoria').value.trim() || 'Outros',
                    qtd: parseQty(document.getElementById('prod-qtd').value),
                    preco: window.utils.parseMonetaryValue(
                        document.getElementById('prod-preco').value),
                    cost: costStr ? window.utils.parseMonetaryValue(costStr) : null,
                    minStock: parseQty(document.getElementById('prod-min').value),
                    maxStock: maxStr ? parseQty(maxStr) : null,
                    unit: document.getElementById('prod-unit').value,
                    supplierId: document.getElementById('prod-supplier').value || null,
                    expiryDate: document.getElementById('prod-expiry').value || null,
                    active: document.getElementById('prod-active').value === 'true'
                };

                if (pe) {
                    const validation = pe.validateProductData(
                        data, products, product?.id || null);
                    if (validation.errors.length) {
                        Swal.showValidationMessage(validation.errors[0]);
                        return false;
                    }
                    data._warnings = validation.warnings;
                } else if (!window.utils.validateProduct(data)) {
                    Swal.showValidationMessage('Preencha todos os campos obrigatórios corretamente.');
                    return false;
                }

                return data;
            }
        }).then((result) => {
            if (result.isConfirmed) {
                const warnings = result.value._warnings || [];
                delete result.value._warnings;
                if (isEditing) {
                    window.state.updateProduct(product.id, result.value);
                    window.utils.showToast('Produto atualizado!', 'success');
                } else {
                    window.state.addProduct(result.value);
                    window.utils.showToast('Produto cadastrado!', 'success');
                }
                window.estoque?.invalidateFilterCache?.();
                warnings.forEach(warning =>
                    window.utils.showToast(warning, 'warning'));

                refreshCurrentModule();
            }
        });
    }


    // ========================================
    // MODAL DE CLIENTE (mantido original)
    // ========================================
    function openClientModal(clientId = null) {
        if (!checkDependencies()) return;

        currentClientId = clientId;

        if (clientId) {
            const client = window.state.getClients().find(c => c.id === clientId);
            if (client) {
                showClientModal(client);
                return;
            }
        }

        showClientModal(null);
    }

    function showClientModal(client) {
        const isEditing = !!client;

        Swal.fire({
            title: isEditing ? 'Editar Cliente' : 'Novo Cliente',
            html: `
                <div class="text-start">
                    <div class="mb-3">
                        <label class="form-label">Nome Completo *</label>
                        <input id="client-nome" class="form-control" value="${client?.nome || ''}" placeholder="Digite o nome completo">
                    </div>
                    
                    <div class="row g-3 mb-3">
                        <div class="col-md-6">
                            <label class="form-label">CPF</label>
                            <input id="client-cpf" class="form-control" 
                                   value="${client?.cpf || ''}" 
                                   placeholder="000.000.000-00"
                                   oninput="this.value = window.utils.maskCPFInput(this.value)">
                        </div>
                        <div class="col-md-6">
                            <label class="form-label">Telefone *</label>
                            <input id="client-fone" class="form-control" 
                                   value="${client?.fone || ''}" 
                                   placeholder="(00) 00000-0000"
                                   oninput="this.value = window.utils.maskPhoneInput(this.value)">
                        </div>
                    </div>
                    
                    <div class="mb-3">
                        <label class="form-label">Email</label>
                        <input type="email" id="client-email" class="form-control" value="${client?.email || ''}" placeholder="cliente@email.com">
                    </div>
                    
                    <div class="row g-3">
                        <div class="col-md-6">
                            <label class="form-label">Data de Nascimento</label>
                            <input type="date" id="client-birth" class="form-control" value="${client?.birthDate || ''}">
                        </div>
                        <div class="col-md-6">
                            <label class="form-label">Gênero</label>
                            <select id="client-gender" class="form-select">
                                <option value="">Não informar</option>
                                <option value="M" ${client?.gender === 'M' ? 'selected' : ''}>Masculino</option>
                                <option value="F" ${client?.gender === 'F' ? 'selected' : ''}>Feminino</option>
                                <option value="O" ${client?.gender === 'O' ? 'selected' : ''}>Outro</option>
                            </select>
                        </div>
                    </div>
                    
                    ${!isEditing ? `
                        <div class="alert alert-info mt-3 mb-0 small">
                            <i class="bi bi-info-circle"></i> 
                            Um código de fidelidade será gerado automaticamente
                            ${window.state.getFidelity().bonus > 0 ? 
                                `e o cliente receberá ${window.state.getFidelity().bonus} pontos de bônus!` : ''}
                        </div>
                    ` : ''}
                </div>
            `,
            showCancelButton: true,
            confirmButtonText: isEditing ? 'Atualizar' : 'Cadastrar',
            cancelButtonText: 'Cancelar',
            preConfirm: () => {
                const nome = document.getElementById('client-nome').value.trim();
                const cpf = document.getElementById('client-cpf').value.trim();
                const fone = document.getElementById('client-fone').value.trim();
                const email = document.getElementById('client-email').value.trim();
                const birthDate = document.getElementById('client-birth').value;
                const gender = document.getElementById('client-gender').value;

                const data = { nome, cpf, fone, email, birthDate, gender };

                if (!window.utils.validateClient(data)) {
                    Swal.showValidationMessage('Preencha nome e telefone corretamente.');
                    return false;
                }

                return data;
            }
        }).then((result) => {
            if (result.isConfirmed) {
                if (isEditing) {
                    window.state.updateClient(client.id, result.value);
                    window.utils.showToast('Cliente atualizado!', 'success');
                } else {
                    window.state.addClient(result.value);
                    window.utils.showToast('Cliente cadastrado!', 'success');
                }

                refreshCurrentModule();
            }
        });
    }

    // ========================================
    // MODAL DE FORNECEDOR (mantido original)
    // ========================================
    function openSupplierModal(supplierId = null) {
        if (!checkDependencies()) return;

        currentSupplierId = supplierId;

        if (supplierId) {
            const supplier = window.state.getSuppliers().find(s => s.id === supplierId);
            if (supplier) {
                showSupplierModal(supplier);
                return;
            }
        }

        showSupplierModal(null);
    }

    function showSupplierModal(supplier) {
        const isEditing = !!supplier;

        Swal.fire({
            title: isEditing ? 'Editar Fornecedor' : 'Novo Fornecedor',
            html: `
                <div class="text-start">
                    <div class="mb-3">
                        <label class="form-label">Razão Social / Nome *</label>
                        <input id="supplier-nome" class="form-control" value="${supplier?.nome || ''}" placeholder="Ex: Distribuidora ABC">
                    </div>
                    
                    <div class="row g-3 mb-3">
                        <div class="col-md-6">
                            <label class="form-label">CNPJ</label>
                            <input id="supplier-cnpj" class="form-control" 
                                   value="${supplier?.cnpj || ''}" 
                                   placeholder="00.000.000/0000-00"
                                   oninput="this.value = window.utils.maskCNPJInput(this.value)">
                        </div>
                        <div class="col-md-6">
                            <label class="form-label">Inscrição Estadual</label>
                            <input id="supplier-ie" class="form-control" value="${supplier?.ie || ''}" placeholder="Opcional">
                        </div>
                    </div>
                    
                    <div class="row g-3 mb-3">
                        <div class="col-md-6">
                            <label class="form-label">Telefone *</label>
                            <input id="supplier-fone" class="form-control" 
                                   value="${supplier?.fone || ''}" 
                                   placeholder="(00) 00000-0000"
                                   oninput="this.value = window.utils.maskPhoneInput(this.value)">
                        </div>
                        <div class="col-md-6">
                            <label class="form-label">Email</label>
                            <input type="email" id="supplier-email" class="form-control" value="${supplier?.email || ''}" placeholder="contato@fornecedor.com">
                        </div>
                    </div>
                    
                    <div class="mb-3">
                        <label class="form-label">Endereço</label>
                        <input id="supplier-endereco" class="form-control" value="${supplier?.endereco || ''}" placeholder="Rua, número, bairro, cidade/UF">
                    </div>
                    
                    <div class="mb-3">
                        <label class="form-label">Contato (pessoa de referência)</label>
                        <input id="supplier-contato" class="form-control" value="${supplier?.contato || ''}" placeholder="Nome do contato comercial">
                    </div>
                    
                    <div class="mb-3">
                        <label class="form-label">Observações</label>
                        <textarea id="supplier-obs" class="form-control" rows="2">${supplier?.obs || ''}</textarea>
                    </div>
                </div>
            `,
            showCancelButton: true,
            confirmButtonText: isEditing ? 'Atualizar' : 'Cadastrar',
            cancelButtonText: 'Cancelar',
            preConfirm: () => {
                const nome = document.getElementById('supplier-nome').value.trim();
                const cnpj = document.getElementById('supplier-cnpj').value.trim();
                const ie = document.getElementById('supplier-ie').value.trim();
                const fone = document.getElementById('supplier-fone').value.trim();
                const email = document.getElementById('supplier-email').value.trim();
                const endereco = document.getElementById('supplier-endereco').value.trim();
                const contato = document.getElementById('supplier-contato').value.trim();
                const obs = document.getElementById('supplier-obs').value.trim();

                if (!nome) {
                    Swal.showValidationMessage('O nome/razão social é obrigatório');
                    return false;
                }
                if (!fone) {
                    Swal.showValidationMessage('O telefone é obrigatório');
                    return false;
                }

                return { nome, cnpj, ie, fone, email, endereco, contato, obs };
            }
        }).then((result) => {
            if (result.isConfirmed) {
                if (isEditing) {
                    window.state.updateSupplier(supplier.id, result.value);
                    window.utils.showToast('Fornecedor atualizado!', 'success');
                } else {
                    window.state.addSupplier(result.value);
                    window.utils.showToast('Fornecedor cadastrado!', 'success');
                }

                const currentView = window.app?.getCurrentView();
                if (currentView === 'fornecedores') {
                    window.fornecedores?.render();
                } else {
                    refreshCurrentModule();
                }
            }
        });
    }

    // ========================================
    // FUNÇÃO AUXILIAR PARA RECARREGAR MÓDULO ATUAL
    // ========================================
    function refreshCurrentModule() {
        const currentView = window.app?.getCurrentView() || 'dashboard';

        switch(currentView) {
            case 'dashboard':
                window.dashboard?.render();
                break;
            case 'estoque':
                window.estoque?.render();
                break;
            case 'clientes':
                window.clientes?.render();
                break;
            case 'pdv':
                window.pdv?.render();
                break;
            case 'relatorios':
                window.relatorios?.render();
                break;
            case 'fidelidade':
                window.fidelidade?.render();
                break;
            case 'fornecedores':
                window.fornecedores?.render();
                break;
        }
    }

    // ========================================
    // API PÚBLICA
    // ========================================
    return {
        openProductModal,
        openClientModal,
        openSupplierModal
    };
})();