"""外部 HTTP 请求拦截器。"""

from __future__ import annotations

import json
import os
import threading
from typing import Any, Dict
from urllib import request as urllib_request
from urllib.parse import urlsplit

import requests

from . import polymarket_v2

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


def raw_request(session, method: str, url: str, **kwargs):
    """绕开拦截器直接发请求（兼容层内部使用，避免被二次翻译）。"""
    original = _ORIGINAL_REQUEST or requests.sessions.Session.request
    return original(session, method, url, **kwargs)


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


def _auto_proxies(url: str) -> Dict[str, str]:
    """Polymarket 域名兜底走本机代理。

    requests 在新版 Python 上不再自动读取 macOS 系统代理（urllib.getproxies()
    只返回环境变量 + 少量特殊项），导致直连 data-api.polymarket.com 超时。
    这里按「环境变量优先、macOS 系统代理兜底」补上代理，只在访问 Polymarket
    相关域名时生效，不影响内网/其他外部请求。
    """
    host = (urlsplit(str(url or "")).hostname or "").lower()
    if not host.endswith("polymarket.com"):
        return {}
    env_https = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    env_http = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
    proxy = env_https or env_http
    if not proxy:
        try:
            sys_proxies = urllib_request.getproxies()
        except Exception:
            sys_proxies = {}
        proxy = sys_proxies.get("https") or sys_proxies.get("http")
    if not proxy:
        try:
            sys_proxies = urllib_request.getproxies_macosx_sysconf()
            proxy = sys_proxies.get("https") or sys_proxies.get("http")
        except Exception:
            proxy = None
    if not proxy:
        return {}
    return {"http": proxy, "https": proxy}


def install_external_request_interceptor() -> None:
    """把 requests.request 统一包一层：日志 + 超时兜底 + Data API v2 兼容。"""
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
            if kwargs.get("proxies") is None:
                proxies = _auto_proxies(url)
                if proxies:
                    kwargs["proxies"] = proxies
            _log_external_request(method, url, kwargs)
            # Data API v1 已下线：所有旧路径/参数/offset 分页在这里翻译成 v2。
            # 兼容层自己发出的请求走 _ORIGINAL_REQUEST，不会回到这里，因此
            # 业务侧即使是 /v2 常量 + 旧参数，也能在这里被正确翻译。
            if str(method).upper() == "GET" and polymarket_v2.is_data_api_url(url):
                def _send(m, u, **extra):
                    return _ORIGINAL_REQUEST(
                        session,
                        m,
                        u,
                        params=extra.get("params"),
                        timeout=extra.get("timeout"),
                        headers=extra.get("headers"),
                        proxies=kwargs.get("proxies"),
                    )

                try:
                    return polymarket_v2.handle_v1_request(
                        _send,
                        method,
                        url,
                        kwargs.get("params"),
                        kwargs.get("timeout"),
                        kwargs.get("headers"),
                    )
                except Exception as exc:  # 兼容层异常时回退原始请求，避免整站不可用
                    print(f"[data-api-v2] 兼容层失败，回退原始请求: {exc}")
            return _ORIGINAL_REQUEST(session, method, url, *args, **kwargs)

        requests.sessions.Session.request = _wrapped_request
        _INSTALLED = True

