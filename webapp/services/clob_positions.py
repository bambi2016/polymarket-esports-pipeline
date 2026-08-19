"""Realtime Polymarket positions built from authenticated CLOB trades."""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Tuple

from webapp.services.clob_auth import get_level_2_clob_client

BEIJING_TZ = timezone(timedelta(hours=8))
POSITION_EPSILON = Decimal("0.000001")
CLOB_INITIAL_CURSOR = "MA=="
CLOB_END_CURSOR = "LTE="
MAX_TRADE_PAGES = 8
MAX_POSITION_ROWS = 120


def _decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError, ValueError):
        return None
    return amount if amount.is_finite() else None


def _float(value: Decimal | None) -> float | None:
    if value is None:
        return None
    return float(value)


def _first_text(data: Dict[str, Any], keys: Tuple[str, ...]) -> str:
    for key in keys:
        value = data.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _normalize_wallet(value: Any) -> str:
    return str(value or "").strip().lower()


def _parse_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        if raw.isdigit():
            ts = int(raw)
            if ts > 10_000_000_000:
                ts = ts / 1000
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        normalized = raw.replace("Z", "+00:00")
        if normalized.endswith("+00"):
            normalized += ":00"
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _format_beijing_time(value: Any) -> str:
    dt = _parse_datetime(value)
    if not dt:
        return ""
    return dt.astimezone(BEIJING_TZ).strftime("%Y-%m-%d %H:%M")


def _event_status(current_price: Decimal | None, start_time: Any, closed: Any = None) -> str:
    if closed is True or (current_price is not None and current_price < Decimal("0.01")):
        return "已结束"
    start_dt = _parse_datetime(start_time)
    if not start_dt:
        return "-"
    now = datetime.now(timezone.utc)
    return "未开始" if now < start_dt else "进行中"


def _trade_status_ok(trade: Dict[str, Any]) -> bool:
    status = str(trade.get("status") or trade.get("state") or "").strip().upper()
    return status == "" or "CONFIRMED" in status or "MATCHED" in status or status == "MINED"


def _trade_size(trade: Dict[str, Any]) -> Decimal | None:
    for key in ("size", "matched_amount", "matchedAmount", "amount", "quantity"):
        value = _decimal(trade.get(key))
        if value is not None:
            return value
    return None


def _trade_price(trade: Dict[str, Any]) -> Decimal | None:
    for key in ("price", "matched_price", "matchedPrice"):
        value = _decimal(trade.get(key))
        if value is not None:
            return value
    return None


def _trade_asset_id(trade: Dict[str, Any]) -> str:
    return _first_text(trade, ("asset_id", "assetId", "token_id", "tokenId", "asset"))


def _trade_market_id(trade: Dict[str, Any]) -> str:
    return _first_text(trade, ("market", "condition_id", "conditionId"))


def _opposite_side(side: str) -> str:
    side = side.upper()
    if side == "BUY":
        return "SELL"
    if side == "SELL":
        return "BUY"
    return side


def _maker_order_side_for_wallet(trade: Dict[str, Any], wallet: str) -> Tuple[str, str, Decimal | None, Decimal | None]:
    maker_orders = trade.get("maker_orders") or trade.get("makerOrders") or []
    if not isinstance(maker_orders, list):
        return "", "", None, None

    for order in maker_orders:
        if not isinstance(order, dict):
            continue
        order_wallet = _normalize_wallet(
            order.get("maker_address")
            or order.get("makerAddress")
            or order.get("owner")
            or order.get("address")
        )
        if order_wallet != wallet:
            continue
        asset_id = _first_text(order, ("asset_id", "assetId", "token_id", "tokenId", "asset"))
        side = _first_text(order, ("side",))
        size = _trade_size(order) or _trade_size(trade)
        price = _trade_price(order) or _trade_price(trade)
        if asset_id or side:
            return asset_id, side.upper(), size, price
    return "", "", None, None


def _trade_side_for_wallet(trade: Dict[str, Any], wallet: str) -> Tuple[str, str, Decimal | None, Decimal | None]:
    side = _first_text(trade, ("side",)).upper()
    trader_side = _first_text(trade, ("trader_side", "traderSide", "type")).upper()
    if trader_side == "MAKER":
        asset_id, maker_side, size, price = _maker_order_side_for_wallet(trade, wallet)
        if maker_side:
            return asset_id or _trade_asset_id(trade), maker_side, size, price
        side = _opposite_side(side)
    return _trade_asset_id(trade), side, _trade_size(trade), _trade_price(trade)


def _apply_buy(position: Dict[str, Any], size: Decimal, price: Decimal) -> None:
    position["size"] += size
    position["cost_basis"] += size * price
    position["total_bought"] += size


