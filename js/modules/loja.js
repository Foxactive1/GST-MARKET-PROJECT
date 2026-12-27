/**
 * Módulo Loja — dados da loja do usuário logado.
 *
 * Mostra nome/ID/cidade da loja atual (GET /api/store) e, para o
 * admin, permite renomear/editar (PATCH /api/store). O nome da loja
 * é o valor do campo "Loja" no login quando o mesmo usuário existe
 * em mais de uma loja, então a tela deixa isso explícito e, ao
 * renomear, atualiza a loja lembrada neste aparelho e o nome na
 * sessão. Operador vê somente leitura. Toda a regra (admin-only,
 * isolamento por loja, nome duplicado) é do backend; aqui é só a
 * superfície, no padrão Bootstrap/dark da PWA.
 */
window.loja = (function () {
    'use strict';

    function esc(value) {
        return String(value ?? '').replace(/[&<>"]/g, (c) => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'
        }[c]));
    }

    async function api(path, options = {}) {
        return window.gstApi.request(path, {
            ...options,
            body: options.body ? JSON.stringify(options.body) : undefined
        });
    }

    function render() {
        const container = document.getElementById('view-loja');
        if (!container) return;
        const me = window.auth?.getUser?.();
        const isAdmin = me?.role === 'admin';
        container.innerHTML = `
            <div class="container-fluid py-3" style="max-width:720px">
                <h2 class="h4 mb-1"><i class="bi bi-shop me-2"></i>Loja</h2>
                <p class="text-muted">
                    Dados da loja em que você está logado. O nome da loja é o
                    que deve ser informado no campo <strong>Loja</strong> da
                    tela de login — só quando o sistema pedir, porque o mesmo
                    usuário existe em mais de uma loja. No uso normal, deixe
                    aquele campo em branco.
                </p>
                <div class="card">
                    <div class="card-body">
                        <div id="storeLoading" class="text-muted">
                            Carregando dados da loja…
                        </div>
                        <form id="storeForm" style="display:none" novalidate>
                            <div class="mb-3">
                                <label class="form-label" for="storeName">Nome da loja</label>
                                <input type="text" class="form-control" id="storeName"
                                       maxlength="160" autocomplete="organization"
                                       ${isAdmin ? '' : 'readonly'}>
                                <div class="form-text">
                                    Acentos e maiúsculas não importam no login,
                                    mas o nome precisa ser diferente do de
                                    qualquer outra loja.
                                </div>
                            </div>
                            <div class="mb-3">
                                <label class="form-label" for="storeCity">Cidade</label>
                                <input type="text" class="form-control" id="storeCity"
                                       maxlength="80" autocomplete="address-level2"
                                       ${isAdmin ? '' : 'readonly'}>
                            </div>
                            <div class="mb-3">
                                <label class="form-label" for="storeId">ID da loja</label>
                                <div class="input-group">
                                    <input type="text" class="form-control" id="storeId" readonly>
                                    <button class="btn btn-outline-primary" type="button" id="storeIdCopy">
                                        <i class="bi bi-clipboard me-1"></i>Copiar
                                    </button>
                                </div>
                                <div class="form-text">
                                    Também pode ser usado no campo Loja do login
                                    e no suporte.
                                </div>
                            </div>
                            <div id="storeFeedback" class="alert" role="alert"
                                 style="display:none"></div>
                            ${isAdmin ? `
                            <button type="submit" class="btn btn-primary" id="storeSave">
                                <i class="bi bi-check-lg me-1"></i>Salvar alterações
                            </button>` : `
                            <p class="text-muted mb-0">
                                <i class="bi bi-lock me-1"></i>Somente um
                                administrador da loja pode alterar estes dados.
                            </p>`}
                        </form>
                    </div>
                </div>
            </div>`;
        load(container, isAdmin);
    }

    function feedback(container, message, type) {
        const box = container.querySelector('#storeFeedback');
        if (!box) return;
        box.className = 'alert alert-' + type;
        box.textContent = message;
        box.style.display = '';
    }

    async function load(container, isAdmin) {
        try {
            const result = await api('/store');
            const store = result.store || {};
            container.querySelector('#storeLoading').style.display = 'none';
            const form = container.querySelector('#storeForm');
            form.style.display = '';
            container.querySelector('#storeName').value = store.name || '';
            container.querySelector('#storeCity').value = store.city || '';
            container.querySelector('#storeId').value = store.id || '';
            container.querySelector('#storeIdCopy')
                .addEventListener('click', async () => {
                    const input = container.querySelector('#storeId');
                    input.select();
                    try {
                        await navigator.clipboard.writeText(input.value);
                        window.utils?.showToast('ID da loja copiado.', 'success');
                    } catch {
                        document.execCommand?.('copy');
                    }
                });
            if (isAdmin) {
                form.addEventListener('submit', (event) => {
                    event.preventDefault();
                    save(container);
                });
            }
        } catch (error) {
            const loading = container.querySelector('#storeLoading');
            if (loading) {
                loading.textContent =
                    error.message || 'Não foi possível carregar a loja.';
            }
        }
    }

    async function save(container) {
        const button = container.querySelector('#storeSave');
        const name = container.querySelector('#storeName').value
            .trim().replace(/\s+/g, ' ');
        const city = container.querySelector('#storeCity').value
            .trim().replace(/\s+/g, ' ');
        if (!name) {
            feedback(container, 'Informe o nome da loja.', 'warning');
            container.querySelector('#storeName').focus();
            return;
        }
        button.disabled = true;
        try {
            const result = await api('/store', {
                method: 'PATCH',
                body: { name, city }
            });
            const store = result.store || {};
            container.querySelector('#storeName').value = store.name || name;
            container.querySelector('#storeCity').value = store.city || '';
            // Próximo login neste aparelho e nome na sessão acompanham
            // a renomeação; a tela Usuários relê do backend ao abrir.
            window.auth?.updateStoreName?.(store.name || name);
            feedback(container,
                'Loja atualizada. No próximo login, se o sistema pedir a ' +
                'loja, informe "' + (store.name || name) + '".',
                'success');
            window.utils?.showToast('Loja atualizada.', 'success');
        } catch (error) {
            feedback(container,
                error.message || 'Não foi possível salvar a loja.',
                'danger');
        } finally {
            button.disabled = false;
        }
    }

    return { render };
})();
