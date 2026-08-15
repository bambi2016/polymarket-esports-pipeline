"""数据库操作模块 - SQLite 实现"""
import sqlite3
import json
from datetime import datetime
from typing import Any, Dict, List, Optional
from pathlib import Path
from .config import config as cfg


class Database:
    """数据库操作封装"""

    def __init__(self, db_path: str = None):
        if db_path is None:
            db_path = cfg["storage"]["path"]
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_tables()

    def _get_conn(self):
        conn = sqlite3.connect(self.db_path)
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
                confidence REAL,
                mapping_method TEXT,
                created_at TEXT DEFAULT (datetime('now')),
                FOREIGN KEY (polymarket_event_id) REFERENCES events(event_id)
            )
        """)

        conn.commit()
        conn.close()

    def insert_event(self, event: Dict[str, Any]) -> bool:
        """插入或更新赛事"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO events (event_id, slug, title, game, league, start_time,
                                   end_time, status, teams, tag_ids, series_id, raw_data)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_id) DO UPDATE SET
                    title=excluded.title,
                    status=excluded.status,
                    teams=excluded.teams,
                    start_time=excluded.start_time,
                    raw_data=excluded.raw_data,
                    updated_at=datetime('now')
            """, (
                event["event_id"], event.get("slug"), event.get("title"),
                event.get("game"), event.get("league"), event.get("start_time"),
                event.get("end_time"), event.get("status", "pending"),
                json.dumps(event.get("teams", [])),
                json.dumps(event.get("tag_ids", [])),
                event.get("series_id"),
                json.dumps(event.get("raw_data", {}))
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Insert event error: {e}")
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

    def insert_mapping(self, mapping: Dict[str, Any]) -> bool:
        """插入数据源映射"""
        conn = self._get_conn()
        cursor = conn.cursor()
        try:
            cursor.execute("""
                INSERT INTO data_source_mapping (polymarket_event_id, polymarket_event_title,
                                                external_match_id, external_source,
                                                external_team_home, external_team_away,
                                                confidence, mapping_method)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                mapping.get("polymarket_event_id"), mapping.get("polymarket_event_title"),
                mapping.get("external_match_id"), mapping.get("external_source"),
                mapping.get("external_team_home"), mapping.get("external_team_away"),
                mapping.get("confidence"), mapping.get("mapping_method")
            ))
            conn.commit()
            return True
        except Exception as e:
            print(f"Insert mapping error: {e}")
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

    def close(self):
        pass