def _apply_sell(position: Dict[str, Any], size: Decimal) -> None:
    current_size = position["size"]
    if current_size <= 0:
        return
    sell_size = min(size, current_size)
    avg_cost = position["cost_basis"] / current_size if current_size > 0 else Decimal("0")
    position["size"] -= sell_size
    position["cost_basis"] -= avg_cost * sell_size
    if position["size"] <= POSITION_EPSILON:
        position["size"] = Decimal("0")
        position["cost_basis"] = Decimal("0")


def _aggregate_trades(trades: List[Dict[str, Any]], wallet: str) -> Dict[str, Dict[str, Any]]:
    wallet = _normalize_wallet(wallet)
    positions: Dict[str, Dict[str, Any]] = {}

    for trade in trades or []:
        if not isinstance(trade, dict) or not _trade_status_ok(trade):
            continue
        asset_id, side, size, price = _trade_side_for_wallet(trade, wallet)
        if not asset_id or side not in ("BUY", "SELL") or size is None or price is None:
            continue
        if size <= 0 or price <= 0:
            continue

        pos = positions.setdefault(
            asset_id,
            {
                "asset": asset_id,
                "market": _trade_market_id(trade),
                "outcome": _first_text(trade, ("outcome", "outcomeName", "name")),
                "title": _first_text(trade, ("title", "question", "market_title", "marketTitle")),
                "slug": _first_text(trade, ("slug", "market_slug", "marketSlug")),
                "size": Decimal("0"),
                "cost_basis": Decimal("0"),
                "total_bought": Decimal("0"),
            },
        )
        if not pos.get("market"):
            pos["market"] = _trade_market_id(trade)
        if not pos.get("outcome"):
            pos["outcome"] = _first_text(trade, ("outcome", "outcomeName", "name"))
        if not pos.get("title"):
            pos["title"] = _first_text(trade, ("title", "question", "market_title", "marketTitle"))
        if not pos.get("slug"):
            pos["slug"] = _first_text(trade, ("slug", "market_slug", "marketSlug"))

        if side == "BUY":
            _apply_buy(pos, size, price)
        else:
            _apply_sell(pos, size)

    return {asset_id: pos for asset_id, pos in positions.items() if pos["size"] > POSITION_EPSILON}


def _extract_price(data: Any) -> Decimal | None:
    if isinstance(data, dict):
        for key in ("mid", "midpoint", "price", "last_trade_price", "lastTradePrice"):
            value = _decimal(data.get(key))
            if value is not None:
                return value
    return _decimal(data)


def _fetch_current_price(client: Any, asset_id: str) -> Decimal | None:
    attempts = (
        lambda: client.get_midpoint(asset_id),
        lambda: client.get_price(asset_id, "SELL"),
        lambda: client.get_price(asset_id, "BUY"),
        lambda: client.get_last_trade_price(asset_id),
    )
    for fn in attempts:
        try:
            price = _extract_price(fn())
            if price is not None and price >= 0:
                return price
        except Exception:
            continue
    return None


def _market_tokens(market_meta: Dict[str, Any]) -> List[Dict[str, Any]]:
    for key in ("tokens", "outcomes", "assets"):
        value = market_meta.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _enrich_market_meta(client: Any, pos: Dict[str, Any], current_price: Decimal | None) -> Dict[str, Any]:
    market_id = str(pos.get("market") or "").strip()
    market_meta: Dict[str, Any] = {}
    if market_id:
        try:
            raw_meta = client.get_market(market_id)
            if isinstance(raw_meta, dict):
                market_meta = raw_meta
        except Exception as exc:
            print(f"Fetch CLOB market meta failed: {market_id} {exc}")

    token_meta = {}
    asset_id = str(pos.get("asset") or "")
    for token in _market_tokens(market_meta):
        token_id = _first_text(token, ("token_id", "tokenId", "asset_id", "assetId", "id"))
        if token_id == asset_id:
            token_meta = token
            break

    title = (
        pos.get("title")
        or _first_text(market_meta, ("question", "title", "description", "market", "condition_id"))
        or market_id
        or asset_id
    )
    outcome = (
        pos.get("outcome")
        or _first_text(token_meta, ("outcome", "name", "ticker"))
        or _first_text(market_meta, ("outcome", "name"))
        or "-"
    )
    slug = pos.get("slug") or _first_text(market_meta, ("slug", "market_slug", "marketSlug"))
    event_start_raw = _first_text(
        market_meta,
        (
            "eventStartTime",
            "event_start_time",
            "gameStartTime",
            "game_start_time",
            "startDate",
            "start_date",
            "start_time",
            "startTime",
            "endDate",
        ),
    )
    closed = market_meta.get("closed") or market_meta.get("archived") or market_meta.get("resolved")

    return {
        "title": title,
        "outcome": outcome,
        "slug": slug,
        "eventStartTime": _format_beijing_time(event_start_raw),
        "eventStatus": _event_status(current_price, event_start_raw, closed),
    }


