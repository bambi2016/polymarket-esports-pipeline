"""实时价格监控的可配置项。"""

from __future__ import annotations

from typing import Any, Dict

from webapp.services.admin_store import AdminStore
from webapp.settings import (
    ADMIN_DB_PATH,
    POLYMARKET_REALTIME_PRICE_CHANGE_THRESHOLD,
    POLYMARKET_REALTIME_PRICE_END_THRESHOLD,
    POLYMARKET_REALTIME_PRICE_EVENT_VOLUME_MIN,
    POLYMARKET_REALTIME_PRICE_MIN_ALERT_PROBABILITY,
)

SETTING_KEY_EVENT_VOLUME_MIN = "realtime_price_monitor.event_volume_min"
SETTING_KEY_CHANGE_THRESHOLD = "realtime_price_monitor.change_threshold"
SETTING_KEY_MIN_ALERT_PROBABILITY = "realtime_price_monitor.min_alert_probability"
SETTING_KEY_END_THRESHOLD = "realtime_price_monitor.end_threshold"


def _store() -> AdminStore:
    return AdminStore(str(ADMIN_DB_PATH))


def _to_float(value: Any, default: float) -> float:
    try:
        if value in (None, ""):
            return float(default)
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def get_realtime_price_monitor_event_volume_min() -> float:
    value = _store().get_app_setting(
        SETTING_KEY_EVENT_VOLUME_MIN,
        str(POLYMARKET_REALTIME_PRICE_EVENT_VOLUME_MIN),
    )
    return _to_float(value, POLYMARKET_REALTIME_PRICE_EVENT_VOLUME_MIN)


def set_realtime_price_monitor_event_volume_min(value: Any) -> float:
    volume_min = _to_float(value, POLYMARKET_REALTIME_PRICE_EVENT_VOLUME_MIN)
    _store().set_app_setting(SETTING_KEY_EVENT_VOLUME_MIN, str(volume_min))
    return volume_min


def get_realtime_price_monitor_change_threshold() -> float:
    value = _store().get_app_setting(
        SETTING_KEY_CHANGE_THRESHOLD,
        str(POLYMARKET_REALTIME_PRICE_CHANGE_THRESHOLD),
    )
    return _to_float(value, POLYMARKET_REALTIME_PRICE_CHANGE_THRESHOLD)


def set_realtime_price_monitor_change_threshold(value: Any) -> float:
    threshold = _to_float(value, POLYMARKET_REALTIME_PRICE_CHANGE_THRESHOLD)
    _store().set_app_setting(SETTING_KEY_CHANGE_THRESHOLD, str(threshold))
    return threshold


def get_realtime_price_monitor_min_alert_probability() -> float:
    value = _store().get_app_setting(
        SETTING_KEY_MIN_ALERT_PROBABILITY,
        str(POLYMARKET_REALTIME_PRICE_MIN_ALERT_PROBABILITY),
    )
    return _to_float(value, POLYMARKET_REALTIME_PRICE_MIN_ALERT_PROBABILITY)


def set_realtime_price_monitor_min_alert_probability(value: Any) -> float:
    probability = _to_float(value, POLYMARKET_REALTIME_PRICE_MIN_ALERT_PROBABILITY)
    _store().set_app_setting(SETTING_KEY_MIN_ALERT_PROBABILITY, str(probability))
    return probability


def get_realtime_price_monitor_end_threshold() -> float:
    value = _store().get_app_setting(
        SETTING_KEY_END_THRESHOLD,
        str(POLYMARKET_REALTIME_PRICE_END_THRESHOLD),
    )
    return _to_float(value, POLYMARKET_REALTIME_PRICE_END_THRESHOLD)


def set_realtime_price_monitor_end_threshold(value: Any) -> float:
    threshold = _to_float(value, POLYMARKET_REALTIME_PRICE_END_THRESHOLD)
    _store().set_app_setting(SETTING_KEY_END_THRESHOLD, str(threshold))
    return threshold


def get_realtime_price_monitor_settings() -> Dict[str, float]:
    volume_min = get_realtime_price_monitor_event_volume_min()
    change_threshold = get_realtime_price_monitor_change_threshold()
    min_alert_probability = get_realtime_price_monitor_min_alert_probability()
    end_threshold = get_realtime_price_monitor_end_threshold()
    return {
        "event_volume_min": volume_min,
        "change_threshold": change_threshold,
        "min_alert_probability": min_alert_probability,
        "end_threshold": end_threshold,
        "default_event_volume_min": float(POLYMARKET_REALTIME_PRICE_EVENT_VOLUME_MIN),
        "default_change_threshold": float(POLYMARKET_REALTIME_PRICE_CHANGE_THRESHOLD),
        "default_min_alert_probability": float(POLYMARKET_REALTIME_PRICE_MIN_ALERT_PROBABILITY),
        "default_end_threshold": float(POLYMARKET_REALTIME_PRICE_END_THRESHOLD),
    }
