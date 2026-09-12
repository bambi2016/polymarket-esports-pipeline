"""关注账号全量刷新任务。"""

import traceback
from typing import Any, Dict, List

from src.utils.database import Database
from webapp.routers.leaderboard_tracker import refresh_followed_account_once

PAGE_SIZE = 500


def refresh_all_followed_accounts() -> Dict[str, Any]:
    """遍历所有关注账号，逐个刷新完整信息。"""
    db = Database()
    accounts: List[Dict[str, Any]] = []
    offset = 0
    total = 0
    try:
        while True:
            page = db.list_followed_accounts(
                limit=PAGE_SIZE,
                offset=offset,
                sort_by="followed_at",
                sort_dir="asc",
            )
            items = page.get("items") or []
            total = int(page.get("total") or total)
            if not items:
                break
            accounts.extend(items)
            offset += len(items)
            if offset >= total:
                break

        success_count = 0
        ignored_count = 0
        failed_count = 0
        details: List[Dict[str, Any]] = []

        for item in accounts:
            wallet = str(item.get("proxy_wallet") or "").strip().lower()
            if not wallet:
                failed_count += 1
                details.append({
                    "wallet": "",
                    "status": "failed",
                    "msg": "缺少钱包地址",
                })
                continue

            try:
                result = refresh_followed_account_once(wallet)
            except Exception as exc:
                failed_count += 1
                details.append({
                    "wallet": wallet,
                    "status": "failed",
                    "msg": f"{type(exc).__name__}: {exc}",
                })
                continue

            if int(result.get("code", 1)) != 0:
                failed_count += 1
                details.append({
                    "wallet": wallet,
                    "status": "failed",
                    "msg": result.get("msg", "刷新失败"),
                })
                continue

            data = result.get("data") or {}
            if data.get("ignored"):
                ignored_count += 1
                details.append({
                    "wallet": wallet,
                    "status": "ignored",
                    "msg": result.get("msg", ""),
                })
            else:
                success_count += 1
                details.append({
                    "wallet": wallet,
                    "status": "success",
                    "msg": result.get("msg", ""),
                })

        return {
            "status": "ok",
            "task": "followed_accounts_refresh",
            "total": total,
            "processed": len(accounts),
            "success_count": success_count,
            "ignored_count": ignored_count,
            "failed_count": failed_count,
            "details": details[:100],
            "details_truncated": len(details) > 100,
        }
    except Exception as exc:
        traceback.print_exc()
        return {
            "status": "error",
            "task": "followed_accounts_refresh",
            "msg": f"{type(exc).__name__}: {exc}",
        }
