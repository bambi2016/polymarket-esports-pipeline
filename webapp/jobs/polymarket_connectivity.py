"""Polymarket 网络联通性检查任务。"""

import time
from typing import Any, Dict

import requests

from webapp.settings import POLYMARKET_CONNECTIVITY_TEST_URL


REQUEST_TIMEOUT_SECONDS = 20


def check_polymarket_connectivity() -> Dict[str, Any]:
    """请求 Polymarket 数据接口，验证当前服务与 Polymarket 的网络联通性。"""
    started = time.monotonic()
    try:
        resp = requests.get(POLYMARKET_CONNECTIVITY_TEST_URL, timeout=REQUEST_TIMEOUT_SECONDS)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        result = {
            "status": "ok",
            "reachable": True,
            "url": POLYMARKET_CONNECTIVITY_TEST_URL,
            "http_status": resp.status_code,
            "elapsed_ms": elapsed_ms,
        }
        resp.raise_for_status()
        try:
            payload = resp.json()
            result["response_type"] = type(payload).__name__
            if isinstance(payload, dict):
                result["response_keys"] = sorted(payload.keys())[:20]
        except ValueError:
            result["response_type"] = "text"
            result["response_preview"] = resp.text[:200]
        return result
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        raise RuntimeError(
            "Polymarket 联通性检查失败："
            f"{exc}; url={POLYMARKET_CONNECTIVITY_TEST_URL}; elapsed_ms={elapsed_ms}"
        ) from exc
