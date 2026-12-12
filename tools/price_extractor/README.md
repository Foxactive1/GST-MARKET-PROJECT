# GST Market — Price Extractor

Worker independente para extrair candidatos a preços de encartes PDF, imagens e etiquetas usando um modelo de visão compatível com a API OpenAI (Groq por padrão). O modelo apenas propõe dados; o worker normaliza e valida antes de enviar.

## Compatibilidade com a API atual

Envia lotes de até 200 itens para `POST /api/prices/history`, usando os campos já aceitos pelo backend:

- `id`, `productName`, `price`, `source`, `sourceType`, `observedCity`, `date`
- metadados adicionais (`ean`, `unit`, `promo`, `condition`, `confidence`, `unitPrice`, `extractor`) ficam preservados em `raw_data`.

O backend atual exige JWT e perfil `admin` para gravar o histórico. Cada registro fica no escopo da loja do usuário autenticado. Não há conexão direta do worker com Neon e nenhuma migração SQL é necessária.

## Instalação

Na raiz do repositório:

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r tools/price_extractor/requirements.txt
```

## Configuração

Defina as variáveis no ambiente ou em um arquivo `.env` no diretório de execução:

```dotenv
GROQ_API_KEY=...
GROQ_VISION_MODEL=qwen/qwen3.8-27b
# Opcional: endpoint/modelo compatível com OpenAI
# LLM_BASE_URL=https://api.groq.com/openai/v1
# LLM_API_KEY=...
# LLM_MODEL=...

GST_API_BASE_URL=https://SEU-BACKEND.onrender.com/api
GST_USER=usuario_admin
GST_PASS=senha_admin
```

Nunca versione o `.env` nem coloque chaves no frontend.

## Uso

Somente extrair e gerar JSON, sem gravar no GST:

```bash
python tools/price_extractor/price_extractor.py encarte.pdf \
  --source "Mercado Exemplo" --city Franca --dry-run
```

Imagem grande em quatro trechos:

```bash
python tools/price_extractor/price_extractor.py etiqueta.jpg \
  --source "Concorrente Centro" --city Franca --tiles 2x2 --dry-run
```

Depois de revisar e corrigir manualmente o JSON gerado, envie somente o arquivo aprovado:

```bash
python tools/price_extractor/price_extractor.py encarte.pdf \
  --source "Mercado Exemplo" --city Franca --source-type competitor
```

Por padrão, confiança abaixo de 0.75 vai para `manual_review` e não entra em `to_send`. A extração nunca envia dados automaticamente. A única operação de gravação é `--upload-json`, que exige um arquivo previamente gerado e revisado por uma pessoa. O `--dry-run` é mantido por compatibilidade e também não chama o endpoint GST.

## Regras e limites

- Preços são convertidos para Decimal e arredondados para centavos.
- EAN é mantido somente quando o dígito verificador é válido.
- Embalagens (kg/g/l/ml) são normalizadas para preço por kg/l quando identificáveis.
- A deduplicação local considera nome, preço e EAN.
- O ID remoto é determinístico por loja concorrente, cidade, produto, preço e dia, permitindo reenvio idempotente no mesmo dia.
- Lotes respeitam o limite atual de 200 registros da API.
- O vínculo `productId` não é inferido neste primeiro incremento: o backend não oferece, no contrato auditado, uma rota pública documentada de catálogo para matching seguro. A cotação continua válida com `product_id` nulo e metadados preservados.
- Nenhuma tabela, migração, endpoint de produção ou integração do Mercado Livre é removida.

## Testes

```bash
python -m unittest discover -s tools/price_extractor/tests -v
```
