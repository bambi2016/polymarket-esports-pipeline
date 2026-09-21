"""数据库操作模块 - SQLite 实现"""
import math
import sqlite3
import json
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Optional
from pathlib import Path

from numpy.ma.core import size

from .config import config as cfg


_ACTIVITY_AMOUNT_SCALE = Decimal("1000000")
# 聚合表全历史累计行的 hour_start 哨兵值（小时桶真实值恒 >= 0，永不冲突）
_AGGREGATE_ALL_HISTORY_HOUR = -1
_ACTIVITY_OVERLAP_SECONDS = 24 * 60 * 60

# “全部ROI”计算规则：总盈亏 / 交易量（profile 主页指标），交易量为 0 或无数据时返回 NULL
_PROFILE_ALL_ROI_EXPR = (
    "CASE WHEN COALESCE(lt.profile_total_volume, 0) > 0 "
    "THEN COALESCE(lt.profile_total_pnl, 0) / COALESCE(lt.profile_total_volume, 0) "
    "ELSE NULL END"
)


def _activity_micros(value: Any) -> int:
    try:
        amount = Decimal(str(value or 0)) * _ACTIVITY_AMOUNT_SCALE
        return int(amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError, ValueError):
        return 0


def _activity_units(value: Any) -> float:
    return float(Decimal(int(value or 0)) / _ACTIVITY_AMOUNT_SCALE)


def _activity_position_key(record: Dict[str, Any]) -> str:
    """Use condition + outcome as the canonical position key.

    REDEEM rows may omit asset, while outcome_index identifies the result
    consistently across BUY, SELL, and REDEEM activity.
    """
    condition_id = str(record.get("condition_id") or record.get("conditionId") or "")
    outcome_index = record.get("outcome_index")
    if outcome_index is None:
        outcome_index = record.get("outcomeIndex")
    # Match the reference algorithm exactly. Missing outcomeIndex is represented
    # by an empty component; asset must not change the position identity.
    return f"{condition_id}|outcome:{'' if outcome_index is None else outcome_index}"


