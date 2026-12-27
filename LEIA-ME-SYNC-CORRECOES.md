# GST Market — Correções pequenas da sincronização

Entrega para revisão (2026-12-16). **Nada foi publicado em produção.**
Contém Etapa 1 (sync offline → relacional) + Etapa 2 (backup versionado,
ver `LEIA-ME-ETAPA2.md`) + as correções pequenas da análise de sincronização
(`analise-sincronizacao-gst-market-2026-12-16.md`, itens 1–7 da tabela §7).
A correção estrutural de identidade multi-loja e deleções continua sendo a
**Etapa 3** — fora deste pacote, de propósito.

## O que mudou

### Frontend (`js/api-client.js`, `js/utils.js`, `js/utils-mask-patch.js`, `js/state.js`)
1. **Versão confirmada persistida** em `localStorage`
   (`gst_sync_confirmed_version`, com `storeId`): boot offline + edição usa a
   última versão confirmada como base, não `0` — mata o 409 garantido ao
   reconectar. Ao voltar a rede (`online`): sem edição pendente, busca
   `GET /api/state` e adota a versão do servidor **sem criar dirty**; com
   edição pendente, reenvia com a base congelada.
2. **UI de conflito 409**: modal em pt-BR com versão local × servidor e dois
   botões — "Baixar a versão do servidor (descarta alterações locais)" ou
   "Manter a minha versão (sobrescreve o servidor)". Não há mesclagem.
   Resolver por "local" envia o **estado atual** (inclui edições feitas
   durante o conflito) e o dirty só limpa após confirmação. O modal pode ser
   fechado para continuar vendendo; um banner fixo mantém o conflito visível
   com botão "Resolver conflito" e nenhum envio é feito até resolver.
3. **Retry + timeout**: timeout de 20 s (`AbortController`) no envio do
   snapshot e no `GET /api/state`; retry só em erro de rede/timeout/5xx
   (nunca 4xx/409), até 5 tentativas por ciclo com backoff ~1s/2s/4s/8s e
   jitter. Se a resposta de um envio confirmado se perdeu e o 409 trouxer
   estado remoto idêntico ao enviado, o cliente trata como confirmado e
   adota a versão do servidor, sem pedir escolha.
4. **IDs com UUID**: `crypto.randomUUID()` (fallbacks `getRandomValues` e
   `Math.random` no mesmo formato). Sem prefixo: UUID completo (36 chars).
   Com prefixo: até 3 chars + `-` + 32 hex = no máximo 36, cabendo nas PKs
   `String(36)` do backend. IDs antigos prefixados continuam válidos.

### Backend (`backend/__init__.py`)
5. **Validação 400/409 identificável** em vez de 500 genérico no sync:
   erro em pt-BR com `{error, code, section, record_id, field}`. Cobre
   inteiros inválidos (`points: "abc"`), booleanos em texto (`"false"` agora
   é `False`, não `True`), id maior que a PK, strings-chave maiores que a
   coluna, overflow de Decimal, negativos claramente inválidos (preço,
   pontos, custos) e duplicidades pré-checadas (CPF, código de fidelidade,
   CNPJ, número de pedido, código de produto → 409 identificando o registro).
   Rollback total mantido, inclusive versão e histórico do backup.
   Sinais ambíguos **não** são validados de propósito: estoque `qtd/sold`
   (negativo operacional), totais de venda (devolução), pontos de transação
   (resgate), saldos de caixa.
6. **`PUT /api/state` descontinuado (410 Gone)**: nenhum chamador no frontend;
   era a porta lateral que gravava só o snapshot sem normalizar. Autenticado
   recebe 410 com `code: STATE_PUT_DEPRECATED` apontando
   `PUT /api/sync/snapshot`; sem sessão, 401 como antes.
   **`GET /api/state` continua igual.**

### Testes (`backend/tests/test_sync_fixes.py`, 15 novos)
Conflito 409 do snapshot com estado remoto; reenvio idêntico e com alteração;
validação 400/409 identificando seção/registro/campo; `PUT /api/state` 410;
multi-loja documentando a **colisão atual de PK** (mesmo id local em duas
lojas → segunda recebe 500 com rollback; o teste deve ser invertido na
Etapa 3) e o contraponto de código/CPF iguais com ids distintos nas duas lojas.

## Como testar

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s backend/tests -v   # 55 testes
node --check js/api-client.js js/utils.js js/utils-mask-patch.js js/state.js
```

Testes usam SQLite em memória; nenhum banco real é acessado. Cenário manual
sugerido: abrir a PWA, desligar a rede, vender, religar — deve sincronizar
sem conflito; editar o mesmo estado em dois navegadores e sincronizar os dois
— o segundo deve ver o modal de conflito com as duas opções.

## Limites conhecidos (não resolvidos aqui)

- **Colisão de PK entre lojas** continua 500 (Etapa 3: identidade por loja).
- **Deleções não propagam** (Etapa 3: tombstones).
- **Multi-aba** sem lock: abas do mesmo navegador podem se sobrescrever.
- Número de pedido `PC-<ano>-<contagem+1>` ainda pode repetir após exclusão
  (agora o erro é 409 identificável, não 500).
- UI de conflito validada com DOM simulado, não em navegador real — confira
  visualmente o banner em tela pequena do PDV.
- Validação de sinal é conservadora; coerência de totais
  (subtotal − desconto = total) não é conferida.
