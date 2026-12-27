# Backend GST Market (Neon)

API Flask com autenticação JWT e estado persistido por mercado em PostgreSQL/Neon. A PWA mantém o cache local e sincroniza após o login. Os dados de cada mercado ficam separados pelo token do usuário. A versão do estado evita sobrescrita silenciosa quando duas sessões editaram dados diferentes.

## Desenvolvimento local

Requisitos: Python 3.11+ e um banco PostgreSQL/Neon. O SQLite é usado apenas como fallback local.

```bash
python -m venv .venv
source .venv/bin/activate                 # Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
cp .env.example .env
# Edite APP_ENV=development, DATABASE_URL, SECRET_KEY, JWT_SECRET_KEY e CORS_ORIGINS
flask --app backend.wsgi:app db upgrade
flask --app backend.wsgi:app create-admin
flask --app backend.wsgi:app run
```

A conexão deve ser copiada do painel Neon. Use a connection string pooled para executar a API; mantenha o segredo apenas nas variáveis do serviço. Não commite o arquivo `.env`.

## Criar as tabelas pelo Neon SQL Editor

Se quiser criar o esquema manualmente no painel do Neon, abra o SQL Editor da branch/banco corretos e execute o arquivo [schema.sql](./schema.sql). Ele cria as tabelas relacionais de operação (`categories`, `suppliers`, `clients`, `products`, `inventory`, `sales`, itens, caixa, movimentos de estoque, fidelidade, pedidos de compra e histórico de preços), além de `stores`, `users` e `store_state`. O script registra a revisão `0002_retail_tables` para o Flask-Migrate.

O serviço também aplica essa migração automaticamente ao iniciar. O script SQL pode ser usado antes ou depois desse primeiro deploy. Em banco novo, não é necessário criar as tabelas pelos dois caminhos.

## Publicação

> **Atenção à produção:** o startup do Render executa `flask --app backend.wsgi:app db upgrade`. Antes de publicar commits que incluam migrações, faça backup externo verificável, confirme a branch/database Neon de destino e registre a revisão atual com `flask --app backend.wsgi:app db current`. Após o deploy, confira `db current`, `GET /api/health` e os fluxos de sincronização com contas de homologação. Não execute `db downgrade` como rollback improvisado; restaure seguindo um plano testado.

1. Publique o serviço web deste repositório no Render usando o `render.yaml`.
2. Configure `DATABASE_URL` com a URL pooled do Neon e `CORS_ORIGINS` com a origem exata da PWA (sem barra final). O `render.yaml` define `APP_ENV=production`; Render gera `SECRET_KEY` e `JWT_SECRET_KEY`. A API falha na inicialização se banco, chaves ou CORS não estiverem configurados. A busca de preços usa a rota autenticada `/api/price-search`, mas consulta o catálogo público do Mercado Livre sem OAuth e sem token global. Não configure `MERCADOLIBRE_ACCESS_TOKEN` para pesquisa pública; a autenticação OAuth de vendedor não é necessária para comparação de preços públicos.
3. O comando de inicialização do Render aplica as migrações versionadas antes de iniciar a API.
4. Crie o primeiro usuário no shell do serviço: `flask --app backend.wsgi:app create-admin`. Use `create-user --store "Nome da Loja"` para cadastrar operadores/admins adicionais na loja certa, `create-store` para uma loja adicional (o login `admin` pode se repetir entre lojas) e `reset-password --store "Nome da Loja" --username login` como saída de emergência. No dia a dia, a gestão é pela tela **Usuários** da PWA (admin). Ver `LEIA-ME-USUARIOS.md` na raiz.
5. Copie a URL HTTPS do serviço para `GST_API_BASE_URL` em `js/api-config.js` e publique novamente o frontend. Essa configuração também é necessária para a pesquisa de preços, que passa pelo backend.

O health check em `/api/health` confirma que a API consegue consultar o Neon. O login exige `GST_API_BASE_URL` configurada e uma conta cadastrada no backend. Não existem credenciais padrão ou autenticação fictícia no frontend. Se a API estiver indisponível temporariamente, uma sessão JWT previamente validada pode continuar acessando a cópia local; operações remotas permanecem pendentes até a conexão voltar.

## API

