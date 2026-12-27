# GST Market — Etapa 3: identidade por loja + tombstones de deleção

Data: 2026-12-17 · Base: Etapa 1 (normalização snapshot → tabelas) +
Etapa 2 (backup JSONB versionado/restauração) + correções pequenas de
sincronização (versão persistida, conflito 409 com UI, retry/timeout,
validação 400 identificável, `PUT /api/state` 410, IDs UUID ≤36).
**Pacote para revisão: nada foi publicado, nenhum banco real/Neon foi
acessado, sem segredos.**

Esta etapa destrava multi-loja/multi-caixa nos dois defeitos
estruturais da análise de 2026-12-16:

1. **Colisão de PK entre lojas** — o mesmo id local (`prod-1`, um
   timestamp) em duas lojas derrubava o sync da segunda com 500.
2. **Deleção que nunca propagava** — registro apagado offline sumia do
   snapshot mas vivia para sempre no relacional, e snapshot antigo de
   outro dispositivo o ressuscitava.

## Desenho

### Identidade por loja: `external_id` + PK interna (sem PK composta)

Escolhida a abordagem menos invasiva e migrável:

- As 8 tabelas sincronizáveis (`suppliers`, `clients`, `products`,
  `cashier_sessions`, `sales`, `purchase_orders`,
  `fidelity_transactions`, `price_history`) ganham:
  - `external_id` (String 100): o id local gerado no frontend, com
    índice único `(store_id, external_id)`;
  - `deleted_at`: marcador de soft-delete.
- A PK `id` continua sendo a identidade interna e **nenhuma FK muda**.
  Linha nova usa `id = external_id` quando esse valor está livre
  globalmente (comportamento histórico: URLs, relatórios e dados
  existentes intactos). Se outra loja já usa o mesmo id local, a linha
  nova ganha um **UUID interno** e o id local vive só em
  `external_id`.
- Toda busca do sync/CRUD/preços é por `(store_id, external_id)`;
  referências do snapshot (`supplierId`, `clientId`, `productId`…)
  são resolvidas para o id interno antes de gravar a FK. `raw_data`
  continua verbatim.
- A API expõe sempre o `external_id` como `id` (e `supplier_id`/
  `productId` também externos): a PK interna nunca vaza.
- Linha legada sem `external_id` (criada por código pré-Etapa 3) é
  encontrada pelo id e **adotada** (`external_id = id`) no primeiro
  acesso — deploy rolante seguro.
- Categorias e `stock_movements` ficam fora: categoria é derivada do
  texto do produto (id do servidor, única por nome/loja) e movimento
  de estoque não é sincronizado pelo snapshot.
- Unicidades já eram por loja e continuam: CPF, código de fidelidade,
  CNPJ, código do produto e número do pedido são `(store_id, valor)` —
  o mesmo valor em outra loja é permitido; na mesma loja, duplicidade
  continua 409 identificável.

Por que não PK composta `(store_id, id)`: exigiria trocar PK e todas
as FKs compostas em produção (migração destrutiva, janela longa,
risco no Neon). `external_id` é aditivo: duas colunas anuláveis +
backfill + índice, sem tocar em linha existente além do backfill.

### Tombstones: deleção propaga e não ressuscita

- Nova tabela `sync_tombstones`: `(store_id, entity, external_id)`
  único, com `client_deleted_at` (relógio do dispositivo, só
  informativo), `applied_version` (versão do snapshot em que a
  deleção foi aplicada; via CRUD, a versão vigente), `origin`
  (`snapshot`/`crud`/`restore`) e `user_id`.
- **Tombstone sempre vence para o mesmo `external_id`**: registro
  tombstonado presente num snapshot é ignorado na extração — venha de
  base anterior à deleção ou da resolução de conflito "manter local"
  com cópia velha. Não existe "desfazer exclusão" do mesmo id:
  recriar o cadastro gera id novo (o frontend já gera UUID).
  Deleção repetida é idempotente (um tombstone só,
  `applied_version` original preservado).
- O payload gravado em `store_state`/histórico é **expurgado** dos
  registros tombstonados, para o excluído não voltar pela UI de quem
  fizer `GET /api/state`.
