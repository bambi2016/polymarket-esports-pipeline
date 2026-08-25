"""后台管理系统 - 只读查询服务。"""
import sqlite3
from typing import Any, Dict, List, Optional


class StatsService:
    """针对管线主库 prometheus_esports.db 的只读聚合查询"""

    def __init__(self, db_path: str):
        self.db_path = db_path

    # ---- 连接 ----
    def _conn(self):
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def _query(self, sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
        conn = self._conn()
        try:
            cur = conn.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def _scalar(self, sql: str, params: tuple = ()) -> Any:
        rows = self._query(sql, params)
        if not rows:
            return None
        return list(rows[0].values())[0] if rows else None

    # ── Leaderboard 跟单账号追踪 ────────────────────────────────────

    def get_leaderboard_trackers(
        self,
        data_date: str = "",
        user_name: str = "",
        sort_by: str = "day_roi",
        sort_dir: str = "desc",
        limit: int = 200,
        offset: int = 0,
        pred_min: Optional[int] = None,
        pred_max: Optional[int] = None,
        pos_min: Optional[int] = None,
        pos_max: Optional[int] = None,
        min_day_roi: float = 0.0,
        max_day_roi: Optional[float] = None,
        min_week_roi: float = 0.0,
        max_week_roi: Optional[float] = None,
        min_month_roi: float = 0.0,
        max_month_roi: Optional[float] = None,
        min_all_roi: float = 0.0,
        max_all_roi: Optional[float] = None,
        min_total_profit: Optional[float] = None,
        max_total_profit: Optional[float] = None,
        min_max_profit: Optional[float] = None,
        max_max_profit: Optional[float] = None,
        join_after: str = "",
        join_before: str = "",
        views_min: Optional[int] = None,
        views_max: Optional[int] = None,
        min_position_value: Optional[float] = None,
        max_position_value: Optional[float] = None,
        min_max_trade_amount: Optional[float] = None,
        max_max_trade_amount: Optional[float] = None,
        min_core_median_amount: Optional[float] = None,
        max_core_median_amount: Optional[float] = None,
        tracker_tag: str = "",
    ) -> Dict[str, Any]:
        """获取跟单账号列表（支持数值、加入时间、浏览量范围筛选）"""
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            # 确定日期
            if not data_date:
                row = conn.execute(
                    "SELECT data_date FROM leaderboard_trackers ORDER BY data_date DESC LIMIT 1"
                ).fetchone()
                data_date = row["data_date"] if row else ""

            # 排序字段白名单
            allowed_sort = {"day_roi", "week_roi", "month_roi", "all_roi",
                "day_vol", "week_vol", "month_vol", "all_vol",
                "day_pnl", "week_pnl", "month_pnl", "all_pnl",
                "total_predictions", "active_positions",
                "max_profit", "total_profit",
                "join_time", "profile_views",
                "user_name", "proxy_wallet",
                "position_value", "max_trade_amount", "core_median_amount",
                "account_score"}
            if sort_by not in allowed_sort:
                sort_by = "day_roi"
            dir_sql = "DESC" if sort_dir == "desc" else "ASC"

            if not data_date:
                return {
                    "items": [],
                    "total": 0,
                    "data_date": "",
                    "updated_at": "",
                }

            conditions = ["data_date = ?"]
            params: list = [data_date]

            if user_name:
                conditions.append("user_name LIKE ?")
                params.append(f"%{user_name}%")
            if pred_min is not None:
                conditions.append("total_predictions >= ?")
                params.append(pred_min)
            if pred_max is not None:
                conditions.append("total_predictions <= ?")
                params.append(pred_max)
            if pos_min is not None:
                conditions.append("active_positions >= ?")
                params.append(pos_min)
            if pos_max is not None:
                conditions.append("active_positions <= ?")
                params.append(pos_max)
            if min_day_roi and min_day_roi > 0:
                conditions.append("day_roi >= ?")
                params.append(min_day_roi)
            if max_day_roi is not None:
                conditions.append("day_roi <= ?")
                params.append(max_day_roi)
            if min_week_roi and min_week_roi > 0:
                conditions.append("week_roi >= ?")
                params.append(min_week_roi)
            if max_week_roi is not None:
                conditions.append("week_roi <= ?")
                params.append(max_week_roi)
            if min_month_roi and min_month_roi > 0:
                conditions.append("month_roi >= ?")
                params.append(min_month_roi)
            if max_month_roi is not None:
                conditions.append("month_roi <= ?")
                params.append(max_month_roi)
            if min_all_roi and min_all_roi > 0:
                conditions.append("all_roi >= ?")
                params.append(min_all_roi)
            if max_all_roi is not None:
                conditions.append("all_roi <= ?")
                params.append(max_all_roi)
            if min_total_profit is not None and min_total_profit > 0:
                conditions.append("total_profit >= ?")
                params.append(min_total_profit)
            if max_total_profit is not None:
                conditions.append("total_profit <= ?")
                params.append(max_total_profit)
            if min_max_profit is not None:
                conditions.append("max_profit >= ?")
                params.append(min_max_profit)
            if max_max_profit is not None:
                conditions.append("max_profit <= ?")
                params.append(max_max_profit)
            if join_after:
                conditions.append("substr(join_time, 1, 10) >= ?")
                params.append(join_after)
            if join_before:
                conditions.append("substr(join_time, 1, 10) <= ?")
                params.append(join_before)
            if views_min is not None:
                conditions.append("profile_views >= ?")
                params.append(views_min)
            if views_max is not None:
                conditions.append("profile_views <= ?")
                params.append(views_max)
            if min_position_value is not None:
                conditions.append("position_value >= ?")
                params.append(min_position_value)
            if max_position_value is not None:
                conditions.append("position_value <= ?")
                params.append(max_position_value)
            if min_max_trade_amount is not None:
                conditions.append("max_trade_amount >= ?")
                params.append(min_max_trade_amount)
            if max_max_trade_amount is not None:
                conditions.append("max_trade_amount <= ?")
                params.append(max_max_trade_amount)
            if min_core_median_amount is not None:
                conditions.append("core_median_amount >= ?")
                params.append(min_core_median_amount)
            if max_core_median_amount is not None:
                conditions.append("core_median_amount <= ?")
                params.append(max_core_median_amount)
            if tracker_tag:
                conditions.append("tracker_tags LIKE ?")
                params.append(f"%{tracker_tag}%")

            where_sql = " AND ".join(conditions)

            count_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM leaderboard_trackers WHERE {where_sql}",
                tuple(params),
            ).fetchone()
            total = count_row["cnt"] if count_row else 0

            if sort_by == "day_roi" and dir_sql == "DESC":
                order_sql = (
                    "CASE WHEN tracker_tags LIKE '%最新插入%' THEN 0 ELSE 1 END ASC, "
                    "day_roi DESC, all_roi DESC"
                )
            else:
                order_sql = f"{sort_by} {dir_sql}"

            if sort_by == "account_score":
                item_rows = conn.execute(
                    f"""SELECT
                            lt.*,
                            acs.expert_score AS account_score,
                            acs.hidden_master_score AS hidden_master_score,
                            acs.confidence AS score_confidence,
                            acs.generated_at AS score_generated_at
                        FROM (
                            SELECT *
                            FROM leaderboard_trackers
                            WHERE {where_sql}
                        ) lt
                        LEFT JOIN account_scores acs
                            ON acs.proxy_wallet = lt.proxy_wallet
                        ORDER BY COALESCE(acs.expert_score, -1) {dir_sql}, lt.day_roi DESC
                        LIMIT ? OFFSET ?""",
                    tuple(params) + (limit, offset),
                ).fetchall()
            else:
                item_rows = conn.execute(
                    f"""SELECT
                            lt.*,
                            acs.expert_score AS account_score,
                            acs.hidden_master_score AS hidden_master_score,
                            acs.confidence AS score_confidence,
                            acs.generated_at AS score_generated_at
                        FROM (
                            SELECT *
                            FROM leaderboard_trackers
                            WHERE {where_sql}
                            ORDER BY {order_sql}
                            LIMIT ? OFFSET ?
                        ) lt
                        LEFT JOIN account_scores acs
                            ON acs.proxy_wallet = lt.proxy_wallet""",
                    tuple(params) + (limit, offset),
                ).fetchall()
            items = [dict(r) for r in item_rows]
            wallets = [str(item.get("proxy_wallet") or "").lower() for item in items if item.get("proxy_wallet")]
            followed_wallets = set()
            if wallets:
                placeholders = ",".join("?" for _ in wallets)
                followed_rows = conn.execute(
                    f"SELECT proxy_wallet FROM followed_accounts WHERE lower(proxy_wallet) IN ({placeholders})",
                    tuple(wallets),
                ).fetchall()
                followed_wallets = {str(r["proxy_wallet"] or "").lower() for r in followed_rows}
            for item in items:
                item["is_followed"] = 1 if str(item.get("proxy_wallet") or "").lower() in followed_wallets else 0

            # 该日最新写入时间（精确到秒）
            ts_row = conn.execute(
                "SELECT MAX(created_at) AS ts FROM leaderboard_trackers WHERE data_date = ?",
                (data_date,),
            ).fetchone()
            updated_at = (ts_row["ts"] if ts_row else "") or ""

            return {
                "items": items,
                "total": total,
                "data_date": data_date,
                "updated_at": updated_at,
            }
        finally:
            conn.close()

    def get_leaderboard_tracker_dates(self) -> List[str]:
        """获取所有有数据的采集日期"""
        rows = self._query(
            "SELECT DISTINCT data_date FROM leaderboard_trackers ORDER BY data_date DESC"
        )
        return [r["data_date"] for r in rows]
