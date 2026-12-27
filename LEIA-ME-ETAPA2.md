# GST Market — Etapa 2: backup JSONB versionado

Entrega para revisão (2026-12-16). **Nada foi publicado em produção.**
Contém Etapa 1 (sync offline → relacional) + Etapa 2 (backup versionado).

## O que mudou

### Novas tabelas (migração aditiva `0004_backup_tables`)
- `store_state_history` — uma cópia do snapshot da PWA por versão aceita,
  com `checksum_sha256`, origem (`snapshot`/`state`/`restore`), usuário e
  dispositivo. Gravada na mesma transação do sync e do `PUT /api/state`.
  Retenção: últimas 30 versões por loja.
- `store_backups` — documento JSONB versionado (`schema_version=1`) com a
  exportação completa das tabelas da loja, contagem e checksum por tabela
  e checksum global.

### Novo módulo `backend/backup.py`
- Exporta **todas** as tabelas relacionais da loja: stores, users (**sem
  `password_hash`**), categories, suppliers, clients, products, inventory,
  cashier_sessions, sales, sale_items, stock_movements, fidelity_config,
  fidelity_transactions, purchase_orders, purchase_order_items,
  price_history, store_state. (`store_backups`/`store_state_history` ficam
  fora: backup dentro de backup recursaria.)
- Decimal/date/datetime/UUID/bytes são codificados com tag de tipo e
  voltam ao tipo original na restauração, sem perda de precisão.
- Validação completa antes de restaurar: schema, conjunto de tabelas,
  contagens, checksum por tabela e global, loja de destino e ausência de
  `password_hash`. Documento adulterado é rejeitado (422).
- Restauração substitui os dados da loja em uma transação e confere as
  contagens finais; divergência reverte tudo.
- Usuários restaurados voltam com senha travada (placeholder) e precisam
  redefinir a senha — hash nunca viaja no backup.

### Endpoints novos (somente admin, JWT existente)
- `POST /api/admin/backup` — cria backup completo da loja (201, metadados)
- `GET /api/admin/backups` — lista backups (metadados)
- `GET /api/admin/backups/<id>` — documento completo (guardar fora do servidor)
- `POST /api/admin/backups/<id>/restore` — **dry-run por padrão** (relata
  diferenças, não altera nada). Aplicar exige
  `{"dry_run": false, "confirm": "RESTAURAR"}` e gera antes um backup do
  estado atual (`source="pre-restore"`), na mesma transação.
- `GET /api/admin/state-history` — versões do snapshot (metadados)

## Como rodar os testes

```bash
pip install -r requirements.txt
python -m unittest backend.tests.test_api backend.tests.test_backup
```

Resultado nesta entrega: **40 testes passando** (30 da Etapa 1 + 10 novos
da Etapa 2), em SQLite em memória. A restauração foi validada restaurando
o backup exportado num segundo banco isolado e vazio, conferindo contagens
e amostras (preço Decimal, datas, usuário com senha travada).

## Como usar com segurança

1. Rode a migração (`flask db upgrade`) — ela é aditiva e idempotente.
2. Crie um backup: `POST /api/admin/backup` e baixe o documento com
   `GET /api/admin/backups/<id>` para guardar fora do servidor.
3. Antes de restaurar qualquer backup, rode o dry-run e confira o `diff`.
4. Só então aplique com `confirm="RESTAURAR"`. O backup `pre-restore`
   gerado automaticamente é o caminho de volta.
5. Após restaurar, redefina as senhas dos usuários.

## O que NÃO fazer

- **Não restaure em produção sem dry-run e sem backup externo baixado.**
- Não edite o documento JSONB na mão: qualquer alteração quebra o checksum
  e a restauração é recusada (é proposital).
- Não rode o downgrade da migração `0004` sem cópia externa dos backups:
  ele apaga `store_backups` e `store_state_history`.
- Backup guardado só no mesmo banco não protege contra perda do banco:
  baixe o documento periodicamente.
