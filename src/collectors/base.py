"""采集器基类"""
import time
from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, List, Optional

import requests

from ..utils.config import config
from ..utils.logger import logger
from ..utils.rate_limiter import RateLimiter


class BaseCollector(ABC):
    """采集器抽象基类 - 带限速、429 自动重试与指数退避"""

    def __init__(self, name: str, rate_limit: int = 300, rate_period: float = 60.0):
        self.name = name
        self.rate_limiter = RateLimiter(rate_limit, rate_period)
        self.logger = logger.bind(collector=self.name)
        retry_cfg = config.get("errors", {})
        self._max_retries = retry_cfg.get("max_retries", 3)
        self._retry_delay = retry_cfg.get("retry_delay", 1.0)
        self._retry_backoff = retry_cfg.get("retry_backoff", 2.0)
        self._request_timeout = retry_cfg.get("request_timeout", 30)

    @abstractmethod
    def collect(self, *args, **kwargs) -> List[Dict[str, Any]]:
        """采集数据的主入口"""
        pass

    def _rate_limited_request(self, func: Callable, *args, **kwargs):
        """在限速保护下执行请求，并在连接/超时/429 类异常时自动重试（指数退避）"""
        attempts = self._max_retries + 1
        delay = self._retry_delay
        for attempt in range(attempts):
            self.rate_limiter.wait_if_needed()
            try:
                return func(*args, **kwargs)
            except requests.exceptions.RequestException as e:
                status = e.response.status_code if hasattr(e, "response") and e.response else 0
                if status == 429:
                    self.logger.warning("rate limited (429)", attempt=attempt + 1)
                elif isinstance(e, (requests.exceptions.ConnectionError,
                                    requests.exceptions.Timeout)):
                    self.logger.warning("conn/timeout, retry", attempt=attempt + 1)
                else:
                    self.logger.error("request failed", error=str(e), attempt=attempt + 1)
                    raise
                if attempt < attempts - 1:
                    time.sleep(delay)
                    delay *= self._retry_backoff
        return None

    def _request_json(self, method: str, url: str, **kwargs) -> Optional[Dict[str, Any]]:
        """发起带限速与 429 重试的 HTTP 请求，返回解析后的 JSON"""
        kwargs.setdefault("timeout", self._request_timeout)
        retry_cfg = config.get("errors", {})
        attempts = retry_cfg.get("max_retries", 3) + 1
        delay = retry_cfg.get("retry_delay", 1.0)
        backoff = retry_cfg.get("retry_backoff", 2.0)
        for attempt in range(attempts):
            self.rate_limiter.wait_if_needed()
            try:
                resp = requests.request(method, url, **kwargs)
                if resp.status_code == 429:
                    retry_after = int(resp.headers.get("Retry-After", delay))
                    self.logger.warning("rate limited (429)", retry_after=retry_after)
                    time.sleep(retry_after)
                    continue
                resp.raise_for_status()
                return resp.json()
            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response else 0
                if status == 429:
                    self.logger.warning("rate limited (429)", attempt=attempt + 1)
                    time.sleep(delay)
                    delay *= backoff
                    continue
                self.logger.error("http error", status=status, error=str(e))
                raise
            except requests.exceptions.RequestException as e:
                self.logger.warning("request retry", error=str(e), attempt=attempt + 1)
                if attempt < attempts - 1:
                    time.sleep(delay)
                    delay *= backoff
        return None