- **Soft-delete com histórico preservado** — a linha nunca é apagada
  fisicamente pelo sync/CRUD:
  - `client`: anonimizado (nome vira "Cliente excluído", CPF/telefone/
    e-mail/nascimento/código de fidelidade apagados, pontos zerados,
    `raw_data` expurgado). Vendas e transações mantêm o vínculo.
  - `supplier`: nome preservado (leitura de pedidos), CNPJ/contato
    apagados e liberados para recadastro.
  - `product`: nome/preço preservados, `code` liberado para reuso,
    `active=false`. Itens de venda/pedido mantêm FK e nome snapshot.
  - `purchase_order`: itens preservados; `number` ganha sufixo
    `#del-<id>` (coluna NOT NULL/única) liberando o número original
    para reuso — o original fica em `raw_data`.
  - `sale`, `cashier_session`, `fidelity_transaction`,
    `price_history`: só `deleted_at`; itens de venda nunca são
    removidos por tombstone.
- Referências a tombstonado: se a linha existe (soft-deletada), o
  vínculo histórico é mantido (venda → cliente anonimizado). Se não
  existe (excluído antes de sincronizar), a FK vira NULL em vez de
  derrubar o sync — exceto transação de fidelidade de cliente
  excluído, que é ignorada. Produto referenciando fornecedor
  tombstonado e ausente sincroniza com `supplier_id` NULL (antes era
  erro duro; continua erro duro para fornecedor inexistente **sem**
  tombstone).
- **Perfil**: excluir cadastro protegido (`supplier`, `product`,
  `price_history`) é só admin, coerente com a regra existente de
  escrita. Deleção de operador nesses casos é **recusada e
  reportada** (`deletions_rejected`, código `DELETION_FORBIDDEN`)
  sem bloquear o restante do sync; a fila do dispositivo a mantém
  até um admin sincronizar do mesmo aparelho. `client`, `sale`,
  `purchase_order`, `cashier_session` e `fidelity_transaction`
  seguem a permissão atual dessas seções (operador pode).

### Protocolo de sync (compatível nos dois sentidos)

```json
PUT /api/sync/snapshot
{
  "state": { "...snapshot completo..." },
  "version": 42,
  "deletions": [
    {"entity": "product", "id": "prod-1",
     "deleted_at": "2026-12-17T10:00:00-03:00"}
  ]
}
```

- `deletions` é campo **novo e opcional**. Cliente antigo não envia e
  continua funcionando. Servidor antigo ignora o campo — por isso o
  **deploy é backend primeiro, frontend depois**, e o frontend só
  limpa a fila com o ack.
- Resposta 200 ganha `deletions_applied` (ack: `[{entity, id}]`,
  incluindo repetições idempotentes), `deletions_rejected` e
  `tombstoned_skipped` (quantos registros do snapshot foram ignorados
  por tombstone). Contagens relacionais anteriores não mudam.
- Entidades aceitas: `supplier`, `client`, `product`,
  `cashier_session`, `sale`, `purchase_order`,
  `fidelity_transaction`, `price_history` (aliases de seção como
  `products`/`pedidos` também são aceitos). Entidade desconhecida ou
  id ausente → 400 identificável (`section: "deletions"`), rollback
  total, como o resto da validação.
- Deleções são aplicadas **depois da extração, na mesma transação**:
  registro presente no snapshot e na lista de deleções é ignorado na
  extração e soft-deletado em seguida; referências de outros
  registros já foram resolvidas para a linha (histórico preservado).

### Frontend: captura + fila persistida

Pontos reais de exclusão inventariados (UI → `js/state.js`):
estoque (`deleteProduct`), clientes (`deleteClient`), fornecedores
(`deleteSupplier`) e pedidos em rascunho (`deletePedido`, incluindo o
fallback localStorage de `js/modules/pedidos.js`). Venda suspensa e
item de carrinho não são entidades sincronizadas (sem tombstone).
Limpar histórico de preços já chama `DELETE /api/prices/history`, que
agora tombstona no servidor.

- `state.js` chama `window.gstApi.queueDeletion(entity, id)` **antes**
  de remover do estado; o `persist()` seguinte enfileira o snapshot
  que carrega a fila.
- Fila em `localStorage` (`gst-market-sync-deletions-pending`),
  deduplicada por `(entity, id)`, com `storeId` da sessão (filtrada
  por loja no envio), sobrevivendo a fechar o app e a logout
  (`clearSession` não a apaga, como o dirty).
