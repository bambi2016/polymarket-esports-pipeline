"""持仓管理页面与 CLOB 实时账户接口。"""

import traceback
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from webapp.services.clob_positions import fetch_realtime_positions
from webapp.services.clob_auth import get_level_2_clob_client, missing_base_config
from webapp.settings import (
    POLYMARKET_SIGNATURE_TYPE,
    POLYMARKET_WALLET_ADDRESS,
)

router = APIRouter(tags=["positions_management"])

templates = None


def init(_templates):
    global templates
    templates = _templates


def _decimal_or_none(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _normalize_usdc_amount(value: Any) -> float | None:
    amount = _decimal_or_none(value)
    if amount is None:
        return None
    if abs(amount) >= Decimal("1000000"):
        amount = amount / Decimal("1000000")
    return float(amount)


def _normalize_balance_allowance(data: Dict[str, Any]) -> Dict[str, Any]:
    balance = (
        data.get("balance")
        or data.get("collateral_balance")
        or data.get("collateralBalance")
        or data.get("cash")
    )
    allowance = data.get("allowance") or data.get("collateral_allowance") or data.get("collateralAllowance")
    return {
        "raw": data,
        "cash_usdc": _normalize_usdc_amount(balance),
        "allowance_usdc": _normalize_usdc_amount(allowance),
    }


def _fetch_clob_cash_balance() -> Dict[str, Any]:
    missing = missing_base_config()
    if missing:
        return {
            "status": "credentials_missing",
            "missing": missing,
            "cash_usdc": None,
            "allowance_usdc": None,
            "raw": {},
            "msg": "CLOB 实时余额需要配置：" + "、".join(missing),
        }

    from py_clob_client.clob_types import AssetType, BalanceAllowanceParams

    client = get_level_2_clob_client()
    params = BalanceAllowanceParams(
        asset_type=AssetType.COLLATERAL,
        signature_type=POLYMARKET_SIGNATURE_TYPE,
    )
    data = client.get_balance_allowance(params)
    normalized = _normalize_balance_allowance(data if isinstance(data, dict) else {})
    normalized.update({
        "status": "ok",
        "missing": [],
        "msg": "",
    })
    return normalized


@router.get("/positions-management", tags=["positions_management"])
async def positions_management_page(request: Request):
    """持仓管理页面。"""
    return templates.TemplateResponse(
        request=request,
        name="positions_management.html",
        context={"active_page": "positions_management"},
    )


@router.get("/api/positions-management/list", tags=["positions_management"])
def positions_management_list():
    """获取当前账号的实时余额和持仓管理状态。"""
    try:
        wallet = (POLYMARKET_WALLET_ADDRESS or "").strip().lower()
        if not wallet.startswith("0x"):
            return JSONResponse(
                status_code=400,
                content={"code": 1, "msg": "未配置 POLYMARKET_WALLET_ADDRESS，无法获取自己的持仓"},
            )

        try:
            balance = _fetch_clob_cash_balance()
        except Exception as balance_exc:
            print(f"Fetch CLOB balance failed: {balance_exc}")
            balance = {
                "cash_usdc": None,
                "allowance_usdc": None,
                "status": "error",
                "missing": [],
                "msg": f"CLOB 实时余额获取失败：{balance_exc}",
            }

        positions: List[Dict[str, Any]] = []
        positions_value = 0.0
        trades_count = 0
        positions_status = "error" if balance.get("status") == "error" else "ok"
        positions_msg = ""
        if balance.get("status") == "error":
            positions_msg = "CLOB 鉴权或网络请求失败，已跳过实时持仓聚合"
        else:
            try:
                realtime_positions = fetch_realtime_positions(wallet)
                positions = realtime_positions["positions"]
                positions_value = realtime_positions["positions_value_usdc"] or 0.0
                trades_count = realtime_positions.get("trades_count") or 0
                positions_status = "ok"
                positions_msg_parts = []
                if not positions:
                    positions_msg_parts.append(f"CLOB 成交记录已读取 {trades_count} 条，当前未聚合出生效持仓")
                if realtime_positions.get("trades_limited"):
                    positions_msg_parts.append("成交记录较多，为避免页面卡死，本次只读取前 8 页")
                if realtime_positions.get("positions_limited"):
                    positions_msg_parts.append("持仓数量较多，本次只展示成本最高的前 120 条")
                positions_msg = "；".join(positions_msg_parts)
            except Exception as pos_exc:
                print(f"Fetch CLOB positions failed: {pos_exc}")
                positions_status = "error"
                positions_msg = f"CLOB 实时持仓聚合失败：{pos_exc}"
        return {
            "code": 0,
            "data": {
                "wallet": wallet,
                "source": "clob",
                "balance": {
                    "cash_usdc": balance.get("cash_usdc"),
                    "allowance_usdc": balance.get("allowance_usdc"),
                    "positions_value_usdc": positions_value,
                    "total_value_usdc": (
                        (balance.get("cash_usdc") or 0.0) + positions_value
                        if balance.get("cash_usdc") is not None
                        else None
                    ),
                    "status": balance.get("status"),
                    "missing": balance.get("missing") or [],
                    "msg": balance.get("msg") or "",
                },
                "positions_status": positions_status,
                "positions_msg": positions_msg,
                "trades_count": trades_count,
                "positions": positions,
            },
        }
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(exc)})
