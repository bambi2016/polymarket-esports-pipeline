"""持仓管理页面与 CLOB 实时账户接口。"""

import asyncio
import traceback
from decimal import Decimal, InvalidOperation
from typing import Any, Dict

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse

from src.utils.database import Database
from webapp.services.clob_auth import (
    get_level_2_clob_client,
    missing_base_config,
)
from webapp.services.user_positions import refresh_local_position_prices, sync_user_trades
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


@router.get("/positions-management/detail", tags=["positions_management"])
async def positions_management_detail_page(
    request: Request,
    wallet: str = Query(default=""),
    user_name: str = Query(default=""),
):
    """任意账号持仓详情页面。"""
    return templates.TemplateResponse(
        request=request,
        name="positions_detail.html",
        context={
            "active_page": "positions_management",
            "hide_sidebar": True,
            "detail_wallet": wallet,
            "detail_user_name": user_name,
        },
    )


@router.get("/api/positions-management/list", tags=["positions_management"])
async def positions_management_list():
    """获取当前账号余额和本地聚合持仓。"""
    try:
        wallet = (POLYMARKET_WALLET_ADDRESS or "").strip()
        if not wallet.startswith("0x"):
            return JSONResponse(
                status_code=400,
                content={"code": 1, "msg": "未配置 POLYMARKET_WALLET_ADDRESS，无法获取自己的持仓"},
            )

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

        db = Database()
        positions_msg = ""
        try:
            await asyncio.wait_for(
                asyncio.to_thread(refresh_local_position_prices, db),
                timeout=12.0,
            )
        except asyncio.TimeoutError:
            positions_msg = "实时价格刷新超时，已展示本地聚合持仓"
        except Exception as pos_exc:
            print(f"Refresh local position prices failed: {pos_exc}")
            positions_msg = f"实时价格刷新失败：{pos_exc}"

        positions = db.list_polymarket_user_positions()
        trades = db.list_polymarket_user_trades(limit=1, offset=0)
        positions_value = sum(float(item.get("current_value") or 0) for item in positions)
        return {
            "code": 0,
            "data": {
                "wallet": wallet,
                "source": "local_aggregate",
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
                "positions_status": "ok",
                "positions_msg": positions_msg,
                "trades_count": trades.get("total", 0),
                "positions": positions,
            },
        }
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(exc)})


@router.get("/api/positions-management/trades", tags=["positions_management"])
async def positions_management_trades(
    limit: int = Query(default=100, ge=1, le=300),
    offset: int = Query(default=0, ge=0),
):
    """分页获取本系统用户交易历史。"""
    try:
        db = Database()
        data = db.list_polymarket_user_trades(limit=limit, offset=offset)
        return {"code": 0, "data": data}
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(exc)})


@router.post("/api/positions-management/sync-trades", tags=["positions_management"])
async def positions_management_sync_trades():
    """手动同步 Polymarket 成交历史并校准本地聚合持仓。"""
    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(sync_user_trades),
            timeout=45.0,
        )
        return {"code": 0, "msg": result.get("msg") or "同步完成", "data": result}
    except asyncio.TimeoutError:
        return JSONResponse(status_code=504, content={"code": 1, "msg": "交易历史同步超时"})
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"code": 1, "msg": str(exc)})
