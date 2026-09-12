"""Polymarket WebSocket 订阅器 - 实时市场数据"""
import asyncio
import json
import time
from typing import Any, Callable, Dict, List, Optional
from .base import BaseCollector
from ..utils.external_apis import POLYMARKET_WS_URL


class PolymarketWSCollector(BaseCollector):
    """WebSocket 订阅器: 实时市场数据"""

    def __init__(self):
        super().__init__(
            name="polymarket_ws",
            rate_limit=1000,
            rate_period=60.0
        )
        self.ws_url = POLYMARKET_WS_URL
        self.subscriptions = []
        self._callbacks = []

    def subscribe(self, market_ids: List[str]):
        """订阅市场"""
        for mid in market_ids:
            sub = {"type": "market", "market_id": mid}
            if sub not in self.subscriptions:
                self.subscriptions.append(sub)

    def on_message(self, callback: Callable):
        """注册消息回调"""
        self._callbacks.append(callback)

    async def _listen(self):
        """监听 WebSocket 连接"""
        import websockets
        async with websockets.connect(self.ws_url) as ws:
            # 发送订阅
            for sub in self.subscriptions:
                await ws.send(json.dumps(sub))

            self.logger.info("ws connected", subscriptions=len(self.subscriptions))

            while True:
                try:
                    message = await ws.recv()
                    data = json.loads(message)
                    for callback in self._callbacks:
                        callback(data)
                except Exception as e:
                    self.logger.error("ws error", error=str(e))
                    break

    def start(self):
        """启动 WebSocket 监听（阻塞）"""
        asyncio.run(self._listen())

    def collect(self, market_ids: List[str] = None) -> List[Dict]:
        """采集入口：返回空列表，实际数据通过回调推送"""
        if market_ids:
            self.subscribe(market_ids)
        self.logger.info("ws collector ready", subscriptions=len(self.subscriptions))
        return []
