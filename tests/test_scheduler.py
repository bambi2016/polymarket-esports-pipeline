"""调度器集成测试 - 验证各阶段编排逻辑（mock 外部依赖）"""
import sys
import os
from pathlib import Path
_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(_ROOT))

from unittest.mock import MagicMock, patch
from datetime import datetime, timedelta

# ── 在导入 scheduler 前清理环境变量，确保不读取真实 API Key ──
os.environ.setdefault("TACHIO_API_KEY", "test")
os.environ.setdefault("PANDASCORE_API_KEY", "test")

from src.orchestrator.scheduler import PipelineScheduler
from src.orchestrator.state_machine import MatchStatus


def _make_pm_event(eid="pm_1", game="lol", slug="test-match"):
    return {
        "id": eid, "event_id": eid, "slug": slug, "title": "Test Match",
        "start_time": (datetime.now() + timedelta(days=2)).isoformat(),
        "game": game,
    }


def _make_ext_match(mid="ext_1", game="lol", team_home="TeamA", team_away="TeamB"):
    return {
        "match_id": mid, "game": game,
        "team_home": team_home, "team_away": team_away,
        "start_time": (datetime.now() + timedelta(days=2)).isoformat(),
        "status": "upcoming", "league": "LCS", "format": "bo3",
    }


def test_pipeline_init():
    """验证调度器初始化时不崩溃"""
    with patch.object(PipelineScheduler, '_restore_state', return_value=None):
        s = PipelineScheduler()
        assert s.db is not None
        assert s.gamma is not None
        assert s.state_machine is not None
    print("PASS: test_pipeline_init")


def test_pre_match_flow():
    """验证 pre_match 阶段编排（mock 所有外部 API）"""
    with patch.object(PipelineScheduler, '_restore_state', return_value=None):
        s = PipelineScheduler()

    # Mock Gamma API
    s.gamma.get_events_by_game = MagicMock(return_value=[_make_pm_event()])
    s.gamma.get_markets = MagicMock(return_value=[{
        "id": "mkt_1", "slug": "test-market",
        "question": "Will TeamA win?",
        "outcomePrices": "[0.45, 0.55]",
        "volume": 1000,
        "clobTokenIds": ["tok_1", "tok_2"],
    }])
    s.clob.get_prices_history = MagicMock(return_value=[])

    # Mock Tachio
    s.tachio.collect = MagicMock(return_value={
        "lol_schedule": [],
        "dota2_schedule": [],
        "cs2_schedule": [],
    })
    s.tachio.get_teams = MagicMock(return_value=[])
    s.pandascore.get_past_matches = MagicMock(return_value=[])

    # Mock PandaScore
    s.pandascore.collect = MagicMock(return_value={
        "lol_upcoming": [],
        "dota2_upcoming": [],
        "csgo_upcoming": [],
    })

    # Mock matcher to return a high-confidence match
    s.matcher.batch_match = MagicMock(return_value=[{
        "polymarket_event_id": "pm_1",
        "external_match_id": "ext_1",
        "confidence": 0.85,
        "mapping_method": "name",
    }])

    # Mock DB to return the external match
    s.db.get_match = MagicMock(return_value=_make_ext_match())
    s.db.get_upcoming_events = MagicMock(return_value=[_make_pm_event()])
    s.db.get_upcoming_matches = MagicMock(return_value=[_make_ext_match()])
    s.db.write_feature = MagicMock(return_value=True)
    s.db.insert_prediction = MagicMock(return_value=True)
    s.db.update_match_state = MagicMock(return_value=True)

    # Mock feature pipeline
    s.features.compute_pre_match = MagicMock(return_value={
        "feature_vector": {"home_winrate_5": 0.6, "away_winrate_5": 0.4},
    })

    # Mock model
    mock_predictor = MagicMock()
    mock_predictor.predict = MagicMock(return_value={
        "probability": 0.55, "confidence": 0.7,
        "home_win_prob": 0.55, "away_win_prob": 0.45,
    })
    s._load_stage_model = MagicMock(return_value=mock_predictor)

    # Run
    s.run_pre_match()

    # Verify
    assert s.gamma.get_events_by_game.called
    assert s.matcher.batch_match.called
    assert s.db.insert_prediction.called
    assert mock_predictor.predict.called
    print("PASS: test_pre_match_flow")


