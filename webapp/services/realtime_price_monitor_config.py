"""实时价格监控的可配置项。"""

from __future__ import annotations

from typing import Any, Dict

from webapp.services.admin_store import AdminStore
from webapp.settings import ADMIN_DB_PATH, POLYMARKET_REALTIME_PRICE_EVENT_VOLUME_MIN

SETTING_KEY_EVENT_VOLUME_MIN = "realtime_price_monitor.event_volume_min"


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


def get_realtime_price_monitor_settings() -> Dict[str, float]:
    volume_min = get_realtime_price_monitor_event_volume_min()
    return {
        "event_volume_min": volume_min,
        "default_event_volume_min": float(POLYMARKET_REALTIME_PRICE_EVENT_VOLUME_MIN),
    }
