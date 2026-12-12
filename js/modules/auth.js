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

    async function login(username, password, rememberMe = false) {
        if (!window.gstApi?.isConfigured()) {
            throw new Error('API não configurada. Configure GST_API_BASE_URL para habilitar o acesso seguro.');
        }
        const result = await window.gstApi.login(username, password);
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
        try {
            await window.gstApi.restoreState();
        } catch (error) {
            storage.removeItem(AUTH_KEY);
            window.gstApi.clearSession();
            throw error;
        }
        return { success: true, user };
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
            await window.gstApi.restoreState();
            return true;
        } catch (error) {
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
            const rememberMe = document.getElementById('rememberMe').checked;

            if (!username || !password) {
                window.utils?.showToast('Preencha todos os campos', 'warning');
                return;
            }

            loginBtn.disabled = true;
            loginBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Entrando...';

            try {
                const result = await login(username, password, rememberMe);
                if (result.success) {
                    window.utils?.showToast(`Bem-vindo, ${result.user.nome}!`, 'success');
                    // Redireciona baseado na role (admin → dashboard, operador → pdv)
                    const defaultView = result.user.role === 'admin' ? 'dashboard' : 'pdv';
                    window.app.switchView(defaultView);
                }
            } catch (error) {
                window.utils?.showToast(error.message || 'Erro ao fazer login', 'danger');
                loginBtn.disabled = false;
                loginBtn.innerHTML = '<i class="bi bi-box-arrow-in-right me-2"></i>Entrar';
            }
        });
    }

    function render() {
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
        restoreSession,
        login,
        logout,
        render,
        renderLogin
    };
})();