- `POST /api/auth/login` — recebe `{ "username": "...", "password": "...", "store": "Nome da Loja (opcional)" }`; devolve JWT e usuário (com `must_change_password`/`last_login`). Mesmo username em mais de uma loja: a senha desambigua; mesma senha nas duas pede a loja (409 `STORE_REQUIRED`); o nome da loja é comparado sem diferenciar caixa, acentos nem espaços extras. Rate limit: 5 falhas/15 min por usuário+loja e 20 por IP, bloqueio de 15 min (429).
- `GET /api/auth/me` — valida o token.
- `POST /api/auth/change-password` — troca a própria senha (`current_password` + `new_password`, mínimo 12). Enquanto `must_change_password`, só esta rota e `/api/auth/me` respondem; as demais dão 403 `MUST_CHANGE_PASSWORD`.
- `GET/POST /api/admin/users`, `PATCH /api/admin/users/<id>`, `POST /api/admin/users/<id>/reset-password` — gestão de usuários da própria loja (admin): criar/redefinir gera senha temporária mostrada uma vez, com troca obrigatória no primeiro login.
- `GET /api/store`, `PATCH /api/store` — loja do usuário logado: qualquer perfil lê (id, nome, cidade); só admin da loja edita nome/cidade. Renomear para nome que colida com outra loja na comparação normalizada (caixa/acentos/espaços) é 409 `STORE_NAME_TAKEN`, para não quebrar a desambiguação do login. Tela **Loja** na PWA.
- `GET /api/state` — leitura do snapshot remoto e sua versão; permanece disponível para bootstrap/compatibilidade.
- `PUT /api/state` — **descontinuado (HTTP 410 Gone)**. Não use para escrita: a rota antiga gravava somente JSON e podia divergir das tabelas relacionais.
- `PUT /api/sync/snapshot` — contrato oficial de escrita/sincronização. Exige JWT, aplica o snapshot nas tabelas relacionais em uma transação, usa controle otimista de versão, mantém o backup JSON e registra histórico versionado. Também processa `deletions` como tombstones/soft-delete e devolve `deletions_applied`, `deletions_rejected` e `tombstoned_skipped`.

- `POST /api/stock-movements` — registra evento append-only de estoque com JWT, produto pertencente à loja autenticada e ID idempotente. O endpoint **não altera o saldo do produto**; o saldo continua sendo atualizado pelo fluxo de estado/snapshot já existente.
- `GET /api/stock-movements?product_id=<id>&limit=100&offset=0` — lista o histórico paginado da própria loja (limite máximo 200).
- `GET /api/health` — verificação da conexão ao banco.
- `GET /api/prices/history?limit=200` — consulta o histórico relacional da loja autenticada (admin).
- `POST /api/prices/history` — grava uma cotação ou lote `{ \"items\": [...] }`; IDs repetidos são ignorados.
- `GET /api/prices/history/{id}` e `DELETE /api/prices/history/{id}` — consulta e exclui uma cotação da própria loja.
- `DELETE /api/prices/history` — limpa o histórico da loja autenticada.
- `POST /api/prices/suggestion` — calcula preço sugerido com margem bruta-alvo e preços concorrentes.

### Inteligência de Preços

Os endpoints de histórico e sugestão exigem JWT válido e perfil `admin`. Todas as consultas, gravações e exclusões são limitadas à loja vinculada ao usuário autenticado; uma cotação de outra loja não pode ser consultada nem removida.

#### Histórico de cotações

- `GET /api/prices/history?limit=200`: lista até 200 registros (o limite aceito é de 1 a 200). Pode receber `product_id` para filtrar pelo identificador do produto.
- `POST /api/prices/history`: aceita uma cotação ou um lote com até 200 itens em `{ "items": [...] }`. Cada item pode conter `id`, `productName`, `price`, `store`, `date` e `productId`.
- IDs já existentes na mesma loja são ignorados, tornando a sincronização idempotente.
- `GET /api/prices/history/{id}` consulta uma cotação da própria loja.
- `DELETE /api/prices/history/{id}` remove uma cotação da própria loja.
- `DELETE /api/prices/history` remove o histórico da loja autenticada. Use com cautela: a operação é abrangente e não afeta outras lojas.

Exemplo de gravação:

```json
{
  "items": [
    {
      "id": "quote-2026-001",
      "productName": "Arroz tipo 1 - 5 kg",
      "price": 24.90,
      "store": "Mercado Livre",
      "date": "2026-12-10T10:00:00Z",
      "productId": "product-123"
    }
  ]
}
```

A FK `product_id` só é associada quando o produto existe na tabela relacional `products` e pertence à mesma loja. O identificador legado continua preservado em `raw_data`, evitando falhas de FK para produtos que existam apenas no snapshot da PWA.

