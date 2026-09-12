from webapp.routers.market_management import (
    _extract_slug_from_url_or_text,
    _holder_stats_from_metrics,
)


def test_extract_market_slug_from_polymarket_url():
    url = "https://polymarket.com/zh/esports/league-of-legends/prime-league-1st-division/lol-es1-khk-2026-08-26"
    assert _extract_slug_from_url_or_text(url) == "lol-es1-khk-2026-08-26"


def test_extract_market_slug_from_markdown_url():
    text = "[https://polymarket.com/zh/event/lol-es1-khk-2026-08-26](https://polymarket.com/zh/event/lol-es1-khk-2026-08-26)"
    assert _extract_slug_from_url_or_text(text) == "lol-es1-khk-2026-08-26"


def test_extract_market_slug_from_plain_slug():
    assert _extract_slug_from_url_or_text("lol-es1-khk-2026-08-26") == "lol-es1-khk-2026-08-26"


def test_holder_stats_requires_complete_calculable_roi():
    stats = _holder_stats_from_metrics(
        "0xabc",
        {
            "all_roi": 0.5,
            "all_roi_complete": False,
            "all_roi_calculable": True,
            "all_pnl": 100,
            "all_vol": 200,
        },
        "db",
    )

    assert stats["all_roi"] is None
    assert stats["all_pnl"] == 100
