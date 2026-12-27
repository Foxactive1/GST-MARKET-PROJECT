/**
 * Módulo de Autenticação
 * Gerencia login, logout e proteção de rotas.
 * Integrado com utils.js (toasts) e commands.js (registro de comando opcional)
 *
 * Alterações (offline-first):
 * - restoreSession: quando /auth/me falha por rede, restaura em modo offline
 *   (restoreState({ offline: true })) sem fazer uma 2ª chamada de rede.
 * - logout: pede confirmação se estiver sem internet (não dá para entrar offline).
 * - "Manter-me conectado" vem marcado: com sessionStorage, fechar o navegador
 *   exige novo login, e o login só funciona online.
 */
window.auth = (function() {
    const AUTH_KEY = 'supermercado_auth';
    const LOGIN_STORE_KEY = 'gst_login_store';

    function isAuthenticated() {
        const authData = localStorage.getItem(AUTH_KEY) || sessionStorage.getItem(AUTH_KEY);
        if (!authData) return false;
        try {
            const parsed = JSON.parse(authData);
            return !!parsed.user && !!parsed.timestamp &&
                   typeof parsed.token === 'string' && parsed.token.length > 20 &&
                   !parsed.token.startsWith('fake-');
        } catch {
            return false;
        }
    }

    function getUser() {
        const authData = localStorage.getItem(AUTH_KEY) || sessionStorage.getItem(AUTH_KEY);
        if (!authData) return null;
        try {
            return JSON.parse(authData).user;
        } catch {
            return null;
        }
    }

    function mustChangePassword() {
        return !!getUser()?.must_change_password;
    }

    function updateStoredUser(user) {
        const storage = localStorage.getItem(AUTH_KEY) ? localStorage : sessionStorage;
        const raw = storage.getItem(AUTH_KEY);
        if (!raw) return;
        try {
            const authData = JSON.parse(raw);
            authData.user = user;
            storage.setItem(AUTH_KEY, JSON.stringify(authData));
        } catch { /* sessão ilegível: próximo login resolve */ }
    }

    function updateStoreName(storeName) {
        // Renomeação da loja (tela Loja): sessão e loja lembrada
        // neste aparelho passam a usar o nome novo no próximo login.
        const user = getUser();
        if (user && storeName) {
            user.store_name = storeName;
            updateStoredUser(user);
        }
        if (storeName) localStorage.setItem(LOGIN_STORE_KEY, storeName);
    }

    async function login(username, password, rememberMe = false, store = '') {
        if (!window.gstApi?.isConfigured()) {
            throw new Error('API não configurada. Configure GST_API_BASE_URL para habilitar o acesso seguro.');
        }
        const result = await window.gstApi.login(username, password, store);
        if (!result?.access_token || !result?.user) {
            throw new Error('A API retornou uma resposta de autenticação inválida.');
        }
        const user = result.user;
        const authData = { user, timestamp: Date.now(), token: result.access_token };
        const storage = rememberMe ? localStorage : sessionStorage;
        // Uma única identidade por origem: evita que uma sessão antiga em
        // localStorage prevaleça sobre o novo login em sessionStorage.
        (rememberMe ? sessionStorage : localStorage).removeItem(AUTH_KEY);
        storage.setItem(AUTH_KEY, JSON.stringify(authData));
        if (user.must_change_password) {
            // Senha temporária: o backend bloqueia sync/estado até a
            // troca (403 MUST_CHANGE_PASSWORD), então nem tenta
            // restaurar o estado agora.
            return { success: true, user, mustChangePassword: true };
        }
        try {
            await window.gstApi.restoreState();
            window.dispatchEvent(new CustomEvent('gst:authenticated'));
        } catch (error) {
            storage.removeItem(AUTH_KEY);
            window.gstApi.clearSession();
            throw error;
        }
        return { success: true, user };
    }

    async function changePassword(currentPassword, newPassword) {
        const result = await window.gstApi.request('/auth/change-password', {
            method: 'POST',
            body: JSON.stringify({
                current_password: currentPassword,
                new_password: newPassword
            })
        });
        if (result?.user) updateStoredUser(result.user);
        return result;
    }

    async function restoreSession() {
        if (!isAuthenticated()) return false;
        if (!window.gstApi?.isConfigured()) {
            localStorage.removeItem(AUTH_KEY);
            sessionStorage.removeItem(AUTH_KEY);
            window.gstApi?.clearSession?.();
            return false;
        }
        try {
            const result = await window.gstApi.request('/auth/me');
            const stored = localStorage.getItem(AUTH_KEY) || sessionStorage.getItem(AUTH_KEY);
            const authData = JSON.parse(stored);
            authData.user = result.user;
            const storage = localStorage.getItem(AUTH_KEY) ? localStorage : sessionStorage;
            storage.setItem(AUTH_KEY, JSON.stringify(authData));
            if (result.user?.must_change_password) {
                // Sessão limitada à troca de senha: sem restaurar
                // estado (o backend bloquearia com 403). O boot
                // manda para a tela de troca obrigatória.
                return true;
            }
            await window.gstApi.restoreState();
            window.dispatchEvent(new CustomEvent('gst:authenticated'));
            return true;
        } catch (error) {
            if (!error.status && mustChangePassword()) {
                // Sem rede e com troca pendente conhecida: não abre
                // offline com senha temporária; a tela de troca
                // avisa que precisa de conexão.
                return true;
            }
            if (!error.status) {
                // Sem rede (ou servidor fora do ar): o /auth/me já falhou, então não repete
                // a chamada. Só inicializa o sincronizador em modo offline, sem tocar no backup local.
                try { await window.gstApi.restoreState({ offline: true }); }
                catch (restoreError) {
                    console.warn('[Auth] Restauração offline adiada:', restoreError.message);
                }
                window.utils?.showToast?.('Sem conexão com a API. Abrindo os dados salvos neste dispositivo; a sincronização será retomada ao reconectar.', 'warning');
                return true;
            }
            localStorage.removeItem(AUTH_KEY);
            sessionStorage.removeItem(AUTH_KEY);
            window.gstApi.clearSession();
            console.warn('[Auth] Sessão remota inválida:', error.message);
            return false;
        }
    }

    function logout() {
        // Sem internet não é possível entrar de novo (o login valida no servidor).
        if (!navigator.onLine && !confirm('Você está sem internet. Se sair agora, só conseguirá entrar novamente quando houver conexão. Sair mesmo assim?')) {
            return;
        }

        localStorage.removeItem(AUTH_KEY);
        sessionStorage.removeItem(AUTH_KEY);
        window.gstApi?.clearSession?.();

        // Remove referência no state (se tiver)
        // if (window.state) window.state.user = null;

        // Redireciona para login
        if (window.app && typeof window.app.switchView === 'function') {
            window.app.switchView('login');
        } else {
            window.location.reload();
        }
    }

    function renderLogin() {
        const main = document.getElementById('mainContent');
        if (!main) return;
        let loginRoot = document.getElementById('view-login');
        if (!loginRoot) {
            loginRoot = document.createElement('div');
            loginRoot.id = 'view-login';
            main.insertBefore(loginRoot, main.firstChild);
        }
        loginRoot.style.display = '';
        loginRoot.innerHTML = `
            <div class="row justify-content-center">
                <div class="col-md-6 col-lg-5">
                    <div class="card shadow-lg border-0 rounded-lg mt-5">
                        <div class="card-header bg-primary text-white text-center py-4">
                            <h3 class="mb-0">
                                <i class="bi bi-shop me-2"></i>Supermercado Pro
                            </h3>
                            <p class="mb-0 mt-2 small">Faça login para acessar o sistema</p>
                        </div>
                        <div class="card-body p-4">
                            <form id="loginForm" novalidate>
                                <div class="mb-3">
                                    <label for="loginStore" class="form-label">Loja <span class="text-muted">(deixe em branco; preencha só se o sistema pedir)</span></label>
                                    <div class="input-group">
                                        <span class="input-group-text"><i class="bi bi-shop"></i></span>
                                        <input type="text" class="form-control" id="loginStore"
                                               placeholder="Nome da loja (opcional)" autocomplete="organization"
                                               value="${(localStorage.getItem(LOGIN_STORE_KEY) || '').replace(/"/g, '&quot;')}">
                                    </div>
                                    <div class="form-text">Só é necessário quando o mesmo usuário e a mesma senha existem em mais de uma loja. Nesse caso, informe o nome da loja (acentos e maiúsculas não importam).</div>
                                </div>
                                <div class="mb-3">
                                    <label for="username" class="form-label">Usuário</label>
                                    <div class="input-group">
                                        <span class="input-group-text"><i class="bi bi-person"></i></span>
                                        <input type="text" class="form-control" id="username" 
                                               placeholder="Digite seu usuário" required autofocus>
                                    </div>
                                </div>
                                <div class="mb-3">
                                    <label for="password" class="form-label">Senha</label>
                                    <div class="input-group">
                                        <span class="input-group-text"><i class="bi bi-lock"></i></span>
                                        <input type="password" class="form-control" id="password" 
                                               placeholder="Digite sua senha" required>
                                    </div>
                                </div>
                                <div class="mb-3 form-check">
                                    <input type="checkbox" class="form-check-input" id="rememberMe" checked>
                                    <label class="form-check-label" for="rememberMe">Manter-me conectado (recomendado para o caixa funcionar offline)</label>
                                </div>
                                <div class="d-grid gap-2">
                                    <button type="submit" class="btn btn-primary btn-lg" id="loginBtn">
                                        <i class="bi bi-box-arrow-in-right me-2"></i>Entrar
                                    </button>
                                </div>
                            </form>
                        </div>
                        <div class="card-footer text-center py-3">
                            <small class="text-muted">
                                ${window.gstApi?.isConfigured() ? 'Entre com um usuário cadastrado no backend.' : 'A API ainda não está configurada. Configure GST_API_BASE_URL para habilitar o login.'}
                            </small>
                        </div>
                    </div>
                </div>
            </div>
        `;

        const form = document.getElementById('loginForm');
        const loginBtn = document.getElementById('loginBtn');

        form.addEventListener('submit', async (e) => {
            e.preventDefault();

            const username = document.getElementById('username').value.trim();
            const password = document.getElementById('password').value;
            const store = document.getElementById('loginStore').value.trim();
            const rememberMe = document.getElementById('rememberMe').checked;
            if (store) localStorage.setItem(LOGIN_STORE_KEY, store);
            else localStorage.removeItem(LOGIN_STORE_KEY);

            if (!username || !password) {
                window.utils?.showToast('Preencha todos os campos', 'warning');
                return;
            }

            loginBtn.disabled = true;
            loginBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Entrando...';

            try {
                const result = await login(username, password, rememberMe, store);
                if (result.success && result.mustChangePassword) {
                    window.utils?.showToast('Troque a senha temporária para continuar.', 'warning');
                    renderChangePassword(true);
                    return;
                }
                if (result.success) {
                    window.utils?.showToast(`Bem-vindo, ${result.user.nome}!`, 'success');
                    // Redireciona baseado na role (admin → dashboard, operador → pdv)
                    const defaultView = result.user.role === 'admin' ? 'dashboard' : 'pdv';
                    window.app.switchView(defaultView);
                }
            } catch (error) {
                window.utils?.showToast(error.message || 'Erro ao fazer login', 'danger');
                if (error.code === 'STORE_REQUIRED') {
                    const storeInput = document.getElementById('loginStore');
                    storeInput.classList.add('is-invalid');
                    storeInput.focus();
                }
                loginBtn.disabled = false;
                loginBtn.innerHTML = '<i class="bi bi-box-arrow-in-right me-2"></i>Entrar';
            }
        });
    }

    function changePasswordFormHtml(forced) {
        return `
            <form id="changePasswordForm" novalidate>
                <div class="mb-3">
                    <label for="currentPassword" class="form-label">${forced ? 'Senha temporária' : 'Senha atual'}</label>
                    <input type="password" class="form-control" id="currentPassword"
                           autocomplete="current-password" required autofocus>
                </div>
                <div class="mb-3">
                    <label for="newPassword" class="form-label">Nova senha <span class="text-muted">(mínimo 12 caracteres)</span></label>
                    <input type="password" class="form-control" id="newPassword"
                           autocomplete="new-password" minlength="12" required>
                </div>
                <div class="mb-3">
                    <label for="confirmPassword" class="form-label">Confirmar nova senha</label>
                    <input type="password" class="form-control" id="confirmPassword"
                           autocomplete="new-password" minlength="12" required>
                </div>
                <div class="d-grid gap-2">
                    <button type="submit" class="btn btn-primary btn-lg" id="changePasswordBtn">
                        <i class="bi bi-key me-2"></i>Trocar senha
                    </button>
                </div>
            </form>`;
    }

    function bindChangePasswordForm(onSuccess) {
        const form = document.getElementById('changePasswordForm');
        const btn = document.getElementById('changePasswordBtn');
        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            const current = document.getElementById('currentPassword').value;
            const next = document.getElementById('newPassword').value;
            const confirm = document.getElementById('confirmPassword').value;
            if (!current || next.length < 12) {
                window.utils?.showToast('Informe a senha atual e uma nova senha com ao menos 12 caracteres.', 'warning');
                return;
            }
            if (next !== confirm) {
                window.utils?.showToast('A confirmação não confere com a nova senha.', 'warning');
                return;
            }
            if (next === current) {
                window.utils?.showToast('A nova senha deve ser diferente da atual.', 'warning');
                return;
            }
            btn.disabled = true;
            btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Trocando...';
            try {
                await changePassword(current, next);
                window.utils?.showToast('Senha trocada com sucesso.', 'success');
                await onSuccess();
            } catch (error) {
                window.utils?.showToast(error.message || 'Erro ao trocar a senha', 'danger');
                btn.disabled = false;
                btn.innerHTML = '<i class="bi bi-key me-2"></i>Trocar senha';
            }
        });
    }

    // Tela de troca obrigatória (senha temporária/redefinida): sem
    // saída para o sistema até trocar — só trocar ou sair da conta.
    function renderChangePassword(forced = true) {
        const main = document.getElementById('mainContent');
        if (!main) return;
        let loginRoot = document.getElementById('view-login');
        if (!loginRoot) {
            loginRoot = document.createElement('div');
            loginRoot.id = 'view-login';
            main.insertBefore(loginRoot, main.firstChild);
        }
        document.querySelectorAll('#mainContent > [id^="view-"]').forEach(container => {
            container.style.display = container.id === 'view-login' ? '' : 'none';
        });
        const user = getUser();
        loginRoot.innerHTML = `
            <div class="row justify-content-center">
                <div class="col-md-6 col-lg-5">
                    <div class="card shadow-lg border-0 rounded-lg mt-5">
                        <div class="card-header bg-primary text-white text-center py-4">
                            <h3 class="mb-0"><i class="bi bi-key me-2"></i>Trocar senha</h3>
                            <p class="mb-0 mt-2 small">${forced
                                ? 'Sua senha é temporária. Defina uma nova senha para continuar.'
                                : 'Defina uma nova senha para a sua conta.'}</p>
                        </div>
                        <div class="card-body p-4">
                            ${user ? `<p class="text-muted small">${String(user.username).replace(/</g, '&lt;')}${user.store_name ? ' · ' + String(user.store_name).replace(/</g, '&lt;') : ''}</p>` : ''}
                            ${changePasswordFormHtml(forced)}
                            <div class="d-grid gap-2 mt-2">
                                <button type="button" class="btn btn-outline-secondary" id="changePasswordLogout">
                                    Sair da conta
                                </button>
                            </div>
                        </div>
                    </div>
                </div>
            </div>`;
        document.getElementById('changePasswordLogout')
            .addEventListener('click', () => logout());
        bindChangePasswordForm(async () => {
            try { await window.gstApi.restoreState(); } catch (error) {
                window.utils?.showToast(error.message || 'Erro ao restaurar os dados da loja.', 'danger');
            }
            const current = getUser();
            window.app.switchView(current?.role === 'admin' ? 'dashboard' : 'pdv');
        });
    }

    // Troca voluntária ("Minha senha" na barra superior): modal.
    function openChangePassword() {
        if (!isAuthenticated()) return;
        if (mustChangePassword()) { renderChangePassword(true); return; }
        document.getElementById('changePasswordModal')?.remove();
        const overlay = document.createElement('div');
        overlay.id = 'changePasswordModal';
        overlay.className = 'modal d-block';
        overlay.style.background = 'rgba(0,0,0,.5)';
        overlay.innerHTML = `
            <div class="modal-dialog">
                <div class="modal-content">
                    <div class="modal-header">
                        <h5 class="modal-title"><i class="bi bi-key me-2"></i>Minha senha</h5>
                        <button type="button" class="btn-close" id="changePasswordClose" aria-label="Fechar"></button>
                    </div>
                    <div class="modal-body">${changePasswordFormHtml(false)}</div>
                </div>
            </div>`;
        document.body.appendChild(overlay);
        document.getElementById('changePasswordClose')
            .addEventListener('click', () => overlay.remove());
        bindChangePasswordForm(async () => overlay.remove());
    }

    function render() {
        if (isAuthenticated() && mustChangePassword()) {
            renderChangePassword(true);
            return;
        }
        if (isAuthenticated()) {
            // Se já autenticado, redireciona para a view padrão baseada na role
            const user = getUser();
            const defaultView = user.role === 'admin' ? 'dashboard' : 'pdv';
            window.app.switchView(defaultView);
            return;
        }
        renderLogin();
    }

    // Inicialização: se já estiver logado, atualiza o state (opcional)
    (function init() {
        if (isAuthenticated() && window.state) {
            // window.state.user = getUser(); // se desejar armazenar no state
        }
    })();

    // Registrar comando de logout na paleta (opcional)
    if (window.commands && window.commands.registerCommand) {
        window.commands.registerCommand({
            id: 'auth-logout',
            label: 'Sair do Sistema',
            icon: 'bi-box-arrow-right',
            category: 'Autenticação',
            action: () => logout()
        });
    }

    return {
        isAuthenticated,
        getUser,
        mustChangePassword,
        restoreSession,
        login,
        logout,
        render,
        renderLogin,
        renderChangePassword,
        openChangePassword,
        changePassword,
        updateStoreName
    };
})();