#### Cálculo do preço sugerido

`POST /api/prices/suggestion` recebe `cost`, `target_margin`, `competitor_prices` e, opcionalmente, `current_price`. A margem é expressa como fração: `0.20` representa 20%.

O piso que preserva a margem bruta-alvo é:

```text
preco_minimo = custo / (1 - margem_alvo)
```

Quando existem preços concorrentes válidos, o sistema calcula uma referência competitiva de R$ 0,05 abaixo do menor preço e escolhe o maior valor entre essa referência e o piso de margem:

```text
preco_sugerido = max(preco_minimo, menor_preco_concorrente - 0.05)
```

Assim, com custo de R$ 100,00, margem-alvo de 20% e menor preço concorrente de R$ 130,00, o piso é R$ 125,00 e a sugestão é R$ 129,95. Se não houver preços concorrentes, a sugestão será o piso de margem (ou o preço atual, quando custo e piso forem zero).

Exemplo de requisição:

```json
{
  "cost": 100.00,
  "target_margin": 0.20,
  "competitor_prices": [130.00, 132.00],
  "current_price": 139.90
}
```

A resposta inclui `suggested_price`, `minimum_price`, `market_lowest`, `target_margin`, `effective_margin` e `comparable_count`. O endpoint aceita até 100 preços concorrentes; valores não positivos, não numéricos ou margens fora do intervalo de 0 (inclusive) a 1 (exclusive) são rejeitados com HTTP 400.

> A sugestão é uma referência matemática baseada nos dados enviados. Ela não substitui a revisão comercial de impostos, taxas, frete, perdas, promoções ou políticas de preço da loja.

O primeiro `PUT` usa versão `0`. Atualizações de versões antigas recebem HTTP 409; a PWA preserva a cópia local e mostra uma mensagem para recarregar e resolver a divergência.

## Como os dados são armazenados

O banco possui tabelas relacionais para produtos e estoque, clientes e fidelidade, fornecedores e pedidos de compra, vendas e itens, sessões de caixa, movimentos de estoque e histórico de preços. Cada registro operacional é associado à loja.

A PWA continua usando `store_state` para preservar a compatibilidade e o funcionamento offline. A Inteligência de Preços também possui endpoints próprios que gravam e consultam `price_history` diretamente. Registros legados podem ser migrados pelo frontend a partir do cache local/snapshot. O vínculo com produto é mantido no payload original; a FK `product_id` só é preenchida quando o produto relacional existe na mesma loja. As senhas ficam somente na tabela de usuários, protegidas por hash.


## Segurança e limites da sincronização atual

- Cada requisição autenticada revalida o usuário no banco; contas desativadas perdem acesso mesmo que ainda exista um JWT não expirado.
- A gravação inicial do snapshot bloqueia a linha da loja no PostgreSQL para serializar primeiras gravações concorrentes.
- O endpoint legado `/api/state` ainda recebe um snapshot integral. Portanto, a autorização fina por módulo/operação ainda depende da migração para endpoints transacionais por domínio. Não exponha o backend a perfis não confiáveis até essa migração.
- O arquivo `clientes.csv` contém apenas fixtures sintéticas, sem CPF ou telefone reais.


### Integração de pesquisa pública com Mercado Livre

O escopo atual do GST Market é exclusivamente pesquisar e comparar preços públicos do catálogo. Para esse caso, a API `/sites/MLB/search` é consultada sem OAuth de vendedor. O JWT do GST Market continua protegendo o endpoint interno `/api/price-search`; ele não é enviado ao Mercado Livre. A aplicação não armazena `client_secret`, `access_token` ou `refresh_token`, pois não há autorização de conta de vendedor nesta funcionalidade.

As cotações que o usuário decidir registrar são persistidas em `price_history`, vinculadas a `store_id`, por `POST /api/prices/history`. O histórico é consultado e gerenciado pelos endpoints autenticados da própria loja. Isso fornece persistência de preços sem armazenar credenciais OAuth desnecessárias.

Se futuramente o produto precisar acessar recursos privados de uma conta (por exemplo, dados privados de anúncios de um vendedor), será necessário um escopo novo: Authorization Code, `state` anti-CSRF, `read` e `offline_access` apenas se houver renovação em segundo plano, criptografia dos tokens em repouso e migração própria. Não habilite `write` para o escopo atual.