def _activity_hour_bucket(timestamp: Any) -> int:
    """UTC 小时桶起点（秒）。"""
    return (int(timestamp or 0) // 3600) * 3600



def _as_float(value, default: float = 0.0) -> float:
    """安全转 float；None/非法返回 default。"""
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class Database:
    """数据库操作封装"""

    def __init__(self, db_path: str = None):
        if db_path is None:
            db_path = cfg["storage"]["path"]
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_tables()

    def _get_conn(self):
        # 多个历史同步 worker 会并行写入；延长锁等待，避免瞬时并发导致 database is locked。
        conn = sqlite3.connect(self.db_path, timeout=60.0)
        conn.execute("PRAGMA busy_timeout = 60000")
        conn.execute("PRAGMA journal_mode = WAL")  # WAL：读写不互斥，避免后台批量写锁阻塞所有读接口
        conn.row_factory = sqlite3.Row
        return conn

    def _init_tables(self):
        """初始化数据库表结构"""
        conn = self._get_conn()
        cursor = conn.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY,
                slug TEXT,
                title TEXT,
                game TEXT,
                league TEXT,
                start_time TEXT,
                end_time TEXT,
                status TEXT DEFAULT 'pending',
                teams TEXT,
                tag_ids TEXT,
                series_id INTEGER,
                raw_data TEXT,
                sync_tachio TEXT DEFAULT 'pending',
                sync_pandascore TEXT DEFAULT 'pending',
                sync_note TEXT,
                volume REAL DEFAULT 0,
                volume_24hr REAL DEFAULT 0,
                open_interest REAL DEFAULT 0,
                liquidity REAL DEFAULT 0,
                comment_count INTEGER DEFAULT 0,
                live INTEGER DEFAULT 0,
                pm_sport TEXT,
                pm_url TEXT,
                data_updated_at TEXT,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS markets (
                market_id TEXT PRIMARY KEY,
                event_id TEXT,
                condition_id TEXT,
                clob_token_ids TEXT,
                question TEXT,
                outcomes TEXT,
                outcome_prices TEXT,
                volume REAL DEFAULT 0,
                liquidity REAL DEFAULT 0,
                volume_24hr REAL DEFAULT 0,
                end_date TEXT,
                active INTEGER DEFAULT 1,
                closed INTEGER DEFAULT 0,
                raw_data TEXT,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (event_id) REFERENCES events(event_id)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS position_market_meta (
                market_slug TEXT PRIMARY KEY,
                market_id TEXT DEFAULT '',
                title TEXT DEFAULT '',
                event_start_time TEXT DEFAULT '',
                raw_data TEXT DEFAULT '{}',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS orderbook_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_id TEXT,
                market_id TEXT,
                timestamp TEXT,
                best_bid REAL,
                best_ask REAL,
                midpoint REAL,
                spread REAL,
                bids TEXT,
                asks TEXT,
                tick_size REAL,
                min_order_size REAL,
                FOREIGN KEY (market_id) REFERENCES markets(market_id)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS match_data (
                match_id TEXT PRIMARY KEY,
                game TEXT,
                team_home TEXT,
                team_away TEXT,
                start_time TEXT,
                status TEXT DEFAULT 'upcoming',
                score_home INTEGER DEFAULT 0,
                score_away INTEGER DEFAULT 0,
                league TEXT,
                format TEXT,
                current_map TEXT,
                odds_home REAL,
                odds_away REAL,
                source TEXT,
                raw_data TEXT,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS features (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                match_id TEXT,
                game TEXT,
                team_home TEXT,
                team_away TEXT,
                feature_timestamp TEXT,
                stage TEXT,
                feature_vector TEXT,
                feature_version TEXT,
                source_data_snapshot TEXT,
                FOREIGN KEY (match_id) REFERENCES match_data(match_id)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS predictions (
                prediction_id TEXT PRIMARY KEY,
                match_id TEXT,
                game TEXT,
                stage TEXT,
                team_home TEXT,
                team_away TEXT,
                pred_winner TEXT,
                pred_confidence REAL,
                pred_prob_home REAL,
                pred_prob_away REAL,
                polymarket_price_home REAL,
                polymarket_price_away REAL,
                signal_type TEXT,
                signal_strength REAL,
                model_version TEXT,
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                market_id TEXT,
                token_id TEXT,
                timestamp TEXT,
                price REAL,
                volume REAL,
                FOREIGN KEY (market_id) REFERENCES markets(market_id)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                market_id TEXT,
                trade_id TEXT UNIQUE,
                timestamp TEXT,
                price REAL,
                size REAL,
                side TEXT,
                maker_address TEXT,
                FOREIGN KEY (market_id) REFERENCES markets(market_id)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS data_source_mapping (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                polymarket_event_id TEXT,
                polymarket_event_title TEXT,
                external_match_id TEXT,
                external_source TEXT,
                external_team_home TEXT,
                external_team_away TEXT,
                external_league TEXT,
                confidence REAL,
                mapping_method TEXT,
                created_at TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (polymarket_event_id) REFERENCES events(event_id),
                UNIQUE(polymarket_event_id, external_source)
            )
        """)

        # 为已有数据库补充 external_league 列与唯一约束（迁移）
        cursor.execute("PRAGMA table_info(data_source_mapping)")
        cols = {r[1] for r in cursor.fetchall()}
        if "external_league" not in cols:
            cursor.execute("ALTER TABLE data_source_mapping ADD COLUMN external_league TEXT")

        # 为已有数据库补充 sync_tachio / sync_pandascore / sync_note 列（迁移）
        cursor.execute("PRAGMA table_info(events)")
        event_cols = {r[1] for r in cursor.fetchall()}
        for col in ("sync_tachio", "sync_pandascore", "sync_note",
                    "volume", "volume_24hr", "open_interest", "liquidity",
                    "comment_count", "live", "pm_sport", "pm_url",
                    "data_updated_at"):
            if col not in event_cols:
                cursor.execute(f"ALTER TABLE events ADD COLUMN {col} TEXT")

        # ── leaderboard_trackers 表（Polymarket 排行榜追踪）────────────────
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leaderboard_trackers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                proxy_wallet TEXT NOT NULL,
                user_name TEXT,
                x_username TEXT DEFAULT '',
                verified_badge INTEGER DEFAULT 0,
                profile_image TEXT DEFAULT '',
                total_predictions INTEGER DEFAULT 0,
                active_positions INTEGER DEFAULT 0,
                max_profit REAL DEFAULT 0,
                total_profit REAL DEFAULT 0,
                day_vol REAL DEFAULT 0,
                day_pnl REAL DEFAULT 0,
                day_roi REAL DEFAULT 0,
                week_vol REAL DEFAULT 0,
                week_pnl REAL DEFAULT 0,
                week_roi REAL DEFAULT 0,
                month_vol REAL DEFAULT 0,
                month_pnl REAL DEFAULT 0,
                month_roi REAL DEFAULT 0,
                all_vol REAL DEFAULT 0,
                all_pnl REAL DEFAULT 0,
                all_roi REAL DEFAULT 0,
                join_time TEXT DEFAULT '',
                profile_views INTEGER DEFAULT 0,
                position_value REAL DEFAULT 0,
                profile_position_value REAL DEFAULT 0,
                profile_total_pnl REAL DEFAULT 0,
                profile_total_volume REAL DEFAULT 0,
                profile_max_win REAL DEFAULT 0,
                profile_total_predictions INTEGER DEFAULT 0,
                max_trade_amount REAL DEFAULT 0,
                core_median_amount REAL DEFAULT 0,
                tracker_tags TEXT DEFAULT '',
                data_date TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now')),
                UNIQUE(proxy_wallet, data_date)
            )
        """)

        # 旧版本曾为 proxy_wallet 单独建立 UNIQUE 约束，会导致同一账号无法保存不同日期的历史快照。
        # 若检测到该约束，重建表并保留已有字段数据，改为 (proxy_wallet, data_date) 联合唯一。
        cursor.execute("PRAGMA index_list(leaderboard_trackers)")
        tracker_indexes = cursor.fetchall()
        has_wallet_only_unique = False
        for index_row in tracker_indexes:
            index_name = index_row[1]
            is_unique = bool(index_row[2])
            cursor.execute(f"PRAGMA index_info({index_name})")
            index_columns = [row[2] for row in cursor.fetchall()]
            if is_unique and index_columns == ["proxy_wallet"]:
                has_wallet_only_unique = True
                break
        if has_wallet_only_unique:
            cursor.execute("ALTER TABLE leaderboard_trackers RENAME TO leaderboard_trackers_legacy")
            cursor.execute("""
                CREATE TABLE leaderboard_trackers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    proxy_wallet TEXT NOT NULL,
                    user_name TEXT,
                    x_username TEXT DEFAULT '',
                    verified_badge INTEGER DEFAULT 0,
                    profile_image TEXT DEFAULT '',
                    total_predictions INTEGER DEFAULT 0,
                    active_positions INTEGER DEFAULT 0,
                    max_profit REAL DEFAULT 0,
                    total_profit REAL DEFAULT 0,
                    day_vol REAL DEFAULT 0, day_pnl REAL DEFAULT 0, day_roi REAL DEFAULT 0,
                    week_vol REAL DEFAULT 0, week_pnl REAL DEFAULT 0, week_roi REAL DEFAULT 0,
                    month_vol REAL DEFAULT 0, month_pnl REAL DEFAULT 0, month_roi REAL DEFAULT 0,
                    all_vol REAL DEFAULT 0, all_pnl REAL DEFAULT 0, all_roi REAL DEFAULT 0,
                    join_time TEXT DEFAULT '', profile_views INTEGER DEFAULT 0,
                    position_value REAL DEFAULT 0, max_trade_amount REAL DEFAULT 0,
                    core_median_amount REAL DEFAULT 0, tracker_tags TEXT DEFAULT '',
                    data_date TEXT NOT NULL, created_at TEXT DEFAULT (datetime('now')),
                    UNIQUE(proxy_wallet, data_date)
                )
            """)
            cursor.execute("PRAGMA table_info(leaderboard_trackers_legacy)")
            legacy_columns = {row[1] for row in cursor.fetchall()}
            target_columns = [
                "id", "proxy_wallet", "user_name", "x_username", "verified_badge", "profile_image",
                "total_predictions", "active_positions", "max_profit", "total_profit",
                "day_vol", "day_pnl", "day_roi", "week_vol", "week_pnl", "week_roi",
                "month_vol", "month_pnl", "month_roi", "all_vol", "all_pnl", "all_roi",
                "join_time", "profile_views", "position_value", "max_trade_amount",
                "core_median_amount", "tracker_tags", "data_date", "created_at",
                "profile_position_value", "profile_total_pnl", "profile_total_volume",
                "profile_max_win", "profile_total_predictions",
            ]
            copied_columns = [column for column in target_columns if column in legacy_columns]
            column_sql = ", ".join(copied_columns)
            cursor.execute(
                f"INSERT OR IGNORE INTO leaderboard_trackers ({column_sql}) "
                f"SELECT {column_sql} FROM leaderboard_trackers_legacy"
            )
            cursor.execute("DROP TABLE leaderboard_trackers_legacy")

        # 兼容旧库：为 leaderboard_trackers 补充新增的热度字段列
        # 该表可能已存在（早期版本），需补列
        try:
            cursor.execute("PRAGMA table_info(leaderboard_trackers)")
            track_cols = {r[1] for r in cursor.fetchall()}
            for tcol in ["total_predictions", "active_positions", "max_profit", "total_profit",
                         "day_vol", "day_pnl", "day_roi",
                         "week_vol", "week_pnl", "week_roi",
                         "month_vol", "month_pnl", "month_roi",
                         "all_vol", "all_pnl", "all_roi",
                         "position_value", "max_trade_amount", "core_median_amount",
                         "profile_position_value", "profile_total_pnl", "profile_total_volume",
                         "profile_max_win", "profile_total_predictions"]:
                if tcol not in track_cols:
                    ttype = "INTEGER DEFAULT 0" if tcol in ("total_predictions", "active_positions", "profile_views") else "REAL DEFAULT 0"
                    cursor.execute(f"ALTER TABLE leaderboard_trackers ADD COLUMN {tcol} {ttype}")
            for tcol in ["join_time", "profile_views"]:
                if tcol not in track_cols:
                    ttype = "TEXT DEFAULT ''" if tcol == "join_time" else "INTEGER DEFAULT 0"
                    cursor.execute(f"ALTER TABLE leaderboard_trackers ADD COLUMN {tcol} {ttype}")
            if "tracker_tags" not in track_cols:
                cursor.execute("ALTER TABLE leaderboard_trackers ADD COLUMN tracker_tags TEXT DEFAULT ''")
        except Exception:
            pass

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leaderboard_user_closed_positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                proxy_wallet TEXT NOT NULL,
                record_key TEXT NOT NULL,
                condition_id TEXT DEFAULT '',
                asset TEXT DEFAULT '',
                title TEXT DEFAULT '',
                slug TEXT DEFAULT '',
                event_slug TEXT DEFAULT '',
                outcome TEXT DEFAULT '',
                outcome_index INTEGER,
                avg_price REAL DEFAULT 0,
                total_bought REAL DEFAULT 0,
                realized_pnl REAL DEFAULT 0,
                end_date TEXT DEFAULT '',
                timestamp INTEGER DEFAULT 0,
                raw_data TEXT DEFAULT '{}',
                history_truncated INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now')),
                UNIQUE(proxy_wallet, record_key)
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_leaderboard_closed_wallet_time
            ON leaderboard_user_closed_positions(proxy_wallet, timestamp DESC)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_leaderboard_closed_wallet_market
            ON leaderboard_user_closed_positions(proxy_wallet, condition_id, asset)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leaderboard_user_activity (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                proxy_wallet TEXT NOT NULL,
                record_key TEXT NOT NULL,
                activity_type TEXT DEFAULT '',
                side TEXT DEFAULT '',
                condition_id TEXT DEFAULT '',
                asset TEXT DEFAULT '',
                title TEXT DEFAULT '',
                slug TEXT DEFAULT '',
                event_slug TEXT DEFAULT '',
                outcome TEXT DEFAULT '',
                outcome_index INTEGER,
                size REAL DEFAULT 0,
                usdc_size REAL DEFAULT 0,
                price REAL DEFAULT 0,
                transaction_hash TEXT DEFAULT '',
                timestamp INTEGER DEFAULT 0,
                raw_data TEXT DEFAULT '{}',
                history_truncated INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now')),
                UNIQUE(proxy_wallet, record_key)
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_leaderboard_activity_wallet_time
            ON leaderboard_user_activity(proxy_wallet, timestamp DESC)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_leaderboard_activity_wallet_market
            ON leaderboard_user_activity(proxy_wallet, condition_id, asset)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leaderboard_user_activity_aggregates (
                proxy_wallet TEXT NOT NULL,
                position_key TEXT NOT NULL,
                hour_start INTEGER NOT NULL DEFAULT 0,
                condition_id TEXT DEFAULT '',
                asset TEXT DEFAULT '',
                title TEXT DEFAULT '',
                slug TEXT DEFAULT '',
                event_slug TEXT DEFAULT '',
                icon TEXT DEFAULT '',
                outcome TEXT DEFAULT '',
                outcome_index INTEGER,
                trade_fill_count INTEGER DEFAULT 0,
                buy_fill_count INTEGER DEFAULT 0,
                sell_fill_count INTEGER DEFAULT 0,
                buy_shares_micros INTEGER DEFAULT 0,
                sell_shares_micros INTEGER DEFAULT 0,
                redeem_shares_micros INTEGER DEFAULT 0,
                invested_usdc_micros INTEGER DEFAULT 0,
                sold_usdc_micros INTEGER DEFAULT 0,
                redeemed_usdc_micros INTEGER DEFAULT 0,
                redeem_count INTEGER DEFAULT 0,
                fee_paid_usdc_micros INTEGER DEFAULT 0,
                fee_unknown_fill_count INTEGER DEFAULT 0,
                first_timestamp INTEGER DEFAULT 0,
                last_timestamp INTEGER DEFAULT 0,
                latest_redeem_timestamp INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY(proxy_wallet, position_key, hour_start)
            ) WITHOUT ROWID
        """)
        cursor.execute("PRAGMA table_info(leaderboard_user_activity_aggregates)")
        aggregate_columns = {row[1] for row in cursor.fetchall()}
        if "redeem_shares_micros" not in aggregate_columns:
            cursor.execute(
                "ALTER TABLE leaderboard_user_activity_aggregates "
                "ADD COLUMN redeem_shares_micros INTEGER DEFAULT 0"
            )
        if "hour_start" not in aggregate_columns:
            # v2 迁移：旧结构（proxy_wallet, position_key）→ 新结构（+hour_start）。
            # 旧全历史行迁入 hour_start=-1 哨兵（全历史语义不变，旧消费方零改动）；
            # 小时桶由 ensure_aggregates_hourly_backfill 按钱包惰性回填。
            cursor.execute(
                "ALTER TABLE leaderboard_user_activity_aggregates "
                "RENAME TO leaderboard_user_activity_aggregates_legacy"
            )
            cursor.execute("""
                CREATE TABLE leaderboard_user_activity_aggregates (
                    proxy_wallet TEXT NOT NULL,
                    position_key TEXT NOT NULL,
                    hour_start INTEGER NOT NULL DEFAULT 0,
                    condition_id TEXT DEFAULT '',
                    asset TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    slug TEXT DEFAULT '',
                    event_slug TEXT DEFAULT '',
                    icon TEXT DEFAULT '',
                    outcome TEXT DEFAULT '',
                    outcome_index INTEGER,
                    trade_fill_count INTEGER DEFAULT 0,
                    buy_fill_count INTEGER DEFAULT 0,
                    sell_fill_count INTEGER DEFAULT 0,
                    buy_shares_micros INTEGER DEFAULT 0,
                    sell_shares_micros INTEGER DEFAULT 0,
                    redeem_shares_micros INTEGER DEFAULT 0,
                    invested_usdc_micros INTEGER DEFAULT 0,
                    sold_usdc_micros INTEGER DEFAULT 0,
                    redeemed_usdc_micros INTEGER DEFAULT 0,
                    redeem_count INTEGER DEFAULT 0,
                    fee_paid_usdc_micros INTEGER DEFAULT 0,
                    fee_unknown_fill_count INTEGER DEFAULT 0,
                    first_timestamp INTEGER DEFAULT 0,
                    last_timestamp INTEGER DEFAULT 0,
                    latest_redeem_timestamp INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now')),
                    updated_at TEXT DEFAULT (datetime('now')),
                    PRIMARY KEY(proxy_wallet, position_key, hour_start)
                ) WITHOUT ROWID
            """)
            cursor.execute("""
                INSERT INTO leaderboard_user_activity_aggregates (
                    proxy_wallet, position_key, hour_start, condition_id, asset, title, slug,
                    event_slug, icon, outcome, outcome_index, trade_fill_count, buy_fill_count,
                    sell_fill_count, buy_shares_micros, sell_shares_micros, redeem_shares_micros,
                    invested_usdc_micros, sold_usdc_micros, redeemed_usdc_micros, redeem_count,
                    fee_paid_usdc_micros, fee_unknown_fill_count, first_timestamp, last_timestamp,
                    latest_redeem_timestamp, created_at, updated_at
                ) SELECT proxy_wallet, position_key, -1, condition_id, asset, title, slug,
                    event_slug, icon, outcome, outcome_index, trade_fill_count, buy_fill_count,
                    sell_fill_count, buy_shares_micros, sell_shares_micros, redeem_shares_micros,
                    invested_usdc_micros, sold_usdc_micros, redeemed_usdc_micros, redeem_count,
                    fee_paid_usdc_micros, fee_unknown_fill_count, first_timestamp, last_timestamp,
                    latest_redeem_timestamp, created_at, updated_at
                FROM leaderboard_user_activity_aggregates_legacy
            """)
            cursor.execute("DROP TABLE leaderboard_user_activity_aggregates_legacy")

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_leaderboard_activity_aggregate_wallet_time
            ON leaderboard_user_activity_aggregates(proxy_wallet, hour_start, last_timestamp DESC)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_leaderboard_activity_aggregate_match
            ON leaderboard_user_activity_aggregates(proxy_wallet, condition_id, outcome)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_leaderboard_activity_aggregate_hour
            ON leaderboard_user_activity_aggregates(proxy_wallet, hour_start, position_key)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leaderboard_user_activity_rebates (
                proxy_wallet TEXT PRIMARY KEY,
                maker_rebate_count INTEGER DEFAULT 0,
                maker_rebate_usdc_micros INTEGER DEFAULT 0,
                taker_rebate_count INTEGER DEFAULT 0,
                taker_rebate_usdc_micros INTEGER DEFAULT 0,
                last_timestamp INTEGER DEFAULT 0,
                updated_at TEXT DEFAULT (datetime('now'))
            ) WITHOUT ROWID
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leaderboard_user_activity_unmatched_redeems (
                proxy_wallet TEXT NOT NULL,
                record_key TEXT NOT NULL,
                condition_id TEXT DEFAULT '',
                asset TEXT DEFAULT '',
                title TEXT DEFAULT '',
                outcome TEXT DEFAULT '',
                outcome_index INTEGER,
                size_micros INTEGER DEFAULT 0,
                usdc_size_micros INTEGER DEFAULT 0,
                timestamp INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY(proxy_wallet, record_key)
            ) WITHOUT ROWID
        """)
        cursor.execute("PRAGMA table_info(leaderboard_user_activity_unmatched_redeems)")
        unmatched_columns = {row[1] for row in cursor.fetchall()}
        if "size_micros" not in unmatched_columns:
            cursor.execute(
                "ALTER TABLE leaderboard_user_activity_unmatched_redeems "
                "ADD COLUMN size_micros INTEGER DEFAULT 0"
            )

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_leaderboard_activity_unmatched_market
            ON leaderboard_user_activity_unmatched_redeems(proxy_wallet, condition_id, outcome)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leaderboard_user_activity_sync_state (
                proxy_wallet TEXT PRIMARY KEY,
                checked_through_timestamp INTEGER DEFAULT 0,
                latest_activity_timestamp INTEGER DEFAULT 0,
                backfill_before_timestamp INTEGER DEFAULT 0,
                backfill_complete INTEGER DEFAULT 0,
                history_truncated INTEGER DEFAULT 0,
                last_success_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT (datetime('now'))
            ) WITHOUT ROWID
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leaderboard_user_activity_seen_keys (
                proxy_wallet TEXT NOT NULL,
                record_key TEXT NOT NULL,
                timestamp INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY(proxy_wallet, record_key)
            ) WITHOUT ROWID
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_leaderboard_activity_seen_wallet_time
            ON leaderboard_user_activity_seen_keys(proxy_wallet, timestamp)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leaderboard_user_activity_aggregation_migrations (
                migration_key TEXT PRIMARY KEY,
                snapshot_max_id INTEGER DEFAULT 0,
                snapshot_timestamp INTEGER DEFAULT 0,
                last_processed_id INTEGER DEFAULT 0,
                processed_records INTEGER DEFAULT 0,
                completed INTEGER DEFAULT 0,
                started_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now')),
                completed_at TEXT DEFAULT ''
            ) WITHOUT ROWID
        """)
        cursor.execute("""
            INSERT OR IGNORE INTO leaderboard_user_activity_aggregation_migrations (
                migration_key, snapshot_max_id, snapshot_timestamp, completed, completed_at
            )
            SELECT 'activity_v1', 0,
                   CASE WHEN COALESCE(MAX(id), 0) = 0
                        THEN CAST(strftime('%s', 'now') AS INTEGER) ELSE 0 END,
                   CASE WHEN COALESCE(MAX(id), 0) = 0 THEN 1 ELSE 0 END,
                   CASE WHEN COALESCE(MAX(id), 0) = 0 THEN datetime('now') ELSE '' END
            FROM leaderboard_user_activity
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leaderboard_user_activity_hourly (
                proxy_wallet TEXT NOT NULL,
                hour_start INTEGER NOT NULL,
                activity_count INTEGER DEFAULT 0,
                buy_count INTEGER DEFAULT 0,
                buy_usdc_micros INTEGER DEFAULT 0,
                sell_count INTEGER DEFAULT 0,
                sell_usdc_micros INTEGER DEFAULT 0,
                redeem_count INTEGER DEFAULT 0,
                redeem_usdc_micros INTEGER DEFAULT 0,
                maker_rebate_count INTEGER DEFAULT 0,
                maker_rebate_usdc_micros INTEGER DEFAULT 0,
                taker_rebate_count INTEGER DEFAULT 0,
                taker_rebate_usdc_micros INTEGER DEFAULT 0,
                reward_count INTEGER DEFAULT 0,
                reward_usdc_micros INTEGER DEFAULT 0,
                referral_reward_count INTEGER DEFAULT 0,
                referral_reward_usdc_micros INTEGER DEFAULT 0,
                ignored_count INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY(proxy_wallet, hour_start)
            ) WITHOUT ROWID
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_leaderboard_activity_hourly_time
            ON leaderboard_user_activity_hourly(hour_start, proxy_wallet)
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leaderboard_user_activity_hourly_seen_keys (
                proxy_wallet TEXT NOT NULL,
                record_key TEXT NOT NULL,
                timestamp INTEGER DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY(proxy_wallet, record_key)
            ) WITHOUT ROWID
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_leaderboard_activity_hourly_seen_wallet_time
            ON leaderboard_user_activity_hourly_seen_keys(proxy_wallet, timestamp)
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leaderboard_user_activity_hourly_sync_state (
                proxy_wallet TEXT PRIMARY KEY,
                checked_through_timestamp INTEGER DEFAULT 0,
                oldest_covered_timestamp INTEGER DEFAULT 0,
                latest_activity_timestamp INTEGER DEFAULT 0,
                backfill_before_timestamp INTEGER DEFAULT 0,
                backfill_complete INTEGER DEFAULT 0,
                history_truncated INTEGER DEFAULT 0,
                last_success_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT (datetime('now'))
            ) WITHOUT ROWID
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS leaderboard_user_roi_snapshots (
                proxy_wallet TEXT NOT NULL,
                data_date TEXT NOT NULL,
                as_of_timestamp INTEGER NOT NULL,
                day_roi REAL,
                week_roi REAL,
                month_roi REAL,
                all_roi REAL,
                recent_trades_roi_n INTEGER DEFAULT 30,
                recent_trades_roi REAL,
                recent_trades_count INTEGER DEFAULT 0,
                recent_trades_invested INTEGER DEFAULT 0,
                recent_trades_returned INTEGER DEFAULT 0,
                recent_trades_profit INTEGER DEFAULT 0,
                day_complete INTEGER DEFAULT 0,
                week_complete INTEGER DEFAULT 0,
                month_complete INTEGER DEFAULT 0,
                all_complete INTEGER DEFAULT 0,
                day_calculable INTEGER DEFAULT 0,
                week_calculable INTEGER DEFAULT 0,
                month_calculable INTEGER DEFAULT 0,
                all_calculable INTEGER DEFAULT 0,
                roi_data_source TEXT DEFAULT 'activity_hourly_cashflow',
                calculated_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY(proxy_wallet, data_date)
            ) WITHOUT ROWID
        """)
        # 兼容已有数据库：最近 N 单 ROI 作为现有 ROI 快照的扩展字段保存。
        cursor.execute("PRAGMA table_info(leaderboard_user_roi_snapshots)")
        roi_snapshot_cols = {r[1] for r in cursor.fetchall()}
        roi_snapshot_migrations = {
            "recent_trades_roi_n": "INTEGER DEFAULT 30",
            "recent_trades_roi": "REAL",
            "recent_trades_count": "INTEGER DEFAULT 0",
            "recent_trades_invested": "INTEGER DEFAULT 0",
            "recent_trades_returned": "INTEGER DEFAULT 0",
            "recent_trades_profit": "INTEGER DEFAULT 0",
        }
        for column, column_type in roi_snapshot_migrations.items():
            if column not in roi_snapshot_cols:
                cursor.execute(
                    f"ALTER TABLE leaderboard_user_roi_snapshots ADD COLUMN {column} {column_type}"
                )
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_leaderboard_roi_snapshots_date
            ON leaderboard_user_roi_snapshots(data_date, proxy_wallet)
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_diagnostic_roi_runs (
                run_id TEXT PRIMARY KEY,
                proxy_wallet TEXT NOT NULL,
                start_timestamp INTEGER NOT NULL,
                end_timestamp INTEGER NOT NULL,
                result_json TEXT NOT NULL,
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_user_diagnostic_roi_wallet
            ON user_diagnostic_roi_runs(proxy_wallet, created_at)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS followed_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                proxy_wallet TEXT NOT NULL UNIQUE,
                user_name TEXT DEFAULT '',
                x_username TEXT DEFAULT '',
                profile_image TEXT DEFAULT '',
                source TEXT DEFAULT 'leaderboard_tracker',
                status TEXT DEFAULT 'enabled',
                note TEXT DEFAULT '',
                alert_threshold REAL DEFAULT NULL,
                refresh_at TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        try:
            cursor.execute("PRAGMA table_info(followed_accounts)")
            follow_cols = {r[1] for r in cursor.fetchall()}
            if "status" not in follow_cols:
                cursor.execute("ALTER TABLE followed_accounts ADD COLUMN status TEXT DEFAULT 'enabled'")
            if "refresh_at" not in follow_cols:
                cursor.execute("ALTER TABLE followed_accounts ADD COLUMN refresh_at TEXT DEFAULT ''")
            if "alert_threshold" not in follow_cols:
                cursor.execute("ALTER TABLE followed_accounts ADD COLUMN alert_threshold REAL DEFAULT NULL")
        except Exception:
            pass

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS followed_position_value_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                proxy_wallet TEXT NOT NULL,
                user_name TEXT DEFAULT '',
                position_value REAL DEFAULT 0,
                previous_position_value REAL,
                delta_value REAL DEFAULT 0,
                max_profit REAL DEFAULT 0,
                threshold_value REAL DEFAULT 0,
                alert_required INTEGER DEFAULT 0,
                alert_sent INTEGER DEFAULT 0,
                error_msg TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_followed_position_history_wallet_time
            ON followed_position_value_history(proxy_wallet, created_at DESC)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS account_scores (
                proxy_wallet TEXT PRIMARY KEY,
                user_name TEXT DEFAULT '',
                expert_score REAL DEFAULT 0,
                hidden_master_score REAL DEFAULT 0,
                confidence REAL DEFAULT 0,
                base_score REAL DEFAULT 0,
                hidden_degree_score REAL DEFAULT 0,
                max_profit_dependency_ratio REAL,
                max_profit_dependency_penalty REAL DEFAULT 0,
                metrics_json TEXT DEFAULT '{}',
                score_json TEXT DEFAULT '{}',
                generated_at TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_account_scores_updated_at
            ON account_scores(updated_at DESC)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS account_pnl_history (
                proxy_wallet TEXT NOT NULL,
                interval TEXT NOT NULL DEFAULT 'all',
                fidelity TEXT NOT NULL DEFAULT '1d',
                points_json TEXT DEFAULT '[]',
                latest_pnl REAL DEFAULT 0,
                points_count INTEGER DEFAULT 0,
                fetched_at TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (proxy_wallet, interval, fidelity)
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_account_pnl_history_updated_at
            ON account_pnl_history(updated_at DESC)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_pnl_cache (
                proxy_wallet TEXT PRIMARY KEY,
                user_name TEXT DEFAULT '',
                avatar_url TEXT DEFAULT '',
                all_roi REAL,
                latest_pnl REAL DEFAULT 0,
                points_json TEXT DEFAULT '[]',
                position_value REAL DEFAULT 0,
                total_pnl REAL DEFAULT 0,
                total_volume REAL DEFAULT 0,
                max_win REAL DEFAULT 0,
                total_predictions INTEGER DEFAULT 0,
                fetched_at TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        # 老库迁移：补齐新增的 profile 指标列
        existing_cols = {
            row["name"]
            for row in cursor.execute("PRAGMA table_info(user_pnl_cache)").fetchall()
        }
        for col, col_type in [
            ("position_value", "REAL DEFAULT 0"),
            ("total_pnl", "REAL DEFAULT 0"),
            ("total_volume", "REAL DEFAULT 0"),
            ("max_win", "REAL DEFAULT 0"),
            ("total_predictions", "INTEGER DEFAULT 0"),
        ]:
            if col not in existing_cols:
                cursor.execute(f"ALTER TABLE user_pnl_cache ADD COLUMN {col} {col_type}")
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_user_pnl_cache_fetched_at
            ON user_pnl_cache(fetched_at DESC)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '',
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS polymarket_order_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                market_title TEXT DEFAULT '',
                outcome TEXT DEFAULT '',
                token_id TEXT DEFAULT '',
                side TEXT DEFAULT '',
                order_kind TEXT DEFAULT '',
                order_type TEXT DEFAULT '',
                amount_usdc REAL DEFAULT 0,
                price REAL,
                size REAL,
                status TEXT DEFAULT '',
                order_id TEXT DEFAULT '',
                error_msg TEXT DEFAULT '',
                request_data TEXT DEFAULT '{}',
                response_data TEXT DEFAULT '{}',
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_polymarket_order_attempts_created
            ON polymarket_order_attempts(created_at DESC)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS polymarket_user_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_uid TEXT NOT NULL UNIQUE,
                order_attempt_id INTEGER,
                order_id TEXT DEFAULT '',
                trade_id TEXT DEFAULT '',
                token_id TEXT NOT NULL,
                market_title TEXT DEFAULT '',
                outcome TEXT DEFAULT '',
                side TEXT DEFAULT '',
                order_kind TEXT DEFAULT '',
                order_type TEXT DEFAULT '',
                price REAL DEFAULT 0,
                size REAL DEFAULT 0,
                amount_usdc REAL DEFAULT 0,
                status TEXT DEFAULT '',
                reconcile_due_at TEXT DEFAULT '',
                raw_data TEXT DEFAULT '{}',
                created_at TEXT DEFAULT (datetime('now')),
                confirmed_at TEXT DEFAULT ''
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_polymarket_user_trades_token_time
            ON polymarket_user_trades(token_id, created_at DESC)
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_polymarket_user_trades_status_due
            ON polymarket_user_trades(status, reconcile_due_at)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS polymarket_user_positions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_id TEXT NOT NULL UNIQUE,
                market_title TEXT DEFAULT '',
                outcome TEXT DEFAULT '',
                side TEXT DEFAULT '',
                total_size REAL DEFAULT 0,
                avg_price REAL DEFAULT 0,
                cost_usdc REAL DEFAULT 0,
                current_price REAL DEFAULT 0,
                current_value REAL DEFAULT 0,
                status TEXT DEFAULT '',
                pending_size REAL DEFAULT 0,
                pending_amount REAL DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_polymarket_user_positions_status
            ON polymarket_user_positions(status, updated_at DESC)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS realtime_price_monitor_events (
                event_id TEXT PRIMARY KEY,
                slug TEXT DEFAULT '',
                title TEXT DEFAULT '',
                pm_url TEXT DEFAULT '',
                tag_slugs TEXT DEFAULT '',
                event_type TEXT DEFAULT '',
                start_time TEXT DEFAULT '',
                end_time TEXT DEFAULT '',
                volume REAL DEFAULT 0,
                monitor_status TEXT DEFAULT 'upcoming',
                hot_condition_count INTEGER DEFAULT 0,
                hot_token_count INTEGER DEFAULT 0,
                last_checked_at TEXT DEFAULT '',
                last_alert_at TEXT DEFAULT '',
                last_error TEXT DEFAULT '',
                raw_data TEXT DEFAULT '{}',
                started_monitoring_at TEXT DEFAULT '',
                ended_at TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_realtime_price_monitor_events_status_time
            ON realtime_price_monitor_events(monitor_status, start_time ASC, updated_at DESC)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS realtime_price_monitor_tokens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL,
                market_id TEXT NOT NULL,
                condition_id TEXT DEFAULT '',
                token_id TEXT NOT NULL UNIQUE,
                market_title TEXT DEFAULT '',
                outcome TEXT DEFAULT '',
                segment_label TEXT DEFAULT '',
                market_volume REAL DEFAULT 0,
                last_price REAL DEFAULT NULL,
                prev_price REAL DEFAULT NULL,
                change_pct REAL DEFAULT NULL,
                status TEXT DEFAULT 'watching',
                last_checked_at TEXT DEFAULT '',
                last_alert_at TEXT DEFAULT '',
                last_error TEXT DEFAULT '',
                ended_at TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now')),
                updated_at TEXT DEFAULT (datetime('now'))
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_realtime_price_monitor_tokens_event_status
            ON realtime_price_monitor_tokens(event_id, status, updated_at DESC)
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS realtime_price_monitor_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL,
                market_id TEXT NOT NULL,
                condition_id TEXT DEFAULT '',
                token_id TEXT DEFAULT '',
                market_title TEXT DEFAULT '',
                outcome TEXT DEFAULT '',
                segment_label TEXT DEFAULT '',
                event_title TEXT DEFAULT '',
                event_url TEXT DEFAULT '',
                previous_price REAL DEFAULT NULL,
                current_price REAL DEFAULT NULL,
                change_pct REAL DEFAULT NULL,
                alert_type TEXT DEFAULT '',
                message TEXT DEFAULT '',
                email_sent INTEGER DEFAULT 0,
                email_error TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now'))
            )
        """)
        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_realtime_price_monitor_alerts_event_time
            ON realtime_price_monitor_alerts(event_id, created_at DESC)
        """)

        conn.commit()
        conn.close()

    def insert_polymarket_order_attempt(self, record: Dict[str, Any]) -> int:
        """保存 Polymarket 下单尝试记录，不包含私钥等敏感信息。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO polymarket_order_attempts (
                    market_title, outcome, token_id, side, order_kind, order_type,
                    amount_usdc, price, size, status, order_id, error_msg,
                    request_data, response_data, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
            """, (
                record.get("market_title", "") or "",
                record.get("outcome", "") or "",
                record.get("token_id", "") or "",
                record.get("side", "") or "",
                record.get("order_kind", "") or "",
                record.get("order_type", "") or "",
                float(record.get("amount_usdc", 0) or 0),
                record.get("price"),
                record.get("size"),
                record.get("status", "") or "",
                record.get("order_id", "") or "",
                record.get("error_msg", "") or "",
                json.dumps(record.get("request_data", {}), ensure_ascii=False),
                json.dumps(record.get("response_data", {}), ensure_ascii=False),
            ))
            conn.commit()
            return int(cursor.lastrowid or 0)
        except Exception as e:
            print(f"Insert polymarket order attempt error: {e}")
            return 0
        finally:
            conn.close()

    @staticmethod
    def _trade_source_uid(record: Dict[str, Any]) -> str:
        source_uid = str(record.get("source_uid") or "").strip()
        if source_uid:
            return source_uid
        trade_id = str(record.get("trade_id") or "").strip()
        if trade_id:
            return f"trade:{trade_id}"
        order_id = str(record.get("order_id") or "").strip()
        token_id = str(record.get("token_id") or "").strip()
        side = str(record.get("side") or "").strip().upper()
        return (
            f"order:{order_id}:{token_id}:{side}:"
            f"{record.get('price', '')}:{record.get('size', '')}:{record.get('created_at', '')}"
        )

    def upsert_polymarket_user_trade(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """新增或更新一笔用户交易历史，用 source_uid 去重。"""
        token_id = str(record.get("token_id") or "").strip()
        if not token_id:
            return {"id": 0, "inserted": False}
        source_uid = self._trade_source_uid(record)
        status = str(record.get("status") or "pending_confirm").strip()
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        reconcile_due_at = record.get("reconcile_due_at") or (
            datetime.now() + timedelta(minutes=3)
        ).strftime("%Y-%m-%d %H:%M:%S")
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if status == "confirmed" and record.get("order_id"):
                cursor.execute("""
                    SELECT id FROM polymarket_user_trades
                    WHERE order_id = ? AND token_id = ? AND upper(side) = ?
                      AND status = 'pending_confirm'
                    ORDER BY datetime(created_at) DESC, id DESC
                    LIMIT 1
                """, (
                    str(record.get("order_id") or ""),
                    token_id,
                    str(record.get("side") or "").upper(),
                ))
                pending = cursor.fetchone()
                if pending:
                    cursor.execute("SELECT id FROM polymarket_user_trades WHERE source_uid = ?", (source_uid,))
                    if not cursor.fetchone():
                        cursor.execute("""
                            UPDATE polymarket_user_trades
                            SET source_uid = ?, trade_id = ?, price = ?, size = ?,
                                amount_usdc = ?, status = 'confirmed',
                                raw_data = ?, confirmed_at = ?, reconcile_due_at = ''
                            WHERE id = ?
                        """, (
                            source_uid,
                            record.get("trade_id", "") or "",
                            float(record.get("price") or 0),
                            float(record.get("size") or 0),
                            float(record.get("amount_usdc") or 0),
                            json.dumps(record.get("raw_data", {}), ensure_ascii=False),
                            record.get("confirmed_at") or now,
                            pending["id"],
                        ))
                        conn.commit()
                        return {"id": int(pending["id"]), "inserted": False, "updated_pending": True}

            cursor.execute("SELECT id FROM polymarket_user_trades WHERE source_uid = ?", (source_uid,))
            existing = cursor.fetchone()
            existing_source_id = int(existing["id"]) if existing else None

            cursor.execute("""
                INSERT INTO polymarket_user_trades (
                    source_uid, order_attempt_id, order_id, trade_id, token_id,
                    market_title, outcome, side, order_kind, order_type,
                    price, size, amount_usdc, status, reconcile_due_at,
                    raw_data, created_at, confirmed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_uid) DO UPDATE SET
                    order_id = COALESCE(NULLIF(excluded.order_id, ''), polymarket_user_trades.order_id),
                    trade_id = COALESCE(NULLIF(excluded.trade_id, ''), polymarket_user_trades.trade_id),
                    market_title = COALESCE(NULLIF(excluded.market_title, ''), polymarket_user_trades.market_title),
                    outcome = COALESCE(NULLIF(excluded.outcome, ''), polymarket_user_trades.outcome),
                    side = COALESCE(NULLIF(excluded.side, ''), polymarket_user_trades.side),
                    order_kind = COALESCE(NULLIF(excluded.order_kind, ''), polymarket_user_trades.order_kind),
                    order_type = COALESCE(NULLIF(excluded.order_type, ''), polymarket_user_trades.order_type),
                    price = CASE WHEN excluded.price > 0 THEN excluded.price ELSE polymarket_user_trades.price END,
                    size = CASE WHEN excluded.size > 0 THEN excluded.size ELSE polymarket_user_trades.size END,
                    amount_usdc = CASE WHEN excluded.amount_usdc > 0 THEN excluded.amount_usdc ELSE polymarket_user_trades.amount_usdc END,
                    status = excluded.status,
                    reconcile_due_at = COALESCE(NULLIF(excluded.reconcile_due_at, ''), polymarket_user_trades.reconcile_due_at),
                    raw_data = excluded.raw_data,
                    confirmed_at = COALESCE(NULLIF(excluded.confirmed_at, ''), polymarket_user_trades.confirmed_at)
            """, (
                source_uid,
                record.get("order_attempt_id"),
                record.get("order_id", "") or "",
                record.get("trade_id", "") or "",
                token_id,
                record.get("market_title", "") or "",
                record.get("outcome", "") or "",
                str(record.get("side") or "").upper(),
                record.get("order_kind", "") or "",
                record.get("order_type", "") or "",
                float(record.get("price") or 0),
                float(record.get("size") or 0),
                float(record.get("amount_usdc") or 0),
                status,
                reconcile_due_at if status == "pending_confirm" else "",
                json.dumps(record.get("raw_data", {}), ensure_ascii=False),
                record.get("created_at") or now,
                record.get("confirmed_at") or (now if status == "confirmed" else ""),
            ))
            conn.commit()
            cursor.execute("SELECT id FROM polymarket_user_trades WHERE source_uid = ?", (source_uid,))
            row = cursor.fetchone()
            return {"id": int(row["id"] if row else 0), "inserted": existing_source_id is None}
        except Exception as e:
            print(f"Upsert polymarket user trade error: {e}")
            return {"id": 0, "inserted": False}
        finally:
            conn.close()

    def mark_due_user_trades_unconfirmed(self) -> int:
        """把已到校准时间但仍未确认的本地交易标为未成交，用于聚合持仓回滚。"""
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE polymarket_user_trades
                SET status = 'unconfirmed'
                WHERE status = 'pending_confirm'
                  AND reconcile_due_at != ''
                  AND reconcile_due_at <= ?
            """, (now,))
            conn.commit()
            return int(cursor.rowcount or 0)
        except Exception as e:
            print(f"Mark due user trades unconfirmed error: {e}")
            return 0
        finally:
            conn.close()

    def rebuild_polymarket_user_positions(self) -> int:
        """根据交易历史重建按 token_id 聚合的我的持仓。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT * FROM polymarket_user_trades
                WHERE status IN ('pending_confirm', 'confirmed', 'partial_confirm')
                ORDER BY datetime(created_at) ASC, id ASC
            """)
            positions: Dict[str, Dict[str, Any]] = {}
            for trade in [dict(r) for r in cursor.fetchall()]:
                token_id = str(trade.get("token_id") or "").strip()
                if not token_id:
                    continue
                pos = positions.setdefault(token_id, {
                    "token_id": token_id,
                    "market_title": trade.get("market_title") or "",
                    "outcome": trade.get("outcome") or "",
                    "side": "BUY",
                    "total_size": 0.0,
                    "avg_price": 0.0,
                    "cost_usdc": 0.0,
                    "current_price": 0.0,
                    "current_value": 0.0,
                    "status": "confirmed",
                    "pending_size": 0.0,
                    "pending_amount": 0.0,
                })
                if trade.get("market_title"):
                    pos["market_title"] = trade.get("market_title")
                if trade.get("outcome"):
                    pos["outcome"] = trade.get("outcome")
                side = str(trade.get("side") or "BUY").upper()
                size = max(0.0, float(trade.get("size") or 0))
                price = max(0.0, float(trade.get("price") or 0))
                amount = max(0.0, float(trade.get("amount_usdc") or (size * price)))
                trade_status = str(trade.get("status") or "")
                if trade_status == "partial_confirm" and pos["status"] != "pending_confirm":
                    pos["status"] = "partial_confirm"
                if trade_status == "pending_confirm":
                    pos["status"] = "pending_confirm"
                    pos["pending_size"] += size if side == "BUY" else -size
                    pos["pending_amount"] += amount if side == "BUY" else -amount
                if side == "SELL":
                    sell_size = min(size, pos["total_size"])
                    pos["cost_usdc"] = max(0.0, pos["cost_usdc"] - pos["avg_price"] * sell_size)
                    pos["total_size"] = max(0.0, pos["total_size"] - sell_size)
                    pos["avg_price"] = pos["cost_usdc"] / pos["total_size"] if pos["total_size"] > 0 else 0.0
                else:
                    pos["total_size"] += size
                    pos["cost_usdc"] += amount
                    pos["avg_price"] = pos["cost_usdc"] / pos["total_size"] if pos["total_size"] > 0 else 0.0
                if price > 0:
                    pos["current_price"] = price
                pos["current_value"] = pos["total_size"] * (pos["current_price"] or pos["avg_price"])

            cursor.execute("DELETE FROM polymarket_user_positions")
            for pos in positions.values():
                if pos["total_size"] <= 0:
                    pos["status"] = "pending_close" if abs(pos["pending_size"]) > 0 else "closed"
                cursor.execute("""
                    INSERT INTO polymarket_user_positions (
                        token_id, market_title, outcome, side, total_size, avg_price,
                        cost_usdc, current_price, current_value, status,
                        pending_size, pending_amount, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
                """, (
                    pos["token_id"], pos["market_title"], pos["outcome"], pos["side"],
                    pos["total_size"], pos["avg_price"], pos["cost_usdc"],
                    pos["current_price"], pos["current_value"], pos["status"],
                    pos["pending_size"], pos["pending_amount"],
                ))
            conn.commit()
            return len(positions)
        except Exception as e:
            print(f"Rebuild polymarket user positions error: {e}")
            return 0
        finally:
            conn.close()

    def update_user_position_market_values(self, position_rows: List[Dict[str, Any]]) -> int:
        """用外部实时持仓结果补充当前价格和当前价值。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        updated = 0
        try:
            for row in position_rows or []:
                token_id = str(row.get("asset") or row.get("token_id") or row.get("tokenId") or "").strip()
                if not token_id:
                    continue
                def pick(keys: List[str]) -> Any:
                    for key in keys:
                        if key in row and row.get(key) is not None and row.get(key) != "":
                            return row.get(key)
                    return ""

                cursor.execute("""
                    UPDATE polymarket_user_positions
                    SET current_price = COALESCE(NULLIF(?, ''), current_price),
                        current_value = COALESCE(NULLIF(?, ''), current_value),
                        market_title = COALESCE(NULLIF(?, ''), market_title),
                        outcome = COALESCE(NULLIF(?, ''), outcome),
                        updated_at = datetime('now')
                    WHERE token_id = ?
                """, (
                    pick(["curPrice", "cur_price", "currentPrice", "current_price"]),
                    pick(["currentValue", "current_value", "value"]),
                    pick(["title", "market", "market_title"]),
                    pick(["outcome"]),
                    token_id,
                ))
                updated += cursor.rowcount or 0
            conn.commit()
            return updated
        except Exception as e:
            print(f"Update user position market values error: {e}")
            return updated
        finally:
            conn.close()

    def upsert_realtime_price_monitor_event(self, record: Dict[str, Any]) -> bool:
        """保存实时价格监控事件状态。"""
        event_id = str(record.get("event_id") or "").strip()
        if not event_id:
            return False
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO realtime_price_monitor_events (
                    event_id, slug, title, pm_url, tag_slugs, event_type,
                    start_time, end_time, volume, monitor_status,
                    hot_condition_count, hot_token_count, last_checked_at,
                    last_alert_at, last_error, raw_data, started_monitoring_at,
                    ended_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
                ON CONFLICT(event_id) DO UPDATE SET
                    slug = COALESCE(NULLIF(excluded.slug, ''), realtime_price_monitor_events.slug),
                    title = COALESCE(NULLIF(excluded.title, ''), realtime_price_monitor_events.title),
                    pm_url = COALESCE(NULLIF(excluded.pm_url, ''), realtime_price_monitor_events.pm_url),
                    tag_slugs = COALESCE(NULLIF(excluded.tag_slugs, ''), realtime_price_monitor_events.tag_slugs),
                    event_type = COALESCE(NULLIF(excluded.event_type, ''), realtime_price_monitor_events.event_type),
                    start_time = COALESCE(NULLIF(excluded.start_time, ''), realtime_price_monitor_events.start_time),
                    end_time = COALESCE(NULLIF(excluded.end_time, ''), realtime_price_monitor_events.end_time),
                    volume = CASE WHEN excluded.volume > 0 THEN excluded.volume ELSE realtime_price_monitor_events.volume END,
                    monitor_status = excluded.monitor_status,
                    hot_condition_count = CASE WHEN excluded.hot_condition_count >= 0 THEN excluded.hot_condition_count ELSE realtime_price_monitor_events.hot_condition_count END,
                    hot_token_count = CASE WHEN excluded.hot_token_count >= 0 THEN excluded.hot_token_count ELSE realtime_price_monitor_events.hot_token_count END,
                    last_checked_at = COALESCE(NULLIF(excluded.last_checked_at, ''), realtime_price_monitor_events.last_checked_at),
                    last_alert_at = COALESCE(NULLIF(excluded.last_alert_at, ''), realtime_price_monitor_events.last_alert_at),
                    last_error = COALESCE(NULLIF(excluded.last_error, ''), realtime_price_monitor_events.last_error),
                    raw_data = excluded.raw_data,
                    started_monitoring_at = COALESCE(NULLIF(excluded.started_monitoring_at, ''), realtime_price_monitor_events.started_monitoring_at),
                    ended_at = COALESCE(NULLIF(excluded.ended_at, ''), realtime_price_monitor_events.ended_at),
                    updated_at = datetime('now')
            """, (
                event_id,
                record.get("slug", "") or "",
                record.get("title", "") or "",
                record.get("pm_url", "") or "",
                record.get("tag_slugs", "") or "",
                record.get("event_type", "") or "",
                record.get("start_time", "") or "",
                record.get("end_time", "") or "",
                float(record.get("volume", 0) or 0),
                record.get("monitor_status", "upcoming") or "upcoming",
                int(record.get("hot_condition_count", 0) or 0),
                int(record.get("hot_token_count", 0) or 0),
                record.get("last_checked_at", "") or "",
                record.get("last_alert_at", "") or "",
                record.get("last_error", "") or "",
                json.dumps(record.get("raw_data", {}), ensure_ascii=False),
                record.get("started_monitoring_at", "") or "",
                record.get("ended_at", "") or "",
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Upsert realtime price monitor event error: {e}")
            return False
        finally:
            conn.close()

    def upsert_realtime_price_monitor_token(self, record: Dict[str, Any]) -> bool:
        """保存实时价格监控 token 状态。"""
        token_id = str(record.get("token_id") or "").strip()
        event_id = str(record.get("event_id") or "").strip()
        market_id = str(record.get("market_id") or "").strip()
        if not token_id or not event_id or not market_id:
            return False
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO realtime_price_monitor_tokens (
                    event_id, market_id, condition_id, token_id, market_title,
                    outcome, segment_label, market_volume, last_price, prev_price,
                    change_pct, status, last_checked_at, last_alert_at,
                    last_error, ended_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
                ON CONFLICT(token_id) DO UPDATE SET
                    event_id = excluded.event_id,
                    market_id = excluded.market_id,
                    condition_id = COALESCE(NULLIF(excluded.condition_id, ''), realtime_price_monitor_tokens.condition_id),
                    market_title = COALESCE(NULLIF(excluded.market_title, ''), realtime_price_monitor_tokens.market_title),
                    outcome = COALESCE(NULLIF(excluded.outcome, ''), realtime_price_monitor_tokens.outcome),
                    segment_label = COALESCE(NULLIF(excluded.segment_label, ''), realtime_price_monitor_tokens.segment_label),
                    market_volume = CASE WHEN excluded.market_volume > 0 THEN excluded.market_volume ELSE realtime_price_monitor_tokens.market_volume END,
                    prev_price = COALESCE(excluded.prev_price, realtime_price_monitor_tokens.prev_price),
                    last_price = COALESCE(excluded.last_price, realtime_price_monitor_tokens.last_price),
                    change_pct = COALESCE(excluded.change_pct, realtime_price_monitor_tokens.change_pct),
                    status = excluded.status,
                    last_checked_at = COALESCE(NULLIF(excluded.last_checked_at, ''), realtime_price_monitor_tokens.last_checked_at),
                    last_alert_at = COALESCE(NULLIF(excluded.last_alert_at, ''), realtime_price_monitor_tokens.last_alert_at),
                    last_error = COALESCE(NULLIF(excluded.last_error, ''), realtime_price_monitor_tokens.last_error),
                    ended_at = COALESCE(NULLIF(excluded.ended_at, ''), realtime_price_monitor_tokens.ended_at),
                    updated_at = datetime('now')
            """, (
                event_id,
                market_id,
                record.get("condition_id", "") or "",
                token_id,
                record.get("market_title", "") or "",
                record.get("outcome", "") or "",
                record.get("segment_label", "") or "",
                float(record.get("market_volume", 0) or 0),
                record.get("last_price"),
                record.get("prev_price"),
                record.get("change_pct"),
                record.get("status", "watching") or "watching",
                record.get("last_checked_at", "") or "",
                record.get("last_alert_at", "") or "",
                record.get("last_error", "") or "",
                record.get("ended_at", "") or "",
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Upsert realtime price monitor token error: {e}")
            return False
        finally:
            conn.close()

    def insert_realtime_price_monitor_alert(self, record: Dict[str, Any]) -> bool:
        """保存实时价格告警历史。"""
        event_id = str(record.get("event_id") or "").strip()
        market_id = str(record.get("market_id") or "").strip()
        if not event_id or not market_id:
            return False
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO realtime_price_monitor_alerts (
                    event_id, market_id, condition_id, token_id, market_title,
                    outcome, segment_label, event_title, event_url,
                    previous_price, current_price, change_pct, alert_type,
                    message, email_sent, email_error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
            """, (
                event_id,
                market_id,
                record.get("condition_id", "") or "",
                record.get("token_id", "") or "",
                record.get("market_title", "") or "",
                record.get("outcome", "") or "",
                record.get("segment_label", "") or "",
                record.get("event_title", "") or "",
                record.get("event_url", "") or "",
                record.get("previous_price"),
                record.get("current_price"),
                record.get("change_pct"),
                record.get("alert_type", "") or "",
                record.get("message", "") or "",
                1 if record.get("email_sent") else 0,
                record.get("email_error", "") or "",
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Insert realtime price monitor alert error: {e}")
            return False
        finally:
            conn.close()

    def delete_realtime_price_monitor_event(self, event_id: str) -> bool:
        event_id = str(event_id or "").strip()
        if not event_id:
            return False
        conn = self._get_conn()
        try:
            conn.execute("DELETE FROM realtime_price_monitor_alerts WHERE event_id = ?", (event_id,))
            conn.execute("DELETE FROM realtime_price_monitor_tokens WHERE event_id = ?", (event_id,))
            conn.execute("DELETE FROM realtime_price_monitor_events WHERE event_id = ?", (event_id,))
            conn.commit()
            return True
        except Exception as e:
            print(f"Delete realtime price monitor event error: {e}")
            return False
        finally:
            conn.close()

    def update_realtime_price_monitor_event_status(
        self,
        event_id: str,
        monitor_status: str,
        last_checked_at: str = "",
        last_error: str = "",
        ended_at: str = "",
    ) -> bool:
        event_id = str(event_id or "").strip()
        monitor_status = str(monitor_status or "").strip() or "upcoming"
        if not event_id:
            return False
        conn = self._get_conn()
        try:
            conn.execute(
                """
                UPDATE realtime_price_monitor_events
                SET monitor_status = ?,
                    last_checked_at = COALESCE(NULLIF(?, ''), last_checked_at),
                    last_error = COALESCE(NULLIF(?, ''), last_error),
                    ended_at = COALESCE(NULLIF(?, ''), ended_at),
                    updated_at = datetime('now')
                WHERE event_id = ?
                """,
                (monitor_status, last_checked_at, last_error, ended_at, event_id),
            )
            conn.commit()
            return True
        except Exception as e:
            print(f"Update realtime price monitor event status error: {e}")
            return False
        finally:
            conn.close()

    def list_realtime_price_monitor_events(
        self,
        status: str = "",
        keyword: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """查询实时价格监控事件列表。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            status = str(status or "").strip()
            keyword = str(keyword or "").strip()
            conditions = []
            params: List[Any] = []
            if status and status != "all":
                conditions.append("e.monitor_status = ?")
                params.append(status)
            if keyword:
                like = f"%{keyword}%"
                conditions.append("(e.title LIKE ? OR e.slug LIKE ? OR e.tag_slugs LIKE ?)")
                params.extend([like, like, like])
            where_sql = "WHERE " + " AND ".join(conditions) if conditions else ""

            cursor.execute(f"""
                SELECT COUNT(*) AS cnt
                FROM realtime_price_monitor_events e
                {where_sql}
            """, params)
            total = int(cursor.fetchone()["cnt"] or 0)

            cursor.execute(f"""
                SELECT
                    e.*,
                    COUNT(DISTINCT t.condition_id) AS condition_count,
                    COUNT(DISTINCT CASE WHEN t.status != 'ended' THEN t.token_id END) AS active_token_count,
                    COUNT(DISTINCT t.token_id) AS token_count,
                    MAX(t.last_checked_at) AS token_last_checked_at,
                    MAX(a.created_at) AS alert_last_at
                FROM realtime_price_monitor_events e
                LEFT JOIN realtime_price_monitor_tokens t ON t.event_id = e.event_id
                LEFT JOIN realtime_price_monitor_alerts a ON a.event_id = e.event_id
                {where_sql}
                GROUP BY e.event_id
                ORDER BY datetime(e.start_time) ASC, datetime(e.updated_at) DESC
                LIMIT ? OFFSET ?
            """, [*params, limit, offset])
            items = [dict(r) for r in cursor.fetchall()]
            return {"items": items, "total": total}
        except Exception as e:
            print(f"List realtime price monitor events error: {e}")
            return {"items": [], "total": 0}
        finally:
            conn.close()

    def get_realtime_price_monitor_event(self, event_id: str) -> Optional[Dict[str, Any]]:
        event_id = str(event_id or "").strip()
        if not event_id:
            return None
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT * FROM realtime_price_monitor_events WHERE event_id = ? LIMIT 1
            """, (event_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_realtime_price_monitor_tokens(self, event_id: str) -> List[Dict[str, Any]]:
        event_id = str(event_id or "").strip()
        if not event_id:
            return []
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT * FROM realtime_price_monitor_tokens
                WHERE event_id = ?
                ORDER BY status ASC, market_volume DESC, updated_at DESC, id ASC
            """, (event_id,))
            return [dict(r) for r in cursor.fetchall()]
        finally:
            conn.close()

    def list_realtime_price_monitor_alerts(self, event_id: str = "", limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        event_id = str(event_id or "").strip()
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            conditions = []
            params: List[Any] = []
            if event_id:
                conditions.append("event_id = ?")
                params.append(event_id)
            where_sql = "WHERE " + " AND ".join(conditions) if conditions else ""
            cursor.execute(f"SELECT COUNT(*) AS cnt FROM realtime_price_monitor_alerts {where_sql}", params)
            total = int(cursor.fetchone()["cnt"] or 0)
            cursor.execute(f"""
                SELECT * FROM realtime_price_monitor_alerts
                {where_sql}
                ORDER BY datetime(created_at) DESC, id DESC
                LIMIT ? OFFSET ?
            """, [*params, limit, offset])
            return {"items": [dict(r) for r in cursor.fetchall()], "total": total}
        finally:
            conn.close()

    def list_polymarket_user_positions(self, include_closed: bool = False) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            where_sql = "" if include_closed else "WHERE status != 'closed' OR total_size > 0"
            cursor.execute(f"""
                SELECT * FROM polymarket_user_positions
                {where_sql}
                ORDER BY current_value DESC, updated_at DESC, id DESC
            """)
            return [dict(r) for r in cursor.fetchall()]
        except Exception as e:
            print(f"List polymarket user positions error: {e}")
            return []
        finally:
            conn.close()

    def list_polymarket_user_trades(self, limit: int = 100, offset: int = 0) -> Dict[str, Any]:
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT COUNT(*) AS cnt FROM polymarket_user_trades")
            total = int(cursor.fetchone()["cnt"] or 0)
            cursor.execute("""
                SELECT * FROM polymarket_user_trades
                ORDER BY datetime(created_at) DESC, id DESC
                LIMIT ? OFFSET ?
            """, (limit, offset))
            return {"items": [dict(r) for r in cursor.fetchall()], "total": total}
        except Exception as e:
            print(f"List polymarket user trades error: {e}")
            return {"items": [], "total": 0}
        finally:
            conn.close()

    def insert_event(self, event: Dict[str, Any]) -> bool:
        """插入或更新赛事"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO events (event_id, slug, title, game, league, start_time,
                                   end_time, status, teams, tag_ids, series_id, raw_data,
                                   volume, volume_24hr, open_interest, liquidity,
                                   comment_count, live, pm_sport, pm_url, data_updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    slug=excluded.slug,
                    title=excluded.title,
                    game=excluded.game,
                    league=excluded.league,
                    end_time=excluded.end_time,
                    status=excluded.status,
                    teams=excluded.teams,
                    tag_ids=excluded.tag_ids,
                    start_time=excluded.start_time,
                    raw_data=excluded.raw_data,
                    volume=excluded.volume,
                    volume_24hr=excluded.volume_24hr,
                    open_interest=excluded.open_interest,
                    liquidity=excluded.liquidity,
                    comment_count=excluded.comment_count,
                    live=excluded.live,
                    pm_sport=excluded.pm_sport,
                    pm_url=excluded.pm_url,
                    data_updated_at=excluded.data_updated_at,
                    updated_at=datetime('now')
            """, (
                event["event_id"], event.get("slug"), event.get("title"),
                event.get("game"), event.get("league"), event.get("start_time"),
                event.get("end_time"), event.get("status", "pending"),
                json.dumps(event.get("teams", [])),
                json.dumps(event.get("tag_ids", [])),
                event.get("series_id"),
                json.dumps(event.get("raw_data", {})),
                float(event.get("volume", 0) or 0),
                float(event.get("volume_24hr", 0) or 0),
                float(event.get("open_interest", 0) or 0),
                float(event.get("liquidity", 0) or 0),
                int(event.get("comment_count", 0) or 0),
                int(event.get("live", 0) or 0),
                event.get("pm_sport"),
                event.get("pm_url"),
                event.get("data_updated_at"),
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Insert event error: {e}")
            return False
        finally:
            conn.close()

    def list_market_events(
        self,
        keyword: str = "",
        event_type: str = "",
        limit: int = 2000,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """查询市场管理事件列表，日期范围由上层按时区做精确过滤。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            conditions = []
            params: List[Any] = []
            keyword = (keyword or "").strip()
            event_type = (event_type or "").strip()

            if keyword:
                like = f"%{keyword}%"
                conditions.append("(title LIKE ? OR slug LIKE ? OR event_id LIKE ?)")
                params.extend([like, like, like])

            if event_type:
                like = f"%{event_type}%"
                conditions.append("(game LIKE ? OR league LIKE ? OR pm_sport LIKE ? OR tag_ids LIKE ? OR raw_data LIKE ?)")
                params.extend([like, like, like, like, like])

            where_sql = "WHERE " + " AND ".join(conditions) if conditions else ""
            cursor.execute(f"SELECT COUNT(*) AS cnt FROM events {where_sql}", params)
            total = int(cursor.fetchone()["cnt"] or 0)

            cursor.execute(f"""
                SELECT *
                FROM events
                {where_sql}
                ORDER BY datetime(start_time) ASC, start_time ASC, updated_at DESC
                LIMIT ? OFFSET ?
            """, [*params, limit, offset])

            items = []
            for row in cursor.fetchall():
                item = dict(row)
                for key in ("teams", "tag_ids", "raw_data"):
                    value = item.get(key)
                    if isinstance(value, str):
                        try:
                            item[key] = json.loads(value) if value else ([] if key != "raw_data" else {})
                        except Exception:
                            item[key] = [] if key != "raw_data" else {}
                items.append(item)

            return {"items": items, "total": total}
        except Exception as e:
            print(f"List market events error: {e}")
            return {"items": [], "total": 0}
        finally:
            conn.close()

    def get_market_event(self, event_id: str = "", slug: str = "") -> Optional[Dict[str, Any]]:
        """按 event_id 或 slug 查询单个市场管理事件。"""
        event_id = str(event_id or "").strip()
        slug = str(slug or "").strip()
        if not event_id and not slug:
            return None
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if event_id:
                cursor.execute("SELECT * FROM events WHERE event_id = ? LIMIT 1", (event_id,))
            else:
                cursor.execute("SELECT * FROM events WHERE slug = ? LIMIT 1", (slug,))
            row = cursor.fetchone()
            if not row:
                return None
            item = dict(row)
            for key in ("teams", "tag_ids", "raw_data"):
                value = item.get(key)
                if isinstance(value, str):
                    try:
                        item[key] = json.loads(value) if value else ([] if key != "raw_data" else {})
                    except Exception:
                        item[key] = [] if key != "raw_data" else {}
            return item
        except Exception as e:
            print(f"Get market event error: {e}")
            return None
        finally:
            conn.close()

    def update_market_event_raw_data(self, event_id: str, raw_data: Dict[str, Any]) -> bool:
        """更新市场事件原始数据，供按需补全 markets 使用。"""
        event_id = str(event_id or "").strip()
        if not event_id:
            return False
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE events
                SET raw_data = ?, updated_at = datetime('now')
                WHERE event_id = ?
            """, (json.dumps(raw_data or {}, ensure_ascii=False), event_id))
            conn.commit()
            return (cursor.rowcount or 0) > 0
        except Exception as e:
            print(f"Update market event raw data error: {e}")
            return False
        finally:
            conn.close()

    def update_event_volume(self, event_id: str, volume_data: Dict[str, Any]) -> bool:
        """更新事件交易量与相关热度字段。"""
        if not event_id:
            return False
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE events
                SET volume = COALESCE(?, volume),
                    volume_24hr = COALESCE(?, volume_24hr),
                    open_interest = COALESCE(?, open_interest),
                    liquidity = COALESCE(?, liquidity),
                    data_updated_at = COALESCE(NULLIF(?, ''), data_updated_at),
                    raw_data = COALESCE(NULLIF(?, ''), raw_data),
                    updated_at = datetime('now')
                WHERE event_id = ?
            """, (
                volume_data.get("volume"),
                volume_data.get("volume_24hr"),
                volume_data.get("open_interest"),
                volume_data.get("liquidity"),
                volume_data.get("data_updated_at") or "",
                json.dumps(volume_data.get("raw_data")) if volume_data.get("raw_data") else "",
                event_id,
            ))
            conn.commit()
            return (cursor.rowcount or 0) > 0
        except Exception as e:
            print(f"Update event volume error: {e}")
            return False
        finally:
            conn.close()

    def insert_market(self, market: Dict[str, Any]) -> bool:
        """插入或更新市场"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO markets (market_id, event_id, condition_id, clob_token_ids,
                                    question, outcomes, outcome_prices, volume, liquidity,
                                    volume_24hr, end_date, active, closed, raw_data)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(market_id) DO UPDATE SET
                    outcome_prices=excluded.outcome_prices,
                    volume=excluded.volume,
                    liquidity=excluded.liquidity,
                    volume_24hr=excluded.volume_24hr,
                    active=excluded.active,
                    closed=excluded.closed,
                    raw_data=excluded.raw_data,
                    updated_at=datetime('now')
            """, (
                market["market_id"], market.get("event_id"), market.get("condition_id"),
                json.dumps(market.get("clob_token_ids", [])),
                market.get("question"), json.dumps(market.get("outcomes", [])),
                json.dumps(market.get("outcome_prices", [])),
                market.get("volume", 0), market.get("liquidity", 0),
                market.get("volume_24hr", 0), market.get("end_date"),
                1 if market.get("active", True) else 0,
                1 if market.get("closed", False) else 0,
                json.dumps(market.get("raw_data", {}))
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Insert market error: {e}")
            return False
        finally:
            conn.close()

    def insert_match(self, match: Dict[str, Any]) -> bool:
        """插入或更新比赛数据"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO match_data (match_id, game, team_home, team_away,
                                       start_time, status, score_home, score_away,
                                       league, format, current_map, odds_home, odds_away,
                                       source, raw_data)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(match_id) DO UPDATE SET
                    status=excluded.status,
                    score_home=excluded.score_home,
                    score_away=excluded.score_away,
                    current_map=excluded.current_map,
                    odds_home=excluded.odds_home,
                    odds_away=excluded.odds_away,
                    raw_data=excluded.raw_data,
                    updated_at=datetime('now')
            """, (
                match["match_id"], match.get("game"), match.get("team_home"),
                match.get("team_away"), match.get("start_time"), match.get("status", "upcoming"),
                match.get("score_home", 0), match.get("score_away", 0),
                match.get("league"), match.get("format"), match.get("current_map"),
                match.get("odds_home"), match.get("odds_away"),
                match.get("source"), json.dumps(match.get("raw_data", {}))
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Insert match error: {e}")
            return False
        finally:
            conn.close()

    def insert_prediction(self, pred: Dict[str, Any]) -> bool:
        """插入预测结果"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO predictions (prediction_id, match_id, game, stage,
                                        team_home, team_away, pred_winner, pred_confidence,
                                        pred_prob_home, pred_prob_away,
                                        polymarket_price_home, polymarket_price_away,
                                        signal_type, signal_strength, model_version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                pred["prediction_id"], pred.get("match_id"), pred.get("game"),
                pred.get("stage"), pred.get("team_home"), pred.get("team_away"),
                pred.get("pred_winner"), pred.get("pred_confidence"),
                pred.get("pred_prob_home"), pred.get("pred_prob_away"),
                pred.get("polymarket_price_home"), pred.get("polymarket_price_away"),
                pred.get("signal_type"), pred.get("signal_strength"),
                pred.get("model_version")
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Insert prediction error: {e}")
            return False
        finally:
            conn.close()

    def insert_orderbook(self, ob: Dict[str, Any]) -> bool:
        """插入订单簿快照"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO orderbook_snapshots (token_id, market_id, timestamp,
                                                best_bid, best_ask, midpoint, spread,
                                                bids, asks, tick_size, min_order_size)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                ob.get("token_id"), ob.get("market_id"), ob.get("timestamp"),
                ob.get("best_bid"), ob.get("best_ask"), ob.get("midpoint"),
                ob.get("spread"), json.dumps(ob.get("bids", [])),
                json.dumps(ob.get("asks", [])), ob.get("tick_size"),
                ob.get("min_order_size")
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Insert orderbook error: {e}")
            return False
        finally:
            conn.close()

    def get_existing_event_ids(self, game: str = None) -> set:
        """获取已落库的 Gamma event_id 集合，供增量判断"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if game:
                cursor.execute("SELECT event_id FROM events WHERE game = ?", (game,))
            else:
                cursor.execute("SELECT event_id FROM events")
            return {r["event_id"] for r in cursor.fetchall() if r["event_id"]}
        finally:
            conn.close()

    def get_mapping_by_event_and_source(self, polymarket_event_id: str,
                                        external_source: str) -> Optional[Dict]:
        """查某事件在某源下已有映射，避免重复插入（取置信度最高一条）"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT * FROM data_source_mapping
                WHERE polymarket_event_id = ? AND external_source IS ?
                ORDER BY confidence DESC
                LIMIT 1
            """, (polymarket_event_id, external_source))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def insert_mapping(self, mapping: Dict[str, Any]) -> bool:
        """按 (polymarket_event_id, external_source) upsert 数据源映射，避免重复堆积

        同一 Gamma 事件对同一外部源只保留一条映射（每次覆盖）。
        """
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            pm_id = mapping.get("polymarket_event_id")
            source = mapping.get("external_source")
            cursor.execute(
                "SELECT id FROM data_source_mapping "
                "WHERE polymarket_event_id = ? AND external_source IS ?",
                (pm_id, source)
            )
            row = cursor.fetchone()
            if row:
                cursor.execute("""
                    UPDATE data_source_mapping SET
                        polymarket_event_title=?, external_match_id=?,
                        external_team_home=?, external_team_away=?,
                        external_league=?, confidence=?, mapping_method=?,
                        created_at=datetime('now')
                    WHERE id=?
                """, (
                    mapping.get("polymarket_event_title"),
                    mapping.get("external_match_id"),
                    mapping.get("external_team_home"),
                    mapping.get("external_team_away"),
                    mapping.get("external_league", ""),
                    mapping.get("confidence"),
                    mapping.get("mapping_method"),
                    row["id"]
                ))
            else:
                cursor.execute("""
                    INSERT INTO data_source_mapping (polymarket_event_id, polymarket_event_title,
                                                    external_match_id, external_source,
                                                    external_team_home, external_team_away,
                                                    external_league, confidence, mapping_method)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    pm_id, mapping.get("polymarket_event_title"),
                    mapping.get("external_match_id"), source,
                    mapping.get("external_team_home"), mapping.get("external_team_away"),
                    mapping.get("external_league", ""),
                    mapping.get("confidence"), mapping.get("mapping_method")
                ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Upsert mapping error: {e}")
            return False
        finally:
            conn.close()

    def get_upcoming_events(self, game: str = None, hours: int = 7 * 24) -> List[Dict]:
        """获取即将到来的赛事"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if game:
                cursor.execute("""
                    SELECT * FROM events
                    WHERE game = ? AND status = 'pending'
                    ORDER BY start_time ASC
                """, (game,))
            else:
                cursor.execute("""
                    SELECT * FROM events WHERE status = 'pending'
                    ORDER BY start_time ASC
                """)
            rows = cursor.fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def get_live_matches(self, game: str = None) -> List[Dict]:
        """获取进行中的比赛"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if game:
                cursor.execute("""
                    SELECT * FROM match_data
                    WHERE game = ? AND status = 'live'
                    ORDER BY start_time ASC
                """, (game,))
            else:
                cursor.execute("""
                    SELECT * FROM match_data WHERE status = 'live'
                    ORDER BY start_time ASC
                """)
            rows = cursor.fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def get_predictions(self, match_id: str = None) -> List[Dict]:
        """获取预测结果"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if match_id:
                cursor.execute("""
                    SELECT * FROM predictions WHERE match_id = ?
                    ORDER BY created_at DESC
                """, (match_id,))
            else:
                cursor.execute("""
                    SELECT * FROM predictions ORDER BY created_at DESC
                """)
            rows = cursor.fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def insert_price(self, market_id: str, token_id: str, price: float,
                     volume: float = 0.0, ts: str = None) -> bool:
        """写入价格历史"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO price_history (market_id, token_id, timestamp, price, volume)
                VALUES (?, ?, ?, ?, ?)
            """, (
                market_id, token_id,
                ts or datetime.now().isoformat(),
                float(price), float(volume)
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Insert price error: {e}")
            return False
        finally:
            conn.close()

    def insert_price_points_unique(self, points: List[Dict[str, Any]]) -> Dict[str, int]:
        """批量写入价格历史，按 market_id + token_id + timestamp 去重。"""
        if not points:
            return {"inserted": 0, "skipped": 0, "total": 0}
        normalized = []
        for point in points:
            market_id = str(point.get("market_id") or "").strip()
            token_id = str(point.get("token_id") or "").strip()
            timestamp = str(point.get("timestamp") or "").strip()
            if not market_id or not token_id or not timestamp:
                continue
            try:
                price = float(point.get("price"))
            except (TypeError, ValueError):
                continue
            try:
                volume = float(point.get("volume") or 0)
            except (TypeError, ValueError):
                volume = 0.0
            normalized.append({
                "market_id": market_id,
                "token_id": token_id,
                "timestamp": timestamp,
                "price": price,
                "volume": volume,
            })
        if not normalized:
            return {"inserted": 0, "skipped": 0, "total": len(points)}

        conn = self._get_conn()
        cursor = conn.cursor()
        inserted = 0
        skipped = 0
        try:
            by_pair: Dict[tuple, List[Dict[str, Any]]] = {}
            for point in normalized:
                by_pair.setdefault((point["market_id"], point["token_id"]), []).append(point)
            for (market_id, token_id), pair_points in by_pair.items():
                timestamps = [point["timestamp"] for point in pair_points]
                placeholders = ",".join("?" for _ in timestamps)
                existing = set()
                if placeholders:
                    rows = cursor.execute(
                        f"""
                        SELECT timestamp FROM price_history
                        WHERE market_id = ? AND token_id = ? AND timestamp IN ({placeholders})
                        """,
                        [market_id, token_id, *timestamps],
                    ).fetchall()
                    existing = {str(row["timestamp"]) for row in rows}
                insert_rows = [
                    (
                        point["market_id"],
                        point["token_id"],
                        point["timestamp"],
                        point["price"],
                        point["volume"],
                    )
                    for point in pair_points
                    if point["timestamp"] not in existing
                ]
                skipped += len(pair_points) - len(insert_rows)
                if insert_rows:
                    cursor.executemany(
                        """
                        INSERT INTO price_history (market_id, token_id, timestamp, price, volume)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        insert_rows,
                    )
                    inserted += len(insert_rows)
            conn.commit()
            return {"inserted": inserted, "skipped": skipped, "total": len(points)}
        except Exception as e:
            print(f"Insert price points unique error: {e}")
            return {"inserted": inserted, "skipped": skipped, "total": len(points)}
        finally:
            conn.close()

    def get_mapping_by_pm_event(self, polymarket_event_id: str) -> Optional[Dict]:
        """按 PM 事件 ID 查数据源映射（取置信度最高的一条）"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT * FROM data_source_mapping
                WHERE polymarket_event_id = ?
                ORDER BY confidence DESC
                LIMIT 1
            """, (polymarket_event_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_mappings(self, confidence_min: float = 0.0) -> List[Dict]:
        """获取全部数据源映射"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT * FROM data_source_mapping
                WHERE confidence >= ?
                ORDER BY confidence DESC
            """, (confidence_min,))
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_leaderboard_tracker_wallets(self, data_date: str = "") -> set:
        """返回已存在的跟单追踪钱包集合。data_date 为空时查询全部日期。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if data_date:
                cursor.execute(
                    "SELECT proxy_wallet FROM leaderboard_trackers WHERE data_date = ?",
                    (data_date,),
                )
            else:
                cursor.execute("SELECT proxy_wallet FROM leaderboard_trackers")
            return {str(r["proxy_wallet"]).lower() for r in cursor.fetchall()}
        finally:
            conn.close()

    @staticmethod
    def _leaderboard_history_table(history_type: str) -> str:
        tables = {
            "activity": "leaderboard_user_activity",
            "closed_positions": "leaderboard_user_closed_positions",
        }
        table = tables.get(str(history_type or "").strip().lower())
        if not table:
            raise ValueError("不支持的排行榜用户历史类型")
        return table

    def get_leaderboard_user_history_state(
        self,
        proxy_wallet: str,
        history_type: str,
    ) -> Dict[str, Any]:
        """返回某个排行榜用户的本地历史数量、最新时间和截断状态。"""
        wallet = str(proxy_wallet or "").strip().lower()
        table = self._leaderboard_history_table(history_type)
        conn = self._get_conn()
        try:
            row = conn.execute(
                f"""
                SELECT COUNT(*) AS record_count,
                       COALESCE(MAX(timestamp), 0) AS latest_timestamp,
                       COALESCE(MAX(history_truncated), 0) AS history_truncated
                FROM {table}
                WHERE proxy_wallet = ?
                """,
                (wallet,),
            ).fetchone()
            return {
                "record_count": int(row["record_count"] or 0),
                "latest_timestamp": int(row["latest_timestamp"] or 0),
                "history_truncated": bool(row["history_truncated"]),
            }
        finally:
            conn.close()

    def get_existing_leaderboard_history_keys(
        self,
        proxy_wallet: str,
        history_type: str,
        record_keys: List[str],
    ) -> set:
        """批量查询已经保存的远程记录键。"""
        wallet = str(proxy_wallet or "").strip().lower()
        table = self._leaderboard_history_table(history_type)
        keys = list(dict.fromkeys(str(key or "").strip() for key in record_keys if str(key or "").strip()))
        if not wallet or not keys:
            return set()
        existing = set()
        conn = self._get_conn()
        try:
            for start in range(0, len(keys), 800):
                chunk = keys[start:start + 800]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT record_key FROM {table} WHERE proxy_wallet = ? "
                    f"AND record_key IN ({placeholders})",
                    (wallet, *chunk),
                ).fetchall()
                existing.update(str(row["record_key"]) for row in rows)
            return existing
        finally:
            conn.close()

    def upsert_leaderboard_user_closed_positions(
        self,
        proxy_wallet: str,
        records: List[Dict[str, Any]],
        *,
        max_records: int = 20000,
        history_truncated: bool = False,
    ) -> Dict[str, Any]:
        """保存结束持仓并按钱包保留最新记录。"""
        wallet = str(proxy_wallet or "").strip().lower()
        if not wallet:
            raise ValueError("钱包地址不能为空")
        values = []
        for record in records or []:
            record_key = str(record.get("record_key") or "").strip()
            if not record_key:
                continue
            raw_data = record.get("raw_data", {})
            if not isinstance(raw_data, str):
                raw_data = json.dumps(raw_data or {}, ensure_ascii=False, sort_keys=True)
            values.append((
                wallet,
                record_key,
                str(record.get("condition_id") or ""),
                str(record.get("asset") or ""),
                str(record.get("title") or ""),
                str(record.get("slug") or ""),
                str(record.get("event_slug") or ""),
                str(record.get("outcome") or ""),
                record.get("outcome_index"),
                float(record.get("avg_price") or 0),
                float(record.get("total_bought") or 0),
                float(record.get("realized_pnl") or 0),
                str(record.get("end_date") or ""),
                int(record.get("timestamp") or 0),
                raw_data,
                1 if history_truncated else 0,
            ))

        conn = self._get_conn()
        try:
            before_row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(MAX(history_truncated), 0) AS truncated "
                "FROM leaderboard_user_closed_positions WHERE proxy_wallet = ?",
                (wallet,),
            ).fetchone()
            before_count = int(before_row["cnt"] or 0)
            was_truncated = bool(before_row["truncated"])
            if values:
                conn.executemany("""
                    INSERT INTO leaderboard_user_closed_positions (
                        proxy_wallet, record_key, condition_id, asset, title, slug,
                        event_slug, outcome, outcome_index, avg_price, total_bought,
                        realized_pnl, end_date, timestamp, raw_data, history_truncated
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(proxy_wallet, record_key) DO UPDATE SET
                        condition_id = excluded.condition_id,
                        asset = excluded.asset,
                        title = excluded.title,
                        slug = excluded.slug,
                        event_slug = excluded.event_slug,
                        outcome = excluded.outcome,
                        outcome_index = excluded.outcome_index,
                        avg_price = excluded.avg_price,
                        total_bought = excluded.total_bought,
                        realized_pnl = excluded.realized_pnl,
                        end_date = excluded.end_date,
                        timestamp = excluded.timestamp,
                        raw_data = excluded.raw_data,
                        history_truncated = MAX(
                            leaderboard_user_closed_positions.history_truncated,
                            excluded.history_truncated
                        ),
                        updated_at = datetime('now')
                """, values)
            untrimmed_count = int(conn.execute(
                "SELECT COUNT(*) AS cnt FROM leaderboard_user_closed_positions WHERE proxy_wallet = ?",
                (wallet,),
            ).fetchone()["cnt"])
            overflow = untrimmed_count > max(1, int(max_records))
            truncated = bool(history_truncated or was_truncated or overflow)
            if overflow:
                conn.execute("""
                    DELETE FROM leaderboard_user_closed_positions
                    WHERE proxy_wallet = ? AND id IN (
                        SELECT id FROM leaderboard_user_closed_positions
                        WHERE proxy_wallet = ?
                        ORDER BY timestamp DESC, id DESC
                        LIMIT -1 OFFSET ?
                    )
                """, (wallet, wallet, max(1, int(max_records))))
            if truncated:
                conn.execute(
                    "UPDATE leaderboard_user_closed_positions SET history_truncated = 1 "
                    "WHERE proxy_wallet = ?",
                    (wallet,),
                )
            stored_count = int(conn.execute(
                "SELECT COUNT(*) AS cnt FROM leaderboard_user_closed_positions WHERE proxy_wallet = ?",
                (wallet,),
            ).fetchone()["cnt"])
            conn.commit()
            return {
                "received": len(values),
                "inserted": max(0, untrimmed_count - before_count),
                "stored": stored_count,
                "history_truncated": truncated,
            }
        finally:
            conn.close()

    @staticmethod
    def _activity_raw_dict(record: Dict[str, Any]) -> Dict[str, Any]:
        raw_data = record.get("raw_data") or {}
        if isinstance(raw_data, dict):
            return raw_data
        try:
            decoded = json.loads(raw_data)
            return decoded if isinstance(decoded, dict) else {}
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _activity_first_nonempty(record: Dict[str, Any], *keys: str) -> Any:
        raw_data = Database._activity_raw_dict(record)
        for source in (record, raw_data):
            for key in keys:
                value = source.get(key)
                if value is not None and value != "":
                    return value
        return ""

    @staticmethod
    def _activity_empty_contribution(record: Dict[str, Any], position_key: str) -> Dict[str, Any]:
        timestamp = int(record.get("timestamp") or 0)
        return {
            "position_key": position_key,
            "condition_id": str(record.get("condition_id") or ""),
            "asset": str(record.get("asset") or ""),
            "title": str(record.get("title") or ""),
            "slug": str(record.get("slug") or ""),
            "event_slug": str(record.get("event_slug") or ""),
            "icon": str(Database._activity_first_nonempty(record, "icon", "marketIcon") or ""),
            "outcome": str(record.get("outcome") or ""),
            "outcome_index": record.get("outcome_index"),
            "trade_fill_count": 0,
            "buy_fill_count": 0,
            "sell_fill_count": 0,
            "buy_shares_micros": 0,
            "sell_shares_micros": 0,
            "redeem_shares_micros": 0,
            "invested_usdc_micros": 0,
            "sold_usdc_micros": 0,
            "redeemed_usdc_micros": 0,
            "redeem_count": 0,
            "fee_paid_usdc_micros": 0,
            "fee_unknown_fill_count": 0,
            "first_timestamp": timestamp,
            "last_timestamp": timestamp,
            "latest_redeem_timestamp": 0,
        }

    @staticmethod
    def _merge_activity_contribution(target: Dict[str, Any], source: Dict[str, Any]) -> None:
        for key in (
            "trade_fill_count", "buy_fill_count", "sell_fill_count",
            "buy_shares_micros", "sell_shares_micros", "redeem_shares_micros",
            "invested_usdc_micros", "sold_usdc_micros", "redeemed_usdc_micros",
            "redeem_count",
            "fee_paid_usdc_micros", "fee_unknown_fill_count",
        ):
            target[key] += int(source.get(key) or 0)
        source_first = int(source.get("first_timestamp") or 0)
        target_first = int(target.get("first_timestamp") or 0)
        if source_first and (not target_first or source_first < target_first):
            target["first_timestamp"] = source_first
        target["last_timestamp"] = max(
            int(target.get("last_timestamp") or 0),
            int(source.get("last_timestamp") or 0),
        )
        target["latest_redeem_timestamp"] = max(
            int(target.get("latest_redeem_timestamp") or 0),
            int(source.get("latest_redeem_timestamp") or 0),
        )
        if int(source.get("last_timestamp") or 0) >= int(target.get("last_timestamp") or 0):
            for key in ("condition_id", "asset", "title", "slug", "event_slug", "icon", "outcome"):
                if source.get(key):
                    target[key] = source[key]
            if source.get("outcome_index") is not None:
                target["outcome_index"] = source["outcome_index"]

    @staticmethod
    def _upsert_activity_contribution(
        conn: sqlite3.Connection,
        wallet: str,
        contribution: Dict[str, Any],
        hour_start: int = _AGGREGATE_ALL_HISTORY_HOUR,
    ) -> None:
        """upsert 指定 hour_start 的聚合行；hour_start=_AGGREGATE_ALL_HISTORY_HOUR(-1) 表示全历史累计行。

        调用方对同一 contribution 分别写小时行（hour_start=该小时）与
        全历史行（hour_start=0），两者在同一事务内原子完成。
        """
        conn.execute("""
            INSERT INTO leaderboard_user_activity_aggregates (
                proxy_wallet, position_key, hour_start, condition_id, asset, title, slug,
                event_slug, icon, outcome, outcome_index, trade_fill_count,
                buy_fill_count, sell_fill_count, buy_shares_micros,
                sell_shares_micros, redeem_shares_micros, invested_usdc_micros,
                sold_usdc_micros, redeemed_usdc_micros, redeem_count, fee_paid_usdc_micros,
                fee_unknown_fill_count, first_timestamp, last_timestamp,
                latest_redeem_timestamp
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(proxy_wallet, position_key, hour_start) DO UPDATE SET
                condition_id = CASE WHEN excluded.condition_id != '' THEN excluded.condition_id ELSE condition_id END,
                asset = CASE WHEN excluded.asset != '' THEN excluded.asset ELSE asset END,
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE title END,
                slug = CASE WHEN excluded.slug != '' THEN excluded.slug ELSE slug END,
                event_slug = CASE WHEN excluded.event_slug != '' THEN excluded.event_slug ELSE event_slug END,
                icon = CASE WHEN excluded.icon != '' THEN excluded.icon ELSE icon END,
                outcome = CASE WHEN excluded.outcome != '' THEN excluded.outcome ELSE outcome END,
                outcome_index = COALESCE(excluded.outcome_index, outcome_index),
                trade_fill_count = trade_fill_count + excluded.trade_fill_count,
                buy_fill_count = buy_fill_count + excluded.buy_fill_count,
                sell_fill_count = sell_fill_count + excluded.sell_fill_count,
                buy_shares_micros = buy_shares_micros + excluded.buy_shares_micros,
                sell_shares_micros = sell_shares_micros + excluded.sell_shares_micros,
                redeem_shares_micros = redeem_shares_micros + excluded.redeem_shares_micros,
                invested_usdc_micros = invested_usdc_micros + excluded.invested_usdc_micros,
                sold_usdc_micros = sold_usdc_micros + excluded.sold_usdc_micros,
                redeemed_usdc_micros = redeemed_usdc_micros + excluded.redeemed_usdc_micros,
                redeem_count = redeem_count + excluded.redeem_count,
                fee_paid_usdc_micros = fee_paid_usdc_micros + excluded.fee_paid_usdc_micros,
                fee_unknown_fill_count = fee_unknown_fill_count + excluded.fee_unknown_fill_count,
                first_timestamp = CASE
                    WHEN first_timestamp = 0 THEN excluded.first_timestamp
                    WHEN excluded.first_timestamp = 0 THEN first_timestamp
                    ELSE MIN(first_timestamp, excluded.first_timestamp)
                END,
                last_timestamp = MAX(last_timestamp, excluded.last_timestamp),
                latest_redeem_timestamp = MAX(latest_redeem_timestamp, excluded.latest_redeem_timestamp),
                updated_at = datetime('now')
        """, (
            wallet, contribution["position_key"], int(hour_start),
            contribution["condition_id"],
            contribution["asset"], contribution["title"], contribution["slug"],
            contribution["event_slug"], contribution["icon"], contribution["outcome"],
            contribution["outcome_index"], contribution["trade_fill_count"],
            contribution["buy_fill_count"], contribution["sell_fill_count"],
            contribution["buy_shares_micros"], contribution["sell_shares_micros"],
            contribution["redeem_shares_micros"], contribution["invested_usdc_micros"],
            contribution["sold_usdc_micros"],
            contribution["redeemed_usdc_micros"], contribution["redeem_count"],
            contribution["fee_paid_usdc_micros"], contribution["fee_unknown_fill_count"],
            contribution["first_timestamp"], contribution["last_timestamp"],
            contribution["latest_redeem_timestamp"],
        ))

    @staticmethod
    def _find_activity_redeem_target(
        conn: sqlite3.Connection,
        wallet: str,
        record: Dict[str, Any],
    ) -> Optional[str]:
        row = conn.execute(
            "SELECT position_key FROM leaderboard_user_activity_aggregates "
            "WHERE proxy_wallet = ? AND position_key = ? AND buy_fill_count > 0",
            (wallet, _activity_position_key(record)),
        ).fetchone()
        return str(row["position_key"]) if row else None

    def _aggregate_activity_records(
        self,
        conn: sqlite3.Connection,
        wallet: str,
        records: List[Dict[str, Any]],
    ) -> Dict[str, int]:
        grouped: Dict[tuple[str, int], Dict[str, Any]] = {}
        redeems: List[Dict[str, Any]] = []
        maker_count = maker_amount = taker_count = taker_amount = rebate_timestamp = 0
        changed_conditions = set()

        for record in records:
            activity_type = str(record.get("activity_type") or "").upper()
            timestamp = int(record.get("timestamp") or 0)
            if activity_type == "TRADE":
                key = _activity_position_key(record)
                hour = _activity_hour_bucket(timestamp)
                item = self._activity_empty_contribution(record, key)
                item["trade_fill_count"] = 1
                side = str(record.get("side") or "").upper()
                if side == "BUY":
                    item["buy_fill_count"] = 1
                    item["buy_shares_micros"] = _activity_micros(record.get("size"))
                    item["invested_usdc_micros"] = _activity_micros(record.get("usdc_size"))
                    if record.get("condition_id"):
                        changed_conditions.add(str(record["condition_id"]))
                elif side == "SELL":
                    item["sell_fill_count"] = 1
                    item["sell_shares_micros"] = _activity_micros(record.get("size"))
                    item["sold_usdc_micros"] = _activity_micros(record.get("usdc_size"))
                fee_value = self._activity_first_nonempty(
                    record, "fee", "feeAmount", "fee_amount", "feePaid", "fee_paid"
                )
                if fee_value == "":
                    item["fee_unknown_fill_count"] = 1
                else:
                    item["fee_paid_usdc_micros"] = _activity_micros(fee_value)
                group_key = (key, hour)
                current = grouped.get(group_key)
                if current is None:
                    grouped[group_key] = item
                else:
                    self._merge_activity_contribution(current, item)
            elif activity_type == "REDEEM":
                redeems.append(record)
            elif activity_type == "MAKER_REBATE":
                maker_count += 1
                maker_amount += _activity_micros(record.get("usdc_size"))
                rebate_timestamp = max(rebate_timestamp, timestamp)
            elif activity_type == "TAKER_REBATE":
                taker_count += 1
                taker_amount += _activity_micros(record.get("usdc_size"))
                rebate_timestamp = max(rebate_timestamp, timestamp)

        for (key, hour), contribution in grouped.items():
            # 小时桶（ROI 区间数据源）+ 全历史行（旧消费方兼容），同一事务内双写。
            self._upsert_activity_contribution(conn, wallet, contribution, hour_start=hour)
            self._upsert_activity_contribution(conn, wallet, contribution)

        unmatched_inserted = 0
        for record in redeems:
            target_key = self._find_activity_redeem_target(conn, wallet, record)
            if target_key:
                item = self._activity_empty_contribution(record, target_key)
                item["redeem_shares_micros"] = _activity_micros(record.get("size"))
                item["redeemed_usdc_micros"] = _activity_micros(record.get("usdc_size"))
                item["redeem_count"] = 1
                item["latest_redeem_timestamp"] = int(record.get("timestamp") or 0)
                hour = _activity_hour_bucket(int(record.get("timestamp") or 0))
                self._upsert_activity_contribution(conn, wallet, item, hour_start=hour)
                self._upsert_activity_contribution(conn, wallet, item)
                continue
            before = conn.total_changes
            conn.execute("""
                INSERT OR IGNORE INTO leaderboard_user_activity_unmatched_redeems (
                    proxy_wallet, record_key, condition_id, asset, title, outcome,
                    outcome_index, size_micros, usdc_size_micros, timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                wallet, str(record.get("record_key") or ""),
                str(record.get("condition_id") or ""), str(record.get("asset") or ""),
                str(record.get("title") or ""), str(record.get("outcome") or ""),
                record.get("outcome_index"), _activity_micros(record.get("size")),
                _activity_micros(record.get("usdc_size")),
                int(record.get("timestamp") or 0),
            ))
            unmatched_inserted += int(conn.total_changes > before)

        if maker_count or taker_count:
            conn.execute("""
                INSERT INTO leaderboard_user_activity_rebates (
                    proxy_wallet, maker_rebate_count, maker_rebate_usdc_micros,
                    taker_rebate_count, taker_rebate_usdc_micros, last_timestamp
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(proxy_wallet) DO UPDATE SET
                    maker_rebate_count = maker_rebate_count + excluded.maker_rebate_count,
                    maker_rebate_usdc_micros = maker_rebate_usdc_micros + excluded.maker_rebate_usdc_micros,
                    taker_rebate_count = taker_rebate_count + excluded.taker_rebate_count,
                    taker_rebate_usdc_micros = taker_rebate_usdc_micros + excluded.taker_rebate_usdc_micros,
                    last_timestamp = MAX(last_timestamp, excluded.last_timestamp),
                    updated_at = datetime('now')
            """, (wallet, maker_count, maker_amount, taker_count, taker_amount, rebate_timestamp))

        reconciled = self._reconcile_activity_redeems(conn, wallet, changed_conditions)
        return {
            "positions_changed": len(grouped),
            "unmatched_inserted": unmatched_inserted,
            "unmatched_reconciled": reconciled,
        }

    def _reconcile_activity_redeems(
        self,
        conn: sqlite3.Connection,
        wallet: str,
        condition_ids: Optional[set] = None,
    ) -> int:
        sql = "SELECT * FROM leaderboard_user_activity_unmatched_redeems WHERE proxy_wallet = ?"
        params: List[Any] = [wallet]
        if condition_ids:
            values = sorted(condition_ids)
            sql += f" AND condition_id IN ({','.join('?' for _ in values)})"
            params.extend(values)
        elif condition_ids == set():
            return 0
        rows = conn.execute(sql, params).fetchall()
        reconciled = 0
        for row in rows:
            record = dict(row)
            target_key = self._find_activity_redeem_target(conn, wallet, record)
            if not target_key:
                continue
            item = self._activity_empty_contribution(record, target_key)
            item["redeem_shares_micros"] = int(record.get("size_micros") or 0)
            item["redeemed_usdc_micros"] = int(record.get("usdc_size_micros") or 0)
            item["redeem_count"] = 1
            item["latest_redeem_timestamp"] = int(record.get("timestamp") or 0)
            hour = _activity_hour_bucket(int(record.get("timestamp") or 0))
            self._upsert_activity_contribution(conn, wallet, item, hour_start=hour)
            self._upsert_activity_contribution(conn, wallet, item)
            conn.execute(
                "DELETE FROM leaderboard_user_activity_unmatched_redeems "
                "WHERE proxy_wallet = ? AND record_key = ?",
                (wallet, record["record_key"]),
            )
            reconciled += 1
        return reconciled

    @staticmethod
    def _find_existing_activity_keys(
        conn: sqlite3.Connection,
        table: str,
        wallet: str,
        keys: List[str],
    ) -> set:
        existing = set()
        for start in range(0, len(keys), 800):
            chunk = keys[start:start + 800]
            if not chunk:
                continue
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"SELECT record_key FROM {table} WHERE proxy_wallet = ? "
                f"AND record_key IN ({placeholders})",
                (wallet, *chunk),
            ).fetchall()
            existing.update(str(row["record_key"]) for row in rows)
        return existing

    @staticmethod
    def _aggregate_activity_hourly_records(
        conn: sqlite3.Connection,
        wallet: str,
        records: List[Dict[str, Any]],
    ) -> int:
        fields = (
            "activity_count", "buy_count", "buy_usdc_micros",
            "sell_count", "sell_usdc_micros", "redeem_count",
            "redeem_usdc_micros", "maker_rebate_count",
            "maker_rebate_usdc_micros", "taker_rebate_count",
            "taker_rebate_usdc_micros", "reward_count",
            "reward_usdc_micros", "referral_reward_count",
            "referral_reward_usdc_micros", "ignored_count",
        )
        buckets: Dict[int, Dict[str, int]] = {}
        for record in records:
            timestamp = max(0, int(record.get("timestamp") or 0))
            hour_start = (timestamp // 3600) * 3600
            bucket = buckets.setdefault(hour_start, {field: 0 for field in fields})
            bucket["activity_count"] += 1
            activity_type = str(record.get("activity_type") or "").strip().upper()
            side = str(record.get("side") or "").strip().upper()
            amount = _activity_micros(record.get("usdc_size"))
            if activity_type == "TRADE" and side == "BUY":
                bucket["buy_count"] += 1
                bucket["buy_usdc_micros"] += amount
            elif activity_type == "TRADE" and side == "SELL":
                bucket["sell_count"] += 1
                bucket["sell_usdc_micros"] += amount
            elif activity_type == "REDEEM":
                bucket["redeem_count"] += 1
                bucket["redeem_usdc_micros"] += amount
            elif activity_type == "MAKER_REBATE":
                bucket["maker_rebate_count"] += 1
                bucket["maker_rebate_usdc_micros"] += amount
            elif activity_type == "TAKER_REBATE":
                bucket["taker_rebate_count"] += 1
                bucket["taker_rebate_usdc_micros"] += amount
            elif activity_type == "REWARD":
                bucket["reward_count"] += 1
                bucket["reward_usdc_micros"] += amount
            elif activity_type == "REFERRAL_REWARD":
                bucket["referral_reward_count"] += 1
                bucket["referral_reward_usdc_micros"] += amount
            else:
                bucket["ignored_count"] += 1

        if not buckets:
            return 0
        update_sql = ",\n                ".join(
            f"{field} = {field} + excluded.{field}" for field in fields
        )
        columns = ", ".join(fields)
        placeholders = ", ".join("?" for _ in fields)
        sql = f"""
            INSERT INTO leaderboard_user_activity_hourly (
                proxy_wallet, hour_start, {columns}
            ) VALUES (?, ?, {placeholders})
            ON CONFLICT(proxy_wallet, hour_start) DO UPDATE SET
                {update_sql},
                updated_at = datetime('now')
        """
        conn.executemany(sql, [
            (wallet, hour_start, *(bucket[field] for field in fields))
            for hour_start, bucket in buckets.items()
        ])
        return len(buckets)

    @staticmethod
    def _activity_insert_values(wallet: str, record: Dict[str, Any], history_truncated: bool):
        raw_data = record.get("raw_data", {})
        if not isinstance(raw_data, str):
            raw_data = json.dumps(raw_data or {}, ensure_ascii=False, sort_keys=True)
        return (
            wallet, str(record.get("record_key") or ""),
            str(record.get("activity_type") or ""), str(record.get("side") or ""),
            str(record.get("condition_id") or ""), str(record.get("asset") or ""),
            str(record.get("title") or ""), str(record.get("slug") or ""),
            str(record.get("event_slug") or ""), str(record.get("outcome") or ""),
            record.get("outcome_index"), float(record.get("size") or 0),
            float(record.get("usdc_size") or 0), float(record.get("price") or 0),
            str(record.get("transaction_hash") or ""), int(record.get("timestamp") or 0),
            raw_data, 1 if history_truncated else 0,
        )

    def upsert_leaderboard_user_activity(
        self,
        proxy_wallet: str,
        records: List[Dict[str, Any]],
        *,
        max_records: int = 100000,
        history_truncated: bool = False,
        storage_mode: str = "dual_write",
        checked_through_timestamp: Optional[int] = None,
        backfill_before_timestamp: Optional[int] = None,
        backfill_complete: Optional[bool] = None,
        write_hourly: bool = True,
        hourly_checked_through_timestamp: Optional[int] = None,
        hourly_backfill_before_timestamp: Optional[int] = None,
        hourly_backfill_complete: Optional[bool] = None,
        hourly_history_truncated: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """原子写入原始明细、仓位聚合、小时聚合及各自游标。"""
        del max_records
        wallet = str(proxy_wallet or "").strip().lower()
        if not wallet:
            raise ValueError("钱包地址不能为空")
        mode = str(storage_mode or "dual_write").strip().lower()
        if mode not in {"dual_write", "aggregate_only"}:
            raise ValueError("activity storage_mode 仅支持 dual_write/aggregate_only")
        unique_records = {
            str(record.get("record_key") or "").strip(): record
            for record in records or []
            if str(record.get("record_key") or "").strip()
        }

        conn = self._get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            keys = list(unique_records)
            if mode == "dual_write":
                existing = self._find_existing_activity_keys(
                    conn,
                    "leaderboard_user_activity",
                    wallet,
                    keys,
                )
                existing.update(self._find_existing_activity_keys(
                    conn,
                    "leaderboard_user_activity_seen_keys",
                    wallet,
                    keys,
                ))
            else:
                existing = self._find_existing_activity_keys(
                    conn,
                    "leaderboard_user_activity_seen_keys",
                    wallet,
                    keys,
                )
            new_records = [record for key, record in unique_records.items() if key not in existing]

            hourly_new_records: List[Dict[str, Any]] = []
            if write_hourly:
                hourly_existing = self._find_existing_activity_keys(
                    conn,
                    "leaderboard_user_activity_hourly_seen_keys",
                    wallet,
                    keys,
                )
                hourly_new_records = [
                    record for key, record in unique_records.items()
                    if key not in hourly_existing
                ]

            if mode == "dual_write" and new_records:
                conn.executemany("""
                    INSERT INTO leaderboard_user_activity (
                        proxy_wallet, record_key, activity_type, side, condition_id,
                        asset, title, slug, event_slug, outcome, outcome_index, size,
                        usdc_size, price, transaction_hash, timestamp, raw_data,
                        history_truncated
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, [
                    self._activity_insert_values(wallet, record, history_truncated)
                    for record in new_records
                ])

            aggregate_result = self._aggregate_activity_records(conn, wallet, new_records)
            hourly_buckets_changed = self._aggregate_activity_hourly_records(
                conn,
                wallet,
                hourly_new_records,
            )
            if new_records:
                conn.executemany("""
                    INSERT OR IGNORE INTO leaderboard_user_activity_seen_keys (
                        proxy_wallet, record_key, timestamp
                    ) VALUES (?, ?, ?)
                """, [
                    (wallet, str(record.get("record_key") or ""), int(record.get("timestamp") or 0))
                    for record in new_records
                ])
            if hourly_new_records:
                conn.executemany("""
                    INSERT OR IGNORE INTO leaderboard_user_activity_hourly_seen_keys (
                        proxy_wallet, record_key, timestamp
                    ) VALUES (?, ?, ?)
                """, [
                    (wallet, str(record.get("record_key") or ""), int(record.get("timestamp") or 0))
                    for record in hourly_new_records
                ])

            latest_timestamp = max(
                (int(record.get("timestamp") or 0) for record in new_records),
                default=0,
            )
            conn.execute(
                "INSERT OR IGNORE INTO leaderboard_user_activity_sync_state (proxy_wallet) VALUES (?)",
                (wallet,),
            )
            updates = [
                "latest_activity_timestamp = MAX(latest_activity_timestamp, ?)",
                "history_truncated = MAX(history_truncated, ?)",
                "last_success_at = datetime('now')",
                "updated_at = datetime('now')",
            ]
            params: List[Any] = [latest_timestamp, 1 if history_truncated else 0]
            if checked_through_timestamp is not None:
                updates.append("checked_through_timestamp = MAX(checked_through_timestamp, ?)")
                params.append(max(0, int(checked_through_timestamp)))
            if backfill_before_timestamp is not None:
                updates.append("backfill_before_timestamp = ?")
                params.append(max(0, int(backfill_before_timestamp)))
            if backfill_complete is not None:
                updates.append("backfill_complete = ?")
                params.append(1 if backfill_complete else 0)
            params.append(wallet)
            conn.execute(
                f"UPDATE leaderboard_user_activity_sync_state SET {', '.join(updates)} "
                "WHERE proxy_wallet = ?",
                params,
            )
            if checked_through_timestamp is not None:
                conn.execute(
                    "DELETE FROM leaderboard_user_activity_seen_keys "
                    "WHERE proxy_wallet = ? AND timestamp < ?",
                    (wallet, max(0, int(checked_through_timestamp) - _ACTIVITY_OVERLAP_SECONDS)),
                )

            if write_hourly:
                hourly_checked = (
                    checked_through_timestamp
                    if hourly_checked_through_timestamp is None
                    else hourly_checked_through_timestamp
                )
                hourly_backfill_before = (
                    backfill_before_timestamp
                    if hourly_backfill_before_timestamp is None
                    else hourly_backfill_before_timestamp
                )
                hourly_complete = (
                    backfill_complete
                    if hourly_backfill_complete is None
                    else hourly_backfill_complete
                )
                hourly_truncated = (
                    history_truncated
                    if hourly_history_truncated is None
                    else hourly_history_truncated
                )
                hourly_timestamps = [
                    int(record.get("timestamp") or 0)
                    for record in hourly_new_records
                    if int(record.get("timestamp") or 0) > 0
                ]
                hourly_oldest = min(hourly_timestamps, default=0)
                hourly_latest = max(hourly_timestamps, default=0)
                conn.execute(
                    "INSERT OR IGNORE INTO leaderboard_user_activity_hourly_sync_state "
                    "(proxy_wallet) VALUES (?)",
                    (wallet,),
                )
                hourly_updates = [
                    "latest_activity_timestamp = MAX(latest_activity_timestamp, ?)",
                    "history_truncated = MAX(history_truncated, ?)",
                    "last_success_at = datetime('now')",
                    "updated_at = datetime('now')",
                ]
                hourly_params: List[Any] = [hourly_latest, 1 if hourly_truncated else 0]
                if hourly_oldest:
                    hourly_updates.append(
                        "oldest_covered_timestamp = CASE "
                        "WHEN oldest_covered_timestamp = 0 THEN ? "
                        "ELSE MIN(oldest_covered_timestamp, ?) END"
                    )
                    hourly_params.extend([hourly_oldest, hourly_oldest])
                if hourly_checked is not None:
                    hourly_updates.append(
                        "checked_through_timestamp = MAX(checked_through_timestamp, ?)"
                    )
                    hourly_params.append(max(0, int(hourly_checked)))
                if hourly_backfill_before is not None:
                    hourly_updates.append("backfill_before_timestamp = ?")
                    hourly_params.append(max(0, int(hourly_backfill_before)))
                if hourly_complete is not None:
                    hourly_updates.append("backfill_complete = ?")
                    hourly_params.append(1 if hourly_complete else 0)
                hourly_params.append(wallet)
                conn.execute(
                    f"UPDATE leaderboard_user_activity_hourly_sync_state "
                    f"SET {', '.join(hourly_updates)} WHERE proxy_wallet = ?",
                    hourly_params,
                )
                if hourly_checked is not None:
                    conn.execute(
                        "DELETE FROM leaderboard_user_activity_hourly_seen_keys "
                        "WHERE proxy_wallet = ? AND timestamp < ?",
                        (wallet, max(0, int(hourly_checked) - _ACTIVITY_OVERLAP_SECONDS)),
                    )
            stored_count = int(conn.execute(
                "SELECT COUNT(*) AS cnt FROM leaderboard_user_activity_aggregates "
                "WHERE proxy_wallet = ? AND hour_start = -1",
                (wallet,),
            ).fetchone()["cnt"])
            state_row = conn.execute(
                "SELECT history_truncated FROM leaderboard_user_activity_sync_state WHERE proxy_wallet = ?",
                (wallet,),
            ).fetchone()
            conn.commit()
            return {
                "received": len(unique_records),
                "inserted": len(new_records),
                "stored": stored_count,
                "aggregate_positions": stored_count,
                "hourly_inserted": len(hourly_new_records),
                "hourly_buckets_changed": hourly_buckets_changed,
                "history_truncated": bool(state_row["history_truncated"]),
                "storage_mode": mode,
                **aggregate_result,
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def upsert_leaderboard_user_activity_hourly(
        self,
        proxy_wallet: str,
        records: List[Dict[str, Any]],
        *,
        checked_through_timestamp: Optional[int] = None,
        backfill_before_timestamp: Optional[int] = None,
        backfill_complete: Optional[bool] = None,
        history_truncated: bool = False,
    ) -> Dict[str, Any]:
        """只回填小时现金流，不触碰仓位聚合或原始 Activity。"""
        wallet = str(proxy_wallet or "").strip().lower()
        if not wallet:
            raise ValueError("钱包地址不能为空")
        unique_records = {
            str(record.get("record_key") or "").strip(): record
            for record in records or []
            if str(record.get("record_key") or "").strip()
        }
        conn = self._get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            keys = list(unique_records)
            existing = self._find_existing_activity_keys(
                conn,
                "leaderboard_user_activity_hourly_seen_keys",
                wallet,
                keys,
            )
            new_records = [
                record for key, record in unique_records.items()
                if key not in existing
            ]
            buckets_changed = self._aggregate_activity_hourly_records(
                conn,
                wallet,
                new_records,
            )
            if new_records:
                conn.executemany("""
                    INSERT OR IGNORE INTO leaderboard_user_activity_hourly_seen_keys (
                        proxy_wallet, record_key, timestamp
                    ) VALUES (?, ?, ?)
                """, [
                    (wallet, str(record.get("record_key") or ""), int(record.get("timestamp") or 0))
                    for record in new_records
                ])
            timestamps = [
                int(record.get("timestamp") or 0)
                for record in new_records
                if int(record.get("timestamp") or 0) > 0
            ]
            oldest = min(timestamps, default=0)
            latest = max(timestamps, default=0)
            conn.execute(
                "INSERT OR IGNORE INTO leaderboard_user_activity_hourly_sync_state "
                "(proxy_wallet) VALUES (?)",
                (wallet,),
            )
            updates = [
                "latest_activity_timestamp = MAX(latest_activity_timestamp, ?)",
                "history_truncated = MAX(history_truncated, ?)",
                "last_success_at = datetime('now')",
                "updated_at = datetime('now')",
            ]
            params: List[Any] = [latest, 1 if history_truncated else 0]
            if oldest:
                updates.append(
                    "oldest_covered_timestamp = CASE "
                    "WHEN oldest_covered_timestamp = 0 THEN ? "
                    "ELSE MIN(oldest_covered_timestamp, ?) END"
                )
                params.extend([oldest, oldest])
            if checked_through_timestamp is not None:
                updates.append("checked_through_timestamp = MAX(checked_through_timestamp, ?)")
                params.append(max(0, int(checked_through_timestamp)))
            if backfill_before_timestamp is not None:
                updates.append("backfill_before_timestamp = ?")
                params.append(max(0, int(backfill_before_timestamp)))
            if backfill_complete is not None:
                updates.append("backfill_complete = ?")
                params.append(1 if backfill_complete else 0)
            params.append(wallet)
            conn.execute(
                f"UPDATE leaderboard_user_activity_hourly_sync_state "
                f"SET {', '.join(updates)} WHERE proxy_wallet = ?",
                params,
            )
            if checked_through_timestamp is not None:
                conn.execute(
                    "DELETE FROM leaderboard_user_activity_hourly_seen_keys "
                    "WHERE proxy_wallet = ? AND timestamp < ?",
                    (
                        wallet,
                        max(0, int(checked_through_timestamp) - _ACTIVITY_OVERLAP_SECONDS),
                    ),
                )
            stored = int(conn.execute(
                "SELECT COUNT(*) FROM leaderboard_user_activity_hourly "
                "WHERE proxy_wallet = ?",
                (wallet,),
            ).fetchone()[0] or 0)
            conn.commit()
            return {
                "received": len(unique_records),
                "inserted": len(new_records),
                "stored": stored,
                "buckets_changed": buckets_changed,
                "history_truncated": bool(history_truncated),
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _decode_leaderboard_history_rows(rows) -> List[Dict[str, Any]]:
        decoded = []
        for row in rows:
            item = dict(row)
            try:
                raw_data = json.loads(item.get("raw_data") or "{}")
            except (TypeError, ValueError, json.JSONDecodeError):
                raw_data = {}
            decoded.append(raw_data if isinstance(raw_data, dict) else {})
        return decoded

    def list_leaderboard_user_closed_positions(
        self,
        proxy_wallet: str,
        *,
        limit: int = 100,
        offset: int = 0,
        sort_by: str = "timestamp",
        sort_dir: str = "desc",
    ) -> List[Dict[str, Any]]:
        """从本地库查询排行榜用户结束持仓，返回原始 API 结构。"""
        wallet = str(proxy_wallet or "").strip().lower()
        sort_column = "realized_pnl" if sort_by == "realized_pnl" else "timestamp"
        direction = "ASC" if str(sort_dir or "").lower() == "asc" else "DESC"
        conn = self._get_conn()
        try:
            rows = conn.execute(
                f"SELECT raw_data FROM leaderboard_user_closed_positions "
                f"WHERE proxy_wallet = ? ORDER BY {sort_column} {direction}, id {direction} "
                "LIMIT ? OFFSET ?",
                (wallet, max(1, int(limit)), max(0, int(offset))),
            ).fetchall()
            return self._decode_leaderboard_history_rows(rows)
        finally:
            conn.close()

    def list_leaderboard_user_activity(
        self,
        proxy_wallet: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """从本地库查询排行榜用户交易活动，返回原始 API 结构。"""
        wallet = str(proxy_wallet or "").strip().lower()
        conn = self._get_conn()
        try:
            rows = conn.execute(
                "SELECT raw_data FROM leaderboard_user_activity "
                "WHERE proxy_wallet = ? ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?",
                (wallet, max(1, int(limit)), max(0, int(offset))),
            ).fetchall()
            return self._decode_leaderboard_history_rows(rows)
        finally:
            conn.close()

    def list_leaderboard_user_activity_history(
        self,
        proxy_wallet: str,
        *,
        min_timestamp: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """按时间正序读取钱包的原始 Activity，供完整 FIFO 重放使用。

        min_timestamp 非空时只返回该时间戳及之后的记录，用于限定
        区间 ROI 的向前匹配窗口（默认向前 10 天）。
        """
        wallet = str(proxy_wallet or "").strip().lower()
        conn = self._get_conn()
        try:
            sql = """
                SELECT activity_type, side, condition_id, outcome_index, outcome,
                       asset, size, usdc_size, timestamp, id
                FROM leaderboard_user_activity
                WHERE proxy_wallet = ?
            """
            params: List[Any] = [wallet]
            if min_timestamp is not None:
                sql += " AND timestamp >= ?"
                params.append(max(0, int(min_timestamp)))
            sql += " ORDER BY timestamp ASC, id ASC"
            rows = conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def get_leaderboard_user_activity_sync_state(self, proxy_wallet: str) -> Dict[str, Any]:
        wallet = str(proxy_wallet or "").strip().lower()
        conn = self._get_conn()
        try:
            row = conn.execute(
                "SELECT * FROM leaderboard_user_activity_sync_state WHERE proxy_wallet = ?",
                (wallet,),
            ).fetchone()
            state = dict(row) if row else {
                "proxy_wallet": wallet,
                "checked_through_timestamp": 0,
                "latest_activity_timestamp": 0,
                "backfill_before_timestamp": 0,
                "backfill_complete": 0,
                "history_truncated": 0,
                "last_success_at": "",
            }
            state["backfill_complete"] = bool(state.get("backfill_complete"))
            state["history_truncated"] = bool(state.get("history_truncated"))
            return state
        finally:
            conn.close()

    def get_leaderboard_user_activity_hourly_sync_state(
        self,
        proxy_wallet: str,
    ) -> Dict[str, Any]:
        wallet = str(proxy_wallet or "").strip().lower()
        conn = self._get_conn()
        try:
            row = conn.execute(
                "SELECT * FROM leaderboard_user_activity_hourly_sync_state "
                "WHERE proxy_wallet = ?",
                (wallet,),
            ).fetchone()
            state = dict(row) if row else {
                "proxy_wallet": wallet,
                "checked_through_timestamp": 0,
                "oldest_covered_timestamp": 0,
                "latest_activity_timestamp": 0,
                "backfill_before_timestamp": 0,
                "backfill_complete": 0,
                "history_truncated": 0,
                "last_success_at": "",
            }
            state["backfill_complete"] = bool(state.get("backfill_complete"))
            state["history_truncated"] = bool(state.get("history_truncated"))
            return state
        finally:
            conn.close()

    def get_leaderboard_user_activity_hourly_totals(
        self,
        proxy_wallet: str,
        *,
        start_hour: Optional[int] = None,
        end_hour: Optional[int] = None,
    ) -> Dict[str, int]:
        wallet = str(proxy_wallet or "").strip().lower()
        amount_fields = [
            "buy_usdc_micros", "sell_usdc_micros", "redeem_usdc_micros",
            "maker_rebate_usdc_micros", "taker_rebate_usdc_micros",
            "reward_usdc_micros", "referral_reward_usdc_micros",
        ]
        count_fields = [
            "activity_count", "buy_count", "sell_count", "redeem_count",
            "maker_rebate_count", "taker_rebate_count", "reward_count",
            "referral_reward_count", "ignored_count",
        ]
        clauses = ["proxy_wallet = ?"]
        params: List[Any] = [wallet]
        if start_hour is not None:
            clauses.append("hour_start >= ?")
            params.append(max(0, int(start_hour)))
        if end_hour is not None:
            clauses.append("hour_start <= ?")
            params.append(max(0, int(end_hour)))
        select_sql = ", ".join(
            f"COALESCE(SUM({field}), 0) AS {field}"
            for field in count_fields + amount_fields
        )
        conn = self._get_conn()
        try:
            row = conn.execute(
                f"SELECT {select_sql} FROM leaderboard_user_activity_hourly "
                f"WHERE {' AND '.join(clauses)}",
                params,
            ).fetchone()
            return {field: int(row[field] or 0) for field in count_fields + amount_fields}
        finally:
            conn.close()

    def save_user_diagnostic_roi_run(
        self,
        run_id: str,
        proxy_wallet: str,
        start_timestamp: int,
        end_timestamp: int,
        result: Dict[str, Any],
    ) -> None:
        """保存一次自定义区间 ROI 诊断，避免覆盖固定周期 ROI 快照。"""
        conn = self._get_conn()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO user_diagnostic_roi_runs(
                    run_id, proxy_wallet, start_timestamp, end_timestamp, result_json
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(run_id),
                    str(proxy_wallet or "").strip().lower(),
                    int(start_timestamp),
                    int(end_timestamp),
                    json.dumps(result, ensure_ascii=False, separators=(",", ":")),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def upsert_leaderboard_user_roi_snapshot(self, snapshot: Dict[str, Any]) -> None:
        wallet = str(snapshot.get("proxy_wallet") or "").strip().lower()
        data_date = str(snapshot.get("data_date") or "").strip()
        if not wallet or not data_date:
            raise ValueError("ROI 快照缺少钱包或日期")
        conn = self._get_conn()
        try:
            conn.execute("""
                INSERT INTO leaderboard_user_roi_snapshots (
                    proxy_wallet, data_date, as_of_timestamp,
                    day_roi, week_roi, month_roi, all_roi,
                    recent_trades_roi_n, recent_trades_roi, recent_trades_count,
                    recent_trades_invested, recent_trades_returned, recent_trades_profit,
                    day_complete, week_complete, month_complete, all_complete,
                    day_calculable, week_calculable, month_calculable, all_calculable,
                    roi_data_source, calculated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(proxy_wallet, data_date) DO UPDATE SET
                    as_of_timestamp = excluded.as_of_timestamp,
                    day_roi = excluded.day_roi,
                    week_roi = excluded.week_roi,
                    month_roi = excluded.month_roi,
                    all_roi = excluded.all_roi,
                    recent_trades_roi_n = excluded.recent_trades_roi_n,
                    recent_trades_roi = excluded.recent_trades_roi,
                    recent_trades_count = excluded.recent_trades_count,
                    recent_trades_invested = excluded.recent_trades_invested,
                    recent_trades_returned = excluded.recent_trades_returned,
                    recent_trades_profit = excluded.recent_trades_profit,
                    day_complete = excluded.day_complete,
                    week_complete = excluded.week_complete,
                    month_complete = excluded.month_complete,
                    all_complete = excluded.all_complete,
                    day_calculable = excluded.day_calculable,
                    week_calculable = excluded.week_calculable,
                    month_calculable = excluded.month_calculable,
                    all_calculable = excluded.all_calculable,
                    roi_data_source = excluded.roi_data_source,
                    calculated_at = datetime('now')
                WHERE excluded.as_of_timestamp >= leaderboard_user_roi_snapshots.as_of_timestamp
            """, (
                wallet, data_date, int(snapshot.get("as_of_timestamp") or 0),
                snapshot.get("day_roi"), snapshot.get("week_roi"),
                snapshot.get("month_roi"), snapshot.get("all_roi"),
                int(snapshot.get("recent_trades_roi_n") or 30),
                snapshot.get("recent_trades_roi"),
                int(snapshot.get("recent_trades_count") or 0),
                int(snapshot.get("recent_trades_invested") or 0),
                int(snapshot.get("recent_trades_returned") or 0),
                int(snapshot.get("recent_trades_profit") or 0),
                1 if snapshot.get("day_complete") else 0,
                1 if snapshot.get("week_complete") else 0,
                1 if snapshot.get("month_complete") else 0,
                1 if snapshot.get("all_complete") else 0,
                1 if snapshot.get("day_calculable") else 0,
                1 if snapshot.get("week_calculable") else 0,
                1 if snapshot.get("month_calculable") else 0,
                1 if snapshot.get("all_calculable") else 0,
                str(snapshot.get("roi_data_source") or "activity_hourly_cashflow"),
            ))
            conn.commit()
        finally:
            conn.close()

    def calculate_recent_trades_roi(
        self,
        proxy_wallet: str,
        recent_n: int = 30,
        include_rewards: bool = False,
    ) -> Dict[str, Any]:
        """按参考算法重放原始 activity，计算结算记录和 ROI。"""
        wallet = str(proxy_wallet or "").strip().lower()
        n = max(1, min(int(recent_n or 30), 700))
        empty = {
            "recent_trades_roi_n": n,
            "recent_trades_roi": None,
            "recent_trades_count": 0,
            "recent_trades_invested": 0,
            "recent_trades_returned": 0,
            "recent_trades_profit": 0,
        }
        if not wallet:
            return empty

        conn = self._get_conn()
        try:
            activity_rows = conn.execute(
                """
                SELECT activity_type, side, condition_id, outcome_index, asset,
                       size, usdc_size, timestamp, id
                FROM leaderboard_user_activity
                WHERE proxy_wallet = ?
                  AND (
                      (UPPER(activity_type) = 'TRADE' AND UPPER(side) IN ('BUY', 'SELL'))
                      OR UPPER(activity_type) IN ('REDEEM', 'REWARD')
                  )
                ORDER BY timestamp ASC, id ASC
                """,
                (wallet,),
            ).fetchall()

            # aggregate_only 旧库不保留原始 activity，继续使用聚合成本作为兼容回退。
            if not activity_rows:
                aggregate_rows = conn.execute(
                    """
                    SELECT a.invested_usdc_micros, a.sold_usdc_micros,
                           a.redeemed_usdc_micros, a.buy_shares_micros,
                           a.sell_shares_micros, a.redeem_shares_micros,
                           a.redeem_count, a.last_timestamp, a.position_key,
                           a.condition_id, a.asset,
                           EXISTS (
                               SELECT 1 FROM leaderboard_user_closed_positions cp
                               WHERE cp.proxy_wallet = a.proxy_wallet
                                 AND cp.condition_id = a.condition_id
                                 AND cp.asset = a.asset
                           ) AS has_closed_position,
                           CASE
                               WHEN COALESCE(a.latest_redeem_timestamp, 0) > 0
                                   THEN a.latest_redeem_timestamp
                               WHEN EXISTS (
                                   SELECT 1 FROM leaderboard_user_closed_positions cp
                                   WHERE cp.proxy_wallet = a.proxy_wallet
                                     AND cp.condition_id = a.condition_id
                                     AND cp.asset = a.asset
                               ) THEN COALESCE((
                                   SELECT MAX(cp.timestamp)
                                   FROM leaderboard_user_closed_positions cp
                                   WHERE cp.proxy_wallet = a.proxy_wallet
                                     AND cp.condition_id = a.condition_id
                                     AND cp.asset = a.asset
                               ), a.last_timestamp)
                               ELSE a.last_timestamp
                           END AS settled_timestamp
                    FROM leaderboard_user_activity_aggregates a
                    WHERE a.proxy_wallet = ? AND a.hour_start = -1
                      AND (COALESCE(a.redeem_count, 0) > 0
                           OR COALESCE(a.sell_shares_micros, 0) > 0
                           OR EXISTS (
                               SELECT 1 FROM leaderboard_user_closed_positions cp
                               WHERE cp.proxy_wallet = a.proxy_wallet
                                 AND cp.condition_id = a.condition_id
                                 AND cp.asset = a.asset
                           ))
                    ORDER BY settled_timestamp DESC, a.last_timestamp DESC,
                             a.position_key DESC
                    LIMIT ?
                    """,
                    (wallet, n),
                ).fetchall()
                invested = 0
                returned = 0
                realized_rows = 0
                for row in aggregate_rows:
                    buy_shares = int(row["buy_shares_micros"] or 0)
                    realized_shares = (
                        int(row["sell_shares_micros"] or 0)
                        + int(row["redeem_shares_micros"] or 0)
                    )
                    if (
                        int(row["redeem_count"] or 0) > 0
                        or int(row["has_closed_position"] or 0) > 0
                    ) and buy_shares > 0:
                        realized_shares = max(realized_shares, buy_shares)
                    realized_shares = min(realized_shares, buy_shares)
                    position_invested = int(row["invested_usdc_micros"] or 0)
                    if realized_shares <= 0 or buy_shares <= 0 or position_invested <= 0:
                        continue
                    invested += position_invested * realized_shares // buy_shares
                    returned += int(row["sold_usdc_micros"] or 0)
                    returned += int(row["redeemed_usdc_micros"] or 0)
                    realized_rows += 1
                profit = returned - invested
                return {
                    "recent_trades_roi_n": n,
                    "recent_trades_roi": (profit / invested) if invested > 0 else None,
                    "recent_trades_count": realized_rows,
                    "recent_trades_invested": invested,
                    "recent_trades_returned": returned,
                    "recent_trades_profit": profit,
                    "roi_warnings": [],
                }

            # 每个持仓键维护独立的 FIFO BUY lots；lot 内部保留剩余份额和剩余成本，
            # 因此同一买入被部分 SELL/REDEEM 时，成本会按实际匹配份额比例扣减。
            lots: Dict[tuple[str, str], List[List[int]]] = {}
            settlements: List[Dict[str, Any]] = []
            warnings: List[str] = []
            total_buy_cost = 0
            total_settlement_profit = 0
            total_rewards = 0
            for activity in activity_rows:
                activity_type = str(activity["activity_type"] or "").upper()
                side = str(activity["side"] or "").upper()
                # Polymarket 的 REDEEM 可能没有 asset；同一结果必须按
                # condition_id + outcome_index 识别，不能按 asset 识别。
                outcome_index = activity["outcome_index"]
                key = (
                    str(activity["condition_id"] or ""),
                    "" if outcome_index is None else str(outcome_index),
                )
                shares = _activity_micros(activity["size"])
                proceeds = _activity_micros(activity["usdc_size"])

                if activity_type == "TRADE" and side == "BUY":
                    if shares > 0 and proceeds >= 0:
                        lots.setdefault(key, []).append([shares, proceeds])
                        total_buy_cost += proceeds
                    continue
                if activity_type == "REWARD":
                    total_rewards += proceeds
                    continue
                if not (
                    activity_type == "REDEEM"
                    or (activity_type == "TRADE" and side == "SELL")
                ):
                    continue
                if shares <= 0:
                    continue

                remaining = shares
                matched_size = 0
                matched_cost = 0
                position_lots = lots.setdefault(key, [])
                while remaining > 0 and position_lots:
                    lot_shares, lot_cost = position_lots[0]
                    if lot_shares <= 0:
                        position_lots.pop(0)
                        continue
                    matched = min(remaining, lot_shares)
                    cost_part = lot_cost * matched // lot_shares
                    matched_size += matched
                    matched_cost += cost_part
                    lot_shares -= matched
                    lot_cost -= cost_part
                    remaining -= matched
                    if lot_shares <= 0:
                        position_lots.pop(0)
                    else:
                        position_lots[0] = [lot_shares, lot_cost]

                # 按参考算法保留每一笔 SELL/REDEEM。无法匹配的份额成本为 0，
                # 但不能静默丢弃该结算，否则会低估实际到账收益。
                if remaining > 0:
                    warnings.append(
                        f"{activity_type} {key[0]}:{key[1]} unmatched_size={_activity_units(remaining)}"
                    )
                total_settlement_profit += proceeds - matched_cost
                settlements.append({
                    "timestamp": int(activity["timestamp"] or 0),
                    "id": int(activity["id"] or 0),
                    "cost": matched_cost,
                    "returned": proceeds,
                    "matched_size": matched_size,
                    "requested_size": shares,
                    "unmatched_size": remaining,
                })

            settlements.sort(key=lambda item: (item["timestamp"], item["id"]), reverse=True)
            selected = settlements[:n]
            recent_invested = sum(int(item["cost"]) for item in selected)
            recent_returned = sum(int(item["returned"]) for item in selected)
            recent_profit = recent_returned - recent_invested
            total_profit = total_settlement_profit + (total_rewards if include_rewards else 0)
            return {
                "recent_trades_roi_n": n,
                # 最近 N 单按选中结算记录计算；全历史 ROI 使用全部 BUY 成本。
                "recent_trades_roi": (
                    recent_profit / recent_invested
                    if recent_invested > 0 else None
                ),
                "recent_trades_count": len(selected),
                "recent_trades_invested": recent_invested,
                "recent_trades_returned": recent_returned,
                "recent_trades_profit": recent_profit,
                "settlements": settlements,
                "all_buy_cost": total_buy_cost,
                "all_settlement_profit": total_settlement_profit,
                "total_rewards": total_rewards,
                "total_profit": total_profit,
                "overall_roi_percent": (
                    total_profit / total_buy_cost * 100
                    if total_buy_cost > 0 else None
                ),
                "roi_warnings": warnings,
            }
        finally:
            conn.close()

    def upsert_leaderboard_user_roi_snapshots(self, snapshots: List[Dict[str, Any]]) -> int:
        """批量保存 ROI 快照，供历史回填后的重算工具使用。"""
        written = 0
        for snapshot in snapshots or []:
            self.upsert_leaderboard_user_roi_snapshot(snapshot)
            written += 1
        return written

    @staticmethod
    def _decode_roi_snapshot(row) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        result = dict(row)
        for period in ("day", "week", "month", "all"):
            result[f"{period}_complete"] = bool(result.get(f"{period}_complete"))
            result[f"{period}_calculable"] = bool(result.get(f"{period}_calculable"))
        result["recent_trades_roi_n"] = int(result.get("recent_trades_roi_n") or 30)
        for field in (
            "recent_trades_count",
            "recent_trades_invested",
            "recent_trades_returned",
            "recent_trades_profit",
        ):
            result[field] = int(result.get(field) or 0)
        return result

    def get_leaderboard_user_roi_snapshot(
        self,
        proxy_wallet: str,
        data_date: str = "",
    ) -> Optional[Dict[str, Any]]:
        wallet = str(proxy_wallet or "").strip().lower()
        conn = self._get_conn()
        try:
            if data_date:
                row = conn.execute(
                    "SELECT * FROM leaderboard_user_roi_snapshots "
                    "WHERE proxy_wallet = ? AND data_date = ?",
                    (wallet, str(data_date)),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM leaderboard_user_roi_snapshots "
                    "WHERE proxy_wallet = ? ORDER BY data_date DESC, as_of_timestamp DESC LIMIT 1",
                    (wallet,),
                ).fetchone()
            return self._decode_roi_snapshot(row)
        finally:
            conn.close()

    def list_leaderboard_user_roi_snapshots(
        self,
        proxy_wallet: str,
        *,
        limit: int = 365,
    ) -> List[Dict[str, Any]]:
        wallet = str(proxy_wallet or "").strip().lower()
        conn = self._get_conn()
        try:
            rows = conn.execute(
                "SELECT * FROM ("
                "SELECT * FROM leaderboard_user_roi_snapshots "
                "WHERE proxy_wallet = ? "
                "ORDER BY data_date DESC, as_of_timestamp DESC LIMIT ?"
                ") ORDER BY data_date ASC, as_of_timestamp ASC",
                (wallet, max(1, int(limit))),
            ).fetchall()
            return [self._decode_roi_snapshot(row) or {} for row in rows]
        finally:
            conn.close()

    def list_leaderboard_tracker_wallet_dates(
        self,
        wallets: Optional[List[str]] = None,
    ) -> List[Dict[str, str]]:
        """返回需要生成历史 ROI 快照的排行榜钱包和统计日期。"""
        normalized = sorted({
            str(wallet or "").strip().lower()
            for wallet in (wallets or [])
            if str(wallet or "").strip()
        })
        clauses = ["proxy_wallet <> ''", "data_date <> ''"]
        params: List[Any] = []
        if normalized:
            placeholders = ",".join("?" for _ in normalized)
            clauses.append(f"proxy_wallet IN ({placeholders})")
            params.extend(normalized)
        conn = self._get_conn()
        try:
            rows = conn.execute(
                "SELECT DISTINCT lower(proxy_wallet) AS proxy_wallet, data_date "
                "FROM leaderboard_trackers "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY data_date ASC, proxy_wallet ASC",
                params,
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def get_leaderboard_user_activity_migration_state(self) -> Dict[str, Any]:
        conn = self._get_conn()
        try:
            row = conn.execute(
                "SELECT * FROM leaderboard_user_activity_aggregation_migrations "
                "WHERE migration_key = 'activity_v1'"
            ).fetchone()
            result = dict(row) if row else {}
            result["completed"] = bool(result.get("completed"))
            return result
        finally:
            conn.close()

    def prepare_leaderboard_user_activity_migration(self) -> Dict[str, Any]:
        """在停写后锁定初始迁移快照；已处理过的迁移只允许续跑。"""
        conn = self._get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            state = conn.execute(
                "SELECT * FROM leaderboard_user_activity_aggregation_migrations "
                "WHERE migration_key = 'activity_v1'"
            ).fetchone()
            if not state:
                raise RuntimeError("activity 聚合迁移状态不存在")
            if bool(state["completed"]):
                conn.commit()
                return {**dict(state), "completed": True, "snapshot_refreshed": False}
            if int(state["last_processed_id"] or 0) > 0 or int(state["processed_records"] or 0) > 0:
                conn.commit()
                return {**dict(state), "completed": False, "snapshot_refreshed": False}

            aggregate_records = int(conn.execute("""
                SELECT
                    (SELECT COUNT(*) FROM leaderboard_user_activity_aggregates WHERE hour_start = -1) +
                    (SELECT COUNT(*) FROM leaderboard_user_activity_rebates) +
                    (SELECT COUNT(*) FROM leaderboard_user_activity_unmatched_redeems)
            """).fetchone()[0] or 0)
            if aggregate_records:
                raise RuntimeError(
                    "activity 聚合表已有数据，不能在未处理状态下重新锁定快照"
                )

            snapshot = conn.execute("""
                SELECT COALESCE(MAX(id), 0) AS max_id,
                       CAST(strftime('%s', 'now') AS INTEGER) AS snapshot_timestamp
                FROM leaderboard_user_activity
            """).fetchone()
            completed = int(snapshot["max_id"] or 0) == 0
            conn.execute("""
                UPDATE leaderboard_user_activity_aggregation_migrations
                SET snapshot_max_id = ?, snapshot_timestamp = ?, last_processed_id = 0,
                    processed_records = 0, completed = ?, started_at = datetime('now'),
                    updated_at = datetime('now'),
                    completed_at = CASE WHEN ? THEN datetime('now') ELSE '' END
                WHERE migration_key = 'activity_v1'
            """, (
                int(snapshot["max_id"] or 0),
                int(snapshot["snapshot_timestamp"] or 0),
                1 if completed else 0,
                1 if completed else 0,
            ))
            conn.commit()
            return {
                "migration_key": "activity_v1",
                "snapshot_max_id": int(snapshot["max_id"] or 0),
                "snapshot_timestamp": int(snapshot["snapshot_timestamp"] or 0),
                "last_processed_id": 0,
                "processed_records": 0,
                "completed": completed,
                "snapshot_refreshed": True,
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def migrate_leaderboard_user_activity_batch(self, batch_size: int = 10000) -> Dict[str, Any]:
        """把旧表快照的下一批记录聚合；不修改或删除任何旧记录。"""
        batch_size = max(1, min(int(batch_size or 10000), 50000))
        conn = self._get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            state = conn.execute(
                "SELECT * FROM leaderboard_user_activity_aggregation_migrations "
                "WHERE migration_key = 'activity_v1'"
            ).fetchone()
            if not state:
                raise RuntimeError("activity 聚合迁移状态不存在")
            if bool(state["completed"]):
                conn.commit()
                return {**dict(state), "completed": True, "batch_records": 0}

            rows = conn.execute("""
                SELECT id, proxy_wallet, record_key, activity_type, side,
                       condition_id, asset, title, slug, event_slug, outcome,
                       outcome_index, size, usdc_size, price, transaction_hash,
                       timestamp, raw_data, history_truncated
                FROM leaderboard_user_activity
                WHERE id > ? AND id <= ?
                ORDER BY id ASC
                LIMIT ?
            """, (
                int(state["last_processed_id"] or 0),
                int(state["snapshot_max_id"] or 0),
                batch_size,
            )).fetchall()

            by_wallet: Dict[str, List[Dict[str, Any]]] = {}
            for row in rows:
                record = dict(row)
                wallet = str(record.pop("proxy_wallet") or "").lower()
                record.pop("id", None)
                by_wallet.setdefault(wallet, []).append(record)

            aggregate_positions = unmatched_inserted = unmatched_reconciled = 0
            overlap_cutoff = max(
                0,
                int(state["snapshot_timestamp"] or 0) - _ACTIVITY_OVERLAP_SECONDS,
            )
            for wallet, records in by_wallet.items():
                result = self._aggregate_activity_records(conn, wallet, records)
                aggregate_positions += result["positions_changed"]
                unmatched_inserted += result["unmatched_inserted"]
                unmatched_reconciled += result["unmatched_reconciled"]
                recent_keys = [
                    (wallet, str(record.get("record_key") or ""), int(record.get("timestamp") or 0))
                    for record in records
                    if int(record.get("timestamp") or 0) >= overlap_cutoff
                ]
                if recent_keys:
                    conn.executemany("""
                        INSERT OR IGNORE INTO leaderboard_user_activity_seen_keys (
                            proxy_wallet, record_key, timestamp
                        ) VALUES (?, ?, ?)
                    """, recent_keys)

                timestamps = [int(record.get("timestamp") or 0) for record in records]
                positive_timestamps = [value for value in timestamps if value > 0]
                earliest = min(positive_timestamps, default=0)
                latest = max(timestamps, default=0)
                truncated = any(bool(record.get("history_truncated")) for record in records)
                conn.execute("""
                    INSERT INTO leaderboard_user_activity_sync_state (
                        proxy_wallet, latest_activity_timestamp,
                        backfill_before_timestamp, history_truncated
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT(proxy_wallet) DO UPDATE SET
                        latest_activity_timestamp = MAX(latest_activity_timestamp, excluded.latest_activity_timestamp),
                        backfill_before_timestamp = CASE
                            WHEN backfill_before_timestamp = 0 THEN excluded.backfill_before_timestamp
                            WHEN excluded.backfill_before_timestamp = 0 THEN backfill_before_timestamp
                            ELSE MIN(backfill_before_timestamp, excluded.backfill_before_timestamp)
                        END,
                        history_truncated = MAX(history_truncated, excluded.history_truncated),
                        updated_at = datetime('now')
                """, (wallet, latest, earliest, 1 if truncated else 0))

            last_processed_id = int(rows[-1]["id"]) if rows else int(state["snapshot_max_id"] or 0)
            completed = last_processed_id >= int(state["snapshot_max_id"] or 0)
            conn.execute("""
                UPDATE leaderboard_user_activity_aggregation_migrations
                SET last_processed_id = ?,
                    processed_records = processed_records + ?,
                    completed = ?,
                    updated_at = datetime('now'),
                    completed_at = CASE WHEN ? THEN datetime('now') ELSE completed_at END
                WHERE migration_key = 'activity_v1'
            """, (last_processed_id, len(rows), 1 if completed else 0, 1 if completed else 0))
            if completed:
                snapshot_timestamp = int(state["snapshot_timestamp"] or 0)
                conn.execute("""
                    UPDATE leaderboard_user_activity_sync_state
                    SET checked_through_timestamp = MAX(checked_through_timestamp, ?),
                        backfill_complete = CASE WHEN history_truncated = 0 THEN 1 ELSE backfill_complete END,
                        last_success_at = datetime('now'),
                        updated_at = datetime('now')
                """, (snapshot_timestamp,))
            conn.commit()
            return {
                "migration_key": "activity_v1",
                "snapshot_max_id": int(state["snapshot_max_id"] or 0),
                "last_processed_id": last_processed_id,
                "processed_records": int(state["processed_records"] or 0) + len(rows),
                "batch_records": len(rows),
                "aggregate_positions": aggregate_positions,
                "unmatched_inserted": unmatched_inserted,
                "unmatched_reconciled": unmatched_reconciled,
                "completed": completed,
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def rebuild_leaderboard_user_activity_aggregate_wallet(
        self,
        proxy_wallet: str,
    ) -> Dict[str, Any]:
        """Atomically rebuild one wallet's aggregates from its retained raw activity."""
        wallet = str(proxy_wallet or "").strip().lower()
        if not wallet:
            raise ValueError("钱包地址不能为空")

        conn = self._get_conn()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("""
                SELECT record_key, activity_type, side, condition_id, asset,
                       title, slug, event_slug, outcome, outcome_index, size,
                       usdc_size, price, transaction_hash, timestamp, raw_data,
                       history_truncated
                FROM leaderboard_user_activity
                WHERE proxy_wallet = ?
                ORDER BY id ASC
            """, (wallet,)).fetchall()
            records = [dict(row) for row in rows]

            conn.execute(
                "DELETE FROM leaderboard_user_activity_aggregates WHERE proxy_wallet = ?",
                (wallet,),
            )
            conn.execute(
                "DELETE FROM leaderboard_user_activity_rebates WHERE proxy_wallet = ?",
                (wallet,),
            )
            conn.execute(
                "DELETE FROM leaderboard_user_activity_unmatched_redeems WHERE proxy_wallet = ?",
                (wallet,),
            )
            result = self._aggregate_activity_records(conn, wallet, records)
            conn.commit()
            return {
                "wallet": wallet,
                "records": len(records),
                **result,
            }
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def list_leaderboard_user_activity_aggregates(
        self,
        proxy_wallet: str,
        *,
        limit: Optional[int] = None,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """返回仓位级 activity 汇总，金额字段恢复为普通 USDC/份额。"""
        wallet = str(proxy_wallet or "").strip().lower()
        sql = (
            "SELECT * FROM leaderboard_user_activity_aggregates "
            "WHERE proxy_wallet = ? AND hour_start = -1 "
            "ORDER BY last_timestamp DESC, position_key ASC"
        )
        params: List[Any] = [wallet]
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([max(1, int(limit)), max(0, int(offset))])
        conn = self._get_conn()
        try:
            rows = conn.execute(sql, params).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                buy_shares = _activity_units(item.pop("buy_shares_micros", 0))
                sell_shares = _activity_units(item.pop("sell_shares_micros", 0))
                invested = _activity_units(item.pop("invested_usdc_micros", 0))
                sold = _activity_units(item.pop("sold_usdc_micros", 0))
                redeemed = _activity_units(item.pop("redeemed_usdc_micros", 0))
                fee_paid = _activity_units(item.pop("fee_paid_usdc_micros", 0))
                item.update({
                    "positionKey": item.pop("position_key"),
                    "conditionId": item.pop("condition_id"),
                    "eventSlug": item.pop("event_slug"),
                    "outcomeIndex": item.pop("outcome_index"),
                    "tradeFills": item.pop("trade_fill_count"),
                    "buyFills": item.pop("buy_fill_count"),
                    "sellFills": item.pop("sell_fill_count"),
                    "buyShares": buy_shares,
                    "sellShares": sell_shares,
                    "investedUsdc": invested,
                    "soldUsdc": sold,
                    "redeemedUsdc": redeemed,
                    "returnedUsdc": sold + redeemed,
                    "netCashPnl": sold + redeemed - invested,
                    "feePaidUsdc": fee_paid,
                    "feeUnknownFills": item.pop("fee_unknown_fill_count"),
                    "redeemCount": item.pop("redeem_count"),
                    "firstTimestamp": item.pop("first_timestamp"),
                    "lastTimestamp": item.pop("last_timestamp"),
                    "latestRedeemTimestamp": item.pop("latest_redeem_timestamp"),
                })
                item["averageBuyPrice"] = invested / buy_shares if buy_shares else 0
                result.append(item)
            return result
        finally:
            conn.close()

    def ensure_aggregates_hourly_backfill(self, proxy_wallet: str) -> bool:
        """惰性回填：钱包小时桶缺失时，从明细表现算该钱包全量小时桶并写回。

        - 只写 hour_start>0 的小时桶行，不触碰全历史行（hour_start=0）、明细、
          seen_keys、unmatched_redeems、rebates 等旁路表。
        - 明细不存在（aggregate_only 库）或无数据时返回 False，由调用方回退。
        """
        wallet = str(proxy_wallet or "").strip().lower()
        conn = self._get_conn()
        try:
            existing = int(conn.execute(
                "SELECT COUNT(*) FROM leaderboard_user_activity_aggregates "
                "WHERE proxy_wallet = ? AND hour_start >= 0",
                (wallet,),
            ).fetchone()[0] or 0)
            if existing > 0:
                return False
            rows = conn.execute(
                "SELECT * FROM leaderboard_user_activity "
                "WHERE proxy_wallet = ? ORDER BY timestamp ASC",
                (wallet,),
            ).fetchall()
            if not rows:
                return False
            grouped: Dict[tuple[str, int], Dict[str, Any]] = {}
            redeems: List[Dict[str, Any]] = []
            for raw in rows:
                record = dict(raw)
                atype = str(record.get("activity_type") or "").upper()
                timestamp = int(record.get("timestamp") or 0)
                if atype == "TRADE":
                    key = _activity_position_key(record)
                    hour = _activity_hour_bucket(timestamp)
                    item = self._activity_empty_contribution(record, key)
                    item["trade_fill_count"] = 1
                    side = str(record.get("side") or "").upper()
                    if side == "BUY":
                        item["buy_fill_count"] = 1
                        item["buy_shares_micros"] = _activity_micros(record.get("size"))
                        item["invested_usdc_micros"] = _activity_micros(record.get("usdc_size"))
                    elif side == "SELL":
                        item["sell_fill_count"] = 1
                        item["sell_shares_micros"] = _activity_micros(record.get("size"))
                        item["sold_usdc_micros"] = _activity_micros(record.get("usdc_size"))
                    fee_value = self._activity_first_nonempty(
                        record, "fee", "feeAmount", "fee_amount", "feePaid", "fee_paid"
                    )
                    if fee_value == "":
                        item["fee_unknown_fill_count"] = 1
                    else:
                        item["fee_paid_usdc_micros"] = _activity_micros(fee_value)
                    group_key = (key, hour)
                    current = grouped.get(group_key)
                    if current is None:
                        grouped[group_key] = item
                    else:
                        self._merge_activity_contribution(current, item)
                elif atype == "REDEEM":
                    redeems.append(record)
            for (key, hour), contribution in grouped.items():
                self._upsert_activity_contribution(conn, wallet, contribution, hour_start=hour)
            for record in redeems:
                target_key = self._find_activity_redeem_target(conn, wallet, record)
                if not target_key:
                    continue  # 无 BUY 匹配的 REDEEM 维持 unmatched 现状，不回填
                item = self._activity_empty_contribution(record, target_key)
                item["redeem_shares_micros"] = _activity_micros(record.get("size"))
                item["redeemed_usdc_micros"] = _activity_micros(record.get("usdc_size"))
                item["redeem_count"] = 1
                item["latest_redeem_timestamp"] = int(record.get("timestamp") or 0)
                hour = _activity_hour_bucket(int(record.get("timestamp") or 0))
                self._upsert_activity_contribution(conn, wallet, item, hour_start=hour)
            conn.commit()
            return True
        finally:
            conn.close()

    @staticmethod
    def _range_full_hour_bounds(
        window_start: int, window_end: int
    ) -> tuple[List[int], set[int]]:
        """返回 (完整小时起点列表, 边界小时集合)。

        完整小时 = 完全落在窗口内的整点小时；边界小时 = 首尾所在小时（窗口非整点
        边界时需用明细精确切分）。
        """
        first_full = math.ceil(window_start / 3600) * 3600
        last_full = math.floor(window_end / 3600) * 3600
        full_hours: List[int] = list(range(first_full, last_full, 3600))
        border: set[int] = set()
        s_hour = (window_start // 3600) * 3600
        e_hour = (window_end // 3600) * 3600
        if s_hour not in full_hours:
            border.add(s_hour)
        if e_hour not in full_hours:
            border.add(e_hour)
        return full_hours, border

    def list_aggregated_activity_for_range(
        self,
        proxy_wallet: str,
        settle_start: int,
        settle_end: int,
        buy_start: int,
        buy_end: int,
    ) -> Dict[str, Any]:
        """区间 ROI 方向级汇总（聚合表为主、明细辅助边界）。

        - 完整小时桶：从 leaderboard_user_activity_aggregates（hour_start>0）SUM
        - 首尾边界小时：从 leaderboard_user_activity 明细精确切分（分钟级窗口不失真）
        - REDEEM 缺 outcome_index 时按 (condition, outcome) 文本映射归组
          （与 calc_roi_by_time_range 预扫描一致，防止兜底路径混淆）

        返回 {position_key: {"settle_size_micros","settle_usdc_micros",
                             "buy_size_micros","buy_usdc_micros",
                             "outcome","outcome_index"}}
        """
        wallet = str(proxy_wallet or "").strip().lower()
        settle_start = int(settle_start or 0)
        settle_end = int(settle_end or 0)
        buy_start = int(buy_start or 0)
        buy_end = int(buy_end or 0)
        result: Dict[str, Dict[str, Any]] = {}
        settlement_count = 0
        conn = self._get_conn()
        try:
            settle_full, settle_border = self._range_full_hour_bounds(settle_start, settle_end)
            buy_full, buy_border = self._range_full_hour_bounds(buy_start, buy_end)

            # 1) 完整小时桶 → 聚合表
            def _sum_buckets(hours: List[int], for_settle: bool) -> None:
                nonlocal settlement_count
                if not hours:
                    return
                rows = conn.execute(f"""
                    SELECT position_key, condition_id, outcome, outcome_index,
                           SUM(buy_shares_micros) AS buy_shares,
                           SUM(invested_usdc_micros) AS invested,
                           SUM(sell_shares_micros) AS sell_shares,
                           SUM(sold_usdc_micros) AS sold,
                           SUM(redeem_shares_micros) AS redeem_shares,
                           SUM(redeemed_usdc_micros) AS redeemed,
                           SUM(sell_fill_count) AS sell_fills,
                           SUM(redeem_count) AS redeem_fills
                    FROM leaderboard_user_activity_aggregates
                    WHERE proxy_wallet = ? AND hour_start IN (
                        {','.join('?' for _ in hours)}
                    ) GROUP BY position_key, condition_id, outcome, outcome_index
                """, [wallet, *hours]).fetchall()
                for row in rows:
                    key = str(row["position_key"] or "")
                    entry = result.setdefault(key, {
                        "settle_size_micros": 0, "settle_usdc_micros": 0,
                        "buy_size_micros": 0, "buy_usdc_micros": 0,
                        "window_buy_usdc_micros": 0,
                        "outcome": str(row["outcome"] or ""),
                        "outcome_index": row["outcome_index"],
                        "condition_id": str(row["condition_id"] or ""),
                    })
                    if for_settle:
                        entry["settle_size_micros"] += int(row["sell_shares"] or 0) + int(row["redeem_shares"] or 0)
                        entry["settle_usdc_micros"] += int(row["sold"] or 0) + int(row["redeemed"] or 0)
                        # 结算完整小时内全部落在窗口内，BUY 即窗口内买入
                        entry["window_buy_usdc_micros"] += int(row["invested"] or 0)
                        settlement_count += int(row["sell_fills"] or 0) + int(row["redeem_fills"] or 0)
                    else:
                        entry["buy_size_micros"] += int(row["buy_shares"] or 0)
                        entry["buy_usdc_micros"] += int(row["invested"] or 0)

            _sum_buckets(settle_full, for_settle=True)
            _sum_buckets(buy_full, for_settle=False)

            # 2) 边界小时 → 明细精确切分
            border_hours = (settle_border | buy_border) - set(settle_full) - set(buy_full)
            if border_hours:
                min_hour = min(border_hours)
                max_hour = max(border_hours)
                detail_rows = conn.execute(
                    "SELECT condition_id, outcome_index, outcome, activity_type, "
                    "side, size, usdc_size, timestamp "
                    "FROM leaderboard_user_activity "
                    "WHERE proxy_wallet = ? AND timestamp >= ? AND timestamp <= ?",
                    (wallet, min_hour, max_hour + 3599),
                ).fetchall()
                # 文本映射：从买入记录建立 (condition, outcome) -> index
                text_to_index: Dict[tuple[str, str], int] = {}
                for raw in detail_rows:
                    rec = dict(raw)
                    cid = str(rec.get("condition_id") or "")
                    otext = str(rec.get("outcome") or "").strip()
                    oidx = rec.get("outcome_index")
                    if oidx is None:
                        oidx = rec.get("outcomeIndex")
                    if cid and otext and oidx is not None:
                        text_to_index.setdefault((cid, otext), int(oidx))
                for raw in detail_rows:
                    rec = dict(raw)
                    ts = int(rec.get("timestamp") or 0)
                    atype = str(rec.get("activity_type") or "").upper()
                    side = str(rec.get("side") or "").upper()
                    rec_hour = (ts // 3600) * 3600
                    cid = str(rec.get("condition_id") or "")
                    oidx = rec.get("outcome_index")
                    if oidx is None:
                        oidx = rec.get("outcomeIndex")
                    otext = str(rec.get("outcome") or "").strip()
                    is_income = (atype == "REDEEM" or side == "SELL") and (settle_start <= ts <= settle_end)
                    is_buy = (side == "BUY") and (buy_start <= ts <= buy_end)
                    if not (is_income or is_buy):
                        continue
                    # 防双计：小时对某窗口是"完整小时"时，该窗口的数据已由聚合桶 SUM，
                    # 明细只切分属于"各自窗口边界小时"的记录（两窗口边界可不同）。
                    if is_income and rec_hour not in settle_border:
                        continue
                    if is_buy and rec_hour not in buy_border:
                        continue
                    key = f"{cid}|outcome:{'' if oidx is None else oidx}"
                    if is_income and oidx is None and otext:
                        mapped = text_to_index.get((cid, otext))
                        if mapped is not None:
                            oidx = mapped
                            key = f"{cid}|outcome:{oidx}"
                    entry = result.setdefault(key, {
                        "settle_size_micros": 0, "settle_usdc_micros": 0,
                        "buy_size_micros": 0, "buy_usdc_micros": 0,
                        "window_buy_usdc_micros": 0,
                        "outcome": otext, "outcome_index": oidx,
                        "condition_id": cid,
                    })
                    size = _activity_micros(rec.get("size"))
                    usdc = _activity_micros(rec.get("usdc_size"))
                    if is_income:
                        entry["settle_size_micros"] += size
                        entry["settle_usdc_micros"] += usdc
                        settlement_count += 1
                    if is_buy:
                        entry["buy_size_micros"] += size
                        entry["buy_usdc_micros"] += usdc
                        if settle_start <= ts <= settle_end:
                            entry["window_buy_usdc_micros"] += usdc

            # 3) 统一文本映射：position_key 缺 outcome_index 的结算归并到正确方向
            #    （聚合桶中 REDEEM 缺 index 时 _activity_position_key 生成空 index）
            mapping: Dict[tuple[str, str], str] = {}
            for key, entry in result.items():
                cid = str(entry.get("condition_id") or "")
                otext = str(entry.get("outcome") or "")
                oidx = entry.get("outcome_index")
                if cid and otext and oidx is not None:
                    mapping.setdefault((cid, otext), key)
            for key in list(result.keys()):
                entry = result[key]
                if entry.get("outcome_index") is not None:
                    continue
                otext = str(entry.get("outcome") or "").strip()
                if not otext:
                    continue
                mapped = mapping.get((str(entry.get("condition_id") or ""), otext))
                if mapped and mapped != key:
                    target = result[mapped]
                    target["settle_size_micros"] += entry["settle_size_micros"]
                    target["settle_usdc_micros"] += entry["settle_usdc_micros"]
                    target["window_buy_usdc_micros"] += entry["window_buy_usdc_micros"]
                    del result[key]

            return {"positions": result, "settlement_count": settlement_count}
        finally:
            conn.close()

    def get_leaderboard_user_activity_aggregate_bundle(
        self,
        proxy_wallet: str,
        *,
        include_positions: bool = True,
    ) -> Dict[str, Any]:
        wallet = str(proxy_wallet or "").strip().lower()
        conn = self._get_conn()
        try:
            rebate_row = conn.execute(
                "SELECT * FROM leaderboard_user_activity_rebates WHERE proxy_wallet = ?",
                (wallet,),
            ).fetchone()
            redeem_rows = conn.execute(
                "SELECT * FROM leaderboard_user_activity_unmatched_redeems "
                "WHERE proxy_wallet = ? ORDER BY timestamp ASC, record_key ASC",
                (wallet,),
            ).fetchall()
            aggregate_totals_row = conn.execute(
                "SELECT COUNT(*) AS cnt, "
                "COALESCE(SUM(invested_usdc_micros), 0) AS invested, "
                "COALESCE(SUM(sold_usdc_micros + redeemed_usdc_micros), 0) AS returned, "
                "COALESCE(SUM(sold_usdc_micros + redeemed_usdc_micros - invested_usdc_micros), 0) AS net_cash_pnl "
                "FROM leaderboard_user_activity_aggregates WHERE proxy_wallet = ? AND hour_start = -1",
                (wallet,),
            ).fetchone()
            aggregate_count = int(aggregate_totals_row["cnt"] or 0)
            sync_row = conn.execute(
                "SELECT * FROM leaderboard_user_activity_sync_state WHERE proxy_wallet = ?",
                (wallet,),
            ).fetchone()
            migration_row = conn.execute(
                "SELECT completed FROM leaderboard_user_activity_aggregation_migrations "
                "WHERE migration_key = 'activity_v1'",
            ).fetchone()
        finally:
            conn.close()

        rebate = dict(rebate_row) if rebate_row else {}
        rebates = {
            "makerRebateCount": int(rebate.get("maker_rebate_count") or 0),
            "makerRebateUsdc": _activity_units(rebate.get("maker_rebate_usdc_micros") or 0),
            "takerRebateCount": int(rebate.get("taker_rebate_count") or 0),
            "takerRebateUsdc": _activity_units(rebate.get("taker_rebate_usdc_micros") or 0),
        }
        unmatched = []
        for row in redeem_rows:
            item = dict(row)
            unmatched.append({
                "recordKey": item["record_key"],
                "conditionId": item["condition_id"],
                "asset": item["asset"],
                "title": item["title"],
                "outcome": item["outcome"],
                "outcomeIndex": item["outcome_index"],
                "usdcSize": _activity_units(item["usdc_size_micros"]),
                "timestamp": item["timestamp"],
            })
        sync_state = dict(sync_row) if sync_row else {}
        history_complete = bool(migration_row and migration_row["completed"]) and bool(
            sync_state.get("backfill_complete")
        )
        return {
            "positions": (
                self.list_leaderboard_user_activity_aggregates(wallet)
                if include_positions else []
            ),
            "rebates": rebates,
            "unmatched_redeems": unmatched,
            "aggregate_count": aggregate_count,
            "totals": {
                "investedUsdc": _activity_units(aggregate_totals_row["invested"]),
                "returnedUsdc": _activity_units(aggregate_totals_row["returned"]),
                "netCashPnl": _activity_units(aggregate_totals_row["net_cash_pnl"]),
            },
            "history_complete": history_complete,
            "sync_state": sync_state,
        }

    def validate_leaderboard_user_activity_aggregates(self, proxy_wallet: str = "") -> Dict[str, Any]:
        """比较旧表与新聚合表的可加总字段，不改变任何数据。"""
        wallet = str(proxy_wallet or "").strip().lower()
        where = "WHERE proxy_wallet = ?" if wallet else ""
        params = (wallet,) if wallet else ()
        conn = self._get_conn()
        try:
            raw = conn.execute(f"""
                SELECT
                    SUM(CASE WHEN activity_type = 'TRADE' THEN 1 ELSE 0 END) AS trade_fills,
                    SUM(CASE WHEN activity_type = 'TRADE' AND side = 'BUY' THEN 1 ELSE 0 END) AS buy_fills,
                    SUM(CASE WHEN activity_type = 'TRADE' AND side = 'SELL' THEN 1 ELSE 0 END) AS sell_fills,
                    SUM(CASE WHEN activity_type = 'TRADE' AND side = 'BUY' THEN size ELSE 0 END) AS buy_shares,
                    SUM(CASE WHEN activity_type = 'TRADE' AND side = 'SELL' THEN size ELSE 0 END) AS sell_shares,
                    SUM(CASE WHEN activity_type = 'TRADE' AND side = 'BUY' THEN usdc_size ELSE 0 END) AS invested,
                    SUM(CASE WHEN activity_type = 'TRADE' AND side = 'SELL' THEN usdc_size ELSE 0 END) AS sold,
                    SUM(CASE WHEN activity_type = 'REDEEM' THEN usdc_size ELSE 0 END) AS redeemed,
                    SUM(CASE WHEN activity_type IN ('MAKER_REBATE','TAKER_REBATE') THEN usdc_size ELSE 0 END) AS rebates
                FROM leaderboard_user_activity {where}
            """, params).fetchone()
            aggregate = conn.execute(f"""
                SELECT SUM(trade_fill_count) AS trade_fills,
                       SUM(buy_fill_count) AS buy_fills,
                       SUM(sell_fill_count) AS sell_fills,
                       SUM(buy_shares_micros) AS buy_shares,
                       SUM(sell_shares_micros) AS sell_shares,
                       SUM(invested_usdc_micros) AS invested,
                       SUM(sold_usdc_micros) AS sold,
                       SUM(redeemed_usdc_micros) AS redeemed
                FROM leaderboard_user_activity_aggregates {"WHERE hour_start = -1" + (" AND proxy_wallet = ?" if wallet else "")}
            """, params).fetchone()
            unmatched = conn.execute(
                f"SELECT SUM(usdc_size_micros) AS redeemed FROM "
                f"leaderboard_user_activity_unmatched_redeems {where}",
                params,
            ).fetchone()
            rebates = conn.execute(
                f"SELECT SUM(maker_rebate_usdc_micros + taker_rebate_usdc_micros) AS rebates "
                f"FROM leaderboard_user_activity_rebates {where}",
                params,
            ).fetchone()
        finally:
            conn.close()

        raw_result = {key: raw[key] or 0 for key in raw.keys()}
        aggregate_result = {
            "trade_fills": int(aggregate["trade_fills"] or 0),
            "buy_fills": int(aggregate["buy_fills"] or 0),
            "sell_fills": int(aggregate["sell_fills"] or 0),
            "buy_shares": _activity_units(aggregate["buy_shares"] or 0),
            "sell_shares": _activity_units(aggregate["sell_shares"] or 0),
            "invested": _activity_units(aggregate["invested"] or 0),
            "sold": _activity_units(aggregate["sold"] or 0),
            "redeemed": _activity_units(
                int(aggregate["redeemed"] or 0) + int(unmatched["redeemed"] or 0)
            ),
            "rebates": _activity_units(rebates["rebates"] or 0),
        }
        differences = {
            key: float(aggregate_result[key]) - float(raw_result[key])
            for key in aggregate_result
        }
        return {
            "wallet": wallet,
            "raw": raw_result,
            "aggregate": aggregate_result,
            "differences": differences,
            "matches": all(abs(value) < 0.000001 for value in differences.values()),
        }

    def get_leaderboard_tracker_latest_insert_wallets(self, data_date: str = "") -> set:
        """返回仍带有“最新插入”标签的跟单追踪钱包集合。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if data_date:
                cursor.execute(
                    "SELECT proxy_wallet FROM leaderboard_trackers "
                    "WHERE data_date = ? AND tracker_tags LIKE '%最新插入%'",
                    (data_date,),
                )
            else:
                cursor.execute(
                    "SELECT proxy_wallet FROM leaderboard_trackers "
                    "WHERE tracker_tags LIKE '%最新插入%'"
                )
            return {str(r["proxy_wallet"]).lower() for r in cursor.fetchall()}
        finally:
            conn.close()

    def clear_latest_insert_tags(self) -> bool:
        """清理上一次采集留下的“最新插入”标签。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE leaderboard_trackers
                SET tracker_tags = CASE
                    WHEN tracker_tags = '最新插入' THEN ''
                    ELSE REPLACE(tracker_tags, '，最新插入', '')
                END
                WHERE tracker_tags LIKE '%最新插入%'
            """)
            conn.commit()
            return True
        except Exception as e:
            print(f"Clear latest insert tags error: {e}")
            return False
        finally:
            conn.close()

    def clear_latest_insert_tags_for_wallets(self, proxy_wallets: List[str], data_date: str = "") -> int:
        """按钱包清除“最新插入”标签，只影响指定账号和可选日期。"""
        wallets = [
            str(wallet or "").strip().lower()
            for wallet in proxy_wallets
            if str(wallet or "").strip()
        ]
        if not wallets:
            return 0
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            placeholders = ",".join("?" for _ in wallets)
            params = list(wallets)
            date_filter = ""
            if data_date:
                date_filter = " AND data_date = ?"
                params.append(data_date)
            cursor.execute(f"""
                UPDATE leaderboard_trackers
                SET tracker_tags = CASE
                    WHEN tracker_tags = '最新插入' THEN ''
                    ELSE TRIM(
                        REPLACE(
                            REPLACE(
                                REPLACE(tracker_tags, '，最新插入', ''),
                                '最新插入，', ''
                            ),
                            '最新插入',
                            ''
                        ),
                        '，, '
                    )
                END
                WHERE proxy_wallet IN ({placeholders})
                  AND tracker_tags LIKE '%最新插入%'
                  {date_filter}
            """, tuple(params))
            conn.commit()
            return max(cursor.rowcount, 0)
        except Exception as e:
            print(f"Clear latest insert tags by wallet error: {e}")
            return 0
        finally:
            conn.close()

    def upsert_leaderboard_trackers(self, items: list) -> Dict[str, int]:
        """批量更新/插入排行榜追踪数据，已存在的钱包更新，新增钱包插入。"""
        if not items:
            return {"inserted": 0, "updated": 0, "total": 0}
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        existing_wallets = self.get_leaderboard_tracker_wallets()
        defaults = {
            "user_name": "",
            "x_username": "",
            "verified_badge": 0,
            "profile_image": "",
            "total_predictions": 0,
            "active_positions": 0,
            "max_profit": 0.0,
            "total_profit": 0.0,
            "join_time": "",
            "profile_views": 0,
            "position_value": 0.0,
            "max_trade_amount": 0.0,
            "core_median_amount": 0.0,
            "tracker_tags": "",
            "profile_position_value": 0.0,
            "profile_total_pnl": 0.0,
            "profile_total_volume": 0.0,
            "profile_max_win": 0.0,
            "profile_total_predictions": 0,
        }
        for period in ("day", "week", "month", "all"):
            defaults[f"{period}_vol"] = 0.0
            defaults[f"{period}_pnl"] = 0.0
            defaults[f"{period}_roi"] = 0.0

        for item in items:
            for key, value in defaults.items():
                item.setdefault(key, value)
            item.setdefault("created_at", now_str)
            item["proxy_wallet"] = str(item.get("proxy_wallet", "")).lower()

        incoming_wallets = {item["proxy_wallet"] for item in items}
        inserted = len(incoming_wallets - existing_wallets)
        updated = len(incoming_wallets & existing_wallets)
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.executemany("""
                INSERT INTO leaderboard_trackers (
                    proxy_wallet, user_name, x_username, verified_badge,
                    day_vol, day_pnl, day_roi,
                    week_vol, week_pnl, week_roi,
                    month_vol, month_pnl, month_roi,
                    all_vol, all_pnl, all_roi,
                    profile_image, total_predictions, active_positions,
                    max_profit, total_profit, join_time, profile_views, position_value,
                    profile_position_value, profile_total_pnl, profile_total_volume,
                    profile_max_win, profile_total_predictions,
                    max_trade_amount, core_median_amount, tracker_tags,
                    data_date, created_at
                ) VALUES (
                    :proxy_wallet, :user_name, :x_username, :verified_badge,
                    :day_vol, :day_pnl, :day_roi,
                    :week_vol, :week_pnl, :week_roi,
                    :month_vol, :month_pnl, :month_roi,
                    :all_vol, :all_pnl, :all_roi,
                    :profile_image, :total_predictions, :active_positions,
                    :max_profit, :total_profit, :join_time, :profile_views, :position_value,
                    :profile_position_value, :profile_total_pnl, :profile_total_volume,
                    :profile_max_win, :profile_total_predictions,
                    :max_trade_amount, :core_median_amount, :tracker_tags,
                    :data_date, :created_at
                )
                ON CONFLICT(proxy_wallet, data_date) DO UPDATE SET
                    user_name=excluded.user_name,
                    x_username=excluded.x_username,
                    verified_badge=excluded.verified_badge,
                    day_vol=excluded.day_vol,
                    day_pnl=excluded.day_pnl,
                    day_roi=excluded.day_roi,
                    week_vol=excluded.week_vol,
                    week_pnl=excluded.week_pnl,
                    week_roi=excluded.week_roi,
                    month_vol=excluded.month_vol,
                    month_pnl=excluded.month_pnl,
                    month_roi=excluded.month_roi,
                    all_vol=excluded.all_vol,
                    all_pnl=excluded.all_pnl,
                    all_roi=excluded.all_roi,
                    profile_image=excluded.profile_image,
                    total_predictions=excluded.total_predictions,
                    active_positions=excluded.active_positions,
                    max_profit=excluded.max_profit,
                    total_profit=excluded.total_profit,
                    join_time=excluded.join_time,
                    profile_views=excluded.profile_views,
                    position_value=excluded.position_value,
                    profile_position_value=excluded.profile_position_value,
                    profile_total_pnl=excluded.profile_total_pnl,
                    profile_total_volume=excluded.profile_total_volume,
                    profile_max_win=excluded.profile_max_win,
                    profile_total_predictions=excluded.profile_total_predictions,
                    max_trade_amount=excluded.max_trade_amount,
                    core_median_amount=excluded.core_median_amount,
                    tracker_tags=excluded.tracker_tags,
                    data_date=excluded.data_date,
                    created_at=excluded.created_at
            """, items)
            conn.commit()
            return {"inserted": inserted, "updated": updated, "total": len(items)}
        except Exception as e:
            print(f"Upsert leaderboard trackers error: {e}")
            return {"inserted": 0, "updated": 0, "total": 0}
        finally:
            conn.close()

    def insert_leaderboard_trackers(self, items: list) -> bool:
        """兼容旧调用：执行 upsert，不再删除或替换整行。"""
        result = self.upsert_leaderboard_trackers(items)
        return result["total"] > 0

    def delete_leaderboard_trackers_by_keys(self, keys: list[tuple[str, str]]) -> int:
        """按钱包+日期精确硬删除跟单追踪行；不触碰关注表。"""
        if not keys:
            return 0
        conn = self._get_conn()
        try:
            conn.execute("BEGIN")
            cursor = conn.executemany(
                "DELETE FROM leaderboard_trackers WHERE proxy_wallet = ? AND data_date = ?",
                [(str(wallet).strip().lower(), str(data_date).strip()) for wallet, data_date in keys],
            )
            deleted = cursor.rowcount
            conn.commit()
            return deleted
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def delete_leaderboard_trackers_by_date(self, data_date: str) -> bool:
        """按采集日期删除排行榜数据"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute(
                "DELETE FROM leaderboard_trackers WHERE data_date = ?",
                (data_date,)
            )
            conn.commit()
            return cursor.rowcount >= 0
        except Exception as e:
            print(f"Delete leaderboard trackers error: {e}")
            return False
        finally:
            conn.close()

    def get_leaderboard_tracker(self, proxy_wallet: str,
                                 data_date: str = "") -> Optional[Dict]:
        """查询某个账号的排行榜追踪数据

        若 data_date 为空，则返回该账号最新日期的记录。
        """
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if data_date:
                cursor.execute(
                    "SELECT * FROM leaderboard_trackers "
                    "WHERE proxy_wallet = ? AND data_date = ?",
                    (proxy_wallet.lower(), data_date)
                )
            else:
                cursor.execute(
                    "SELECT * FROM leaderboard_trackers "
                    "WHERE proxy_wallet = ? "
                    "ORDER BY data_date DESC LIMIT 1",
                    (proxy_wallet.lower(),)
                )
            row = cursor.fetchone()
            return dict(row) if row else None
        except Exception as e:
            print(f"Get leaderboard tracker error: {e}")
            return None
        finally:
            conn.close()

    def upsert_account_score(self, record: Dict[str, Any]) -> bool:
        """保存账号最新评分结果。"""
        wallet = str(record.get("proxy_wallet") or record.get("wallet") or "").strip().lower()
        if not wallet:
            return False
        score = record.get("score") or {}
        metrics = record.get("metrics") or {}
        penalty = ((score.get("penalties") or {}).get("max_profit_dependency") or {})
        generated_at = record.get("generated_at") or datetime.now().isoformat()
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO account_scores (
                    proxy_wallet, user_name, expert_score, hidden_master_score,
                    confidence, base_score, hidden_degree_score,
                    max_profit_dependency_ratio, max_profit_dependency_penalty,
                    metrics_json, score_json, generated_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
                ON CONFLICT(proxy_wallet) DO UPDATE SET
                    user_name=excluded.user_name,
                    expert_score=excluded.expert_score,
                    hidden_master_score=excluded.hidden_master_score,
                    confidence=excluded.confidence,
                    base_score=excluded.base_score,
                    hidden_degree_score=excluded.hidden_degree_score,
                    max_profit_dependency_ratio=excluded.max_profit_dependency_ratio,
                    max_profit_dependency_penalty=excluded.max_profit_dependency_penalty,
                    metrics_json=excluded.metrics_json,
                    score_json=excluded.score_json,
                    generated_at=excluded.generated_at,
                    updated_at=datetime('now')
            """, (
                wallet,
                metrics.get("user_name") or record.get("user_name") or "",
                float(score.get("expert_score") or 0),
                float(score.get("hidden_master_score") or 0),
                float(score.get("confidence") or 0),
                float(score.get("base_score") or 0),
                float(score.get("hidden_degree_score") or 0),
                penalty.get("ratio"),
                float(penalty.get("deduction") or 0),
                json.dumps(metrics, ensure_ascii=False),
                json.dumps(score, ensure_ascii=False),
                generated_at,
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Upsert account score error: {e}")
            return False
        finally:
            conn.close()

    def get_account_score(self, proxy_wallet: str) -> Optional[Dict[str, Any]]:
        """查询账号最新评分结果。"""
        wallet = str(proxy_wallet or "").strip().lower()
        if not wallet:
            return None
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT * FROM account_scores WHERE proxy_wallet = ?", (wallet,))
            row = cursor.fetchone()
            if not row:
                return None
            item = dict(row)
            try:
                item["metrics"] = json.loads(item.get("metrics_json") or "{}")
            except Exception:
                item["metrics"] = {}
            try:
                item["score"] = json.loads(item.get("score_json") or "{}")
            except Exception:
                item["score"] = {}
            return item
        except Exception as e:
            print(f"Get account score error: {e}")
            return None
        finally:
            conn.close()

    def upsert_account_pnl_history(self, record: Dict[str, Any]) -> bool:
        """保存账号盈亏曲线缓存。"""
        wallet = str(record.get("proxy_wallet") or record.get("wallet") or "").strip().lower()
        if not wallet:
            return False
        interval = str(record.get("interval") or "all").strip().lower()
        fidelity = str(record.get("fidelity") or "1d").strip().lower()
        points = record.get("points") or record.get("data") or []
        if not isinstance(points, list):
            points = []
        latest_pnl = 0.0
        clean_points = []
        for item in points:
            if not isinstance(item, dict):
                continue
            try:
                t = float(item.get("t") or item.get("timestamp") or item.get("time") or 0)
                p = float(item.get("p") or item.get("pnl") or item.get("value") or item.get("profit") or 0)
            except (TypeError, ValueError):
                continue
            if t <= 0:
                continue
            clean_points.append({"t": int(t), "p": p})
        clean_points.sort(key=lambda item: item["t"])
        if clean_points:
            latest_pnl = float(clean_points[-1].get("p") or 0)
        fetched_at = record.get("fetched_at") or datetime.now().isoformat()
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO account_pnl_history (
                    proxy_wallet, interval, fidelity, points_json, latest_pnl,
                    points_count, fetched_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
                ON CONFLICT(proxy_wallet, interval, fidelity) DO UPDATE SET
                    points_json=excluded.points_json,
                    latest_pnl=excluded.latest_pnl,
                    points_count=excluded.points_count,
                    fetched_at=excluded.fetched_at,
                    updated_at=datetime('now')
            """, (
                wallet,
                interval,
                fidelity,
                json.dumps(clean_points, ensure_ascii=False),
                latest_pnl,
                len(clean_points),
                fetched_at,
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Upsert account pnl history error: {e}")
            return False
        finally:
            conn.close()

    def get_account_pnl_history(self, proxy_wallet: str,
                                interval: str = "all",
                                fidelity: str = "1d") -> Optional[Dict[str, Any]]:
        """查询账号盈亏曲线缓存。"""
        wallet = str(proxy_wallet or "").strip().lower()
        if not wallet:
            return None
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT *
                FROM account_pnl_history
                WHERE proxy_wallet = ? AND interval = ? AND fidelity = ?
            """, (wallet, str(interval or "all").lower(), str(fidelity or "1d").lower()))
            row = cursor.fetchone()
            if not row:
                return None
            item = dict(row)
            try:
                item["points"] = json.loads(item.get("points_json") or "[]")
            except Exception:
                item["points"] = []
            return item
        except Exception as e:
            print(f"Get account pnl history error: {e}")
            return None
        finally:
            conn.close()

    def update_leaderboard_tracker_position_value(self, proxy_wallet: str,
                                                  position_value: float) -> bool:
        """只更新跟单追踪账号的持仓价值，不触碰其它指标。"""
        wallet = str(proxy_wallet or "").strip().lower()
        if not wallet:
            return False
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE leaderboard_trackers
                SET position_value = ?, created_at = datetime('now')
                WHERE proxy_wallet = ?
            """, (float(position_value or 0), wallet))
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            print(f"Update leaderboard tracker position value error: {e}")
            return False
        finally:
            conn.close()

    def update_leaderboard_tracker_position_stats(self, proxy_wallet: str,
                                                   position_value: float,
                                                   active_positions: int) -> bool:
        """同时更新跟单追踪账号的持仓价值和生效持仓数。"""
        wallet = str(proxy_wallet or "").strip().lower()
        if not wallet:
            return False
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE leaderboard_trackers
                SET position_value = ?, active_positions = ?, created_at = datetime('now')
                WHERE proxy_wallet = ?
            """, (float(position_value or 0), int(active_positions or 0), wallet))
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            print(f"Update leaderboard tracker position stats error: {e}")
            return False
        finally:
            conn.close()

    def add_followed_account(self, account: Dict[str, Any]) -> bool:
        """新增或更新关注账号。"""
        wallet = str(account.get("proxy_wallet", "")).strip().lower()
        if not wallet:
            return False
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO followed_accounts (
                    proxy_wallet, user_name, x_username, profile_image, source, status, note, alert_threshold
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(proxy_wallet) DO UPDATE SET
                    user_name=excluded.user_name,
                    x_username=excluded.x_username,
                    profile_image=excluded.profile_image,
                    source=excluded.source,
                    note=excluded.note,
                    alert_threshold=COALESCE(excluded.alert_threshold, alert_threshold),
                    updated_at=datetime('now')
            """, (
                wallet,
                account.get("user_name", "") or "",
                account.get("x_username", "") or "",
                account.get("profile_image", "") or "",
                account.get("source", "leaderboard_tracker") or "leaderboard_tracker",
                account.get("status", "enabled") or "enabled",
                account.get("note", "") or "",
                account.get("alert_threshold", None),
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Add followed account error: {e}")
            return False
        finally:
            conn.close()

    def get_app_setting(self, key: str, default: str = "") -> str:
        """读取应用级 key-value 配置（不存在返回 default）。"""
        try:
            conn = self._get_conn()
            try:
                row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
                return str(row["value"]) if row else default
            finally:
                conn.close()
        except Exception as e:
            print(f"Get app_setting error: {e}")
            return default

    def set_app_setting(self, key: str, value: str) -> bool:
        """写入应用级 key-value 配置（upsert）。"""
        try:
            conn = self._get_conn()
            try:
                conn.execute(
                    """INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, datetime('now'))
                       ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                                       updated_at = datetime('now')""",
                    (key, str(value)),
                )
                conn.commit()
                return True
            finally:
                conn.close()
        except Exception as e:
            print(f"Set app_setting error: {e}")
            return False

    def get_followed_account(self, proxy_wallet: str) -> Optional[Dict]:
        """按钱包查询关注账号。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute(
                "SELECT * FROM followed_accounts WHERE proxy_wallet = ?",
                (proxy_wallet.lower(),)
            )
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def delete_followed_account(self, proxy_wallet: str) -> bool:
        """删除关注账号。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute(
                "DELETE FROM followed_accounts WHERE proxy_wallet = ?",
                (proxy_wallet.lower(),)
            )
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            print(f"Delete followed account error: {e}")
            return False
        finally:
            conn.close()

    def update_followed_account_status(self, proxy_wallet: str, status: str) -> bool:
        """更新关注账号状态。"""
        if status not in ("enabled", "disabled", "copying"):
            return False
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE followed_accounts
                SET status = ?, updated_at = datetime('now')
                WHERE proxy_wallet = ?
            """, (status, proxy_wallet.lower()))
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            print(f"Update followed account status error: {e}")
            return False
        finally:
            conn.close()

    def update_followed_account_note(self, proxy_wallet: str, note: str = "") -> bool:
        """更新关注账号备注。"""
        wallet = str(proxy_wallet or "").strip().lower()
        if not wallet:
            return False
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE followed_accounts
                SET note = ?, updated_at = datetime('now')
                WHERE proxy_wallet = ?
            """, (note or "", wallet))
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            print(f"Update followed account note error: {e}")
            return False
        finally:
            conn.close()

    def update_followed_account_alert_threshold(self, proxy_wallet: str, alert_threshold: Optional[float]) -> bool:
        """更新关注账号告警阈值，空值表示不配置。"""
        wallet = str(proxy_wallet or "").strip().lower()
        if not wallet:
            return False
        threshold_value = None
        if alert_threshold is not None and str(alert_threshold).strip() != "":
            try:
                threshold_value = float(alert_threshold)
            except Exception:
                return False
            if threshold_value < 0:
                return False
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE followed_accounts
                SET alert_threshold = ?, updated_at = datetime('now')
                WHERE proxy_wallet = ?
            """, (threshold_value, wallet))
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            print(f"Update followed account alert threshold error: {e}")
            return False
        finally:
            conn.close()

    def update_followed_account_refresh_info(self, proxy_wallet: str,
                                             user_name: str = "",
                                             x_username: str = "",
                                             profile_image: str = "") -> bool:
        """刷新关注账号展示信息与刷新时间，不修改来源/备注/状态。"""
        wallet = str(proxy_wallet or "").strip().lower()
        if not wallet:
            return False
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE followed_accounts
                SET
                    user_name = COALESCE(NULLIF(?, ''), user_name),
                    x_username = COALESCE(NULLIF(?, ''), x_username),
                    profile_image = COALESCE(NULLIF(?, ''), profile_image),
                    refresh_at = datetime('now'),
                    updated_at = datetime('now')
                WHERE proxy_wallet = ?
            """, (
                user_name or "",
                x_username or "",
                profile_image or "",
                wallet,
            ))
            conn.commit()
            return cursor.rowcount > 0
        except Exception as e:
            print(f"Update followed account refresh info error: {e}")
            return False
        finally:
            conn.close()

    def list_enabled_followed_accounts_for_position_monitor(self) -> List[Dict[str, Any]]:
        """查询启用中的关注账号及当前追踪指标，用于持仓价值监控。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT
                    fa.proxy_wallet AS proxy_wallet,
                    COALESCE(NULLIF(lt.user_name, ''), fa.user_name, '') AS user_name,
                    COALESCE(lt.max_profit, 0) AS max_profit,
                    COALESCE(lt.position_value, 0) AS position_value,
                    fa.alert_threshold AS alert_threshold,
                    fa.note AS note
                FROM followed_accounts fa
                LEFT JOIN leaderboard_trackers lt
                    ON lt.id = (
                        SELECT latest_lt.id
                        FROM leaderboard_trackers latest_lt
                        WHERE latest_lt.proxy_wallet = fa.proxy_wallet
                        ORDER BY latest_lt.data_date DESC, datetime(latest_lt.created_at) DESC, latest_lt.id DESC
                        LIMIT 1
                    )
                LEFT JOIN leaderboard_user_roi_snapshots rs
                    ON rs.proxy_wallet = fa.proxy_wallet
                    AND rs.data_date = (
                        SELECT latest_rs.data_date
                        FROM leaderboard_user_roi_snapshots latest_rs
                        WHERE latest_rs.proxy_wallet = fa.proxy_wallet
                        ORDER BY latest_rs.data_date DESC, latest_rs.as_of_timestamp DESC
                        LIMIT 1
                    )
                WHERE fa.status IN ('enabled', 'copying')
                ORDER BY CASE WHEN rs.day_roi IS NULL THEN 1 ELSE 0 END ASC,
                         rs.day_roi DESC, fa.created_at DESC, fa.id DESC
            """)
            return [dict(r) for r in cursor.fetchall()]
        except Exception as e:
            print(f"List enabled followed accounts for monitor error: {e}")
            return []
        finally:
            conn.close()

    def get_latest_followed_position_history(self, proxy_wallet: str) -> Optional[Dict[str, Any]]:
        """查询关注账号最近一次持仓价值监控记录。"""
        wallet = str(proxy_wallet or "").strip().lower()
        if not wallet:
            return None
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT *
                FROM followed_position_value_history
                WHERE proxy_wallet = ?
                ORDER BY created_at DESC, id DESC
                LIMIT 1
            """, (wallet,))
            row = cursor.fetchone()
            return dict(row) if row else None
        except Exception as e:
            print(f"Get latest followed position history error: {e}")
            return None
        finally:
            conn.close()

    def insert_followed_position_history(self, record: Dict[str, Any]) -> Optional[int]:
        """保存一次关注账号持仓价值监控快照。"""
        wallet = str(record.get("proxy_wallet", "") or "").strip().lower()
        if not wallet:
            return None
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO followed_position_value_history (
                    proxy_wallet, user_name, position_value, previous_position_value,
                    delta_value, max_profit, threshold_value, alert_required,
                    alert_sent, error_msg, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                wallet,
                record.get("user_name", "") or "",
                float(record.get("position_value") or 0),
                record.get("previous_position_value"),
                float(record.get("delta_value") or 0),
                float(record.get("max_profit") or 0),
                float(record.get("threshold_value") or 0),
                1 if record.get("alert_required") else 0,
                1 if record.get("alert_sent") else 0,
                record.get("error_msg", "") or "",
                record.get("created_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            ))
            conn.commit()
            return int(cursor.lastrowid)
        except Exception as e:
            print(f"Insert followed position history error: {e}")
            return None
        finally:
            conn.close()

    def mark_followed_position_alert_sent(self, history_ids: List[int]) -> bool:
        """标记指定持仓监控记录已发送邮件。"""
        ids = [int(x) for x in history_ids if x]
        if not ids:
            return True
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            placeholders = ",".join("?" for _ in ids)
            cursor.execute(
                f"UPDATE followed_position_value_history SET alert_sent = 1 WHERE id IN ({placeholders})",
                tuple(ids),
            )
            conn.commit()
            return True
        except Exception as e:
            print(f"Mark followed position alert sent error: {e}")
            return False
        finally:
            conn.close()

    def list_followed_accounts(self, limit: int = 200, offset: int = 0,
                               sort_by: str = "position_value", sort_dir: str = "desc",
                               user_name: str = "",
                               status: str = "", source: str = "", note: str = "",
                               followed_after: str = "", followed_before: str = "",
                               refresh_after: str = "", refresh_before: str = "",
                               pred_min: Optional[int] = None, pred_max: Optional[int] = None,
                               views_min: Optional[int] = None, views_max: Optional[int] = None,
                               pos_min: Optional[int] = None, pos_max: Optional[int] = None,
                               min_position_value: Optional[float] = None,
                               max_position_value: Optional[float] = None,
                               min_max_profit: Optional[float] = None, max_max_profit: Optional[float] = None,
                               min_total_profit: Optional[float] = None, max_total_profit: Optional[float] = None,
                               min_alert_threshold: Optional[float] = None,
                               max_alert_threshold: Optional[float] = None,
                               min_day_roi: Optional[float] = None, max_day_roi: Optional[float] = None,
                               min_week_roi: Optional[float] = None, max_week_roi: Optional[float] = None,
                               min_month_roi: Optional[float] = None, max_month_roi: Optional[float] = None,
                               min_all_roi: Optional[float] = None, max_all_roi: Optional[float] = None,
                               join_after: str = "", join_before: str = "",
                               min_max_trade_amount: Optional[float] = None,
                               max_max_trade_amount: Optional[float] = None,
                               min_core_median_amount: Optional[float] = None,
                               max_core_median_amount: Optional[float] = None) -> Dict[str, Any]:
        """分页查询关注账号列表，并关联最新跟单追踪指标。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            conditions = []
            params: list = []
            if user_name:
                conditions.append("COALESCE(NULLIF(lt.user_name, ''), fa.user_name, '') LIKE ?")
                params.append(f"%{user_name}%")
            if status in ("enabled", "disabled", "copying"):
                conditions.append("fa.status = ?")
                params.append(status)
            if source:
                conditions.append("fa.source = ?")
                params.append(source)
            if note:
                conditions.append("fa.note LIKE ?")
                params.append(f"%{note}%")
            if followed_after:
                conditions.append("substr(fa.created_at, 1, 10) >= ?")
                params.append(followed_after)
            if followed_before:
                conditions.append("substr(fa.created_at, 1, 10) <= ?")
                params.append(followed_before)
            if refresh_after:
                conditions.append("substr(fa.refresh_at, 1, 10) >= ?")
                params.append(refresh_after)
            if refresh_before:
                conditions.append("substr(fa.refresh_at, 1, 10) <= ?")
                params.append(refresh_before)
            numeric_filters = [
                ("lt.total_predictions", ">=", pred_min),
                ("lt.total_predictions", "<=", pred_max),
                ("lt.profile_views", ">=", views_min),
                ("lt.profile_views", "<=", views_max),
                ("lt.active_positions", ">=", pos_min),
                ("lt.active_positions", "<=", pos_max),
                ("lt.position_value", ">=", min_position_value),
                ("lt.position_value", "<=", max_position_value),
                ("lt.max_profit", ">=", min_max_profit),
                ("lt.max_profit", "<=", max_max_profit),
                ("lt.total_profit", ">=", min_total_profit),
                ("lt.total_profit", "<=", max_total_profit),
                ("fa.alert_threshold", ">=", min_alert_threshold),
                ("fa.alert_threshold", "<=", max_alert_threshold),
                ("rs.day_roi", ">=", min_day_roi),
                ("rs.day_roi", "<=", max_day_roi),
                ("rs.week_roi", ">=", min_week_roi),
                ("rs.week_roi", "<=", max_week_roi),
                ("rs.month_roi", ">=", min_month_roi),
                ("rs.month_roi", "<=", max_month_roi),
                ("rs.all_roi", ">=", min_all_roi),
                ("rs.all_roi", "<=", max_all_roi),
                ("lt.max_trade_amount", ">=", min_max_trade_amount),
                ("lt.max_trade_amount", "<=", max_max_trade_amount),
                ("lt.core_median_amount", ">=", min_core_median_amount),
                ("lt.core_median_amount", "<=", max_core_median_amount),
            ]
            for field, op, value in numeric_filters:
                if value is not None:
                    if field.startswith("rs."):
                        period = field.split(".", 1)[1].split("_", 1)[0]
                        conditions.append(
                            f"rs.{period}_complete = 1 AND rs.{period}_calculable = 1 "
                            f"AND {field} {op} ?"
                        )
                    else:
                        conditions.append(f"COALESCE({field}, 0) {op} ?")
                    params.append(value)
            if join_after:
                conditions.append("substr(COALESCE(lt.join_time, ''), 1, 10) >= ?")
                params.append(join_after)
            if join_before:
                conditions.append("substr(COALESCE(lt.join_time, ''), 1, 10) <= ?")
                params.append(join_before)
            where_sql = "WHERE " + " AND ".join(conditions) if conditions else ""
            sort_fields = {
                "status": "fa.status",
                "user_name": "COALESCE(NULLIF(lt.user_name, ''), fa.user_name, '')",
                "source": "fa.source",
                "note": "fa.note",
                "followed_at": "fa.created_at",
                "refresh_at": "fa.refresh_at",
                "total_predictions": "COALESCE(lt.total_predictions, 0)",
                "profile_views": "COALESCE(lt.profile_views, 0)",
                "active_positions": "COALESCE(lt.active_positions, 0)",
                "position_value": "COALESCE(lt.position_value, 0)",
                "max_profit": "COALESCE(lt.max_profit, 0)",
                "total_profit": "COALESCE(lt.total_profit, 0)",
                "profile_position_value": "COALESCE(lt.profile_position_value, 0)",
                "profile_total_pnl": "COALESCE(lt.profile_total_pnl, 0)",
                "profile_total_volume": "COALESCE(lt.profile_total_volume, 0)",
                "profile_max_win": "COALESCE(lt.profile_max_win, 0)",
                "profile_total_predictions": "COALESCE(lt.profile_total_predictions, 0)",
                "alert_threshold": "COALESCE(fa.alert_threshold, -1)",
                "day_roi": "rs.day_roi",
                "week_roi": "rs.week_roi",
                "month_roi": "rs.month_roi",
                "all_roi": "rs.all_roi",
                "profile_all_roi": _PROFILE_ALL_ROI_EXPR,
                "recent_trades_roi": "rs.recent_trades_roi",
                "join_time": "COALESCE(lt.join_time, '')",
                "max_trade_amount": "COALESCE(lt.max_trade_amount, 0)",
                "core_median_amount": "COALESCE(lt.core_median_amount, 0)",
                "account_score": "COALESCE(acs.expert_score, -1)",
            }
            sort_expr = sort_fields.get(sort_by, sort_fields["position_value"])
            sort_direction = "ASC" if str(sort_dir).lower() == "asc" else "DESC"
            if sort_by in {"day_roi", "week_roi", "month_roi", "all_roi", "recent_trades_roi", "profile_all_roi"}:
                order_sql = (
                    f"CASE WHEN {sort_expr} IS NULL THEN 1 ELSE 0 END ASC, "
                    f"{sort_expr} {sort_direction}, fa.created_at DESC, fa.id DESC"
                )
            else:
                order_sql = f"{sort_expr} {sort_direction}, fa.created_at DESC, fa.id DESC"
            from_sql = """
                FROM followed_accounts fa
                LEFT JOIN leaderboard_trackers lt
                    ON lt.id = (
                        SELECT latest_lt.id
                        FROM leaderboard_trackers latest_lt
                        WHERE latest_lt.proxy_wallet = fa.proxy_wallet
                        ORDER BY latest_lt.data_date DESC, datetime(latest_lt.created_at) DESC, latest_lt.id DESC
                        LIMIT 1
                    )
                LEFT JOIN account_scores acs
                    ON acs.proxy_wallet = fa.proxy_wallet
                LEFT JOIN leaderboard_user_roi_snapshots rs
                    ON rs.proxy_wallet = fa.proxy_wallet
                    AND rs.data_date = (
                        SELECT latest_rs.data_date
                        FROM leaderboard_user_roi_snapshots latest_rs
                        WHERE latest_rs.proxy_wallet = fa.proxy_wallet
                        ORDER BY latest_rs.data_date DESC, latest_rs.as_of_timestamp DESC
                        LIMIT 1
                    )
                LEFT JOIN user_pnl_cache upc
                    ON upc.proxy_wallet = fa.proxy_wallet
            """
            cursor.execute(f"SELECT COUNT(*) AS cnt {from_sql} {where_sql}", tuple(params))
            row = cursor.fetchone()
            total = int(row["cnt"] if row else 0)
            cursor.execute(f"""
                SELECT
                    fa.id AS id,
                    fa.proxy_wallet AS proxy_wallet,
                    COALESCE(NULLIF(lt.user_name, ''), fa.user_name, '') AS user_name,
                    COALESCE(NULLIF(lt.x_username, ''), fa.x_username, '') AS x_username,
                    COALESCE(NULLIF(lt.profile_image, ''), fa.profile_image, '') AS profile_image,
                    fa.source AS source,
                    fa.status AS status,
                    fa.note AS note,
                    fa.refresh_at AS refresh_at,
                    fa.created_at AS followed_at,
                    fa.updated_at AS followed_updated_at,
                    COALESCE(lt.total_predictions, 0) AS total_predictions,
                    COALESCE(lt.profile_views, 0) AS profile_views,
                    COALESCE(lt.active_positions, 0) AS active_positions,
                    COALESCE(lt.position_value, 0) AS position_value,
                    COALESCE(lt.max_profit, 0) AS max_profit,
                    COALESCE(lt.total_profit, 0) AS total_profit,
                    COALESCE(lt.profile_position_value, 0) AS profile_position_value,
                    COALESCE(lt.profile_total_pnl, 0) AS profile_total_pnl,
                    COALESCE(lt.profile_total_volume, 0) AS profile_total_volume,
                    COALESCE(lt.profile_max_win, 0) AS profile_max_win,
                    COALESCE(lt.profile_total_predictions, 0) AS profile_total_predictions,
                    fa.alert_threshold AS alert_threshold,
                    rs.day_roi AS day_roi,
                    rs.week_roi AS week_roi,
                    rs.month_roi AS month_roi,
                    rs.all_roi AS all_roi,
                    {_PROFILE_ALL_ROI_EXPR} AS profile_all_roi,
                    rs.recent_trades_roi AS recent_trades_roi,
                    COALESCE(rs.recent_trades_roi_n, 30) AS recent_trades_roi_n,
                    COALESCE(rs.recent_trades_count, 0) AS recent_trades_count,
                    COALESCE(rs.recent_trades_invested, 0) AS recent_trades_invested,
                    COALESCE(rs.recent_trades_returned, 0) AS recent_trades_returned,
                    COALESCE(rs.recent_trades_profit, 0) AS recent_trades_profit,
                    COALESCE(rs.day_complete, 0) AS day_roi_complete,
                    COALESCE(rs.week_complete, 0) AS week_roi_complete,
                    COALESCE(rs.month_complete, 0) AS month_roi_complete,
                    COALESCE(rs.all_complete, 0) AS all_roi_complete,
                    COALESCE(rs.day_calculable, 0) AS day_roi_calculable,
                    COALESCE(rs.week_calculable, 0) AS week_roi_calculable,
                    COALESCE(rs.month_calculable, 0) AS month_roi_calculable,
                    COALESCE(rs.all_calculable, 0) AS all_roi_calculable,
                    COALESCE(rs.roi_data_source, 'activity_hourly_cashflow') AS roi_data_source,
                    rs.as_of_timestamp AS roi_as_of,
                    COALESCE(lt.join_time, '') AS join_time,
                    COALESCE(lt.max_trade_amount, 0) AS max_trade_amount,
                    COALESCE(lt.core_median_amount, 0) AS core_median_amount,
                    COALESCE(lt.data_date, '') AS data_date,
                    COALESCE(lt.created_at, '') AS tracker_updated_at,
                    acs.expert_score AS account_score,
                    acs.hidden_master_score AS hidden_master_score,
                    acs.confidence AS score_confidence,
                    acs.generated_at AS score_generated_at,
                    upc.points_json AS points_json
                {from_sql}
                {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
            """, tuple(params) + (limit, offset))
            items = [dict(r) for r in cursor.fetchall()]
            for item in items:
                item["spark_points"] = self._downsample_points_json(
                    item.pop("points_json", None), max_points=80
                )
            return {
                "items": items,
                "total": total,
            }
        except Exception as e:
            print(f"List followed accounts error: {e}")
            return {"items": [], "total": 0}
        finally:
            conn.close()

    def get_mapping_by_external(self, external_match_id: str) -> Optional[Dict]:
        """按外部比赛 ID 查映射（用于 live 阶段反查 PM 事件）"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT * FROM data_source_mapping
                WHERE external_match_id = ?
                LIMIT 1
            """, (external_match_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_match(self, match_id: str) -> Optional[Dict]:
        """按 match_id 查外部比赛"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT * FROM match_data WHERE match_id = ?", (match_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_match_by_game_and_time(self, game: str, start_time: str,
                                   tolerance_seconds: int = 3600) -> Optional[Dict]:
        """按游戏 + 时间窗口查外部比赛"""
        from datetime import datetime, timedelta
        try:
            start_dt = datetime.fromisoformat(start_time)
        except Exception:
            return None
        begin = (start_dt - timedelta(seconds=tolerance_seconds)).isoformat()
        end = (start_dt + timedelta(seconds=tolerance_seconds)).isoformat()
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT * FROM match_data
                WHERE game = ? AND start_time BETWEEN ? AND ?
                LIMIT 1
            """, (game, begin, end))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_upcoming_matches(self, game: str = None, hours: int = 7 * 24) -> List[Dict]:
        """获取即将开始的外部比赛"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if game:
                cursor.execute("""
                    SELECT * FROM match_data
                    WHERE game = ? AND status = 'upcoming'
                    ORDER BY start_time ASC
                """, (game,))
            else:
                cursor.execute("""
                    SELECT * FROM match_data WHERE status = 'upcoming'
                    ORDER BY start_time ASC
                """)
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_orderbook_snapshot(self, market_id: str, token_id: str = None) -> Optional[Dict]:
        """获取最新订单簿快照"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if token_id:
                cursor.execute("""
                    SELECT * FROM orderbook_snapshots
                    WHERE market_id = ? AND token_id = ?
                    ORDER BY timestamp DESC LIMIT 1
                """, (market_id, token_id))
            else:
                cursor.execute("""
                    SELECT * FROM orderbook_snapshots
                    WHERE market_id = ?
                    ORDER BY timestamp DESC LIMIT 1
                """, (market_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_price_history(self, market_id: str, token_id: str = None,
                          minutes: int = 24 * 60) -> List[Dict]:
        """获取价格历史序列"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if token_id:
                cursor.execute("""
                    SELECT * FROM price_history
                    WHERE market_id = ? AND token_id = ?
                    AND timestamp >= datetime('now', ?)
                    ORDER BY timestamp ASC
                """, (market_id, token_id, f"-{minutes} minutes"))
            else:
                cursor.execute("""
                    SELECT * FROM price_history
                    WHERE market_id = ?
                    AND timestamp >= datetime('now', ?)
                    ORDER BY timestamp ASC
                """, (market_id, f"-{minutes} minutes"))
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_market_price_history(self, market_id: str, token_id: str = "") -> List[Dict[str, Any]]:
        """获取某个市场已保存的全部价格曲线。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if token_id:
                cursor.execute("""
                    SELECT * FROM price_history
                    WHERE market_id = ? AND token_id = ?
                    ORDER BY timestamp ASC, id ASC
                """, (market_id, token_id))
            else:
                cursor.execute("""
                    SELECT * FROM price_history
                    WHERE market_id = ?
                    ORDER BY token_id ASC, timestamp ASC, id ASC
                """, (market_id,))
            return [dict(r) for r in cursor.fetchall()]
        except Exception as e:
            print(f"Get market price history error: {e}")
            return []
        finally:
            conn.close()

    def list_markets_by_event(self, event_id: str) -> List[Dict[str, Any]]:
        """查询事件下已保存的 markets。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT * FROM markets
                WHERE event_id = ?
                ORDER BY volume DESC, market_id ASC
            """, (event_id,))
            items = []
            for row in cursor.fetchall():
                item = dict(row)
                for key in ("clob_token_ids", "outcomes", "outcome_prices", "raw_data"):
                    value = item.get(key)
                    if isinstance(value, str):
                        try:
                            item[key] = json.loads(value) if value else ([] if key != "raw_data" else {})
                        except Exception:
                            item[key] = [] if key != "raw_data" else {}
                items.append(item)
            return items
        except Exception as e:
            print(f"List markets by event error: {e}")
            return []
        finally:
            conn.close()

    def list_history_price_events(self, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        """查询已采集历史价格曲线的事件聚合列表。"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT COUNT(*) AS cnt
                FROM (
                    SELECT e.event_id
                    FROM events e
                    JOIN markets m ON m.event_id = e.event_id
                    JOIN price_history ph ON ph.market_id = m.market_id
                    GROUP BY e.event_id
                ) t
            """)
            total = int(cursor.fetchone()["cnt"] or 0)
            cursor.execute("""
                SELECT
                    e.event_id,
                    e.slug,
                    e.title,
                    e.game,
                    e.league,
                    e.start_time,
                    e.end_time,
                    e.status,
                    e.volume,
                    e.pm_url,
                    COUNT(DISTINCT m.condition_id) AS condition_count,
                    COUNT(DISTINCT ph.token_id) AS token_count,
                    COUNT(ph.id) AS price_points,
                    MIN(ph.timestamp) AS curve_start,
                    MAX(ph.timestamp) AS curve_end,
                    MAX(e.updated_at) AS collected_at
                FROM events e
                JOIN markets m ON m.event_id = e.event_id
                JOIN price_history ph ON ph.market_id = m.market_id
                GROUP BY e.event_id
                ORDER BY e.volume DESC, datetime(e.start_time) DESC
                LIMIT ? OFFSET ?
            """, (limit, offset))
            return {"items": [dict(r) for r in cursor.fetchall()], "total": total}
        except Exception as e:
            print(f"List history price events error: {e}")
            return {"items": [], "total": 0}
        finally:
            conn.close()

    def get_latest_price(self, market_id: str, token_id: str = None) -> Optional[Dict]:
        """获取最新一条价格"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if token_id:
                cursor.execute("""
                    SELECT * FROM price_history
                    WHERE market_id = ? AND token_id = ?
                    ORDER BY timestamp DESC LIMIT 1
                """, (market_id, token_id))
            else:
                cursor.execute("""
                    SELECT * FROM price_history
                    WHERE market_id = ?
                    ORDER BY timestamp DESC LIMIT 1
                """, (market_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_trades_range(self, market_id: str, minutes: int = 60) -> List[Dict]:
        """获取时段交易"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT * FROM trades
                WHERE market_id = ?
                AND timestamp >= datetime('now', ?)
                ORDER BY timestamp ASC
            """, (market_id, f"-{minutes} minutes"))
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_market(self, market_id: str) -> Optional[Dict]:
        """按 market_id 查市场"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT * FROM markets WHERE market_id = ?", (market_id,))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_markets_by_event(self, event_id: str) -> List[Dict]:
        """按事件查市场列表"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT * FROM markets WHERE event_id = ?
                ORDER BY updated_at DESC
            """, (event_id,))
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_position_market_meta_map(self, market_slugs: List[str]) -> Dict[str, Dict[str, Any]]:
        """按 slug 批量查询持仓页市场静态信息。"""
        slugs = [str(x or "").strip() for x in market_slugs if str(x or "").strip()]
        if not slugs:
            return {}
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            placeholders = ",".join("?" for _ in slugs)
            cursor.execute(
                f"SELECT * FROM position_market_meta WHERE market_slug IN ({placeholders})",
                tuple(slugs),
            )
            rows = cursor.fetchall()
            return {row["market_slug"]: dict(row) for row in rows}
        except Exception as e:
            print(f"Get position market meta map error: {e}")
            return {}
        finally:
            conn.close()

    def upsert_position_market_meta(self, meta: Dict[str, Any]) -> bool:
        """保存持仓页市场静态信息。"""
        market_slug = str(meta.get("market_slug", "") or "").strip()
        if not market_slug:
            return False
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO position_market_meta (
                    market_slug, market_id, title, event_start_time, raw_data, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, datetime('now'), datetime('now'))
                ON CONFLICT(market_slug) DO UPDATE SET
                    market_id=COALESCE(NULLIF(excluded.market_id, ''), position_market_meta.market_id),
                    title=COALESCE(NULLIF(excluded.title, ''), position_market_meta.title),
                    event_start_time=COALESCE(NULLIF(excluded.event_start_time, ''), position_market_meta.event_start_time),
                    raw_data=excluded.raw_data,
                    updated_at=datetime('now')
            """, (
                market_slug,
                meta.get("market_id", "") or "",
                meta.get("title", "") or "",
                meta.get("event_start_time", "") or "",
                json.dumps(meta.get("raw_data", {}), ensure_ascii=False),
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Upsert position market meta error: {e}")
            return False
        finally:
            conn.close()

    def get_feature(self, match_id: str, stage: str) -> Optional[Dict]:
        """获取某场比赛某阶段最新特征"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                SELECT * FROM features
                WHERE match_id = ? AND stage = ?
                ORDER BY feature_timestamp DESC LIMIT 1
            """, (match_id, stage))
            row = cursor.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def write_feature(self, match_id: str, game: str, team_home: str, team_away: str,
                      feature_vector: Dict, stage: str,
                      feature_version: str = "v1",
                      source_data_snapshot: Dict = None) -> bool:
        """写入特征"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO features (match_id, game, team_home, team_away,
                                     feature_timestamp, stage, feature_vector,
                                     feature_version, source_data_snapshot)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                match_id, game, team_home, team_away,
                datetime.now().isoformat(), stage, json.dumps(feature_vector),
                feature_version, json.dumps(source_data_snapshot or {})
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Write feature error: {e}")
            return False
        finally:
            conn.close()

    def get_match_state(self, event_id: str) -> Optional[str]:
        """获取比赛状态机当前状态"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT status FROM events WHERE event_id = ?", (event_id,))
            row = cursor.fetchone()
            return row["status"] if row else None
        finally:
            conn.close()

    def update_match_state(self, event_id: str, status: str) -> bool:
        """更新比赛状态机状态"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                UPDATE events SET status = ?, updated_at = datetime('now')
                WHERE event_id = ?
            """, (status, event_id))
            conn.commit()
            return True
        except Exception as e:
            print(f"Update match state error: {e}")
            return False
        finally:
            conn.close()

    def get_events_by_status(self, status: str, game: str = None) -> List[Dict]:
        """按状态获取赛事"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            if game:
                cursor.execute("""
                    SELECT * FROM events WHERE status = ? AND game = ?
                    ORDER BY start_time ASC
                """, (status, game))
            else:
                cursor.execute("""
                    SELECT * FROM events WHERE status = ?
                    ORDER BY start_time ASC
                """, (status,))
            rows = cursor.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def upsert_user_pnl_cache(self, record: Dict[str, Any]) -> bool:
        """保存盈亏曲线页缓存：曲线点 + 全部ROI快照 + 头像 + 上次更新时间。"""
        wallet = str(record.get("proxy_wallet") or record.get("wallet") or "").strip().lower()
        if not wallet:
            return False
        points = record.get("points") or record.get("data") or []
        clean_points = []
        if isinstance(points, list):
            for item in points:
                if not isinstance(item, dict):
                    continue
                try:
                    t = float(item.get("t") or item.get("timestamp") or item.get("time") or 0)
                    p = float(item.get("p") or item.get("pnl") or item.get("value") or item.get("profit") or 0)
                except (TypeError, ValueError):
                    continue
                if t <= 0:
                    continue
                clean_points.append({"t": int(t), "p": p})
        clean_points.sort(key=lambda item: item["t"])
        latest_pnl = float(clean_points[-1].get("p") or 0) if clean_points else 0.0
        fetched_at = str(record.get("fetched_at") or datetime.now().isoformat())
        user_name = str(record.get("user_name") or "").strip()
        avatar_url = str(record.get("avatar_url") or "").strip()
        all_roi = record.get("all_roi")
        pos_value = _as_float(record.get("position_value"))
        total_pnl = _as_float(record.get("total_pnl"))
        total_volume = _as_float(record.get("total_volume"))
        max_win = _as_float(record.get("max_win"))
        total_pred = int(_as_float(record.get("total_predictions")) or 0)
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO user_pnl_cache (
                    proxy_wallet, user_name, avatar_url, all_roi,
                    latest_pnl, points_json, position_value, total_pnl, total_volume,
                    max_win, total_predictions, fetched_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
                ON CONFLICT(proxy_wallet) DO UPDATE SET
                    user_name=excluded.user_name,
                    avatar_url=CASE WHEN excluded.avatar_url != '' THEN excluded.avatar_url ELSE user_pnl_cache.avatar_url END,
                    all_roi=excluded.all_roi,
                    latest_pnl=excluded.latest_pnl,
                    points_json=excluded.points_json,
                    position_value=excluded.position_value,
                    total_pnl=excluded.total_pnl,
                    total_volume=excluded.total_volume,
                    max_win=excluded.max_win,
                    total_predictions=excluded.total_predictions,
                    fetched_at=excluded.fetched_at,
                    updated_at=datetime('now')
            """, (
                wallet, user_name, avatar_url,
                all_roi if all_roi is not None else None,
                latest_pnl,
                json.dumps(clean_points, ensure_ascii=False),
                pos_value, total_pnl, total_volume, max_win, total_pred,
                fetched_at,
            ))
            conn.commit()
            return True
        except Exception as exc:
            print(f"Upsert user_pnl_cache error: {exc}")
            return False
        finally:
            conn.close()

    def list_pnl_curve_accounts(self) -> List[Dict[str, str]]:
        """盈亏曲线页用户集合：关注账号 ∪ 跟单追踪列表（按钱包去重）。"""
        conn = self._get_conn()
        try:
            rows = conn.execute("""
                SELECT wallet, user_name FROM (
                    SELECT proxy_wallet AS wallet, user_name FROM followed_accounts
                    WHERE proxy_wallet IS NOT NULL AND proxy_wallet != ''
                    UNION
                    SELECT proxy_wallet AS wallet, user_name FROM leaderboard_trackers
                    WHERE proxy_wallet IS NOT NULL AND proxy_wallet != ''
                ) GROUP BY wallet
                ORDER BY wallet
            """).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_user_pnl_cache(self, proxy_wallet: str) -> Optional[Dict[str, Any]]:
        """查询单个用户的盈亏曲线缓存。"""
        wallet = str(proxy_wallet or "").strip().lower()
        if not wallet:
            return None
        conn = self._get_conn()
        try:
            row = conn.execute(
                "SELECT * FROM user_pnl_cache WHERE proxy_wallet = ?",
                (wallet,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_user_pnl_dashboard(
        self,
        limit: int = 100,
        offset: int = 0,
        sort_by: str = "all_roi",
        sort_dir: str = "desc",
        keyword: str = "",
        filters: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """盈亏曲线页列表：关联 leaderboard_trackers 指标 + user_pnl_cache 曲线缓存。

        全部ROI 统一按 总盈亏/交易量（profile_total_pnl / profile_total_volume）计算，
        交易量为 0 或无数据时为 NULL。

        filters 支持按字段范围筛选，键形如 min_<field> / max_<field>，
        可筛字段：all_roi, position_value, total_pnl, total_volume,
        max_win, total_predictions, profile_views。
        """
        conn = self._get_conn()
        conditions = []
        params: list = []
        if keyword:
            conditions.append("(COALESCE(lt.user_name, '') LIKE ? OR lt.proxy_wallet LIKE ?)")
            params += [f"%{keyword}%", f"%{keyword}%"]
        filter_exprs = {
            "all_roi": "CASE WHEN COALESCE(NULLIF(upc.total_volume, 0), lt.profile_total_volume, 0) > 0 "
                       "THEN COALESCE(NULLIF(upc.total_pnl, 0), lt.profile_total_pnl, 0) "
                       "/ COALESCE(NULLIF(upc.total_volume, 0), lt.profile_total_volume, 0) "
                       "ELSE NULL END",
            "position_value": "COALESCE(NULLIF(upc.position_value, 0), lt.profile_position_value, 0)",
            "total_pnl": "COALESCE(NULLIF(upc.total_pnl, 0), lt.profile_total_pnl, 0)",
            "total_volume": "COALESCE(NULLIF(upc.total_volume, 0), lt.profile_total_volume, 0)",
            "max_win": "COALESCE(NULLIF(upc.max_win, 0), lt.profile_max_win, 0)",
            "total_predictions": "COALESCE(NULLIF(upc.total_predictions, 0), lt.profile_total_predictions, 0)",
            "profile_views": "COALESCE(lt.profile_views, 0)",
        }
        filters = filters or {}
        for key, value in filters.items():
            if value is None or value == "":
                continue
            try:
                num = float(value)
            except (TypeError, ValueError):
                continue
            if key.startswith("min_") and key[4:] in filter_exprs:
                conditions.append(f"COALESCE({filter_exprs[key[4:]]}, -9e99) >= ?")
                params.append(num)
            elif key.startswith("max_") and key[4:] in filter_exprs:
                conditions.append(f"COALESCE({filter_exprs[key[4:]]}, 9e99) <= ?")
                params.append(num)
        where_sql = (" WHERE " + " AND ".join(conditions)) if conditions else ""
        sort_dir_sql = "ASC" if str(sort_dir).lower() == "asc" else "DESC"
        sort_expr_map = {
            "all_roi": "COALESCE(NULLIF(upc.total_volume, 0), lt.profile_total_volume, 0) > 0",
            "position_value": "COALESCE(NULLIF(upc.position_value, 0), lt.profile_position_value, 0)",
            "total_pnl": "COALESCE(NULLIF(upc.total_pnl, 0), lt.profile_total_pnl, 0)",
            "total_volume": "COALESCE(NULLIF(upc.total_volume, 0), lt.profile_total_volume, 0)",
            "max_win": "COALESCE(NULLIF(upc.max_win, 0), lt.profile_max_win, 0)",
            "total_predictions": "COALESCE(NULLIF(upc.total_predictions, 0), lt.profile_total_predictions, 0)",
            "profile_views": "COALESCE(lt.profile_views, 0)",
            "user_name": "COALESCE(NULLIF(lt.user_name, ''), upc.user_name, '')",
        }
        if sort_by not in sort_expr_map:
            sort_by = "all_roi"
        if sort_by == "all_roi":
            order_sql = (
                "CASE WHEN COALESCE(NULLIF(upc.total_volume, 0), lt.profile_total_volume, 0) > 0 THEN 0 ELSE 1 END ASC, "
                "CASE WHEN COALESCE(NULLIF(upc.total_volume, 0), lt.profile_total_volume, 0) > 0 "
                "THEN COALESCE(NULLIF(upc.total_pnl, 0), lt.profile_total_pnl, 0) "
                "/ COALESCE(NULLIF(upc.total_volume, 0), lt.profile_total_volume, 0) "
                "ELSE NULL END " + sort_dir_sql
            )
        else:
            expr = sort_expr_map[sort_by]
            order_sql = f"{expr} {sort_dir_sql}"
        # 只取每个钱包最新 data_date 的行
        latest_sql = """
            FROM leaderboard_trackers lt
            INNER JOIN (
                SELECT proxy_wallet AS w3, MAX(data_date) AS d3
                FROM leaderboard_trackers GROUP BY proxy_wallet
            ) ml ON ml.w3 = lt.proxy_wallet AND ml.d3 = lt.data_date
            LEFT JOIN user_pnl_cache upc ON upc.proxy_wallet = lt.proxy_wallet
            LEFT JOIN followed_accounts fa ON fa.proxy_wallet = lt.proxy_wallet
        """
        total = conn.execute(
            f"SELECT COUNT(*) AS cnt {latest_sql} {where_sql}",
            tuple(params),
        ).fetchone()["cnt"]
        rows = conn.execute(
            f"""SELECT
                    lt.proxy_wallet,
                    CASE WHEN fa.proxy_wallet IS NOT NULL THEN 1 ELSE 0 END AS is_followed,
                    COALESCE(NULLIF(lt.user_name, ''), upc.user_name, '') AS user_name,
                    upc.avatar_url,
                    CASE WHEN COALESCE(NULLIF(upc.total_volume, 0), lt.profile_total_volume, 0) > 0
                         THEN COALESCE(NULLIF(upc.total_pnl, 0), lt.profile_total_pnl, 0)
                         / COALESCE(NULLIF(upc.total_volume, 0), lt.profile_total_volume, 0)
                         ELSE NULL END AS all_roi,
                    COALESCE(NULLIF(upc.position_value, 0), lt.profile_position_value, 0) AS position_value,
                    COALESCE(NULLIF(upc.total_pnl, 0), lt.profile_total_pnl, 0) AS total_pnl,
                    COALESCE(NULLIF(upc.total_volume, 0), lt.profile_total_volume, 0) AS total_volume,
                    COALESCE(NULLIF(upc.max_win, 0), lt.profile_max_win, 0) AS max_win,
                    COALESCE(NULLIF(upc.total_predictions, 0), lt.profile_total_predictions, 0) AS total_predictions,
                    COALESCE(lt.profile_views, 0) AS profile_views,
                    upc.latest_pnl,
                    upc.fetched_at,
                    upc.updated_at,
                    upc.points_json
                {latest_sql}
                {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?""",
            tuple(params) + (limit, offset),
        ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            spark = self._downsample_points_json(item.pop("points_json", None), max_points=80)
            item["spark_points"] = spark
            items.append(item)
        return {"total": total, "items": items}

    @staticmethod
    def _downsample_points_json(points_json: str, max_points: int = 80) -> List[Dict[str, Any]]:
        """把缓存曲线降采样为最多 max_points 个点（按时间均匀抽取），供列表行内迷你曲线。"""
        if not points_json:
            return []
        try:
            points = json.loads(points_json)
        except (TypeError, ValueError):
            return []
        if not isinstance(points, list) or not points:
            return []
        clean = []
        for item in points:
            if not isinstance(item, dict):
                continue
            try:
                t = int(item.get("t") or 0)
                p = float(item.get("p") or 0)
            except (TypeError, ValueError):
                continue
            if t > 0:
                clean.append({"t": t, "p": p})
        if not clean:
            return []
        clean.sort(key=lambda x: x["t"])
        if len(clean) <= max_points:
            return clean
        step = (len(clean) - 1) / (max_points - 1)
        picked = [clean[int(round(i * step))] for i in range(max_points)]
        if picked[-1]["t"] != clean[-1]["t"]:
            picked[-1] = clean[-1]
        return picked

    def close(self):
        pass
