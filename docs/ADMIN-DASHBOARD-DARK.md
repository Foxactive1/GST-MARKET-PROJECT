# Auditoria e evolução do painel administrativo

Branch de trabalho: `feat/admin-dashboard-dark`  
Base: `main`  
Escopo: painel administrativo completo, identidade visual dark e preservação dos dados.

## Alterações desta etapa

- Novo módulo `js/modules/admin-dashboard.js`, carregado após o dashboard legado para substituir sua implementação sem remover o arquivo original.
- Novo stylesheet `css/admin-dark.css`, com identidade dark para navegação, painéis, tabelas, formulários, modais e alertas administrativos.
- O tema dark é aplicado como padrão apenas quando o navegador ainda não possui preferência salva. O controle de tema existente continua disponível.
- Dashboard com KPIs de faturamento do período, vendas do dia, ticket médio, estoque em atenção, gráfico com períodos de 7 dias/30 dias/12 meses, listas operacionais e estado de conectividade/sincronização.
- Escape de conteúdo textual dinâmico no HTML do dashboard.
- Indicadores financeiros excluem explicitamente estados cancelados, estornados, recusados e pendentes; vendas legadas sem status continuam contabilizadas.
- Datas aceitam `date`, `sold_at`, `soldAt`, `created_at`, `createdAt` e `data`.
- O dashboard usa o snapshot local autenticado e não realiza gravações.

## Contratos frontend/backend verificados

| Recurso | Contrato | Uso |
|---|---|---|
| Saúde | `GET /api/health` | Verifica disponibilidade da API e conexão com banco |
| Autenticação | `GET /api/auth/me` | Sessão JWT restaurada pelo módulo de autenticação |
| Snapshot | `PUT /api/sync/snapshot` | Sincronização com versão otimista e proteção contra conflito |
| Preços | `/api/prices/*` e `/api/price-search` | Inteligência de preços já existente |

O cliente `js/api-client.js` expõe `request`, `getSyncStatus`, `isConfigured` e o estado de sincronização. O backend define `/api/health` e o endpoint de snapshot autenticado. O dashboard utiliza somente esses contratos já existentes.

## Limites e pontos que exigem etapa própria

- Não foi identificada uma rota de pagamentos Asaas no contrato/documentação do backend consultado nesta auditoria. Não exibir dados de cobrança nem simular conciliação até que exista contrato de pagamentos documentado e testado.
- Faturamento do dashboard é calculado a partir do snapshot local autenticado; não representa conciliação financeira bancária.
- Margem e lucro não são exibidos como KPIs enquanto custo, impostos, taxas, devoluções e cancelamentos não estiverem reconciliados em uma fonte confiável.
- O ranking de produtos usa o campo legado `sold`; sua substituição por agregação de itens de venda relacionais requer endpoint analítico dedicado.
- As demais telas administrativas recebem a camada visual dark global. A revisão funcional e de acessibilidade de cada módulo deve seguir em etapas, sem alterar contratos de gravação ou regras de negócio.

## Proteção de dados e implantação

- Nenhuma migração SQL, exclusão, reset de tabelas ou alteração de schema foi executada.
- Nenhuma chamada de escrita ao Neon foi feita por esta alteração.
- A branch não altera `main` e não deve ser implantada em produção antes da validação manual e automatizada.
- Validar em navegador desktop e mobile: login admin, navegação entre módulos, alternância de tema, gráfico, conexão API, modo offline e comportamento de conflito.
- Executar a suíte backend existente em ambiente de teste isolado; nunca apontar testes destrutivos para o Neon de produção.

## Próximas etapas recomendadas

1. Revisar visual e responsividade de Estoque, Clientes, Fornecedores, Relatórios, Fidelidade, Pedidos e Inteligência de Preços.
2. Criar contratos analíticos read-only para KPIs relacionais, com escopo por loja e autorização admin.
3. Especificar separadamente integração Asaas, eventos/webhooks e conciliação, caso seja necessária neste produto.
4. Adicionar testes de contrato e smoke tests do dashboard antes de abrir a PR para revisão final.
