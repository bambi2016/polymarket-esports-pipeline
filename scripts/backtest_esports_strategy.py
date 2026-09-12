#!/usr/bin/env python3
"""Single-segment Polymarket esports backtest.

Strategy:
- Universe: LoL / Dota Game/Map winner markets with volume >= 50k
- Model: logistic regression on price-curve features
- Entry: first 5-minute snapshot after start where top token probability >= threshold
         and token-vs-opponent spread >= min_gap
- Exit: hold to settlement

This script is intentionally small and reproducible so the user can rerun it.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler


DEFAULT_DB = "data/polymarket_esports.db"
FEATURES = [
    "price",
    "gap",
    "mom5",
    "mom15",
    "mom30",
    "accel",
    "vol5",
    "minute_since_start",
]


def parse_json(value: Any, fallback: Any = None) -> Any:
    if value is None:
        return fallback
    if isinstance(value, (list, dict)):
        return value
    try:
        parsed = json.loads(value)
        if isinstance(parsed, str):
            try:
                parsed = json.loads(parsed)
            except Exception:
                pass
        return parsed
    except Exception:
        return fallback


def parse_dt(value: Any) -> Optional[pd.Timestamp]:
    if value in (None, ""):
        return None
    ts = pd.Timestamp(str(value).replace("Z", "+00:00"))
    if ts.tzinfo is None:
        return ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


def load_markets(conn: sqlite3.Connection) -> pd.DataFrame:
    markets_df = pd.read_sql_query(
        """
        SELECT m.market_id, m.event_id, m.question, m.volume, m.clob_token_ids,
               m.outcome_prices, m.raw_data,
               e.start_time AS event_start_time
        FROM markets m
        JOIN events e ON e.event_id = m.event_id
        WHERE m.volume >= 50000
          AND (m.question LIKE '%Game % Winner%' OR m.question LIKE '%Map % Winner%')
          AND (LOWER(m.question) LIKE '%lol%' OR LOWER(m.question) LIKE '%dota%')
          AND m.clob_token_ids IS NOT NULL
          AND m.raw_data IS NOT NULL
        """,
        conn,
    )

    records: List[Dict[str, Any]] = []
    for _, row in markets_df.iterrows():
        raw = parse_json(row.raw_data, {})
        tokens = parse_json(row.clob_token_ids, [])
        outcome_prices = parse_json(row.outcome_prices, [])
        if not isinstance(tokens, list) or len(tokens) != 2:
            continue
        if not isinstance(outcome_prices, list) or len(outcome_prices) != 2:
            continue
        outcome_prices = [str(x) for x in outcome_prices]
        if "1" not in outcome_prices:
            continue
        winner_idx = outcome_prices.index("1")
        event_start = parse_dt(raw.get("gameStartTime") or raw.get("eventStartTime") or row.event_start_time)
        close_time = parse_dt(raw.get("closedTime"))
        if event_start is None:
            continue
        if close_time is None:
            close_time = event_start + pd.Timedelta(hours=4)
        records.append(
            {
                "market_id": row.market_id,
                "event_id": row.event_id,
                "question": row.question,
                "volume": float(row.volume or 0.0),
                "event_start": event_start,
                "close_time": close_time,
                "token_a": str(tokens[0]),
                "token_b": str(tokens[1]),
                "winner_token": str(tokens[winner_idx]),
            }
        )
    return pd.DataFrame(records)


def load_frames(conn: sqlite3.Connection, markets: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    market_ids = list(markets.market_id.unique())
    if not market_ids:
        return {}
    ph = pd.read_sql_query(
        f"""
        SELECT market_id, token_id, timestamp, price
        FROM price_history
        WHERE market_id IN ({','.join('?' for _ in market_ids)})
        ORDER BY market_id, timestamp
        """,
        conn,
        params=market_ids,
    )
    ph["timestamp"] = pd.to_datetime(ph["timestamp"], utc=True)
    ph["minute"] = ph["timestamp"].dt.floor("min")

    frames: Dict[str, pd.DataFrame] = {}
    for market_id, group in ph.groupby("market_id", sort=False):
        pivot = (
            group.sort_values("timestamp")
            .groupby(["minute", "token_id"])["price"]
            .last()
            .unstack("token_id")
            .sort_index()
        )
        if pivot.shape[1] < 2:
            continue
        market = markets.loc[markets.market_id == market_id].iloc[0]
        idx = pd.date_range(
            market.event_start.floor("min") - pd.Timedelta(minutes=30),
            market.close_time.ceil("min"),
            freq="1min",
            tz="UTC",
        )
        frames[market_id] = pivot.reindex(idx).ffill()
    return frames


def build_feature_row(df: pd.DataFrame, ts: pd.Timestamp, tok: str, other: str, event_start: pd.Timestamp) -> Optional[Dict[str, float]]:
    row = df.loc[:ts].tail(1)
    if row.empty:
        return None
    row = row.iloc[0]
    price = row.get(tok)
    other_price = row.get(other)
    if pd.isna(price) or pd.isna(other_price):
        return None

    def past_price(delta: int) -> float:
        hist = df.loc[: ts - pd.Timedelta(minutes=delta), tok]
        if hist.empty:
            return float("nan")
        return float(hist.iloc[-1])

    p5 = past_price(5)
    p15 = past_price(15)
    p30 = past_price(30)
    if np.isnan(p5) or np.isnan(p15) or np.isnan(p30) or float(price) <= 0:
        return None

    mom5 = float(price / p5 - 1.0)
    mom15 = float(price / p15 - 1.0)
    mom30 = float(price / p30 - 1.0)
    accel = float(mom5 - (p15 / p30 - 1.0))
    vol5 = float(df.loc[ts - pd.Timedelta(minutes=15) : ts, tok].pct_change().std(skipna=True) or 0.0)

    return {
        "price": float(price),
        "gap": float(price - other_price),
        "mom5": mom5,
        "mom15": mom15,
        "mom30": mom30,
        "accel": accel,
        "vol5": vol5,
        "minute_since_start": (ts - event_start).total_seconds() / 60.0,
    }


def build_snapshots(markets: pd.DataFrame, frames: Dict[str, pd.DataFrame], event_ids: Iterable[str]) -> pd.DataFrame:
    rows: List[Dict[str, Any]] = []
    subset = markets[markets.event_id.isin(set(event_ids))]
    for market in subset.itertuples(index=False):
        df = frames.get(market.market_id)
        if df is None or df.empty:
            continue
        cols = [c for c in [market.token_a, market.token_b] if c in df.columns]
        if len(cols) < 2:
            continue
        start = market.event_start + pd.Timedelta(minutes=5)
        end = min(market.event_start + pd.Timedelta(minutes=90), market.close_time - pd.Timedelta(minutes=15))
        if end <= start:
            continue
        times = pd.date_range(start.floor("min"), end.floor("min"), freq="5min", tz="UTC")
        for ts in times:
            for tok in cols:
                other = cols[1] if tok == cols[0] else cols[0]
                feats = build_feature_row(df, ts, tok, other, market.event_start)
                if feats is None:
                    continue
                feats.update(
                    {
                        "market_id": market.market_id,
                        "event_id": market.event_id,
                        "token_id": tok,
                        "label": 1 if tok == market.winner_token else 0,
                    }
                )
                rows.append(feats)
    return pd.DataFrame(rows)


def summarize(trades: Sequence[Tuple[float, float, bool]]) -> Dict[str, float]:
    if not trades:
        return {
            "trades": 0,
            "win_rate": 0.0,
            "avg_roi": 0.0,
            "total_pnl": 0.0,
            "avg_pnl": 0.0,
        }
    total = float(sum(x[0] for x in trades))
    return {
        "trades": len(trades),
        "win_rate": sum(1 for x in trades if x[2]) / len(trades),
        "avg_roi": sum(x[1] for x in trades) / len(trades),
        "total_pnl": total,
        "avg_pnl": total / len(trades),
    }


def backtest(
    markets: pd.DataFrame,
    frames: Dict[str, pd.DataFrame],
    event_ids: Iterable[str],
    model,
    prob_threshold: float,
    min_gap: float,
) -> Dict[str, float]:
    """用历史市场价格和赛事特征重放信号流程，评估策略在过去样本中的交易表现。"""
    trades: List[Tuple[float, float, bool]] = []
    subset = markets[markets.event_id.isin(set(event_ids))]
    for market in subset.itertuples(index=False):
        df = frames.get(market.market_id)
        if df is None or df.empty:
            continue
        cols = [c for c in [market.token_a, market.token_b] if c in df.columns]
        if len(cols) < 2:
            continue

        start = market.event_start + pd.Timedelta(minutes=5)
        end = min(market.event_start + pd.Timedelta(minutes=90), market.close_time - pd.Timedelta(minutes=15))
        if end <= start:
            continue
        times = pd.date_range(start.floor("min"), end.floor("min"), freq="5min", tz="UTC")

        bought = False
        for ts in times:
            candidates: List[Tuple[float, str, float]] = []
            for tok in cols:
                other = cols[1] if tok == cols[0] else cols[0]
                feats = build_feature_row(df, ts, tok, other, market.event_start)
                if feats is None:
                    continue
                if feats["gap"] < min_gap:
                    continue
                prob = float(model.predict_proba(pd.DataFrame([feats])[FEATURES].fillna(0.0))[0, 1])
                if prob >= prob_threshold:
                    candidates.append((prob, tok, feats["price"]))
            if not candidates:
                continue
            candidates.sort(reverse=True)
            _, token_id, entry_price = candidates[0]
            win = token_id == market.winner_token
            pnl = (1.0 - entry_price) if win else (-entry_price)
            roi = pnl / entry_price
            trades.append((pnl, roi, win))
            bought = True
            break
        if not bought:
            continue
    return summarize(trades)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--threshold", type=float, default=0.70)
    parser.add_argument("--min-gap", type=float, default=0.05)
    args = parser.parse_args()

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    try:
        markets = load_markets(conn)
        if markets.empty:
            raise SystemExit("No eligible markets found.")

        frames = load_frames(conn, markets)
        markets = markets[markets.market_id.isin(frames.keys())].copy().reset_index(drop=True)
        if markets.empty:
            raise SystemExit("No markets with usable price frames found.")

        event_order = markets.groupby("event_id")["event_start"].min().sort_values()
        split = int(len(event_order) * 0.7)
        train_events = set(event_order.index[:split])
        test_events = set(event_order.index[split:])

        train_snapshots = build_snapshots(markets, frames, train_events)
        if train_snapshots.empty:
            raise SystemExit("No training snapshots built.")

        X_train = train_snapshots[FEATURES].fillna(0.0)
        y_train = train_snapshots["label"].astype(int).values
        model = make_pipeline(
            StandardScaler(),
            LogisticRegression(max_iter=2000),
        )
        model.fit(X_train, y_train)

        train_result = backtest(markets, frames, train_events, model, args.threshold, args.min_gap)
        test_result = backtest(markets, frames, test_events, model, args.threshold, args.min_gap)
        all_result = backtest(markets, frames, set(markets.event_id.unique()), model, args.threshold, args.min_gap)

        print("=== Single-segment esports backtest ===")
        print(f"Universe: {len(markets)} markets / {markets.event_id.nunique()} events")
        print(f"Snapshots: {len(train_snapshots)}")
        print(f"Threshold: {args.threshold:.2f}  Min gap: {args.min_gap:.2f}")
        print("")
        print("Train:", train_result)
        print("Test :", test_result)
        print("All  :", all_result)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