- O envio captura a lista uma única vez por snapshot (retries mandam
  a mesma lista); só sai da fila o que vier em `deletions_applied`.
  Sem ack (servidor antigo) ou rejeitada, permanece e é reenviada.
  No 409 espúrio (resposta perdida, estado idêntico), as deleções
  enviadas foram aplicadas na mesma transação do snapshot e são
  limpas. `getSyncStatus().pendingDeletions` expõe o tamanho da fila.

### Backup/restauração (Etapa 2 íntegra com a nova identidade)

- Documento sobe para **`schema_version` 2**: inclui
  `sync_tombstones` e as colunas `external_id`/`deleted_at`. Backup
  **v1 continua restaurável**: `external_id` é preenchido a partir do
  `id` (era o id local) e a ausência de tombstones é tratada.
- **Semântica escolhida**: restaurar backup antigo **não desfaz
  deleções feitas depois dele**. Tombstones atuais com
  `applied_version >=` versão do `store_state` do backup (o `>=`
  cobre deleção via CRUD, que não avança a versão) e que não estão
  no backup são preservados (união), reaplicados sobre os dados
  restaurados — inclusive re-anonimizar cliente excluído depois do
  backup — e o payload restaurado é expurgado. O relatório traz
  `tombstones_preserved` e `backup_state_version`. Quem precisa do
  cadastro de volta recria com id novo.
- IDs locais iguais em lojas distintas restauram sem colisão: o
  backup é por loja, os ids internos são distintos e as FKs do
  documento já apontam para os internos daquela loja.

### CRUD e preços

- `DELETE /api/products|clients|suppliers/<id>` agora grava
  tombstone + soft-delete (idempotente: segunda chamada responde
  `already_deleted: true`). Leituras ignoram `deleted_at`; update de
  excluído é 404. Criação pelo CRUD grava `external_id = id` gerado,
  para o snapshot que adotar esse id encontrar a mesma linha.
- `DELETE /api/prices/history` (limpar tudo) e
  `DELETE /api/prices/history/<id>` tombstonam em vez de apagar
  fisicamente; GET e médias ignoram deletados; POST de cotação
  tombstonada é ignorado (não ressuscita).
- Categorias mantêm delete físico (derivadas, sem id sincronizado).

## Arquivos alterados/novos

| Arquivo | Mudança |
|---|---|
| `backend/models.py` | `external_id`/`deleted_at` nas 8 tabelas + `SyncTombstone` |
| `backend/tombstones.py` | **novo**: identidade (find/create), aplicar tombstone, anonimização, expurgo de payload |
| `backend/__init__.py` | sync: `deletions`, skip por tombstone, resolução external→interno, ack; preços: ids externos, delete=tombstone, médias sem deletados |
| `backend/resources.py` | CRUD com id externo, leituras sem deletados, DELETE=tombstone |
| `backend/backup.py` | schema v2, aceita v1, restore preserva deleções posteriores |
| `migrations/versions/0005_store_identity_tombstones.py` | **nova**: migração aditiva/idempotente + backfill |
| `js/api-client.js` | fila de deleções persistida, envio + ack, status |
| `js/state.js` | captura nos 4 `delete*` |
| `js/modules/pedidos.js` | captura no fallback de `deletePedido` |
| `backend/tests/test_etapa3.py` | **novo**: 20 testes |
| `backend/tests/test_sync_fixes.py` | teste de colisão invertido para o comportamento novo |
| `backend/tests/test_backup.py` | asserção de `schema_version` 1 → 2 |
| `tests-js/tombstone-queue-harness.js` | **novo**: harness Node da fila (5 cenários) |

Etapa 1, Etapa 2 e as correções pequenas foram preservadas (suíte
anterior inteira verde, ver abaixo).

## Como testar

```bash
pip install -r requirements.txt   # ou o venv do projeto
python -m unittest backend.tests.test_api backend.tests.test_backup \
                   backend.tests.test_sync_fixes backend.tests.test_etapa3
node --check js/api-client.js && node --check js/state.js \
  && node --check js/modules/pedidos.js
node tests-js/tombstone-queue-harness.js
```

Resultado nesta entrega: **75 testes OK** (55 anteriores + 20 novos),
`node --check` limpo nos JS alterados e harness da fila com 5
cenários OK (dedupe/envio/ack, servidor antigo sem ack, rejeitada
permanece, 409 espúrio limpa, sem deleções o campo não vai).
A migração 0005 é testada em SQLite isolado a partir de schema
pré-Etapa 3 com dados (downgrade → dado legado → upgrade 2× →
backfill conferido → segunda loja com mesmo id sincroniza). Não foi
testada em PostgreSQL/Neon real.

