"""Local user position and trade history helpers."""

from __future__ import annotations

import time
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

from src.utils.database import Database
from webapp.services.clob_auth import get_level_2_clob_client_v2, missing_base_config
from webapp.services.clob_positions import fetch_data_api_positions
from webapp.settings import DB_PATH, POLYMARKET_WALLET_ADDRESS


def _pick(data: Dict[str, Any], keys: List[str], default: Any = "") -> Any:
    for key in keys:
        value = data.get(key)
        if value is not None and str(value).strip() != "":
            return value
    return default


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(str(value).replace(",", ""))
    except Exception:
        return default


def _order_price(preview: Dict[str, Any]) -> float:
    return _to_float(
        preview.get("price")
        or preview.get("max_price")
        or preview.get("min_price")
        or preview.get("estimated_price")
        or 0
    )


def record_submitted_order(
    db: Database,
    attempt_id: int,
    payload: Dict[str, Any],
    preview: Dict[str, Any],
    response_data: Dict[str, Any],
) -> Dict[str, Any]:
    """Write a successful local order into trade history and rebuild positions."""
    side = str(preview.get("side") or payload.get("side") or "BUY").upper()
    price = _order_price(preview)
    size = _to_float(preview.get("size"))
    amount_usdc = _to_float(preview.get("amount_usdc"))
    if side == "SELL" and amount_usdc <= 0:
        amount_usdc = size * price
    order_id = str(
        response_data.get("order_id")
        or response_data.get("orderID")
        or response_data.get("orderId")
        or response_data.get("id")
        or ""
    )
    trade = {
        "source_uid": f"local:{attempt_id}",
        "order_attempt_id": attempt_id,
        "order_id": order_id,
        "token_id": preview.get("token_id") or payload.get("token_id") or "",
        "market_title": payload.get("market_title") or "",
        "outcome": payload.get("outcome") or "",
        "side": side,
        "order_kind": preview.get("order_kind") or payload.get("order_kind") or "",
        "order_type": preview.get("order_type") or "",
        "price": price,
        "size": size,
        "amount_usdc": amount_usdc,
        "status": "pending_confirm",
        "raw_data": {
            "payload": payload,
            "preview": preview,
            "response": response_data,
        },
    }
    result = db.upsert_polymarket_user_trade(trade)
    db.rebuild_polymarket_user_positions()
    return result


def schedule_order_reconcile(delay_seconds: int = 180) -> None:
    """Run one delayed trade sync after an order submission for optimistic rows."""
    def run_once() -> None:
        try:
            sync_user_trades(max_pages=2)
        except Exception as exc:
            print(f"Delayed user trade reconcile failed: {exc}")

    timer = threading.Timer(delay_seconds, run_once)
    timer.daemon = True
    timer.start()


