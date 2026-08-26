from webapp.routers.account_score import (
    _active_positions_score,
    _follower_count_score,
    _lifetime_roi_score,
    _roi_trend_analysis,
    calculate_account_score,
)


def test_active_positions_score_prefers_one_to_five_positions():
    assert _active_positions_score(1) == 100.0
    assert _active_positions_score(5) == 100.0
    assert _active_positions_score(6) < _active_positions_score(5)
    assert _active_positions_score(10) == 75.0
    assert _active_positions_score(15) == 40.0
    assert _active_positions_score(20) == 20.0
    assert _active_positions_score(21) == 12.0
    assert _active_positions_score(23) == 0.0


def test_account_score_drops_when_active_positions_are_too_many():
    base_metrics = {
        "day_roi": 0.05,
        "week_roi": 0.1,
        "month_roi": 0.15,
        "all_roi": 0.2,
        "closed_positions": 20,
        "position_value": 10000,
        "max_profit": 1000,
        "total_profit": 5000,
        "total_predictions": 500,
        "max_trade_amount": 2000,
        "core_median_amount": 500,
    }
    focused = calculate_account_score({**base_metrics, "active_positions": 5})
    crowded = calculate_account_score({**base_metrics, "active_positions": 23})
    assert focused["dimension_scores"]["active_positions"]["score"] == 100.0
    assert crowded["dimension_scores"]["active_positions"]["score"] == 0.0
    assert focused["expert_score"] > crowded["expert_score"]


def test_lifetime_roi_score_prefers_positive_and_strongly_rewards_three_plus():
    assert _lifetime_roi_score(-0.01) == 0.0
    assert _lifetime_roi_score(0.0) == 0.0
    assert _lifetime_roi_score(0.5) == 20.0
    assert _lifetime_roi_score(1.0) == 55.0
    assert _lifetime_roi_score(3.0) == 100.0
    assert _lifetime_roi_score(5.0) == 100.0


def test_negative_lifetime_roi_only_gets_a_limited_recent_recovery_score():
    assert _lifetime_roi_score(-0.1, month_roi=0.6, week_roi=0.4, stability_score=85, trend_score=85) <= 25.0
    assert _lifetime_roi_score(-0.1, month_roi=0.6, week_roi=0.4, stability_score=65, trend_score=85) == 0.0


def test_roi_trend_rewards_consistent_recent_increase():
    history = [
        {"data_date": f"2026-08-{day:02d}", "all_roi": index * 0.1}
        for index, day in enumerate(range(1, 11))
    ]
    trend = _roi_trend_analysis(history)
    assert trend["direction"] == "稳定上升"
    assert trend["recent_30_score"] >= 88.0
    assert trend["positive_steps"] == 9


def test_negative_lifetime_roi_is_capped_without_recent_recovery():
    result = calculate_account_score({
        "all_roi": -0.2,
        "month_roi": 0.1,
        "week_roi": 0.05,
        "day_roi": 0.02,
        "active_positions": 3,
        "position_value": 10000,
        "total_profit": -1000,
    })
    assert result["expert_score"] <= 15.0
    assert result["lifetime_roi_context"]["negative_lifetime_exception"] is False


def test_follower_count_score_penalizes_large_followings():
    assert _follower_count_score(50) == 100.0
    assert _follower_count_score(500) == 90.0
    assert _follower_count_score(1000) == 70.0
    assert _follower_count_score(2000) == 15.0
    assert _follower_count_score(2500) == 0.0


def test_account_score_penalizes_high_follower_count():
    base_metrics = {
        "day_roi": 0.05,
        "week_roi": 0.1,
        "month_roi": 0.15,
        "all_roi": 3.0,
        "closed_positions": 20,
        "position_value": 10000,
        "max_profit": 1000,
        "total_profit": 5000,
        "total_predictions": 500,
        "max_trade_amount": 2000,
        "core_median_amount": 500,
        "active_positions": 5,
    }
    low_followers = calculate_account_score({**base_metrics, "follower_count": 100})
    high_followers = calculate_account_score({**base_metrics, "follower_count": 2500})
    assert low_followers["dimension_scores"]["follower_count"]["score"] > high_followers["dimension_scores"]["follower_count"]["score"]
    assert low_followers["expert_score"] > high_followers["expert_score"]
    assert low_followers["hidden_master_score"] > high_followers["hidden_master_score"]
