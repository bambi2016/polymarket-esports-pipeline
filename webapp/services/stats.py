"""后台管理系统 - 只读查询服务。"""
import sqlite3
from .contracts import LeaderboardPage
from typing import Any, Dict, List, Optional
from src.utils.database import _PROFILE_ALL_ROI_EXPR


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
    ) -> LeaderboardPage:
        """获取跟单账号列表（支持数值、加入时间、浏览量范围筛选）"""
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            # 确定日期：跟单账号追踪列表只展示「排行榜来源」的行（标签含日/周/月/全部排行），
            # 因此默认日期也要选「有排行标签数据」的最新日期，避免落在只有关注账号/手动查询写入的日期上。
            if not data_date:
                row = conn.execute(
                    "SELECT data_date FROM leaderboard_trackers "
                    "WHERE tracker_tags LIKE '%排行%' "
                    "ORDER BY data_date DESC LIMIT 1"
                ).fetchone()
                data_date = row["data_date"] if row else ""

            # 排序字段白名单
            allowed_sort = {"day_roi", "week_roi", "month_roi", "all_roi", "profile_all_roi", "recent_trades_roi",
                "day_vol", "week_vol", "month_vol", "all_vol",
                "day_pnl", "week_pnl", "month_pnl", "all_pnl",
                "total_predictions", "active_positions",
                "max_profit", "total_profit",
                "join_time", "profile_views",
                "user_name", "proxy_wallet",
                "position_value", "max_trade_amount", "core_median_amount",
                "profile_position_value", "profile_total_pnl", "profile_total_volume",
                "profile_max_win", "profile_total_predictions",
                "created_at",
                "account_score"}
            if sort_by not in allowed_sort:
                sort_by = "day_roi"
            dir_sql = "DESC" if sort_dir == "desc" else "ASC"

            if not data_date:
                return LeaderboardPage([], 0, "", "")

            conditions = ["lt.data_date = ?"]
            params: list = [data_date]

            # 未显式按标签筛选时，只展示排行榜来源的行（日/周/月/全部排行）。
            # 关注账号刷新、手动查询写入的「关注账号/手动查询」或空标签行不进入该列表，
            # 避免 18:00 关注账号刷新任务把跟单账号追踪列表污染成关注账号列表。
            if not tracker_tag:
                conditions.append("lt.tracker_tags LIKE '%排行%'")

            if user_name:
                conditions.append("lt.user_name LIKE ?")
                params.append(f"%{user_name}%")
            if pred_min is not None:
                conditions.append("lt.total_predictions >= ?")
                params.append(pred_min)
            if pred_max is not None:
                conditions.append("lt.total_predictions <= ?")
                params.append(pred_max)
            if pos_min is not None:
                conditions.append("lt.active_positions >= ?")
                params.append(pos_min)
            if pos_max is not None:
                conditions.append("lt.active_positions <= ?")
                params.append(pos_max)
            if min_day_roi and min_day_roi > 0:
                conditions.append("rs.day_complete = 1 AND rs.day_calculable = 1 AND rs.day_roi >= ?")
                params.append(min_day_roi)
            if max_day_roi is not None:
                conditions.append("rs.day_complete = 1 AND rs.day_calculable = 1 AND rs.day_roi <= ?")
                params.append(max_day_roi)
            if min_week_roi and min_week_roi > 0:
                conditions.append("rs.week_complete = 1 AND rs.week_calculable = 1 AND rs.week_roi >= ?")
                params.append(min_week_roi)
            if max_week_roi is not None:
                conditions.append("rs.week_complete = 1 AND rs.week_calculable = 1 AND rs.week_roi <= ?")
                params.append(max_week_roi)
            if min_month_roi and min_month_roi > 0:
                conditions.append("rs.month_complete = 1 AND rs.month_calculable = 1 AND rs.month_roi >= ?")
                params.append(min_month_roi)
            if max_month_roi is not None:
                conditions.append("rs.month_complete = 1 AND rs.month_calculable = 1 AND rs.month_roi <= ?")
                params.append(max_month_roi)
            if min_all_roi and min_all_roi > 0:
                conditions.append("rs.all_complete = 1 AND rs.all_calculable = 1 AND rs.all_roi >= ?")
                params.append(min_all_roi)
            if max_all_roi is not None:
                conditions.append("rs.all_complete = 1 AND rs.all_calculable = 1 AND rs.all_roi <= ?")
                params.append(max_all_roi)
            if min_total_profit is not None and min_total_profit > 0:
                conditions.append("lt.total_profit >= ?")
                params.append(min_total_profit)
            if max_total_profit is not None:
                conditions.append("lt.total_profit <= ?")
                params.append(max_total_profit)
            if min_max_profit is not None:
                conditions.append("lt.max_profit >= ?")
                params.append(min_max_profit)
            if max_max_profit is not None:
                conditions.append("lt.max_profit <= ?")
                params.append(max_max_profit)
            if join_after:
                conditions.append("substr(lt.join_time, 1, 10) >= ?")
                params.append(join_after)
            if join_before:
                conditions.append("substr(lt.join_time, 1, 10) <= ?")
                params.append(join_before)
            if views_min is not None:
                conditions.append("lt.profile_views >= ?")
                params.append(views_min)
            if views_max is not None:
                conditions.append("lt.profile_views <= ?")
                params.append(views_max)
            if min_position_value is not None:
                conditions.append("lt.position_value >= ?")
                params.append(min_position_value)
            if max_position_value is not None:
                conditions.append("lt.position_value <= ?")
                params.append(max_position_value)
            if min_max_trade_amount is not None:
                conditions.append("lt.max_trade_amount >= ?")
                params.append(min_max_trade_amount)
            if max_max_trade_amount is not None:
                conditions.append("lt.max_trade_amount <= ?")
                params.append(max_max_trade_amount)
            if min_core_median_amount is not None:
                conditions.append("lt.core_median_amount >= ?")
                params.append(min_core_median_amount)
            if max_core_median_amount is not None:
                conditions.append("lt.core_median_amount <= ?")
                params.append(max_core_median_amount)
            if tracker_tag:
                conditions.append("lt.tracker_tags LIKE ?")
                params.append(f"%{tracker_tag}%")

            where_sql = " AND ".join(conditions)

            from_sql = """
                FROM leaderboard_trackers lt
                LEFT JOIN leaderboard_user_roi_snapshots rs
                    ON rs.proxy_wallet = lt.proxy_wallet AND rs.data_date = lt.data_date
                LEFT JOIN account_scores acs
                    ON acs.proxy_wallet = lt.proxy_wallet
                LEFT JOIN user_pnl_cache upc
                    ON upc.proxy_wallet = lt.proxy_wallet
            """
            count_row = conn.execute(
                f"SELECT COUNT(*) AS cnt {from_sql} WHERE {where_sql}",
                tuple(params),
            ).fetchone()
            total = count_row["cnt"] if count_row else 0

            if sort_by == "day_roi" and dir_sql == "DESC":
                order_sql = (
                    "CASE WHEN rs.day_roi IS NULL THEN 1 ELSE 0 END ASC, "
                    "CASE WHEN lt.tracker_tags LIKE '%最新插入%' THEN 0 ELSE 1 END ASC, "
                    "rs.day_roi DESC, rs.all_roi DESC"
                )
            else:
                if sort_by in {"day_roi", "week_roi", "month_roi", "recent_trades_roi"}:
                    order_sql = (
                        f"CASE WHEN rs.{sort_by} IS NULL THEN 1 ELSE 0 END ASC, "
                        f"rs.{sort_by} {dir_sql}"
                    )
                elif sort_by == "all_roi":
                    order_sql = (
                        "CASE WHEN rs.all_roi IS NULL THEN 1 ELSE 0 END ASC, "
                        f"rs.all_roi {dir_sql}"
                    )
                elif sort_by == "profile_all_roi":
                    order_sql = (
                        f"CASE WHEN {_PROFILE_ALL_ROI_EXPR} IS NULL THEN 1 ELSE 0 END ASC, "
                        f"{_PROFILE_ALL_ROI_EXPR} {dir_sql}"
                    )
                else:
                    order_sql = f"lt.{sort_by} {dir_sql}"

            if sort_by == "account_score":
                order_sql = (
                    f"COALESCE(acs.expert_score, -1) {dir_sql}, "
                    "CASE WHEN rs.day_roi IS NULL THEN 1 ELSE 0 END ASC, rs.day_roi DESC"
                )
            item_rows = conn.execute(
                f"""SELECT
                        lt.*,
                        rs.day_roi AS snapshot_day_roi,
                        rs.week_roi AS snapshot_week_roi,
                        rs.month_roi AS snapshot_month_roi,
                        rs.all_roi AS snapshot_all_roi,
                        {_PROFILE_ALL_ROI_EXPR} AS profile_all_roi,
                        rs.recent_trades_roi,
                        rs.recent_trades_roi_n,
                        rs.recent_trades_count,
                        rs.recent_trades_invested,
                        rs.recent_trades_returned,
                        rs.recent_trades_profit,
                        rs.day_complete, rs.week_complete, rs.month_complete, rs.all_complete,
                        rs.day_calculable, rs.week_calculable,
                        rs.month_calculable, rs.all_calculable,
                        rs.roi_data_source, rs.as_of_timestamp AS roi_as_of,
                        acs.expert_score AS account_score,
                        acs.hidden_master_score AS hidden_master_score,
                        acs.confidence AS score_confidence,
                        acs.generated_at AS score_generated_at,
                        upc.points_json AS points_json
                    {from_sql}
                    WHERE {where_sql}
                    ORDER BY {order_sql}
                    LIMIT ? OFFSET ?""",
                tuple(params) + (limit, offset),
            ).fetchall()
            items = [dict(r) for r in item_rows]
            from src.utils.database import Database
            for item in items:
                for period in ("day", "week", "month", "all"):
                    item[f"{period}_roi"] = item.pop(f"snapshot_{period}_roi", None)
                    item[f"{period}_roi_complete"] = bool(item.pop(f"{period}_complete", 0))
                    item[f"{period}_roi_calculable"] = bool(item.pop(f"{period}_calculable", 0))
                item["roi_history_complete"] = bool(item.get("all_roi_complete"))
                # 盈亏曲线（与关注账号页一致：user_pnl_cache 缓存，降采样后前端行内渲染）
                item["spark_points"] = Database._downsample_points_json(
                    item.pop("points_json", None), max_points=80
                )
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

            return LeaderboardPage(items, total, data_date, updated_at)
        finally:
            conn.close()

    def get_leaderboard_tracker_dates(self) -> List[str]:
        """获取所有有数据的采集日期（仅含排行榜来源标签的日期，与列表口径一致）"""
        rows = self._query(
            "SELECT DISTINCT data_date FROM leaderboard_trackers "
            "WHERE tracker_tags LIKE '%排行%' "
            "ORDER BY data_date DESC"
        )
        return [r["data_date"] for r in rows]
