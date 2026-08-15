"""特征工程测试"""
import sys
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from src.features import (
    TeamStatsFeatures,
    MarketFeatures,
    LiveFeatures,
    FeaturePipeline,
)


def test_team_stats():
    """测试队伍统计特征"""
    print("=== Testing TeamStatsFeatures ===")
    engine = TeamStatsFeatures()

    data = {
        "team_home": "Team A",
        "team_away": "Team B",
        "home_history": [
            {"won": True}, {"won": True}, {"won": False},
            {"won": True}, {"won": False}, {"won": True},
            {"won": True}, {"won": False}, {"won": False}, {"won": True},
        ],
        "away_history": [
            {"won": False}, {"won": True}, {"won": False},
            {"won": True}, {"won": True}, {"won": False},
            {"won": False}, {"won": True}, {"won": True}, {"won": False},
        ],
        "h2h_results": [
            {"winner": "home"}, {"winner": "away"},
            {"winner": "home"}, {"winner": "home"},
        ],
    }

    features = engine.compute(data)
    assert "home_winrate_5" in features
    assert "home_winrate_10" in features
    assert "away_winrate_5" in features
    assert "h2h_winrate_home" in features
    print(f"  Features computed: {len(features)}")
    print(f"  Home winrate (10): {features['home_winrate_10']:.2f}")
    print(f"  H2H winrate: {features['h2h_winrate_home']:.2f}")
    print("  PASS: TeamStatsFeatures works")


def test_market_features():
    """测试市场特征"""
    print("\n=== Testing MarketFeatures ===")
    engine = MarketFeatures()

    data = {
        "market": {
            "outcome_prices": [0.55, 0.45],
            "volume": 10000,
            "volume_24hr": 5000,
        },
        "orderbook": {
            "best_bid": 0.54,
            "best_ask": 0.56,
            "spread": 0.02,
            "midpoint": 0.55,
        },
        "price_history": [
            {"price": 0.50}, {"price": 0.52}, {"price": 0.51},
            {"price": 0.53}, {"price": 0.55},
        ],
        "trades": [
            {"side": "BUY", "size": 100},
            {"side": "BUY", "size": 200},
            {"side": "SELL", "size": 50},
            {"side": "BUY", "size": 1500},
        ],
    }

    features = engine.compute(data)
    assert "price_home" in features
    assert "orderbook_spread" in features
    assert "buy_sell_ratio" in features
    print(f"  Features computed: {len(features)}")
    print(f"  Price home: {features['price_home']:.2f}")
    print(f"  Buy/Sell ratio: {features['buy_sell_ratio']:.2f}")
    print("  PASS: MarketFeatures works")


def test_live_features():
    """测试实时比赛特征"""
    print("\n=== Testing LiveFeatures ===")
    engine = LiveFeatures()

    data = {
        "match": {
            "score_home": 2,
            "score_away": 1,
            "format": "bo3",
            "current_map": "mirage",
            "ct_rounds": 8,
            "t_rounds": 4,
            "current_kills": {"home": 45, "away": 38},
        },
        "events": [
            {"type": "first_blood", "team": "home"},
            {"type": "first_tower", "team": "home"},
            {"type": "first_blood", "team": "away"},
        ],
    }

    features = engine.compute(data)
    assert "score_diff" in features
    assert "progress_pct" in features
    print(f"  Features computed: {len(features)}")
    print(f"  Score diff: {features['score_diff']}")
    print(f"  Progress: {features['progress_pct']:.2f}")
    print("  PASS: LiveFeatures works")


def test_feature_pipeline():
    """测试特征管线"""
    print("\n=== Testing FeaturePipeline ===")
    pipeline = FeaturePipeline()

    match_data = {
        "team_home": "Team A",
        "team_away": "Team B",
        "home_history": [{"won": True}] * 10,
        "away_history": [{"won": False}] * 10,
        "h2h_results": [{"winner": "home"}] * 5,
        "league": "Major Championship",
        "rest_days_home": 5,
        "rest_days_away": 3,
        "format": "bo3",
    }

    market_data = {
        "market": {"outcome_prices": [0.60, 0.40], "volume": 5000, "volume_24hr": 2000},
        "orderbook": {"best_bid": 0.59, "best_ask": 0.61, "spread": 0.02, "midpoint": 0.60},
        "price_history": [{"price": 0.55}, {"price": 0.58}, {"price": 0.60}],
        "trades": [{"side": "BUY", "size": 100}, {"side": "SELL", "size": 50}],
    }

    # 测试赛前特征
    pre_match = pipeline.compute_pre_match(match_data)
    assert pre_match["stage"] == "pre_match"
    assert pre_match["feature_version"] == "v1"
    print(f"  Pre-match features: {len(pre_match['feature_vector'])}")

    # 测试赛前10小时特征
    pre_10h = pipeline.compute_pre_10h(match_data, market_data)
    assert pre_10h["stage"] == "pre_10h"
    assert pre_10h["feature_version"] == "v2"
    print(f"  Pre-10h features: {len(pre_10h['feature_vector'])}")

    # 测试实时特征
    live_data = dict(match_data)
    live_data["score_home"] = 1
    live_data["score_away"] = 0
    live_data["format"] = "bo3"
    live_data["current_map"] = "inferno"
    live_data["events"] = [{"type": "first_blood", "team": "home"}]
    live = pipeline.compute_live(live_data, market_data)
    assert live["stage"] == "live"
    assert live["feature_version"] == "v3"
    print(f"  Live features: {len(live['feature_vector'])}")

    print("  PASS: FeaturePipeline works")


if __name__ == "__main__":
    test_team_stats()
    test_market_features()
    test_live_features()
    test_feature_pipeline()