"""持仓管理页面与 CLOB 实时账户接口。"""

import asyncio
import traceback
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from webapp.services.clob_positions import fetch_data_api_positions
from webapp.services.clob_auth import (
    get_level_2_clob_client,
    missing_base_config,
)
from webapp.settings import POLYMARKET_SIGNATURE_TYPE, POLYMARKET_WALLET_ADDRESS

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

    try:
        from py_clob_client_v2 import AssetType, BalanceAllowanceParams
    except Exception as exc:
        raise ImportError(
            "CLOB V2 客户端未安装，无法获取实时余额："
            "python3 -m pip install --upgrade py-clob-client-v2"
        ) from exc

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
async def positions_management_list():
    """获取当前账号的实时余额和持仓管理状态。"""
    try:
        wallet = (POLYMARKET_WALLET_ADDRESS or "").strip()
        if not wallet.startswith("0x"):
            return JSONResponse(
                status_code=400,
                content={"code": 1, "msg": "未配置 POLYMARKET_WALLET_ADDRESS，无法获取自己的持仓"},
            )

        # 现金余额使用 CLOB V2；持仓列表直接使用 Polymarket Data API。
        balance = {
            "cash_usdc": None,
            "allowance_usdc": None,
            "status": "error",
            "missing": [],
            "msg": "现金余额暂未获取",
        }
        try:
            balance = await asyncio.wait_for(
                asyncio.to_thread(_fetch_clob_cash_balance),
                timeout=12.0,
            )
        except asyncio.TimeoutError:
            balance["msg"] = "CLOB 余额请求超时，持仓明细仍可正常加载"
        except Exception as balance_exc:
            print(f"Fetch CLOB balance failed: {balance_exc}")
            balance["msg"] = f"CLOB 实时余额获取失败：{balance_exc}"

        positions: List[Dict[str, Any]] = []
        positions_value = 0.0
        trades_count = 0
        positions_status = "error"
        positions_msg = ""
        try:
            positions_payload = await asyncio.wait_for(
                asyncio.to_thread(fetch_data_api_positions, wallet),
                timeout=12.0,
            )
            positions = positions_payload["positions"]
            positions_value = positions_payload["positions_value_usdc"] or 0.0
            trades_count = positions_payload.get("trades_count") or 0
            positions_status = "ok"
            positions_msg_parts = []
            if not positions:
                positions_msg_parts.append("当前没有生效持仓")
            if positions_payload.get("positions_limited"):
                positions_msg_parts.append("持仓数量较多，本次只展示前 50 条")
            positions_msg = "；".join(positions_msg_parts)
        except asyncio.TimeoutError:
            positions_msg = "Polymarket Data API 持仓请求超时"
        except Exception as pos_exc:
            print(f"Fetch Data API positions failed: {pos_exc}")
            positions_msg = f"Polymarket Data API 持仓获取失败：{pos_exc}"
        return {
            "code": 0,
            "data": {
                "wallet": wallet,
                "source": "data_api",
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
