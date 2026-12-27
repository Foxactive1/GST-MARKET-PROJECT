# GST Market — Usuários MVP (escopo (a))

Data: 2026-12-17 · Base: Etapas 1 (normalização snapshot → tabelas) +
2 (backup JSONB versionado/restauração) + correções de sincronização
+ 3 (identidade por loja + tombstones), 75/75 testes. Análise de
origem: `analise-usuarios-gst-market-2026-12-17.md`.
**Pacote para revisão: nada foi publicado, nenhum banco real/Neon foi
acessado, sem segredos.**

Fecha os buracos 1, 2, 3 e 5 da análise: gestão de usuários na
UI/API, login resolvendo a loja, redefinição de senha (inclusive a
travada pós-restore) e rate limit de login. Fora de escopo, como
combinado: recuperação por e-mail, permissões granulares, auditoria
completa, convites/SaaS.

## Decisões

### Login por loja: campo Loja opcional, ninguém é renomeado
`username` continua único **por loja** (`uq_users_store_username`
intacta, nenhuma migração de usernames). O login aceita `store`
opcional (nome exato da loja, sem diferenciar maiúsculas, ou
`store_id`):

- Sem o campo, a **senha desambigua**: se ela confere com exatamente
  um usuário ativo daquele username, entra na loja dele. Quem já usa
  não muda nada — inclusive duas lojas com `admin` e senhas
  diferentes entram cada uma na sua, sem preencher a loja.
