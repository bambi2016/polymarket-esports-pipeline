"""WebSocket 桥接器 - 独立线程运行 asyncio 事件循环，高性能价格订阅"""
import asyncio
import json
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set
from ..utils.logger import logger


class WSPriceBridge:
    """WebSocket 价格桥接器

    在独立线程中运行 asyncio 事件循环，订阅 Polymarket
    WebSocket 价格流，通过线程安全的快照接口供 scheduler 轮询消费。
    """

    WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"

    def __init__(self, max_snapshots: int = 1000):
        self.logger = logger.bind(component="ws_bridge")
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._running = threading.Event()
        self._stopped = threading.Event()

        # 线程安全的价格快照缓存: {market_id: {token_id: price, ...}}
        self._snapshots: Dict[str, Dict[str, Any]] = {}
        self._snapshot_lock = threading.Lock()

        # 订阅列表
        self._subscriptions: Set[str] = set()
        self._sub_lock = threading.Lock()

        # 回调
        self._callbacks: List[Callable] = []
        self._cb_lock = threading.Lock()

        self._ws = None
        self._reconnect_delay = 1.0
        self._max_reconnect_delay = 60.0
        self._max_snapshots = max_snapshots

    # ──── 公共接口 ────

    def start(self):
        """启动价格订阅后台线程，为实时监控和盘中预测持续提供最新快照。"""
        if self._thread and self._thread.is_alive():
            self.logger.warning("ws bridge already running")
            return

        self._running.set()
        self._stopped.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        self.logger.info("ws bridge started")

    def stop(self):
        """停止价格订阅线程，释放实时监控占用的连接资源。"""
        self._running.clear()
        if self._loop:
            asyncio.run_coroutine_threadsafe(self._stop_ws(), self._loop)
        self._stopped.wait(timeout=5.0)
        self.logger.info("ws bridge stopped")

    def subscribe(self, market_id: str, token_ids: List[str] = None):
        """添加订阅（线程安全）"""
        with self._sub_lock:
            self._subscriptions.add(market_id)

        if self._loop and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(
                self._do_subscribe(market_id, token_ids), self._loop
            )

    def unsubscribe(self, market_id: str):
        """取消订阅（线程安全）"""
        with self._sub_lock:
            self._subscriptions.discard(market_id)

        if self._loop and not self._loop.is_closed():
            asyncio.run_coroutine_threadsafe(
                self._do_unsubscribe(market_id), self._loop
            )

    def snapshot(self, market_id: str, token_id: str = None) -> Optional[Dict]:
        """获取某市场的最新价格快照（线程安全）"""
        with self._snapshot_lock:
            snap = self._snapshots.get(market_id)
            if snap is None:
                return None
            if token_id:
                price = snap.get(token_id)
                if price is None:
                    return None
                return {"market_id": market_id, "token_id": token_id, "price": price}
            return snap

    def all_snapshots(self) -> Dict[str, Dict[str, Any]]:
        """获取所有快照（线程安全，浅拷贝）"""
        with self._snapshot_lock:
            return dict(self._snapshots)

    def on_price(self, callback: Callable):
        """注册价格回调"""
        with self._cb_lock:
            self._callbacks.append(callback)

    def is_connected(self) -> bool:
        """检查是否已连接"""
        return self._ws is not None and not self._ws.closed if hasattr(self, '_ws') else False

    # ──── 内部实现 ────

    def _run_loop(self):
        """后台线程入口"""
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._run_forever())
        except Exception as e:
            self.logger.error("ws bridge loop error", error=str(e))
        finally:
            self._loop.close()
            self._stopped.set()

    async def _run_forever(self):
        """主循环：连接 + 重连"""
        while self._running.is_set():
            try:
                await self._connect_and_listen()
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.logger.warning("ws connection lost, reconnecting",
                                    delay=round(self._reconnect_delay, 1),
                                    error=str(e))
                await asyncio.sleep(self._reconnect_delay)
                self._reconnect_delay = min(
                    self._reconnect_delay * 2, self._max_reconnect_delay
                )

    async def _connect_and_listen(self):
        """连接并监听 WebSocket"""
        import websockets

        # 构建订阅消息
        sub_msg = json.dumps({
            "type": "subscribe",
            "channel": "market",
            "markets": list(self._subscriptions) if self._subscriptions else [],
        })

        async with websockets.connect(self.WS_URL) as ws:
            self._ws = ws
            self._reconnect_delay = 1.0
            self.logger.info("ws connected", subscriptions=len(self._subscriptions))

            # 发送初始订阅
            if self._subscriptions:
                await ws.send(sub_msg)

            # 持续监听
            async for message in ws:
                await self._on_message(message)

    async def _on_message(self, raw: str):
        """处理收到的消息"""
        try:
            data = json.loads(raw)
            msg_type = data.get("type", "")

            if msg_type == "price":
                market_id = data.get("market")
                token_id = data.get("asset_id")
                price = data.get("price")

                if market_id and token_id is not None and price is not None:
                    # 更新快照
                    with self._snapshot_lock:
                        snap = self._snapshots.get(market_id, {})
                        snap[token_id] = {
                            "price": float(price),
                            "timestamp": time.time(),
                        }
                        self._snapshots[market_id] = snap

                        # 限制缓存大小
                        if len(self._snapshots) > self._max_snapshots:
                            oldest = min(self._snapshots.keys(),
                                         key=lambda k: self._snapshots[k].get(
                                             list(self._snapshots[k].keys())[0], {}
                                         ).get("timestamp", 0)
                                         )
                            del self._snapshots[oldest]

                    # 回调通知
                    with self._cb_lock:
                        for cb in self._callbacks:
                            try:
                                cb(market_id, token_id, float(price))
                            except Exception as e:
                                self.logger.warning("callback error", error=str(e))

            elif msg_type == "error":
                self.logger.error("ws error", data=data)

        except json.JSONDecodeError:
            self.logger.warning("ws decode error", raw=raw[:200])
        except Exception as e:
            self.logger.warning("ws message handler error", error=str(e))

    async def _do_subscribe(self, market_id: str, token_ids: List[str] = None):
        """发送订阅（主线程安全）"""
        if not self._ws or (hasattr(self._ws, 'closed') and self._ws.closed):
            self.logger.warning("ws not connected, subscription queued",
                                market_id=market_id)
            with self._sub_lock:
                self._subscriptions.add(market_id)
            return

        msg = json.dumps({
            "type": "subscribe",
            "channel": "market",
            "markets": [market_id],
        })
        try:
            await self._ws.send(msg)
            self.logger.info("subscribed", market_id=market_id)
        except Exception as e:
            self.logger.warning("subscribe failed", market_id=market_id, error=str(e))

    async def _do_unsubscribe(self, market_id: str):
        """发送取消订阅"""
        if not self._ws or (hasattr(self._ws, 'closed') and self._ws.closed):
            return

        msg = json.dumps({
            "type": "unsubscribe",
            "channel": "market",
            "markets": [market_id],
        })
        try:
            await self._ws.send(msg)
            self.logger.info("unsubscribed", market_id=market_id)
        except Exception as e:
            self.logger.warning("unsubscribe failed", market_id=market_id, error=str(e))

    async def _stop_ws(self):
        """关闭连接"""
        if self._ws and not (hasattr(self._ws, 'closed') and self._ws.closed):
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None