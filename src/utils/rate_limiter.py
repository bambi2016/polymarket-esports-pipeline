"""API 请求限速器"""
import time
import threading
from collections import deque


class RateLimiter:
    """令牌桶限速器"""

    def __init__(self, max_calls: int, period: float = 60.0):
        self.max_calls = max_calls
        self.period = period
        self.calls = deque()
        self.lock = threading.Lock()

    def wait_if_needed(self):
        """等待直到可以发起请求"""
        with self.lock:
            now = time.time()
            # 移除过期的调用记录
            while self.calls and now - self.calls[0] > self.period:
                self.calls.popleft()

            if len(self.calls) >= self.max_calls:
                # 需要等待
                wait_time = self.period - (now - self.calls[0])
                if wait_time > 0:
                    time.sleep(wait_time)
                # 移除最旧的记录
                self.calls.popleft()

            self.calls.append(time.time())