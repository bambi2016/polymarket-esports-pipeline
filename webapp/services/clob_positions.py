"""Polymarket positions fetched directly from the Data API."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List

import requests

from src.utils.config import config

POSITIONS_API_TIMEOUT_SECONDS = 10
POSITIONS_LIMIT = 50
POSITIONS_SIZE_THRESHOLD = ".1"


def _decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        amount = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, AttributeError, ValueError):
        return None
    return amount if amount.is_finite() else None


def _float(value: Decimal | None) -> float | None:
    if value is None:
        return None
    return float(value)


def _normalize_wallet(value: Any) -> str:
    return str(value or "").strip()


def positions_api_url() -> str:
    return str(config["apis"]["py"]["data_base_url"]).rstrip("/") + "/positions"


def _positions_value(rows: List[Dict[str, Any]]) -> float:
    total = Decimal("0")
    for row in rows:
        amount = _decimal(row.get("currentValue") or row.get("current_value") or row.get("value"))
        if amount is not None:
            total += amount
    return _float(total) or 0.0


def fetch_data_api_positions(wallet: str) -> Dict[str, Any]:
    """Fetch current wallet positions using Polymarket's positions Data API."""
    wallet = _normalize_wallet(wallet)
    if not wallet.startswith("0x"):
        raise ValueError("钱包地址格式无效")

    params = {
        "user": wallet,
        "sizeThreshold": POSITIONS_SIZE_THRESHOLD,
        "limit": POSITIONS_LIMIT,
        "offset": 0,
        "sortBy": "CURRENT",
        "sortDirection": "DESC",
        "redeemable":"false"
    }
    response = requests.get(
        positions_api_url(),
        params=params,
        timeout=POSITIONS_API_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    payload = response.json()

    rows = payload if isinstance(payload, list) else payload.get("data", [])
    positions = [row for row in rows if isinstance(row, dict)]
    return {
        "positions": positions,
        "positions_value_usdc": _positions_value(positions),
        "trades_count": 0,
        "positions_limited": len(positions) >= POSITIONS_LIMIT,
    }