def test_pre_10h_flow():
    """验证 pre_10h 阶段编排"""
    with patch.object(PipelineScheduler, '_restore_state', return_value=None):
        s = PipelineScheduler()

    # Mock DB to return upcoming events near start time
    near_start = (datetime.now() + timedelta(hours=5)).isoformat()
    mock_event = {**_make_pm_event(eid="pm_2"), "start_time": near_start}
    s.db.get_events_by_status = MagicMock(return_value=[mock_event])

    # Mock Gamma
    s.gamma.get_markets = MagicMock(return_value=[{
        "id": "mkt_2", "question": "Will TeamA win?",
        "outcomePrices": "[0.50, 0.50]",
        "volume": 500, "clobTokenIds": ["tok_1"],
    }])

    # Mock orderbook
    s.clob.collect_book_snapshot = MagicMock(return_value={
        "market_id": "mkt_2", "token_id": "tok_1",
        "best_bid": 0.45, "best_ask": 0.55,
    })
    s.clob.get_prices_history = MagicMock(return_value=[])

    # Mock Tachio lineup
    s.tachio.get_match = MagicMock(return_value={
        "lineup": {"home_pick_quality": 0.8, "away_pick_quality": 0.6}
    })

    # Mock mapping & match
    s.db.get_mapping_by_pm_event = MagicMock(return_value={
        "polymarket_event_id": "pm_2",
        "external_match_id": "ext_2",
        "confidence": 0.85,
    })
    s.db.get_match = MagicMock(return_value={
        **_make_ext_match(mid="ext_2"),
        "start_time": near_start,
    })
    s.db.write_feature = MagicMock(return_value=True)
    s.db.insert_prediction = MagicMock(return_value=True)
    s.db.update_match_state = MagicMock(return_value=True)

    # Mock features
    s.features.compute_pre_10h = MagicMock(return_value={
        "feature_vector": {"price_home": 0.5, "price_away": 0.5},
    })

    # Mock model
    s._load_stage_model = MagicMock(return_value=None)

    # Run
    s.run_pre_10h()

    # Verify
    assert s.db.get_events_by_status.called
    assert s.clob.collect_book_snapshot.called
    print("PASS: test_pre_10h_flow")


def test_live_flow():
    """验证 live 阶段编排"""
    with patch.object(PipelineScheduler, '_restore_state', return_value=None):
        s = PipelineScheduler()

    # Mock DB to return live events
    s.db.get_events_by_status = MagicMock(return_value=[
        _make_pm_event(eid="pm_3")
    ])

    # Mock mapping
    s.db.get_mapping_by_pm_event = MagicMock(return_value={
        "polymarket_event_id": "pm_3",
        "external_match_id": "ext_3",
        "confidence": 0.85,
    })
    s.db.get_match = MagicMock(return_value=_make_ext_match(mid="ext_3"))

    # Mock live data
    s.tachio.get_live = MagicMock(return_value=[{
        "id": "ext_3", "match_id": "ext_3",
        "status": "live", "score_home": 1, "score_away": 0,
        "events": [],
    }])

    s.db.write_feature = MagicMock(return_value=True)
    s.db.insert_prediction = MagicMock(return_value=True)
    s.db.update_match_state = MagicMock(return_value=True)

    # Mock features
    s.features.compute_live = MagicMock(return_value={
        "feature_vector": {"score_home": 1, "score_away": 0},
    })

    # Mock model
    s._load_stage_model = MagicMock(return_value=None)

    # Run
    s.run_live()

    # Verify
    assert s.tachio.get_live.called
    assert s.db.get_events_by_status.called
    print("PASS: test_live_flow")


if __name__ == "__main__":
    test_pipeline_init()
    test_pre_match_flow()
    test_pre_10h_flow()
    test_live_flow()
    print("All scheduler tests passed!")