- Se a mesma senha conferir em mais de uma loja, a API responde
  **409 `STORE_REQUIRED`** ("Informe o nome da loja para concluir o
  login.") — só depois da senha correta, sem contar como falha e sem
  emitir token ambíguo. O frontend foca o campo Loja.
- Erro de credencial é sempre o mesmo **401 genérico** ("Usuário ou
  senha inválidos."), igual para usuário inexistente, loja
  inexistente, loja errada e senha errada. Login de usuário
  inexistente paga uma verificação de hash descartável (timing não
  vaza existência).
- A tela de login ganhou o campo **Loja (opcional)**, lembrado no
  aparelho (`gst_login_store`) para o caixa não redigitar.
- Nomes de loja duplicados: a senha ainda desambigua; se a senha
  também for igual, só o `store_id` resolve — mantenha nomes de loja
  distintos (recomendação operacional, sem constraint nova).

Alternativa descartada: username globalmente único. Exigiria renomear
`admin` de lojas existentes e comunicar todo mundo — mais invasivo
para quem já usa, sem ganho enquanto o campo Loja resolve.

### Rate limit de login: próprio, em memória, relógio injetável
Sem dependência externa (`backend/users.py::LoginRateLimiter`,
thread-safe):

- **5 falhas em 15 min por usuário+loja** → bloqueio de 15 min.
  A chave inclui a dica de loja: errar na loja A não bloqueia o
  `admin` da loja B quando a loja é informada.
- **20 falhas em 15 min por IP** → bloqueio de 15 min (limite maior
  porque a loja inteira sai pelo mesmo IP/NAT).
- Resposta **429 `LOGIN_RATE_LIMITED`**, mensagem pt-BR genérica
  ("Muitas tentativas de login. Aguarde alguns minutos e tente
  novamente."), `Retry-After` e `retry_after_seconds`. Mesma
  resposta para usuário/loja inexistentes — não vaza existência.
- Sucesso limpa o contador do usuário (não o do IP). Expirado o
  bloqueio, o contador zera.
- Configurável por ambiente: `LOGIN_RATE_LIMIT_MAX_ATTEMPTS`,
  `LOGIN_RATE_LIMIT_IP_MAX_ATTEMPTS`,
  `LOGIN_RATE_LIMIT_WINDOW_SECONDS`,
  `LOGIN_RATE_LIMIT_BLOCK_SECONDS`. Relógio injetável via
  `LOGIN_RATE_LIMIT_CLOCK` (testes avançam o tempo sem `sleep`).
- IP real atrás de proxy: só com `TRUST_PROXY_HEADERS=1` o backend
  lê `X-Forwarded-For` (Render). Sem isso usa `remote_addr` — o
  header é forjável em acesso direto, por isso o opt-in.
- Limite conhecido: estado **por processo** (mesmo pressuposto do
  cache de preços). Com N workers Gunicorn, o bloqueio fica N vezes
  mais permissivo; escalar workers pede mover o contador para Redis.
- A troca da própria senha tem o mesmo freio por usuário
  (5 falhas de senha atual → 15 min).

### `must_change_password`: sessão limitada à troca
Enquanto a flag está ligada, **todas** as rotas `/api` respondem
**403 `MUST_CHANGE_PASSWORD`**, exceto `GET /api/health`,
`POST /api/auth/login`, `GET /api/auth/me` e
`POST /api/auth/change-password` (gate central em `before_request`,
estado lido do banco a cada requisição — vale também para JWT
emitido antes da redefinição). Sync, CRUD, preços, backup e gestão
de usuários ficam bloqueados; quem não está nesse estado não é
afetado (sync normal). No frontend, a navegação fica presa na tela
de troca obrigatória (trocar ou sair), o login com temporária nem
tenta restaurar o estado, e sessão com troca pendente não abre
offline com os dados do aparelho.

A flag liga em: criação de usuário (API ou CLI
`--temporary-password`), redefinição pelo admin e restauração de
backup. Desliga só com a troca concluída (senha atual/temporária +
nova ≥ 12, diferente da atual).

### Senha travada pós-restore: admin redefine, troca no login
Restore continua gravando o hash-placeholder da Etapa 2 e agora
também liga `must_change_password` em todos os usuários restaurados
(relatório ganha `users_password_reset_required`). A tela Usuários
mostra o selo **"Senha travada (restauração)"**; o admin redefine,
entrega a temporária e o usuário troca no primeiro login. Se o
admin que restaurou é o único e ficou travado, a saída é a CLI
`reset-password` no servidor (documentada abaixo) — a sessão antiga
dele fica limitada e a tela de troca avisa para pedir a redefinição.

### Senha temporária: mostrada uma vez, nunca gravada em claro
Formato `XXXX-XXXX-XXXX-XXXX` (19 caracteres, alfabeto sem
`0/O/1/l/I` para ditar por telefone, gerada com `secrets`). Volta
uma única vez na resposta da criação/redefinição (ou no terminal da
CLI), o frontend mostra em modal com botão copiar e não grava no
aparelho. No banco só o hash (Werkzeug, como antes).

## O que mudou (changelog)

### Backend
- `backend/users.py` (novo): rate limiter, senha temporária,
  serialização pública do usuário, validações de username/senha.
- `backend/models.py`: `users.must_change_password` (boolean, NOT
  NULL, default false) e `users.last_login` (timestamptz, anulável).
- `backend/__init__.py`:
  - `POST /api/auth/login` resolvendo a loja + rate limit +
    `last_login` gravado no sucesso; resposta inclui
    `must_change_password`, `last_login`, `store_name`.
  - `GET /api/auth/me` com os mesmos campos.
  - `POST /api/auth/change-password` (própria senha; rate limit;
    senha travada por restore responde 403 `PASSWORD_LOCKED`).
  - Gate `must_change_password` em `before_request`.
  - Gestão admin-only, restrita à loja do admin (outra loja = 404):
    `GET /api/admin/users`, `POST /api/admin/users` (201 +
    temporária), `PATCH /api/admin/users/<id>` (nome/e-mail/papel/
    ativo), `POST /api/admin/users/<id>/reset-password`
    (temporária + troca obrigatória; auto-redefinição recusada com
    orientação para usar a troca da própria senha).
  - Proteções: admin não desativa (`SELF_DEACTIVATION`) nem rebaixa
    (`SELF_DEMOTION`) a si mesmo; último admin ativo não pode ser
    desativado/rebaixado (`LAST_ACTIVE_ADMIN`). Desativar corta o
    acesso na hora, mesmo com JWT válido (já funcionava; agora
    testado também via gestão). Redefinir suspende sessões
    existentes até a troca. Operador em gestão = 403.
  - CLI: `create-user` aceita `--store/--username/--name/--email/
    --role/--temporary-password` (sem `--store` e com mais de uma
    loja, lista as lojas e recusa — nunca cria na loja errada em
    silêncio como antes; com uma loja só, comportamento antigo).
    `create-store` cria loja adicional + admin (login pode repetir
    o de outra loja). `reset-password --store --username` gera
    temporária (saída de emergência). `create-admin` inalterado no
    comportamento, só imprime o id da loja.
- `backend/backup.py`: restore liga `must_change_password` e o
  relatório traz `users_password_reset_required`. Backup passa a
  incluir as colunas novas automaticamente (só `password_hash`
  continua fora); backup antigo sem as colunas restaura igual
  (usuário volta travado e marcado).
- `migrations/versions/0006_users_mvp.py`: aditiva/idempotente,
  backfill marca quem já estava com senha-placeholder de restore.
- `backend/README.md`: rotas e CLI novos documentados.
- Um teste da Etapa 3 ajustado
  (`test_restore_preserves_crud_deletion_after_backup`): depois do
  restore a sessão do admin fica limitada (403), então o teste
  destrava via CLI + troca antes da asserção original de tombstone,
  que permanece idêntica.

### Frontend (PWA, padrão visual existente, sem framework novo)
- `js/modules/users.js` (novo): tela **Usuários** (admin) — lista
  com perfil editável, situação (ativo/inativo, troca pendente,
  senha travada, "Você"), último login, criar/editar, ativar/
  desativar com confirmação, redefinir senha com modal da
  temporária (mostrada uma vez, botão copiar). Ações sobre si mesmo
  desabilitadas com explicação.
- `js/modules/auth.js`: campo Loja no login (lembrado no aparelho,
  foco automático no 409 `STORE_REQUIRED`), tela de troca
  obrigatória, modal "Minha senha" (troca voluntária), sessão com
  troca pendente sem restore/offline.
- `js/api-client.js`: `login(username, password, store)`.
- `js/app.js` + `index.html`: view `usuarios` (admin) no menu
  mobile e na subnav desktop, botão "Minha senha" na barra
  superior, boot/navegação presos na troca obrigatória.
- `service-worker.js`: `users.js` no cache estático e
  `CACHE_VERSION` v1.0.9 (força atualizar o frontend no aparelho).

## Como testar

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m unittest discover -s backend/tests        # suíte completa
python -m unittest backend.tests.test_users         # só usuários
node --check js/modules/users.js js/modules/auth.js js/app.js js/api-client.js
node tests-js/users-harness.js                      # fluxo JS de login/troca
node tests-js/tombstone-queue-harness.js            # harness Etapa 3
```

Resultado nesta entrega: **101 testes Python (75 anteriores + 26
novos), todos verdes**; harness JS de usuários 3 cenários OK;
harness de tombstones 5 cenários OK; `node --check` em todos os JS.

Manual (local, SQLite): `flask --app backend.wsgi:app db upgrade`,
`create-admin`, subir backend + frontend, entrar como admin, abrir
**Usuários**, criar `caixa2`, sair, entrar com a temporária (cai na
troca obrigatória), trocar e conferir o PDV. Segunda loja:
`flask --app backend.wsgi:app create-store --name "Mercado Beta"
--username admin --admin-name "Admin Beta"` e entrar com o `admin`
de cada loja (campo Loja só se as senhas forem iguais).

## Ordem de aplicação em produção (junto das Etapas 1–3)

Nada aqui foi aplicado. Se as Etapas 1–3 ainda não foram, a ordem
continua a dos LEIA-MEs delas (backup Etapa 2 → migrações 0004/0005
→ backend → frontend), e este MVP entra **depois**, na mesma janela
ou na seguinte:

1. **Backup** da loja (Etapa 2) baixado para fora do servidor e
   janela fora do pico, como nas etapas anteriores.
2. **Migração 0006**: `flask --app backend.wsgi:app db upgrade`
   (no Render, o start já aplica migrações — confira o log). É
   aditiva: duas colunas em `users`, sem tocar linhas além do
   backfill de quem já estava travado por restore. Backend antigo
   continua funcionando sobre o schema novo (colunas com default).
3. **Backend** novo. A partir daqui: login já resolve loja, rate
   limit ativo, gestão disponível para admin. Configure
   `TRUST_PROXY_HEADERS=1` no Render para o limite por IP usar o IP
   real (sem isso, todos compartilham o IP do proxy e o limite de
   20 falhas pode bloquear a loja inteira num ataque — ou num
   funcionário errando muito).
4. **Frontend** novo (cache v1.0.9 força a atualização nos
   aparelhos; confira um caixa abrindo a tela Usuários e o campo
   Loja no login). Frontend antigo contra backend novo continua
   entrando (campo `store` é opcional); só não tem tela de usuários
   nem troca obrigatória — usuário com temporária no frontend antigo
   recebe 403 nas chamadas até trocar pelo frontend novo, então não
   crie usuário antes de o frontend subir nos aparelhos.
5. **Conferência**: criar um operador de teste pela tela, entrar com
   a temporária em outro aparelho/navegador, trocar a senha,
   desativar e confirmar que o acesso cai na hora; reativar ou
   deixar desativado. Se houver segunda loja, testar o `admin` das
   duas.

Rollback: frontend e backend voltam sem migração reversa (colunas
novas são ignoradas pelo código antigo; senhas temporárias vigentes
continuam válidas, só sem troca forçada). Downgrade da 0006 só com
backend/frontend também revertidos — perde `last_login` e o
marcador de troca.

## Limites e riscos conhecidos

- Rate limit em memória por processo (ver decisão acima); reiniciar
  o backend zera os contadores.
- Sem revogação de JWT: logout continua local e o token vale 8h —
  mas desativar, rebaixar e redefinir senha têm efeito imediato
  porque o estado vem do banco a cada requisição.
- Redefinição/criação depende do admin entregar a temporária por
  canal seguro; ela vale até ser trocada (sem expiração própria —
  se vazar e ninguém trocar, continua válida; redefina de novo).
- Nome de loja duplicado + mesma senha + mesmo username exige
  `store_id` no login (ver decisão). Mantenha nomes distintos.
- Admin único que restaura backup fica travado até a CLI
  `reset-password` (ou outro admin redefinir). É o comportamento
  seguro herdado da Etapa 2, agora com saída documentada e testada.
- Auditoria de quem criou/redefiniu/desativou continua fora de
  escopo (escopo (b)); `last_login` é o único registro novo.
- Operador continua podendo o que o sync já permitia (clientes/
  pontos/estoque absoluto) — permissões granulares são escopo (b).
