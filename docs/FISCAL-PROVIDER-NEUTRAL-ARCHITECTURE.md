# Arquitetura do módulo fiscal — provider-neutral

## Objetivo e limites

O módulo fiscal do GST-MARKET-PROJECT deve operar como um bounded context independente. A primeira entrega cobre a fundação e a integração futura de NF-e (modelo 55) e NFC-e (modelo 65), sem acoplar regras fiscais ao núcleo de vendas, estoque ou financeiro.

**Estado inicial obrigatório:** módulo desativado por padrão; emissão desativada por padrão; nenhum documento transmitido automaticamente. A ativação exige configuração explícita por ambiente e estabelecimento, credenciais válidas e aprovação operacional.

Este documento é arquitetural. Não cria tabelas, migrations, rotas de emissão, chamadas externas ou alterações no banco de produção.

## Princípios

1. **Isolamento multi-tenant:** toda configuração, documento, evento e arquivo pertence a um `store_id`. Toda leitura ou mutação valida o tenant no servidor; nunca confiar em `store_id` enviado pelo cliente sem autorização.
2. **Contrato interno estável:** domínio fiscal não conhece endpoints, tokens ou formatos proprietários do provedor.
3. **Sem emissão implícita:** uma venda concluída não emite nota automaticamente nesta fase. A emissão futura será uma ação explícita, com política configurável.
4. **Idempotência e reconciliação:** cada intenção de emissão recebe uma referência interna única. Timeout não autoriza reenvio cego; primeiro consultar o provedor por referência/chave externa e reconciliar.
5. **Auditoria imutável:** registrar ator, tenant, operação, horário, estado anterior/novo, referência externa e resultado, sem gravar tokens ou certificados em logs.
6. **Segredos fora do banco operacional:** tokens e senhas devem vir de secret manager/variáveis protegidas; certificado A1 e senha devem ter armazenamento cifrado e acesso restrito, nunca em texto puro ou no repositório.
7. **Fail closed:** provedor indisponível, configuração incompleta ou feature flag desligada bloqueia emissão sem afetar operações não fiscais.
8. **Conformidade por versão:** regras legais, leiautes, prazos e particularidades estaduais devem ser versionados e validados com contador/consultoria fiscal antes de produção.

## Componentes propostos

### Domínio

- `FiscalConfiguration`: estabelecimento emissor, CNPJ, IE, UF, ambiente, modelo habilitado, série, regime/parametrização tributária e estado de ativação. Segredos não ficam em campos de texto comuns.
- `FiscalDocument`: intenção e ciclo de vida do documento; `store_id`, modelo, referência interna, venda de origem, série/número quando aplicável, chave de acesso, status, protocolo, timestamps e referência do provedor.
- `FiscalEvent`: histórico de autorização, rejeição, cancelamento, carta de correção (quando aplicável), contingência e reconciliação.
- `FiscalArtifact`: metadados e localização protegida de XML autorizado, XML de envio, protocolo e DANFE/espelho. Preferir object storage privado; banco guarda metadados e checksum.
- `FiscalAudit`: trilha de auditoria das ações humanas e sistêmicas.
- `FiscalOutbox` (quando necessário): fila transacional para intenções de emissão e processamento de callbacks, com deduplicação e retentativas controladas.

### Camada de aplicação

- `FiscalService`: valida pré-condições, autorização, idempotência e transições de estado.
- `FiscalProvider`: interface/porta independente do fornecedor.
- Adaptadores concretos, inicialmente um único provedor escolhido após validação comercial e técnica.
- `FiscalWebhookService`: valida assinatura/autenticidade, persiste evento recebido e responde rapidamente; processamento ocorre depois, com deduplicação.
- `FiscalReconciliationJob`: reconcilia documentos em processamento ou com callback perdido sem repetir emissão às cegas.

## Contrato mínimo do adaptador

O adaptador deve expor operações normalizadas equivalentes a:

- `validate_configuration()`
- `issue(document, idempotency_reference)`
- `get_status(provider_reference)`
- `cancel(provider_reference, reason)`
- `get_xml(provider_reference)`
- `get_printable_document(provider_reference)`
- `health_check()`

Operações não suportadas por um fornecedor devem retornar capacidade explicitamente não suportada; não simular sucesso. NF-e e NFC-e terão políticas distintas de processamento e contingência.

## Máquina de estados interna

Estados sugeridos:

`draft → validated → queued → processing → authorized`

Estados alternativos:

- `rejected`: rejeição fiscal; guardar código e mensagem saneada.
- `cancel_pending → cancelled`: cancelamento solicitado e confirmado.
- `contingency`: emissão em contingência, com reconciliação posterior.
- `unknown`: resultado inconclusivo após timeout; exige consulta antes de qualquer nova tentativa.
- `error`: falha técnica não recuperável sem intervenção.

A resposta HTTP do provedor ou o aceite da requisição não deve ser confundido com autorização fiscal. Só marcar `authorized` após confirmação verificável e protocolo/chave correspondente.

## Segurança e isolamento