def _normalize_clob_trade(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    token_id = str(_pick(row, [
        "asset_id", "asset", "token_id", "tokenId", "maker_asset_id", "taker_asset_id"
    ])).strip()
    if not token_id:
        return None
    price = _to_float(_pick(row, ["price", "avg_price", "average_price"]))
    size = _to_float(_pick(row, ["size", "matched_amount", "shares", "amount"]))
    side = str(_pick(row, ["side", "trader_side", "maker_side", "taker_side"], "BUY")).upper()
    if side not in ("BUY", "SELL"):
        side = "BUY" if side in ("BID", "MAKER") else "SELL" if side in ("ASK",) else "BUY"
    amount_usdc = _to_float(_pick(row, ["amount_usdc", "usdc_amount", "notional", "value"]))
    if amount_usdc <= 0:
        amount_usdc = price * size
    trade_id = str(_pick(row, ["id", "trade_id", "tradeId", "transaction_hash", "transactionHash"])).strip()
    order_id = str(_pick(row, ["order_id", "orderID", "orderId", "order_hash", "orderHash"])).strip()
    created_at = str(_pick(row, ["created_at", "createdAt", "timestamp", "time"], "")).strip()
    if created_at.isdigit():
        ts = int(created_at)
        if ts > 10_000_000_000:
            ts = ts // 1000
        created_at = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
    elif not created_at:
        created_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    source_uid = f"trade:{trade_id}" if trade_id else (
        f"sync:{order_id}:{token_id}:{side}:{price}:{size}:{created_at}"
    )
    return {
        "source_uid": source_uid,
        "order_id": order_id,
        "trade_id": trade_id,
        "token_id": token_id,
        "market_title": str(_pick(row, ["market_title", "market", "title", "question"], "")),
        "outcome": str(_pick(row, ["outcome", "outcome_name", "asset_name"], "")),
        "side": side,
        "order_kind": str(_pick(row, ["order_kind", "orderKind"], "sync")),
        "order_type": str(_pick(row, ["order_type", "type"], "")),
        "price": price,
        "size": size,
        "amount_usdc": amount_usdc,
        "status": "confirmed",
        "confirmed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "created_at": created_at,
        "raw_data": row,
    }


def refresh_local_position_prices(db: Database) -> Dict[str, Any]:
    wallet = (POLYMARKET_WALLET_ADDRESS or "").strip()
    if not wallet.startswith("0x"):
        return {"status": "skipped", "updated": 0, "msg": "未配置钱包地址"}
    payload = fetch_data_api_positions(wallet)
    updated = db.update_user_position_market_values(payload.get("positions") or [])
    return {
        "status": "ok",
        "updated": updated,
        "positions_value_usdc": payload.get("positions_value_usdc") or 0.0,
        "msg": "",
    }


def sync_user_trades(db_path: str | None = None, max_pages: int = 5) -> Dict[str, Any]:
    """Sync wallet trades from CLOB and reconcile pending local orders."""
    db = Database(db_path or DB_PATH)
    missing = missing_base_config()
    if missing:
        return {
            "status": "warning",
            "synced": 0,
            "positions": db.rebuild_polymarket_user_positions(),
            "msg": "CLOB 交易同步需要配置：" + "、".join(missing),
        }
    try:
        from py_clob_client_v2 import TradeParams
    except Exception as exc:
        return {"status": "warning", "synced": 0, "msg": f"CLOB V2 客户端不可用：{exc}"}

    wallet = (POLYMARKET_WALLET_ADDRESS or "").strip()
    client = get_level_2_clob_client_v2()
    params = TradeParams(maker_address=wallet)
    next_cursor = None
    synced = 0
    rows_seen = 0
    for _ in range(max_pages):
        if next_cursor:
            data = client.get_trades_paginated(params, next_cursor=next_cursor)
        else:
            data = client.get_trades_paginated(params)
        if isinstance(data, list):
            rows = data
            next_cursor = None
        else:
            rows = data.get("data") or data.get("trades") or data.get("items") or []
            next_cursor = data.get("next_cursor") or data.get("nextCursor") or data.get("next")
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            rows_seen += 1
            trade = _normalize_clob_trade(row)
            if not trade:
                continue
            result = db.upsert_polymarket_user_trade(trade)
            if result.get("inserted") or result.get("updated_pending"):
                synced += 1
        if not next_cursor or str(next_cursor).upper() in ("END", "LTE="):
            break
        time.sleep(0.05)

    unconfirmed = db.mark_due_user_trades_unconfirmed()
    positions = db.rebuild_polymarket_user_positions()
    price_msg = ""
    try:
        refresh_local_position_prices(db)
    except Exception as exc:
        price_msg = f"；价格刷新失败：{exc}"
    return {
        "status": "ok",
        "synced": synced,
        "rows_seen": rows_seen,
        "unconfirmed": unconfirmed,
        "positions": positions,
        "msg": f"交易同步完成，处理 {rows_seen} 条{price_msg}",
    }
