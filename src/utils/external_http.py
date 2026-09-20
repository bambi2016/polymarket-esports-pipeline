"""外部 HTTP 请求拦截器。"""

from __future__ import annotations

import json
import threading
from typing import Any, Dict
from urllib.parse import urlsplit

import requests

_LOCK = threading.Lock()
_INSTALLED = False
_ORIGINAL_REQUEST = None

_DEFAULT_HEADER_NAMES = {
    "accept",
    "accept-encoding",
    "connection",
    "content-length",
    "content-type",
    "host",
    "user-agent",
}


def _should_log(url: str) -> bool:
    parts = urlsplit(str(url or ""))
    if parts.scheme not in {"http", "https"}:
        return False
    host = (parts.hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        return False
    return True


def _format_request_payload(kwargs: Dict[str, Any]) -> str:
    headers = kwargs.get("headers") or {}
    filtered_headers = {
        key: value
        for key, value in headers.items()
        if str(key).lower() not in _DEFAULT_HEADER_NAMES
    }
    parts = []
    if filtered_headers:
        parts.append("[external-request] headers=" + json.dumps(filtered_headers, ensure_ascii=False, sort_keys=True, default=str))

    body = kwargs.get("json")
    if body is None:
        body = kwargs.get("data")
    if body not in (None, "", b""):
        if isinstance(body, bytes):
            try:
                body = body.decode("utf-8")
            except Exception:
                body = repr(body)
        parts.append("[external-request] body=" + (json.dumps(body, ensure_ascii=False, sort_keys=True, default=str) if not isinstance(body, str) else body))
    return "\n".join(parts)


def _log_external_request(method: str, url: str, kwargs: Dict[str, Any]) -> None:
    if not _should_log(url):
        return
    prepared = requests.Request(
        method=str(method or "GET").upper(),
        url=url,
        params=kwargs.get("params"),
        headers=kwargs.get("headers"),
        data=kwargs.get("data"),
        json=kwargs.get("json"),
    ).prepare()
    print(f"[external-request] {prepared.method} {prepared.url}")
    extra = _format_request_payload(kwargs)
    if extra:
        print(extra)


def install_external_request_interceptor() -> None:
    """把 requests.request 统一包一层，自动打印外部请求。"""
    global _INSTALLED, _ORIGINAL_REQUEST
    with _LOCK:
        if _INSTALLED:
            return
        _ORIGINAL_REQUEST = requests.sessions.Session.request

        # 全局兜底：外部请求必须带超时，防止代理挂起时无限等待卡住服务。
        # 页面接口的外部请求大多不显式传 timeout，会用这里的默认值：
        # 短超时（3s/6s）保证 uvicorn 同步路由线程池快速释放，避免线程池被
        # 慢外部请求占满后连纯查库接口都排队。重活（如定时任务抓取）会
        # 显式传入更大的 timeout（如 leaderboard 任务 10s/30s），不受影响。
        _DEFAULT_REQUEST_TIMEOUT = (3.0, 6.0)  # (连接超时, 读取超时)

        def _wrapped_request(session, method, url, *args, **kwargs):
            if kwargs.get("timeout") is None:
                kwargs["timeout"] = _DEFAULT_REQUEST_TIMEOUT
            _log_external_request(method, url, kwargs)
            return _ORIGINAL_REQUEST(session, method, url, *args, **kwargs)

        requests.sessions.Session.request = _wrapped_request
        _INSTALLED = True