def _trade_params(**kwargs: Any) -> Any:
    try:
        from py_clob_client_v2 import TradeParams
    except Exception as exc:
        raise ImportError(
            "CLOB V2 客户端未安装，无法获取实时成交并重建持仓："
            "python3 -m pip install --upgrade py-clob-client-v2"
        ) from exc
    return TradeParams(**kwargs)


def _trades_from_page(payload: Any) -> Tuple[List[Dict[str, Any]], str]:
    if isinstance(payload, dict):
        raw_rows = payload.get("trades") or payload.get("data") or []
        next_cursor = str(payload.get("next_cursor") or CLOB_END_CURSOR)
    else:
        raw_rows = payload if isinstance(payload, list) else []
        next_cursor = CLOB_END_CURSOR
    rows = [row for row in raw_rows if isinstance(row, dict)]
    return rows, next_cursor


def _fetch_trades_limited(
    client: Any,
    params: Any = None,
    max_pages: int = MAX_TRADE_PAGES,
) -> Tuple[List[Dict[str, Any]], bool]:
    """Fetch CLOB V2 trades with a hard page cap."""
    next_cursor = CLOB_INITIAL_CURSOR
    trades: List[Dict[str, Any]] = []

    for _ in range(max_pages):
        if hasattr(client, "get_trades_paginated"):
            payload = client.get_trades_paginated(params=params, next_cursor=next_cursor)
        else:
            payload = client.get_trades(
                params=params,
                next_cursor=next_cursor,
                only_first_page=True,
            )
        page_rows, page_cursor = _trades_from_page(payload)
        trades.extend(page_rows)
        if not page_cursor or page_cursor == CLOB_END_CURSOR or page_cursor == next_cursor:
            return trades, False
        next_cursor = page_cursor

    return trades, next_cursor != CLOB_END_CURSOR


def _fetch_wallet_trades(client: Any, wallet: str) -> Tuple[List[Dict[str, Any]], bool]:
    try:
        trades, limited = _fetch_trades_limited(client)
    except Exception:
        trades, limited = _fetch_trades_limited(client, _trade_params(maker_address=wallet))
    if not trades:
        trades, maker_limited = _fetch_trades_limited(client, _trade_params(maker_address=wallet))
        limited = limited or maker_limited
    return trades, limited


def fetch_realtime_positions(wallet: str) -> Dict[str, Any]:
    """Fetch current positions from CLOB trades and realtime token prices."""
    wallet = _normalize_wallet(wallet)
    client = get_level_2_clob_client()
    trades, trades_limited = _fetch_wallet_trades(client, wallet)

    aggregated = _aggregate_trades(trades, wallet)
    position_candidates = sorted(
        aggregated.values(),
        key=lambda item: item.get("cost_basis") or Decimal("0"),
        reverse=True,
    )
    positions_limited = len(position_candidates) > MAX_POSITION_ROWS
    rows: List[Dict[str, Any]] = []
    total_value = Decimal("0")

    for pos in position_candidates[:MAX_POSITION_ROWS]:
        asset_id = str(pos["asset"])
        size = pos["size"]
        cost_basis = pos["cost_basis"]
        avg_price = cost_basis / size if size > 0 else None
        current_price = _fetch_current_price(client, asset_id)
        current_value = size * current_price if current_price is not None else None
        if current_value is not None:
            total_value += current_value

        meta = _enrich_market_meta(client, pos, current_price)
        row = {
            "proxyWallet": wallet,
            "asset": asset_id,
            "conditionId": pos.get("market") or "",
            "size": _float(size),
            "avgPrice": _float(avg_price),
            "curPrice": _float(current_price),
            "totalBought": _float(size),
            "initialValue": _float(cost_basis),
            "currentValue": _float(current_value),
            "cashPnl": _float(current_value - cost_basis) if current_value is not None else None,
            "percentPnl": _float((current_price - avg_price) / avg_price * Decimal("100")) if current_price is not None and avg_price and avg_price > 0 else None,
            **meta,
        }
        rows.append(row)

    rows.sort(key=lambda item: item.get("currentValue") or 0, reverse=True)
    return {
        "positions": rows,
        "positions_value_usdc": _float(total_value),
        "trades_count": len(trades or []),
        "trades_limited": trades_limited,
        "positions_limited": positions_limited,
    }
