"""Polymarket 下单预览与提交服务。

默认只做订单簿预览；真实交易必须显式打开环境变量开关。
"""
import json
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_UP
from typing import Any, Dict, List, Optional

import requests

from src.utils.config import config
from src.utils.database import Database
from webapp.services.user_positions import record_submitted_order, schedule_order_reconcile
from webapp.settings import (
    POLYMARKET_PRIVATE_KEY,
    POLYMARKET_TRADING_ENABLED,
    POLYMARKET_WALLET_ADDRESS,
)


class TradingError(Exception):
    """可展示给前端的交易错误。"""


def _decimal(value: Any, name: str) -> Decimal:
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError):
        raise TradingError(f"{name}必须是数字")
    if not d.is_finite():
        raise TradingError(f"{name}必须是有效数字")
    return d


def _optional_decimal(value: Any) -> Optional[Decimal]:
    if value is None or value == "":
        return None
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError):
        return None
    return d if d.is_finite() else None


def _float(value: Optional[Decimal]) -> Optional[float]:
    if value is None:
        return None
    return float(value)


def _round_price(value: Decimal, tick_size: Decimal) -> Decimal:
    if tick_size <= 0:
        return value
    units = (value / tick_size).to_integral_value(rounding=ROUND_DOWN)
    return units * tick_size


def _ceil_price(value: Decimal, tick_size: Decimal) -> Decimal:
    if tick_size <= 0:
        return value
    units = (value / tick_size).to_integral_value(rounding=ROUND_UP)
    return units * tick_size


def _is_tick_aligned(value: Decimal, tick_size: Decimal) -> bool:
    if tick_size <= 0:
        return True
    rounded = _round_price(value, tick_size)
    return abs(value - rounded) <= Decimal("0.000000001")


def _serialize_response(resp: Any) -> Dict[str, Any]:
    if resp is None:
        return {}
    if isinstance(resp, dict):
        return resp
    for attr in ("model_dump", "dict"):
        fn = getattr(resp, attr, None)
        if callable(fn):
            try:
                data = fn()
                return data if isinstance(data, dict) else {"value": data}
            except Exception:
                pass
    try:
        return json.loads(json.dumps(resp, default=str))
    except Exception:
        return {"value": str(resp)}


def _pick_order_id(data: Dict[str, Any]) -> str:
    for key in ("order_id", "orderID", "orderId", "id"):
        value = data.get(key)
        if value:
            return str(value)
    nested = data.get("order") if isinstance(data.get("order"), dict) else {}
    for key in ("id", "order_id", "orderId"):
        value = nested.get(key)
        if value:
            return str(value)
    return ""


