/**
 * Módulo Usuários (MVP escopo (a)) — gestão admin da própria loja.
 *
 * Lista, cria (senha temporária mostrada uma única vez), edita
 * nome/e-mail/papel, ativa/desativa e redefine senha (temporária +
 * troca obrigatória no próximo login). Toda a regra (admin-only,
 * isolamento por loja, último admin, auto-desativação) é do backend
 * (/api/admin/users); aqui é só a superfície, no padrão visual
 * Bootstrap da PWA. A senha temporária nunca é gravada no aparelho:
 * vive só no modal até fechar.
 */
window.users = (function () {
    'use strict';

    let editingId = null;
    let currentUsers = [];

    function esc(value) {
        return String(value ?? '').replace(/[&<>"']/g, (c) => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;',
            '"': '&quot;', "'": '&#39;'
        }[c]));
    }

    function formatLastLogin(value) {
        if (!value) return 'nunca entrou';
        const date = new Date(value);
        return Number.isNaN(date.getTime())
            ? '—'
            : date.toLocaleString('pt-BR');
    }

    function badges(user, me) {
        const parts = [];
        parts.push(user.active
            ? '<span class="badge bg-success">Ativo</span>'
            : '<span class="badge bg-secondary">Inativo</span>');
        if (user.password_locked) {
            parts.push('<span class="badge bg-danger">Senha travada (restauração)</span>');
        } else if (user.must_change_password) {
            parts.push('<span class="badge bg-warning text-dark">Troca de senha pendente</span>');
        }
        if (me && user.id === me.id) {
            parts.push('<span class="badge bg-info text-dark">Você</span>');
        }
        return parts.join(' ');
    }

    function showTemporaryPassword(username, temporary) {
        document.getElementById('temporaryPasswordModal')?.remove();
        const overlay = document.createElement('div');
        overlay.id = 'temporaryPasswordModal';
        overlay.className = 'modal d-block';
        overlay.style.background = 'rgba(0,0,0,.5)';
        overlay.innerHTML = `
            <div class="modal-dialog">
                <div class="modal-content">
                    <div class="modal-header">
                        <h5 class="modal-title"><i class="bi bi-key me-2"></i>Senha temporária</h5>
                    </div>
                    <div class="modal-body">
                        <p>Entregue esta senha para <strong>${esc(username)}</strong>.
                           Ela é mostrada <strong>uma única vez</strong> e a troca
                           é obrigatória no primeiro login.</p>
                        <div class="input-group">
                            <input type="text" class="form-control" id="temporaryPasswordValue"
                                   readonly value="${esc(temporary)}">
                            <button class="btn btn-outline-primary" type="button" id="temporaryPasswordCopy">
                                <i class="bi bi-clipboard me-1"></i>Copiar
                            </button>
                        </div>
                    </div>
                    <div class="modal-footer">
                        <button type="button" class="btn btn-primary" id="temporaryPasswordClose">
                            Já anotei, fechar
                        </button>
                    </div>
                </div>
            </div>`;
        document.body.appendChild(overlay);
        document.getElementById('temporaryPasswordCopy')
            .addEventListener('click', async () => {
                const input = document.getElementById('temporaryPasswordValue');
                input.select();
                try {
                    await navigator.clipboard.writeText(input.value);
                    window.utils?.showToast('Senha temporária copiada.', 'success');
                } catch {
                    document.execCommand?.('copy');
                }
            });
        document.getElementById('temporaryPasswordClose')
            .addEventListener('click', () => overlay.remove());
    }

    async function api(path, options = {}) {
        return window.gstApi.request(path, {
            ...options,
            body: options.body ? JSON.stringify(options.body) : undefined
        });
    }

    async function load(container) {
        const tbody = container.querySelector('#usersTableBody');
        try {
            const result = await api('/admin/users');
            currentUsers = result.users || [];
            const storeLabel = container.querySelector('#usersStoreName');
            if (storeLabel && result.store?.name) {
                storeLabel.textContent = 'Loja: ' + result.store.name;
            }
            const me = window.auth?.getUser?.();
            tbody.innerHTML = currentUsers.map((user) => `
                <tr>
                    <td><strong>${esc(user.username)}</strong><br>
                        <span class="text-muted small">${esc(user.nome)}${user.email ? ' · ' + esc(user.email) : ''}</span></td>
                    <td>
                        <select class="form-select form-select-sm user-role" data-id="${esc(user.id)}"
                                ${me && user.id === me.id ? 'disabled title="Você não pode rebaixar o próprio perfil"' : ''}>
                            <option value="operador" ${user.role === 'operador' ? 'selected' : ''}>Operador</option>
                            <option value="admin" ${user.role === 'admin' ? 'selected' : ''}>Administrador</option>
                        </select>
                    </td>
                    <td>${badges(user, me)}</td>
                    <td class="small">${esc(formatLastLogin(user.last_login))}</td>
                    <td class="text-end text-nowrap">
                        <button class="btn btn-sm btn-outline-secondary user-edit" data-id="${esc(user.id)}" title="Editar nome/e-mail">
                            <i class="bi bi-pencil"></i>
                        </button>
                        <button class="btn btn-sm btn-outline-warning user-reset" data-id="${esc(user.id)}"
                                ${me && user.id === me.id ? 'disabled title="Use Minha senha para a sua própria senha"' : 'title="Redefinir senha (gera temporária)"'}>
                            <i class="bi bi-key"></i>
                        </button>
                        <button class="btn btn-sm ${user.active ? 'btn-outline-danger' : 'btn-outline-success'} user-toggle"
                                data-id="${esc(user.id)}" data-active="${user.active}"
                                ${me && user.id === me.id ? 'disabled title="Você não pode desativar o próprio usuário"' : ''}>
                            ${user.active ? 'Desativar' : 'Ativar'}
                        </button>
                    </td>
                </tr>`).join('') ||
                '<tr><td colspan="5" class="text-muted">Nenhum usuário.</td></tr>';
            bindRowActions(container);
        } catch (error) {
            tbody.innerHTML = `<tr><td colspan="5" class="text-danger">${esc(error.message || 'Erro ao carregar usuários.')}</td></tr>`;
        }
    }

    async function confirmAction(title, text, confirmText) {
        if (window.utils?.showConfirm) {
            const result = await window.utils.showConfirm(title, text, confirmText);
            return !!result?.isConfirmed;
        }
        return confirm(title + (text ? '\n' + text : ''));
    }

    function bindRowActions(container) {
        container.querySelectorAll('.user-role').forEach((select) => {
            select.addEventListener('change', async () => {
                try {
                    await api(`/admin/users/${select.dataset.id}`, {
                        method: 'PATCH', body: { role: select.value }
                    });
                    window.utils?.showToast('Perfil atualizado.', 'success');
                } catch (error) {
                    window.utils?.showToast(error.message || 'Erro ao atualizar perfil.', 'danger');
                }
                load(container);
            });
        });
        container.querySelectorAll('.user-toggle').forEach((button) => {
            button.addEventListener('click', async () => {
                const user = currentUsers.find((u) => u.id === button.dataset.id);
                const activating = button.dataset.active !== 'true';
                if (!activating && !await confirmAction(
                        'Desativar usuário?',
                        `${user?.username} perde o acesso imediatamente, mesmo já logado.`,
                        'Desativar')) return;
                try {
                    await api(`/admin/users/${button.dataset.id}`, {
                        method: 'PATCH', body: { active: activating }
                    });
                    window.utils?.showToast(
                        activating ? 'Usuário ativado.' : 'Usuário desativado.', 'success');
                } catch (error) {
                    window.utils?.showToast(error.message || 'Erro ao atualizar usuário.', 'danger');
                }
                load(container);
            });
        });
        container.querySelectorAll('.user-reset').forEach((button) => {
            button.addEventListener('click', async () => {
                const user = currentUsers.find((u) => u.id === button.dataset.id);
                if (!await confirmAction(
                        'Redefinir senha?',
                        `Uma senha temporária será gerada para ${user?.username}; a atual deixa de valer e a troca é obrigatória no próximo login.`,
                        'Redefinir')) return;
                try {
                    const result = await api(
                        `/admin/users/${button.dataset.id}/reset-password`,
                        { method: 'POST', body: {} });
                    showTemporaryPassword(user?.username, result.temporary_password);
                } catch (error) {
                    window.utils?.showToast(error.message || 'Erro ao redefinir senha.', 'danger');
                }
                load(container);
            });
        });
        container.querySelectorAll('.user-edit').forEach((button) => {
            button.addEventListener('click', () => {
                const user = currentUsers.find((u) => u.id === button.dataset.id);
                if (!user) return;
                editingId = user.id;
                container.querySelector('#userFormTitle').textContent =
                    'Editar usuário: ' + user.username;
                container.querySelector('#userUsername').value = user.username;
                container.querySelector('#userUsername').disabled = true;
                container.querySelector('#userName').value = user.nome || '';
                container.querySelector('#userEmail').value = user.email || '';
                container.querySelector('#userRole').value = user.role;
                container.querySelector('#userRole').disabled =
                    window.auth?.getUser?.()?.id === user.id;
                container.querySelector('#userSubmit').textContent = 'Salvar alterações';
                container.querySelector('#userCancelEdit').style.display = '';
                container.querySelector('#userName').focus();
            });
        });
    }

    function resetForm(container) {
        editingId = null;
        container.querySelector('#userForm').reset();
        container.querySelector('#userFormTitle').textContent = 'Novo usuário';
        container.querySelector('#userUsername').disabled = false;
        container.querySelector('#userRole').disabled = false;
        container.querySelector('#userSubmit').textContent = 'Criar usuário';
        container.querySelector('#userCancelEdit').style.display = 'none';
    }

    function render() {
        const container = document.getElementById('view-usuarios');
        if (!container) return;
        container.innerHTML = `
            <div class="container-fluid">
                <div class="d-flex flex-wrap align-items-center gap-2 mb-3">
                    <h4 class="mb-0"><i class="bi bi-people me-2"></i>Usuários</h4>
                    <span class="text-muted" id="usersStoreName"></span>
                </div>
                <div class="row g-3">
                    <div class="col-lg-4">
                        <div class="card shadow-sm">
                            <div class="card-header" id="userFormTitle">Novo usuário</div>
                            <div class="card-body">
                                <form id="userForm" novalidate>
                                    <div class="mb-3">
                                        <label class="form-label" for="userUsername">Login</label>
                                        <input class="form-control" id="userUsername" required
                                               placeholder="ex.: caixa2" autocomplete="off">
                                        <div class="form-text">Letras minúsculas, números, ponto, hífen ou underscore. Pode repetir login de outra loja.</div>
                                    </div>
                                    <div class="mb-3">
                                        <label class="form-label" for="userName">Nome</label>
                                        <input class="form-control" id="userName" required placeholder="Nome do funcionário">
                                    </div>
                                    <div class="mb-3">
                                        <label class="form-label" for="userEmail">E-mail <span class="text-muted">(opcional)</span></label>
                                        <input class="form-control" id="userEmail" type="email" placeholder="nome@exemplo.com">
                                    </div>
                                    <div class="mb-3">
                                        <label class="form-label" for="userRole">Perfil</label>
                                        <select class="form-select" id="userRole">
                                            <option value="operador" selected>Operador (só PDV)</option>
                                            <option value="admin">Administrador</option>
                                        </select>
                                    </div>
                                    <div class="d-grid gap-2">
                                        <button class="btn btn-primary" type="submit" id="userSubmit">Criar usuário</button>
                                        <button class="btn btn-outline-secondary" type="button"
                                                id="userCancelEdit" style="display:none">Cancelar edição</button>
                                    </div>
                                    <p class="text-muted small mt-3 mb-0">
                                        Ao criar, uma senha temporária é gerada e mostrada uma
                                        única vez; o funcionário troca no primeiro login.
                                    </p>
                                </form>
                            </div>
                        </div>
                    </div>
                    <div class="col-lg-8">
                        <div class="card shadow-sm">
                            <div class="card-body p-0">
                                <div class="table-responsive">
                                    <table class="table table-hover align-middle mb-0">
                                        <thead>
                                            <tr>
                                                <th>Usuário</th><th>Perfil</th><th>Situação</th>
                                                <th>Último login</th><th class="text-end">Ações</th>
                                            </tr>
                                        </thead>
                                        <tbody id="usersTableBody">
                                            <tr><td colspan="5" class="text-muted">Carregando...</td></tr>
                                        </tbody>
                                    </table>
                                </div>
                            </div>
                        </div>
                    </div>
                </div>
            </div>`;

        container.querySelector('#userCancelEdit')
            .addEventListener('click', () => resetForm(container));
        container.querySelector('#userForm')
            .addEventListener('submit', async (event) => {
                event.preventDefault();
                const username = container.querySelector('#userUsername').value.trim().toLowerCase();
                const name = container.querySelector('#userName').value.trim();
                const email = container.querySelector('#userEmail').value.trim();
                const role = container.querySelector('#userRole').value;
                if (!name || (!editingId && !username)) {
                    window.utils?.showToast('Informe login e nome.', 'warning');
                    return;
                }
                const submit = container.querySelector('#userSubmit');
                submit.disabled = true;
                try {
                    if (editingId) {
                        await api(`/admin/users/${editingId}`, {
                            method: 'PATCH',
                            body: { name, email: email || null, role }
                        });
                        window.utils?.showToast('Usuário atualizado.', 'success');
                    } else {
                        const result = await api('/admin/users', {
                            method: 'POST',
                            body: { username, name, email: email || null, role }
                        });
                        window.utils?.showToast('Usuário criado.', 'success');
                        showTemporaryPassword(username, result.temporary_password);
                    }
                    resetForm(container);
                    load(container);
                } catch (error) {
                    window.utils?.showToast(error.message || 'Erro ao salvar usuário.', 'danger');
                } finally {
                    submit.disabled = false;
                }
            });

        load(container);
    }

    return { render };
})();