## Como aplicar em produção (com segurança)

Ordem importa: **backup → migração → backend → frontend**.

1. **Backup antes de tudo** (Etapa 2): `POST /api/admin/backup` por
   loja e guarde o documento fora do servidor
   (`GET /api/admin/backups/<id>`). Confira `table_counts`.
2. **Janela**: a migração é aditiva (2 colunas anuláveis + backfill +
   índice único por tabela + 1 tabela nova), mas o índice único e o
   backfill tomam lock breve de escrita nas 8 tabelas. Em loja
   pequena é segundos; faça fora do horário de pico mesmo assim.
3. **Migração**: `flask db upgrade` (revisão
   `0005_store_identity_tombstones`). Idempotente: rodar de novo é
   no-op. Validação pós-migração (somente leitura):
   ```sql
   SELECT count(*) FROM products WHERE external_id IS NULL;  -- 0
   SELECT count(*) FROM sync_tombstones;                    -- 0 no início
   ```
   (repita a primeira nas outras 7 tabelas, se quiser).
4. **Backend novo** sobe em seguida. Backend antigo rodando sobre o
   schema novo também funciona (colunas novas são ignoradas; linhas
   que ele criar nascem com `external_id` NULL e são adotadas depois),
   mas **não** aplique o frontend novo antes do backend: as deleções
   seriam ignoradas pelo servidor antigo e ficariam na fila (sem
   perda, mas sem propagar até o backend subir).
5. **Frontend novo** por último (PWA: force atualização do service
   worker/cache nos caixas).
6. **Smoke test** numa loja de teste ou com registro descartável:
   criar produto, sincronizar, excluir, sincronizar, conferir que
   some do CRUD (`GET /api/products`) e que reenviar snapshot antigo
   não o traz de volta; conferir `deletions_applied` na resposta.

**Rollback**: frontend e backend podem voltar às versões anteriores
sem tocar no banco (colunas/tabela novas são ignoradas pelo código
antigo; deleções já aplicadas ficam como soft-delete — o código
antigo volta a enxergar essas linhas nas leituras, porque não filtra
`deleted_at`, e um snapshot antigo pode ressuscitá-las no
relacional). O downgrade da migração (`flask db downgrade`) apaga
`sync_tombstones` e as colunas novas: só rode com backup recente e
ciente de que os tombstones se perdem. Restauração de backup segue o
fluxo da Etapa 2 (dry-run → `confirm="RESTAURAR"` → backup
pré-restauração automático).

## Limites e riscos conhecidos

- **Sem desfazer exclusão do mesmo id** (decisão): recriar gera id
  novo. Exclusão acidental de cliente anonimiza os dados pessoais —
  não há como recuperar nome/CPF pelo sistema (só por backup anterior
  à exclusão, e a restauração preserva a deleção posterior; seria
  preciso recadastrar manualmente a partir do documento).
- **Histórico antigo retém dado**: versões anteriores em
  `store_state_history` (retenção 30) e backups antigos ainda contêm
  o registro excluído/anonimizado até expirarem. Expurgo de histórico
  para LGPD é processo à parte, não feito aqui.
- **Payload de vendas** pode conter nome do cliente embutido
  (`raw_data` da venda): a anonimização cobre o cadastro e o payload
  atual das seções, não reescreve vendas históricas.
- **Operador excluindo produto/fornecedor**: a deleção fica na fila
  daquele dispositivo até um admin sincronizar do mesmo aparelho; se
  isso nunca acontecer, o registro continua ativo no servidor (a UI
  local já o removeu). É o preço de manter o cadastro protegido.
- **Multi-aba**: a fila usa read-modify-write em `localStorage`, como
  o dirty atual; abas simultâneas podem se sobrescrever (limite já
  conhecido, sem lock). Deleção feita deslogado entra na fila sem
  loja e é enviada para a loja do próximo login.
- **Cotação legada sem id** (hash determinístico `snap-...`): o
  tombstone bloqueia a normalização, mas o expurgo do payload não a
  identifica (sem id no registro) — ela pode continuar visível na
  seção `priceHistory` do snapshot, fora do relacional.
- `backend/schema.sql` continua sendo referência legada (revisão
  antiga); a fonte de verdade do schema são as migrações 0001–0005.
- Estoque continua absoluto no snapshot e fidelidade continua sem
  ledger no frontend — são as próximas etapas do plano, não esta.