- JWT e autorização por papel, com privilégio administrativo específico para configuração fiscal.
- Verificação de propriedade do estabelecimento em cada endpoint e tarefa assíncrona.
- Webhooks: validar assinatura conforme o mecanismo documentado pelo provedor; não confiar apenas em IP ou payload.
- Deduplicar notificações usando identificador do evento e/ou hash do payload.
- Redigir logs: nunca registrar certificado, senha, token, XML completo ou dados pessoais desnecessários.
- Restringir download de XML/DANFE ao tenant e aos papéis autorizados; URLs temporárias para objetos privados.
- Rate limit, timeout, circuit breaker e retentativa exponencial apenas para falhas transitórias.
- Métricas sem dados sensíveis: taxa de autorização/rejeição, latência, backlog e idade de documentos pendentes.

## Integração com o núcleo

A venda permanece fonte de dados comerciais. O módulo fiscal recebe um snapshot fiscal explícito da venda, contendo itens, quantidades, valores, descontos, destinatário e dados do estabelecimento no momento da emissão. Não deve recalcular ou alterar estoque, pagamentos ou liquidação.

A relação com a venda é por referência e tenant. Falha fiscal não desfaz uma venda já confirmada nem altera lançamentos financeiros automaticamente. Qualquer política de bloqueio comercial exige decisão de produto separada.

## Feature flags e ativação em etapas

- `FISCAL_MODULE_ENABLED=false` por padrão.
- `FISCAL_EMISSION_ENABLED=false` por padrão e independente da flag do módulo.
- Ambiente inicial `homologation`; produção só após checklist e autorização explícita.
- Configuração por estabelecimento, sem ativação global acidental.
- Menu/rotas fiscais só aparecem quando o módulo está habilitado e o usuário autorizado.

## Requisitos de homologação antes da produção

1. Confirmar com o provedor e com assessoria fiscal os fluxos de NF-e e NFC-e aplicáveis à UF/IE e as regras vigentes em 2027, inclusive autorização síncrona quando exigida.
2. Testar autorização, rejeição, cancelamento, numeração, contingência, indisponibilidade SEFAZ, timeout, webhook duplicado e webhook fora de ordem.
3. Validar certificado A1, validade, renovação e revogação de acesso.
4. Comparar XML autorizado, protocolo e DANFE com os dados fiscais da venda.
5. Testar isolamento entre lojas e impedir acesso cruzado por ID previsível.
6. Testar recuperação após restart/deploy e reconciliação de documentos pendentes.
7. Aprovação formal do responsável fiscal/contábil antes de habilitar produção.

## Critérios para seleção do provedor

Avaliar em prova de conceito:

- NF-e síncrona quando legalmente exigida e NFC-e síncrona;
- cobertura das UFs e contingência aplicável;
- modelo de multi-CNPJ/estabelecimentos e termos para SaaS multi-tenant;
- webhooks assinados, reentrega e identificador de evento;
- idempotência/referência de emissão e consulta após timeout;
- disponibilidade de XML, protocolo e DANFE e prazo contratual de retenção;
- gestão segura do certificado A1;
- suporte, SLA, onboarding e canal de incidentes;
- custo total por volume, CNPJ, documento adicional, armazenamento e recursos extras;
- portabilidade dos documentos e plano de saída do fornecedor.

## Decisão preliminar de fornecedor

Focus NFe e NFE.io permanecem candidatos. A documentação pública indica suporte a NF-e/NFC-e e APIs REST em ambos. A Focus documenta emissão NFC-e síncrona e NF-e assíncrona por padrão, com opção síncrona condicionada a estado/configuração. A NFE.io documenta fluxos assíncronos e modo síncrono de NFC-e, além de webhook e idempotência no tratamento de eventos.

A escolha fica pendente de prova de conceito e confirmação comercial por escrito sobre:
- autorização síncrona de NF-e conforme exigência regulatória de 2027;
- suporte a operação SaaS multi-tenant com CNPJs dos lojistas;
- preço por CNPJ/documento para o volume esperado do GST;
- retenção, exportação e portabilidade dos XMLs;
- SLA e suporte para incidentes fiscais.

**Não selecionar ou ativar um fornecedor apenas com base nesta documentação pública.**

## Referências oficiais consultadas

- Focus NFe — introdução: https://doc.focusnfe.com.br/reference/introducao
- Focus NFe — operações NF-e: https://doc.focusnfe.com.br/docs/operacoes-disponiveis-na-api
- Focus NFe — operações NFC-e: https://doc.focusnfe.com.br/docs/nfce-operacoes-disponiveis-na-api
- Focus NFe — ambientes: https://doc.focusnfe.com.br/reference/ambiente
- Focus NFe — preços: https://focusnfe.com.br/precos/
- NFE.io — introdução REST API: https://nfe.io/docs/rest-api/
- NFE.io — arquitetura NF-e/NFC-e: https://nfe.io/docs/emissao-nfe-nfce-arquitetura/
- NFE.io — resiliência, idempotência e contingência: https://nfe.io/docs/emissao-nfe-nfce-processamento-resiliencia-e-contingencia/
- NFE.io — preços NF-e: https://nfe.io/precos/emissao-nfe/
- NFE.io — preços NFC-e: https://nfe.io/precos/emissao-nfce/
