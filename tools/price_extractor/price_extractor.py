#!/usr/bin/env python3
"""GST Market Price Extractor: vision ETL for flyers, PDFs and shelf labels.

The model extracts candidate data; deterministic validation decides what can be
sent. The worker never writes to the database directly: it uses the authenticated
POST /api/prices/history contract.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

SOURCE_TYPES = {"own_store", "competitor", "supplier", "market_survey"}
MIN_PRICE, MAX_PRICE = Decimal("0.01"), Decimal("10000.00")
SIZE_RE = re.compile(r"(?:(\d+)\s*x\s*)?(\d+(?:[.,]\d+)?)\s*(kg|g|ml|l)\b", re.I)

SYSTEM_PROMPT = """Extraia produtos de encartes, folhetos e etiquetas de supermercados brasileiros.
Responda SOMENTE JSON: {"itens":[{"nome":"marca + produto + embalagem","descricao":null,
"preco":19.90,"unidade":"UN","ean":null,"promocao":false,"condicao":null,"confianca":0.0}]}.
Use o preço pago pelo cliente na unidade vendida. Não invente itens, EANs ou preços.
Se um dado estiver ilegível, omita o item ou use null. Registre condições da oferta."""

def parse_price(value):
    """Parse BRL OCR values without silently turning R$ 1.299 into R$ 1,30."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        text = str(value)
    else:
        text = re.sub(r"[^0-9,.-]", "", str(value).strip())
        if not text or text in {".", ",", "-", "-.", "-,"}:
            return None
        if "," in text and "." in text:
            # Brazilian notation: 1.299,90
            text = text.replace(".", "").replace(",", ".")
        elif "," in text:
            text = text.replace(",", ".")
        elif text.count(".") == 1:
            whole, fraction = text.split(".")
            # A lone dot followed by three digits is commonly a thousands mark
            # in Brazilian price labels (e.g. "1.299").
            if len(fraction) == 3 and whole.lstrip("-").isdigit() and len(whole.lstrip("-")) <= 3:
                text = whole + fraction
    try:
        result = Decimal(text).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None

def valid_ean(value):
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) not in (8, 12, 13, 14):
        return None
    body, check = digits[:-1], int(digits[-1])
    total = sum(int(d) * (3 if (len(body) - i) % 2 else 1) for i, d in enumerate(body))
    expected = (10 - total % 10) % 10
    return digits if check == expected else None

def pack_size(name):
    match = SIZE_RE.search(name or "")
    if not match:
        return None
    multiplier = int(match.group(1) or 1)
    amount = Decimal(match.group(2).replace(",", ".")) * multiplier
    unit = match.group(3).lower()
    if unit == "kg":
        return "mass", amount * 1000
    if unit == "g":
        return "mass", amount
    if unit == "l":
        return "volume", amount * 1000
    return "volume", amount

def unit_price(name, price):
    size = pack_size(name)
    if not size or size[1] <= 0:
        return None
    kind, amount = size
    return {"base": "kg" if kind == "mass" else "l",
            "value": float((Decimal(price) / amount * 1000).quantize(Decimal("0.01")))}

def normalize_item(raw):
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("nome") or "").strip()[:200]
    price = parse_price(raw.get("preco"))
    if len(name) < 2 or price is None or not (MIN_PRICE <= price <= MAX_PRICE):
        return None
    try:
        confidence = max(0.0, min(1.0, float(raw.get("confianca", 0.0))))
    except (TypeError, ValueError):
        confidence = 0.0
    promo_value = raw.get("promocao", False)
    promo = promo_value if isinstance(promo_value, bool) else str(promo_value).strip().lower() in {"1", "true", "sim", "yes"}
    return {
        "nome": name,
        "descricao": str(raw.get("descricao") or "").strip()[:500] or None,
        "preco": price,
        "unidade": str(raw.get("unidade") or "").strip().upper()[:20] or None,
        "ean": valid_ean(raw.get("ean")),
        "promocao": promo,
        "condicao": str(raw.get("condicao") or "").strip()[:160] or None,
        "confianca": confidence,
    }

def dedupe(items):
    seen, result = set(), []
    for item in items:
        key = (item["nome"].casefold(), str(item["preco"]), item.get("ean"))
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result

def stable_id(source, city, item, observed_at, source_type="competitor"):
    day = observed_at.date().isoformat()
    identity = "|".join((source_type, source.casefold(), (city or "").casefold(),
                         item["nome"].casefold(), str(item["preco"]), day))
    return "vision_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:40]

