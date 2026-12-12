"""Histórico de gastos por sala, gravado em disco (data/spend.json).

O registro da sala em curso é regravado a cada poucos segundos, então derrubar o
servidor no meio não perde a conta.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

PATH = Path(__file__).parent.parent / "data" / "spend.json"

# USD por 1M tokens (entrada, saída) — diretor
DIRECTOR_PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}


def director_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    price_in, price_out = DIRECTOR_PRICES.get(model, (0.0, 0.0))
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


def load() -> list[dict]:
    try:
        return json.loads(PATH.read_text())
    except (OSError, ValueError):
        return []


def upsert(record: dict) -> None:
    """Grava (ou atualiza, pelo id) o registro de uma sala."""
    records = [r for r in load() if r.get("id") != record["id"]]
    records.append(record)
    records.sort(key=lambda r: r.get("started_at", 0))
    PATH.parent.mkdir(exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(records, ensure_ascii=False, indent=1))
    tmp.replace(PATH)


def summary(limit: int = 30) -> dict:
    records = load()
    today = time.strftime("%Y-%m-%d")
    total = sum(r.get("total_usd", 0) for r in records)
    day = sum(
        r.get("total_usd", 0)
        for r in records
        if time.strftime("%Y-%m-%d", time.localtime(r.get("started_at", 0))) == today
    )
    return {
        "total_usd": round(total, 3),
        "today_usd": round(day, 3),
        "minutes": round(sum(r.get("minutes", 0) for r in records), 1),
        "count": len(records),
        "sessions": records[-limit:][::-1],
    }
