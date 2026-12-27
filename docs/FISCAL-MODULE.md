# Módulo Fiscal Opcional — GST-MARKET

## Objetivo

O módulo fiscal é um componente independente do núcleo de vendas, estoque e
financeiro. Sua preparação não transforma o GST-MARKET em emissor fiscal e
não altera os fluxos operacionais existentes.

## Estado inicial seguro

O módulo fica desabilitado por padrão:

```env
FISCAL_MODULE_ENABLED=false
FISCAL_EMISSION_ENABLED=false
FISCAL_ENVIRONMENT=homologation
FISCAL_PROVIDER=
```

Com `FISCAL_MODULE_ENABLED=false`, o Flask não registra o Blueprint fiscal;
por isso, as rotas fiscais retornam 404 e o restante da API não depende dele.
Não são exigidos certificados, credenciais de provedor ou comunicação com a
SEFAZ. Nenhuma migration ou tabela fiscal é criada nesta etapa.

## Primeiro incremento entregue

Quando explicitamente habilitado em ambiente controlado, existe apenas
`GET /api/fiscal/status`, protegido por JWT e restrito ao perfil admin da
loja. Ele informa que a integração ainda não foi implementada. Não há rotas
de emissão, cancelamento, inutilização, consulta ou transmissão de XML.

A emissão permanece bloqueada mesmo que `FISCAL_EMISSION_ENABLED=true`.
Essa variável é apenas uma trava futura; não existe implementação de emissão.

## Próximas etapas

1. Definir os documentos e operações fiscais exigidos pelo público-alvo.
2. Avaliar provedores fiscais e contrato de integração.
3. Modelar estabelecimentos, parâmetros fiscais e documentos com isolamento
   por loja, após definir o provedor e validar requisitos.
4. Implementar adaptador, certificado e armazenamento seguro de XML/protocolos.
5. Implementar homologação síncrona NF-e/NFC-e e regras estaduais aplicáveis.
6. Habilitar por estabelecimento com autorização administrativa e auditoria.

## Segurança e dados

Não armazene certificados, senhas ou tokens em tabelas de configuração
comuns, snapshots da PWA ou logs. Segredos devem permanecer no gerenciador de
segredos do ambiente/serviço fiscal. O módulo não deve alterar diretamente
estoque ou pagamento; deve consumir referências de venda e registrar o estado
fiscal em seu próprio domínio.