def build_entries(items, source, city, source_type, observed_at=None, model="unknown"):
    observed_at = observed_at or datetime.now(timezone.utc)
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=timezone.utc)
    entries = []
    for item in items:
        entries.append({
            "id": stable_id(source, city, item, observed_at, source_type),
            "productName": item["nome"],
            "price": float(item["preco"]),
            "source": source[:160],
            "sourceType": source_type,
            "observedCity": (city or "")[:80] or None,
            "date": observed_at.isoformat(),
            "description": item["descricao"],
            "unit": item["unidade"],
            "ean": item["ean"],
            "promo": item["promocao"],
            "condition": item["condicao"],
            "confidence": item["confianca"],
            "unitPrice": unit_price(item["nome"], item["preco"]),
            "extractor": f"vision:{model}",
        })
    return entries

def extract_json(text):
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise
        return json.loads(text[start:end + 1])

def load_images(path, dpi=160):
    from PIL import Image
    path = str(path)
    if path.lower().endswith(".pdf"):
        try:
            import fitz
        except ImportError as exc:
            raise RuntimeError("Para PDF instale o extra pymupdf.") from exc
        with fitz.open(path) as document:
            for page in document:
                pixmap = page.get_pixmap(dpi=dpi, alpha=False)
                yield Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
    else:
        with Image.open(path) as image:
            yield image.convert("RGB")

def split_tiles(image, rows=1, columns=1, overlap=0.06):
    if rows < 1 or columns < 1 or rows * columns > 16:
        raise ValueError("A divisão deve ter entre 1 e 16 trechos.")
    width, height = image.size
    tile_w, tile_h = width / columns, height / rows
    for row in range(rows):
        for col in range(columns):
            left = max(0, int(col * tile_w - tile_w * overlap))
            top = max(0, int(row * tile_h - tile_h * overlap))
            right = min(width, int((col + 1) * tile_w + tile_w * overlap))
            bottom = min(height, int((row + 1) * tile_h + tile_h * overlap))
            yield image.crop((left, top, right, bottom))

def image_data_url(image, max_side=1600):
    import PIL.Image
    image = image.copy()
    image.thumbnail((max_side, max_side))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=88, optimize=True)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return "data:image/jpeg;base64," + encoded

def call_vision(data_url, api_key, model, base_url=None, timeout=90):
    import requests
    base_url = (base_url or os.getenv("LLM_BASE_URL") or "https://api.groq.com/openai/v1").rstrip("/")
    payload = {
        "model": model, "temperature": 0, "max_tokens": 4096,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": [
                {"type": "text", "text": "Extraia os produtos e preços legíveis desta imagem."},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]},
        ],
    }
    for attempt in range(5):
        try:
            response = requests.post(
                f"{base_url}/chat/completions", json=payload,
                headers={"Authorization": f"Bearer {api_key}"}, timeout=timeout,
            )
        except requests.RequestException:
            if attempt == 4:
                raise
            time.sleep(min(2 ** attempt, 20))
            continue
        if response.status_code == 400 and "response_format" in response.text and "response_format" in payload:
            payload.pop("response_format")
            continue
        if response.status_code == 429 or response.status_code >= 500:
            if attempt == 4:
                response.raise_for_status()
            retry_after = response.headers.get("retry-after")
            try:
                delay = min(max(float(retry_after), 1), 60) if retry_after else min(2 ** (attempt + 1), 30)
            except ValueError:
                delay = min(2 ** (attempt + 1), 30)
            time.sleep(delay)
            continue
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        data = extract_json(content)
        return data.get("itens", []) if isinstance(data, dict) and isinstance(data.get("itens"), list) else []
    raise RuntimeError("Modelo de visão indisponível após cinco tentativas.")

def api_base():
    base = os.getenv("GST_API_BASE_URL", "").strip().rstrip("/")
    if not base:
        raise RuntimeError("Defina GST_API_BASE_URL no ambiente.")
    return base if base.endswith("/api") else base + "/api"

def login(base, username, password):
    import requests
    response = requests.post(f"{base}/auth/login",
                             json={"username": username, "password": password}, timeout=30)
    response.raise_for_status()
    token = response.json().get("access_token")
    if not token:
        raise RuntimeError("Login não retornou access_token.")
    return {"Authorization": f"Bearer {token}"}

def post_entries(base, headers, entries):
    import requests
    created = 0
    for offset in range(0, len(entries), 200):
        batch = entries[offset:offset + 200]
        response = requests.post(f"{base}/prices/history",
                                 json={"items": batch}, headers=headers, timeout=60)
        response.raise_for_status()
        payload = response.json()
        created += int(payload.get("created", 0))
    return created

