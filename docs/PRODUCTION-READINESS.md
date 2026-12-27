# GST Market — Plano de prontidão para produção

Atualizado em 27/12/2026. Este documento separa o que está implementado no repositório do que ainda precisa ser comprovado em ambiente real.

## Regras de segurança da mudança

- Não alterar diretamente a branch `main` durante a estabilização.
- Não executar migrações, SQL destrutivo, resets ou restaurações no Neon de produção a partir de uma rotina automatizada de CI.
- Não incluir credenciais, tokens, dumps de produção ou dados pessoais reais em commits e fixtures.
- Toda alteração de esquema deve ter migração aditiva, teste em banco isolado e plano de rollback/recuperação revisado.
- O deploy só pode ser considerado aprovado após backup externo verificável e smoke tests com usuários de homologação.

## Estado confirmado no código

- [x] API Flask com JWT e isolamento de consultas por `store_id`.
- [x] Escrita do snapshot via `PUT /api/sync/snapshot`.
- [x] Leitura de estado via `GET /api/state`; escrita legada `PUT /api/state` descontinuada (410).
- [x] Histórico versionado de snapshots e backup relacional.
- [x] Tombstones e soft-delete para exclusões propagadas.
- [x] Gestão básica de usuários, senha temporária e troca obrigatória.
- [x] Testes automatizados Python e CI GitHub Actions.
- [x] Harness JavaScript de regras puras do editor de estoque; ligado à CI nesta branch.

## Pendências que exigem execução/observação no ambiente

- [ ] Confirmar revisão aplicada no Neon com `flask --app backend.wsgi:app db current`; conferir se as revisões 0004, 0005 e 0006 foram aplicadas. Não presumir que merge/deploy executou migrações.
- [ ] Exportar backup do Neon para fora do serviço e validar checksum/possibilidade de leitura.
- [ ] Confirmar variáveis Render: `DATABASE_URL` pooled, `SECRET_KEY`, `JWT_SECRET_KEY`, `CORS_ORIGINS`, `APP_ENV=production`, `TRUST_PROXY_HEADERS=1`.
- [ ] Confirmar que a origem CORS corresponde exatamente ao domínio publicado.
- [ ] Testar login admin/operador, senha temporária, troca de senha, desativação e acesso negado.
- [ ] Testar duas sessões/dispositivos editando a mesma loja; conflito 409 deve preservar dados locais e exigir reconciliação.
- [ ] Testar exclusão offline e confirmar tombstone no segundo dispositivo; testar que snapshot antigo não ressuscita registro.
- [ ] Validar backup e restauração primeiro em banco isolado, incluindo backup pré-restore.
- [ ] Executar smoke tests de estoque, PDV, clientes, fornecedores, compras, fidelidade e inteligência de preços.
- [ ] Homologar em navegador real Android e desktop; CI sintática não substitui teste E2E.
- [ ] Planejar endpoint transacional para movimentações de estoque: entrada, saída, perda, ajuste, ator, motivo, timestamp e idempotência. Atualmente o histórico de movimentações do módulo de estoque permanece local e não deve ser tratado como auditoria central.

## Critério de liberação

A release só recebe status **GO** quando todas as pendências de ambiente acima estiverem marcadas com evidência (log/resultado sem segredo, print sanitizado ou relatório). Se não houver acesso ao Render/Neon, o status permanece **BLOCKED — validação operacional pendente**.

## Sequência recomendada

1. Backup externo e verificação.
2. Revisão de configuração e revisão Alembic atual.
3. Deploy do backend em janela de baixo movimento, observando logs de migração.
4. Verificação de health, autenticação e sincronização.
5. Deploy do frontend.
6. Smoke tests com usuários de homologação.
7. Monitoramento e decisão de liberação.

## Recuperação

Não fazer downgrade automático como primeira resposta a uma falha. Preservar logs, estado local e backup externo; identificar a migração/contrato afetado; restaurar em ambiente isolado e só então executar procedimento de recuperação aprovado.
