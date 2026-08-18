"""后台管理系统 - 统计聚合查询

基于管线 SQLite 主库的只读聚合查询（按 game / status / volume 等维度统计）。
直接用 sqlite3 连接同一 DB 文件做只读查询，避免改动管线源码的 Database 类。
"""
import sqlite3
from datetime import datetime, timedelta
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

    # ---- 表计数 ----
    def table_counts(self) -> Dict[str, int]:
        tables = [
            "events", "markets", "match_data", "features", "predictions",
            "price_history", "trades", "data_source_mapping", "orderbook_snapshots",
        ]
        out = {}
        for t in tables:
            try:
                out[t] = self._scalar(
                    f"SELECT COUNT(*) AS c FROM {t}"
                ) or 0
            except Exception:
                out[t] = 0
        return out

    # ---- 概览 ----
    def overview(self) -> Dict[str, Any]:
        counts = self.table_counts()

        # 最近采集/预测时间
        last_match = self._scalar(
            "SELECT MAX(created_at) FROM match_data"
        )
        last_pred = self._scalar(
            "SELECT MAX(created_at) FROM predictions"
        )
        last_snapshot = self._scalar(
            "SELECT MAX(timestamp) FROM orderbook_snapshots"
        )

        # 分布
        game_dist = self.game_distribution("events")
        status_dist = self.status_distribution("events")

        # 总预算（volume 合计）
        total_volume = self._scalar(
            "SELECT COALESCE(SUM(volume),0) FROM markets"
        )
        avg_event_mentions = None

        return {
            "counts": counts,
            "last_match": last_match,
            "last_prediction": last_pred,
            "last_snapshot": last_snapshot,
            "game_distribution": game_dist,
            "status_distribution": status_dist,
            "total_volume": total_volume,
        }

    # ---- 分布 ----
    def game_distribution(self, table: str) -> List[Dict[str, Any]]:
        try:
            return self._query(
                f"SELECT game AS key, COUNT(*) AS value FROM {table} "
                "WHERE game IS NOT NULL AND game != '' "
                "GROUP BY game ORDER BY value DESC"
            )
        except Exception:
            return []

    def status_distribution(self, table: str) -> List[Dict[str, Any]]:
        try:
            return self._query(
                f"SELECT status AS key, COUNT(*) AS value FROM {table} "
                "WHERE status IS NOT NULL AND status != '' "
                "GROUP BY status ORDER BY value DESC"
            )
        except Exception:
            return []

    def source_distribution(self) -> List[Dict[str, Any]]:
        try:
            return self._query(
                "SELECT source AS key, COUNT(*) AS value FROM match_data "
                "WHERE source IS NOT NULL AND source != '' "
                "GROUP BY source ORDER BY value DESC"
            )
        except Exception:
            return []

    # ---- 热点 ----
    def hot_events(self, game: str = "", source: str = "",
                    limit: int = 10) -> List[Dict[str, Any]]:
        """按关联市场累计成交量排序的热点赛事"""
        conditions = []
        params = []
        if game:
            conditions.append("e.game = ?")
            params.append(game)
        # 注意: events 表无 source 列，无法按数据源筛选事件
        where = "WHERE " + " AND ".join(conditions) if conditions else ""
        params.append(limit)
        return self._query(
            f"""
            SELECT e.event_id AS id, e.slug, e.title, e.game, e.status,
                   e.start_time,
                   COUNT(m.market_id) AS market_count,
                   COALESCE(SUM(m.volume),0) AS total_volume
            FROM events e
            LEFT JOIN markets m ON m.event_id = e.event_id
            {where}
            GROUP BY e.event_id
            ORDER BY total_volume DESC, e.start_time DESC
            LIMIT ?
            """,
            tuple(params),
        )

    def hot_markets(self, game: str = "", source: str = "",
                    limit: int = 10) -> List[Dict[str, Any]]:
        """按成交量排序的热点市场（game 列来自关联的 events 表）"""
        conditions = []
        params = []
        if game:
            conditions.append("e.game = ?")
            params.append(game)
        # 注意: markets 表无 source 列，无法按数据源筛选市场
        where = "WHERE " + " AND ".join(conditions) if conditions else ""
        params.append(limit)
        return self._query(
            f"""
            SELECT m.market_id AS id, m.question, m.event_id, e.game,
                   COALESCE(m.volume,0) AS volume,
                   COALESCE(m.liquidity,0) AS liquidity,
                   m.volume_24hr, m.active, m.closed,
                   m.outcome_prices, m.end_date
            FROM markets m
            LEFT JOIN events e ON e.event_id = m.event_id
            {where}
            ORDER BY m.volume DESC
            LIMIT ?
            """,
            tuple(params),
        )

    def price_series(self, market_id: str, hours: int = 168,
                     limit: int = 500) -> List[Dict[str, Any]]:
        """某市场最近 N 小时的价格时间序列"""
        since = (datetime.now() - timedelta(hours=hours)).isoformat()
        return self._query(
            """
            SELECT market_id, token_id, timestamp, price, volume
            FROM price_history
            WHERE market_id = ? AND timestamp >= ?
            ORDER BY timestamp ASC
            LIMIT ?
            """,
            (market_id, since, limit),
        )

    def orderbook_depth(self, market_id: str) -> Dict[str, Any]:
        """最近一笔订单簿快照的深度数据"""
        snap = self._query(
            """
            SELECT * FROM orderbook_snapshots
            WHERE market_id = ?
            ORDER BY timestamp DESC LIMIT 1
            """,
            (market_id,),
        )
        if not snap:
            return {}
        return snap[0]

    def recent_predictions(self, limit: int = 8) -> List[Dict[str, Any]]:
        return self._query(
            """
            SELECT prediction_id AS id, match_id, game, stage,
                   team_home, team_away, pred_winner,
                   pred_confidence, pred_prob_home, pred_prob_away,
                   polymarket_price_home, polymarket_price_away,
                   signal_type, model_version, created_at
            FROM predictions
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (limit,),
        )

    def mapping_stats(self) -> Dict[str, Any]:
        total = self._scalar("SELECT COUNT(*) FROM data_source_mapping") or 0
        by_source = self._query(
            "SELECT external_source AS key, COUNT(*) AS value "
            "FROM data_source_mapping GROUP BY external_source"
        )
        avg_conf = self._scalar(
            "SELECT COALESCE(AVG(confidence),0) FROM data_source_mapping"
        )
        by_game = self._query(
            """
            SELECT COALESCE(e.game,'unknown') AS key, COUNT(*) AS value
            FROM data_source_mapping m
            LEFT JOIN events e ON e.event_id = m.polymarket_event_id
            GROUP BY key
            """
        )
        return {
            "total": total,
            "by_source": by_source,
            "by_game": by_game,
            "avg_confidence": round(avg_conf, 3) if avg_conf else 0,
        }

    def table_growth(self, table: str, days: int = 14) -> List[Dict[str, Any]]:
        """按天统计某表新增记录数（趋势图）"""
        since = (datetime.now() - timedelta(days=days)).isoformat()
        time_col = "created_at"
        if table == "price_history":
            time_col = "timestamp"
        elif table == "orderbook_snapshots":
            time_col = "timestamp"
        try:
            return self._query(
                f"SELECT substr({time_col},1,10) AS key, COUNT(*) AS value "
                f"FROM {table} WHERE {time_col} >= ? "
                f"GROUP BY key ORDER BY key ASC",
                (since,),
            )
        except Exception:
            return []

    # ── PM 同步状态 ──────────────────────────────────────────────────

    def pm_events_with_sync(self, game: str = "",
                            sync_status: str = "",
                            source: str = "",
                            live_only: bool = False,
                            sort_by: str = "start_time",
                            sort_dir: str = "asc",
                            limit: int = 100,
                            offset: int = 0) -> Dict[str, Any]:
        """分页查询 Gamma 事件列表（含同步状态、热度、市场数、关联映射）

        返回: {"items": [...], "total": int, "sync_summary": {...}}
        sort_by: 'start_time' | 'volume'（按热度排序）
        sort_dir: 'asc' | 'desc'
        live_only: True 时只返回正在进行中的事件
        """
        conditions = []
        params = []

        if game:
            conditions.append("e.game = ?")
            params.append(game)

        if sync_status and source:
            col = f"sync_{source}" if source in ("tachio", "pandascore") else None
            if col:
                conditions.append(f"e.{col} = ?")
                params.append(sync_status)

        if live_only:
            conditions.append("e.live = 1")

        where = "WHERE " + " AND ".join(conditions) if conditions else ""

        # 排序字段白名单
        order_col = "e.start_time"
        if sort_by in ("volume", "volume_24hr", "open_interest", "liquidity"):
            order_col = f"e.{sort_by}"
        elif sort_by == "comment":
            order_col = "e.comment_count"
        direction = "DESC" if sort_dir == "desc" else "ASC"
        order = f"ORDER BY {order_col} {direction}, e.start_time ASC"

        # 总条数
        total = self._scalar(
            f"SELECT COUNT(*) FROM events e {where}", tuple(params)
        ) or 0

        # 分页数据
        items = self._query(
            f"""
            SELECT e.event_id, e.slug, e.title, e.game, e.league,
                   e.start_time, e.end_time, e.status, e.teams,
                   e.sync_tachio, e.sync_pandascore, e.sync_note,
                   e.volume, e.volume_24hr, e.open_interest, e.liquidity,
                   e.comment_count, e.live, e.pm_sport, e.pm_url, e.data_updated_at,
                   e.created_at, e.updated_at,
                   (SELECT COUNT(*) FROM markets m WHERE m.event_id = e.event_id) AS market_count,
                   (SELECT external_match_id FROM data_source_mapping dsm
                    WHERE dsm.polymarket_event_id = e.event_id AND dsm.external_source = 'tachio'
                    LIMIT 1) AS tachio_match_id,
                   (SELECT external_match_id FROM data_source_mapping dsm
                    WHERE dsm.polymarket_event_id = e.event_id AND dsm.external_source = 'pandascore'
                    LIMIT 1) AS pandascore_match_id
            FROM events e
            {where}
            {order}
            LIMIT ? OFFSET ?
            """,
            tuple(params) + (limit, offset),
        )

        # 同步状态汇总
        sync_summary = {}
        for src in ("tachio", "pandascore"):
            stats = self._query(
                f"SELECT {src}_col AS key, COUNT(*) AS value "
                f"FROM (SELECT CASE WHEN sync_{src} IS NULL THEN 'pending' ELSE sync_{src} END AS {src}_col FROM events e {where}) "
                f"GROUP BY key",
                tuple(params),
            )
            sync_summary[src] = {r["key"]: r["value"] for r in stats} if stats else {}

        return {"items": items, "total": total, "sync_summary": sync_summary}

    def match_detail_by_id(self, match_id: str) -> Optional[Dict[str, Any]]:
        """按 match_id 查 match_data 详情（含关联的 PM 事件信息）"""
        rows = self._query(
            """
            SELECT md.match_id, md.game, md.team_home, md.team_away,
                   md.start_time, md.status, md.score_home, md.score_away,
                   md.league, md.format, md.current_map,
                   md.odds_home, md.odds_away, md.source, md.raw_data,
                   md.created_at, md.updated_at,
                   dsm.polymarket_event_id,
                   dsm.confidence, dsm.mapping_method
            FROM match_data md
            LEFT JOIN data_source_mapping dsm
                ON dsm.external_match_id = md.match_id
            WHERE md.match_id = ?
            LIMIT 1
            """,
            (match_id,),
        )
        return rows[0] if rows else None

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
                "position_value", "max_trade_amount", "core_median_amount"}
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

            item_rows = conn.execute(
                f"""SELECT * FROM leaderboard_trackers
                    WHERE {where_sql}
                    ORDER BY {order_sql}
                    LIMIT ? OFFSET ?""",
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