def validate_upload_entries(entries):
    if not isinstance(entries, list) or not entries:
        raise ValueError("O arquivo não contém cotações em to_send.")
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ValueError(f"Registro {index} não é um objeto.")
        if not str(entry.get("productName") or "").strip():
            raise ValueError(f"Registro {index} sem productName.")
        price = parse_price(entry.get("price"))
        if price is None or not (MIN_PRICE <= price <= MAX_PRICE):
            raise ValueError(f"Registro {index} com preço inválido.")
        if entry.get("sourceType") not in SOURCE_TYPES:
            raise ValueError(f"Registro {index} com sourceType inválido.")
        if not str(entry.get("source") or "").strip():
            raise ValueError(f"Registro {index} sem origem.")
        if not str(entry.get("observedCity") or "").strip():
            raise ValueError(f"Registro {index} sem cidade.")
        if not str(entry.get("id") or "").strip():
            raise ValueError(f"Registro {index} sem ID idempotente.")
    return entries

def main(argv=None):
    parser = argparse.ArgumentParser(description="Extrai preços de encartes e etiquetas com IA de visão.")
    parser.add_argument("files", nargs="*", help="Arquivos JPG, PNG ou PDF.")
    parser.add_argument("--source", help="Nome do concorrente/loja observado.")
    parser.add_argument("--city", help="Cidade onde o preço foi observado.")
    parser.add_argument("--source-type", default="competitor", choices=sorted(SOURCE_TYPES))
    parser.add_argument("--tiles", default="1x1", help="Divisão LINHASxCOLUNAS, máximo 16 trechos.")
    parser.add_argument("--min-conf", type=float, default=0.75)
    parser.add_argument("--out", help="Arquivo JSON de saída.")
    parser.add_argument("--upload-json", help="Envia um JSON previamente extraído e revisado manualmente.")
    parser.add_argument("--dry-run", action="store_true", help="Compatibilidade: extração sem upload (padrão).")
    args = parser.parse_args(argv)

    # Upload is deliberately a separate operation so a person can inspect and
    # correct the generated JSON before anything reaches price_history.
    if args.upload_json:
        with open(args.upload_json, encoding="utf-8") as file:
            payload = json.load(file)
        entries = validate_upload_entries(payload.get("to_send") if isinstance(payload, dict) else None)
        base = api_base()
        headers = login(base, os.getenv("GST_USER", ""), os.getenv("GST_PASS", ""))
        created = post_entries(base, headers, entries)
        print(f"GST Market recebeu {created} novas cotações de {len(entries)} registros revisados.")
        return 0

    if not args.files:
        parser.error("Informe arquivos para extração ou use --upload-json.")
    if not args.source or not args.city:
        parser.error("--source e --city são obrigatórios na extração.")
    if not 0 <= args.min_conf <= 1:
        parser.error("--min-conf deve estar entre 0 e 1.")
    tile_match = re.fullmatch(r"(\\d+)x(\\d+)", args.tiles)
    if not tile_match:
        parser.error("--tiles deve usar LINHASxCOLUNAS.")
    rows, columns = map(int, tile_match.groups())
    if rows < 1 or columns < 1 or rows * columns > 16:
        parser.error("--tiles aceita no máximo 16 trechos.")

    api_key = os.getenv("LLM_API_KEY") or os.getenv("GROQ_API_KEY")
    model = os.getenv("LLM_MODEL") or os.getenv("GROQ_VISION_MODEL", "qwen/qwen3.8-27b")
    if not api_key:
        parser.error("Defina LLM_API_KEY ou GROQ_API_KEY.")

    extracted = []
    for filename in args.files:
        for page_number, page in enumerate(load_images(filename), 1):
            for tile_number, tile in enumerate(split_tiles(page, rows, columns), 1):
                print(f"{Path(filename).name}: página {page_number}, trecho {tile_number}", file=sys.stderr)
                raw_items = call_vision(image_data_url(tile), api_key, model)
                for raw in raw_items:
                    item = normalize_item(raw)
                    if item:
                        extracted.append(item)

    unique_items = dedupe(extracted)
    accepted = [item for item in unique_items if item["confianca"] >= args.min_conf]
    review = [item for item in unique_items if item["confianca"] < args.min_conf]
    observed_at = datetime.now(timezone.utc)
    entries = build_entries(accepted, args.source, args.city, args.source_type, observed_at, model)
    output = args.out or f"price_extraction_{observed_at:%Y%m%d_%H%M%S}.json"
    with open(output, "w", encoding="utf-8") as file:
        json.dump({
            "source": args.source, "city": args.city, "source_type": args.source_type,
            "observed_at": observed_at.isoformat(), "to_send": entries,
            "manual_review": [{**item, "preco": float(item["preco"])} for item in review],
        }, file, ensure_ascii=False, indent=2)
    print(f"{len(unique_items)} itens únicos; {len(accepted)} candidatos; {len(review)} para revisão.")
    print(f"Arquivo salvo: {output}")
    print("Nenhum dado foi enviado ao GST. Revise o JSON e use --upload-json após aprovação.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