class PolymarketTradingService:
    """封装订单预览、校验和提交。"""

    def __init__(self, db: Optional[Database] = None):
        self.db = db or Database()
        self.clob_base_url = config["apis"]["py"]["clob_base_url"].rstrip("/")

    def fetch_book(self, token_id: str) -> Dict[str, Any]:
        resp = requests.get(
            f"{self.clob_base_url}/book",
            params={"token_id": token_id},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else {}

    def preview_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        token_id = str(payload.get("token_id") or payload.get("asset") or "").strip()
        if not token_id:
            raise TradingError("缺少 tokenId，无法下单")

        side = str(payload.get("side") or "BUY").strip().upper()
        if side not in ("BUY", "SELL"):
            raise TradingError("下单方向无效")

        order_kind = str(payload.get("order_kind") or "limit").strip().lower()
        if order_kind not in ("limit", "market"):
            raise TradingError("订单类型无效")

        current_price = _optional_decimal(payload.get("current_price"))
        if current_price is not None and (current_price < Decimal("0.01") or current_price > Decimal("0.993")):
            raise TradingError("当前价格小于 0.01 或大于 0.993，市场可能已结束，禁止下单")

        amount = None
        sell_size = None
        if side == "BUY":
            amount = _decimal(payload.get("amount_usdc"), "投入金额")
            if amount <= 0:
                raise TradingError("投入金额必须大于 0")
        else:
            sell_size = _decimal(payload.get("size") or payload.get("sell_size"), "卖出份额")
            if sell_size <= 0:
                raise TradingError("卖出份额必须大于 0")

        book = self.fetch_book(token_id)
        bids = self._parse_levels(book.get("bids"), reverse=True)
        asks = self._parse_levels(book.get("asks"))
        best_bid = bids[0]["price"] if bids else None
        best_ask = asks[0]["price"] if asks else None
        tick_size = (
            _optional_decimal(book.get("tick_size"))
            or _optional_decimal(book.get("tickSize"))
            or _optional_decimal(book.get("minimum_tick_size"))
            or Decimal("0.01")
        )
        min_order_size = (
            _optional_decimal(book.get("min_order_size"))
            or _optional_decimal(book.get("minOrderSize"))
            or _optional_decimal(book.get("minimum_order_size"))
            or Decimal("0")
        )
        neg_risk = bool(book.get("neg_risk") or book.get("negRisk"))

        result = {
            "token_id": token_id,
            "side": side,
            "order_kind": order_kind,
            "order_type": "GTC" if order_kind == "limit" else "FAK",
            "amount_usdc": _float(amount),
            "price": None,
            "size": None,
            "estimated_price": None,
            "max_price": None,
            "min_price": None,
            "best_bid": _float(best_bid),
            "best_ask": _float(best_ask),
            "tick_size": _float(tick_size),
            "min_order_size": _float(min_order_size),
            "neg_risk": neg_risk,
            "warnings": [],
            "valid": True,
        }

        if order_kind == "limit":
            price = _optional_decimal(payload.get("price")) or current_price
            if price is None:
                raise TradingError("现价单需要价格")
            if price <= 0 or price >= 1:
                raise TradingError("价格必须大于 0 且小于 1")
            if not _is_tick_aligned(price, tick_size):
                aligned = _round_price(price, tick_size)
                raise TradingError(f"价格不符合步长 {tick_size}，可使用 {aligned}")
            size = amount / price if side == "BUY" else sell_size
            amount_value = amount if side == "BUY" else size * price
            if min_order_size > 0 and size < min_order_size:
                raise TradingError(f"预计份额小于最小下单量 {min_order_size}")
            result.update({
                "amount_usdc": _float(amount_value),
                "price": _float(price),
                "size": _float(size),
                "estimated_price": _float(price),
            })
            if side == "BUY" and best_ask is not None and price < best_ask:
                result["warnings"].append("现价低于当前卖一价，可能不会立即成交")
            if side == "SELL" and best_bid is not None and price > best_bid:
                result["warnings"].append("限价高于当前买一价，可能不会立即成交")
        else:
            slippage_pct = _optional_decimal(payload.get("slippage_pct")) or Decimal("1.2")
            if slippage_pct < 0 or slippage_pct > 100:
                raise TradingError("滑点必须在 0 到 100 之间")
            execution_type = str(payload.get("execution_type") or "FAK").upper()
            if execution_type not in ("FAK", "FOK"):
                raise TradingError("市价单执行类型只支持 FAK 或 FOK")
            if side == "BUY":
                fill = self._estimate_market_buy(amount, asks)
                if not fill.get("enough_liquidity"):
                    raise TradingError("订单簿流动性不足，无法按当前金额估算市价单")
                size = fill["size"]
                estimated_price = fill["estimated_price"]
                max_price = fill["worst_price"] * (Decimal("1") + slippage_pct / Decimal("100"))
                max_price = min(max_price, Decimal("0.999"))
                max_price = _ceil_price(max_price, tick_size)
                amount_value = amount
                result["max_price"] = _float(max_price)
            else:
                fill = self._estimate_market_sell(sell_size, bids)
                if not fill.get("enough_liquidity"):
                    raise TradingError("订单簿流动性不足，无法按当前份额估算卖出")
                size = sell_size
                estimated_price = fill["estimated_price"]
                min_price = fill["worst_price"] * (Decimal("1") - slippage_pct / Decimal("100"))
                min_price = max(min_price, Decimal("0.001"))
                min_price = _round_price(min_price, tick_size)
                amount_value = fill["proceeds"]
                result["min_price"] = _float(min_price)
            if min_order_size > 0 and size < min_order_size:
                raise TradingError(f"预计份额小于最小下单量 {min_order_size}")
            result.update({
                "order_type": execution_type,
                "amount_usdc": _float(amount_value),
                "size": _float(size),
                "estimated_price": _float(estimated_price),
                "slippage_pct": _float(slippage_pct),
            })

        return result

    @staticmethod
    def _parse_levels(levels: Any, reverse: bool = False) -> List[Dict[str, Decimal]]:
        parsed = []
        for level in levels or []:
            try:
                price = Decimal(str(level.get("price")))
                size = Decimal(str(level.get("size")))
            except Exception:
                continue
            if price > 0 and size > 0:
                parsed.append({"price": price, "size": size})
        parsed.sort(key=lambda x: x["price"], reverse=reverse)
        return parsed

    @staticmethod
    def _estimate_market_buy(amount: Decimal, asks: List[Dict[str, Decimal]]) -> Dict[str, Any]:
        remain = amount
        got_size = Decimal("0")
        spent = Decimal("0")
        for level in asks:
            price = level["price"]
            size = level["size"]
            level_value = price * size
            if level_value <= remain:
                got_size += size
                spent += level_value
                remain -= level_value
                worst_price = price
            else:
                partial_size = remain / price
                got_size += partial_size
                spent += remain
                remain = Decimal("0")
                worst_price = price
                break
        return {
            "enough_liquidity": remain <= Decimal("0.000001") and got_size > 0,
            "size": got_size,
            "spent": spent,
            "worst_price": worst_price if got_size > 0 else None,
            "estimated_price": spent / got_size if got_size > 0 else None,
        }

    @staticmethod
    def _estimate_market_sell(size_to_sell: Decimal, bids: List[Dict[str, Decimal]]) -> Dict[str, Any]:
        remain = size_to_sell
        sold_size = Decimal("0")
        proceeds = Decimal("0")
        worst_price = None
        for level in bids:
            price = level["price"]
            size = level["size"]
            if size <= remain:
                sold_size += size
                proceeds += price * size
                remain -= size
                worst_price = price
            else:
                sold_size += remain
                proceeds += price * remain
                worst_price = price
                remain = Decimal("0")
                break
        return {
            "enough_liquidity": remain <= Decimal("0.000001") and sold_size > 0,
            "size": sold_size,
            "proceeds": proceeds,
            "worst_price": worst_price if sold_size > 0 else None,
            "estimated_price": proceeds / sold_size if sold_size > 0 else None,
        }

    def place_order(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        preview = self.preview_order(payload)
        if not bool(payload.get("confirm")):
            raise TradingError("请先确认下单风险")

        record = {
            "market_title": payload.get("market_title", "") or "",
            "outcome": payload.get("outcome", "") or "",
            "token_id": preview["token_id"],
            "side": preview["side"],
            "order_kind": preview["order_kind"],
            "order_type": preview["order_type"],
            "amount_usdc": preview["amount_usdc"],
            "price": preview.get("price") or preview.get("max_price") or preview.get("min_price"),
            "size": preview.get("size"),
            "request_data": {
                "market_title": payload.get("market_title", "") or "",
                "outcome": payload.get("outcome", "") or "",
                "token_id": preview["token_id"],
                "side": preview["side"],
                "order_kind": preview["order_kind"],
                "amount_usdc": preview["amount_usdc"],
                "price": preview.get("price"),
                "max_price": preview.get("max_price"),
                "min_price": preview.get("min_price"),
                "size": preview.get("size"),
            },
        }

        if not POLYMARKET_TRADING_ENABLED:
            record.update({"status": "rejected", "error_msg": "交易未启用"})
            attempt_id = self.db.insert_polymarket_order_attempt(record)
            raise TradingError(f"交易未启用，已记录审计 #{attempt_id}")

        if not POLYMARKET_PRIVATE_KEY or not POLYMARKET_WALLET_ADDRESS:
            record.update({"status": "rejected", "error_msg": "交易密钥或钱包地址未配置"})
            self.db.insert_polymarket_order_attempt(record)
            raise TradingError("交易密钥或钱包地址未配置")

        try:
            response = self._submit_with_clob_sdk(preview)
            response_data = _serialize_response(response)
            order_id = _pick_order_id(response_data)
            response_ok = response_data.get("ok")
            error_msg = response_data.get("error") or response_data.get("error_msg") or response_data.get("message") or ""
            if response_ok is False:
                record.update({
                    "status": "rejected",
                    "order_id": order_id,
                    "error_msg": str(error_msg or "交易所拒绝订单"),
                    "response_data": response_data,
                })
                attempt_id = self.db.insert_polymarket_order_attempt(record)
                raise TradingError(f"交易所拒绝订单，已记录审计 #{attempt_id}: {record['error_msg']}")
            record.update({
                "status": "submitted",
                "order_id": order_id,
                "response_data": response_data,
            })
            attempt_id = self.db.insert_polymarket_order_attempt(record)
            local_trade = record_submitted_order(
                self.db,
                attempt_id=attempt_id,
                payload=payload,
                preview=preview,
                response_data={**response_data, "order_id": order_id},
            )
            schedule_order_reconcile()
            return {
                "attempt_id": attempt_id,
                "local_trade": local_trade,
                "order_id": order_id,
                "response": response_data,
                "preview": preview,
            }
        except TradingError:
            raise
        except Exception as exc:
            record.update({
                "status": "failed",
                "error_msg": str(exc),
                "response_data": {"error": str(exc)},
            })
            self.db.insert_polymarket_order_attempt(record)
            raise

    def _submit_with_clob_sdk(self, preview: Dict[str, Any]) -> Any:
        """Use py-clob-client-v2 for signed order submission."""
        try:
            from py_clob_client_v2 import MarketOrderArgs, OrderArgs, OrderType, PartialCreateOrderOptions, Side
            from webapp.services.clob_auth import get_level_2_clob_client_v2
        except ImportError as exc:
            raise TradingError(
                "服务端要求最新订单版本，请先安装 py-clob-client-v2："
                "python3 -m pip install --upgrade py-clob-client-v2；"
                f"当前导入失败: {exc}"
            )
        except Exception as exc:
            raise TradingError(f"py-clob-client-v2 导入失败: {exc}")

        try:
            client = get_level_2_clob_client_v2()
            options = PartialCreateOrderOptions(
                tick_size=str(preview.get("tick_size") or "0.01"),
                neg_risk=bool(preview.get("neg_risk")),
            )
            if preview["order_kind"] == "limit":
                sdk_side = Side.SELL if preview["side"] == "SELL" else Side.BUY
                return client.create_and_post_order(
                    OrderArgs(
                        token_id=preview["token_id"],
                        price=float(preview["price"]),
                        size=float(preview["size"]),
                        side=sdk_side,
                    ),
                    options=options,
                )

            order_type = str(preview.get("order_type") or OrderType.FAK).upper()
            if order_type not in (OrderType.FAK, OrderType.FOK):
                order_type = OrderType.FAK
            sdk_side = Side.SELL if preview["side"] == "SELL" else Side.BUY
            return client.create_and_post_market_order(
                MarketOrderArgs(
                    token_id=preview["token_id"],
                    amount=float(preview["size"] if preview["side"] == "SELL" else preview["amount_usdc"]),
                    side=sdk_side,
                    price=float(preview.get("min_price") if preview["side"] == "SELL" else preview.get("max_price")),
                    order_type=order_type,
                ),
                options=options,
            )
        except TradingError:
            raise
        except ValueError as exc:
            raise TradingError(str(exc))
        except Exception as exc:
            raise TradingError(f"py-clob-client-v2 下单失败: {exc}")
