"""토스 WebSocket 클라이언트 (계획서 4.4, Task 5).

- 연결 후 보내는 JSON 배열 하나가 전체 구독이다(full-replace). 재연결하면 전체를 다시 보낸다.
- 60초마다 PING을 보낸다(180초 무송신 시 서버가 끊음).
- 수신 루프는 큐에 넣기만 한다(2초 넘게 막히면 서버가 끊음). 주문 이벤트가 버려지지 않게 큐는 무제한이다.
- 끊기면 지수 백오프로 재연결하고, 재연결 후 `on_reconnect`(REST 주문 재동기화)를 호출한다.
- `{"type":"error","error":{"code":"server-shutdown"}}`을 받으면 즉시 재연결한다.
- 계정당 동시 연결은 2개뿐이므로 트레이더 프로세스만 이 클라이언트를 연다.

형식은 `spec/asyncapi.json` 기준: 구독 원소 `{"type": "trade:kr", "codes": [...]}`, 수신 프레임은 top-level
`type`(subscriptions·message·error·pong)으로 구분하고 데이터는 `{"type":"message","topic":"trade:kr:496080","data":{...}}`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from typing import Any

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from toss_trader.logsetup import get_logger

log = get_logger(__name__)

PING_MESSAGE = "PING"
PONG_MESSAGES = {"PONG", '{"type":"PONG"}'}
CONTROL_SHUTDOWN = "server-shutdown"


def build_subscriptions(symbols: list[str], account_seq: int | None) -> list[dict[str, Any]]:
    subs: list[dict[str, Any]] = []
    if symbols:  # codes는 비어 있으면 안 된다
        subs.append({"type": "trade:kr", "codes": list(symbols)})
        subs.append({"type": "orderbook:kr", "codes": list(symbols)})
    if account_seq is not None:
        subs.append({"type": "personal:order", "codes": [str(account_seq)]})
    return subs


class WsClient:
    def __init__(
        self,
        url: str,
        *,
        token_provider: Callable[[], Awaitable[str]],
        subscriptions: list[dict[str, Any]],
        on_reconnect: Callable[[], Awaitable[None]] | None = None,
        on_forbidden: Callable[[str], Any] | None = None,
        ping_interval: float = 60.0,
        backoff_base: float = 1.0,
        backoff_max: float = 60.0,
        connect_kwargs: dict[str, Any] | None = None,
    ):
        self.url = url
        self._token_provider = token_provider
        self.subscriptions = subscriptions
        self._on_reconnect = on_reconnect
        self._on_forbidden = on_forbidden
        self._ping_interval = ping_interval
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
        self._connect_kwargs = connect_kwargs or {}
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._stop = asyncio.Event()
        self._ws: Any = None
        self.connected = asyncio.Event()
        self.reconnect_count = 0
        self.failed_attempts = 0
        self.invalid_messages = 0
        self.last_backoff = 0.0
        self._resync_tasks: set[asyncio.Task[None]] = set()

    async def stop(self) -> None:
        self._stop.set()
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()

    async def run(self) -> None:
        sessions = 0
        while not self._stop.is_set():
            try:
                token = await self._token_provider()
                async with connect(
                    self.url,
                    additional_headers={"Authorization": f"Bearer {token}"},
                    ping_interval=None,  # 프로토콜 PING을 직접 보낸다
                    **self._connect_kwargs,
                ) as ws:
                    self._ws = ws
                    await ws.send(json.dumps(self.subscriptions, ensure_ascii=False))
                    self.connected.set()
                    self.failed_attempts = 0
                    if sessions > 0:
                        self.reconnect_count += 1
                        self._schedule_resync()
                    sessions += 1
                    log.info("ws_connected", subscriptions=len(self.subscriptions), session=sessions)
                    await self._session(ws)
            except InvalidStatus as e:
                status = e.response.status_code
                log.error("ws_handshake_rejected", status=status)
                if status == 403 and self._on_forbidden is not None:
                    result = self._on_forbidden("WS 403")
                    if asyncio.iscoroutine(result):
                        await result
                self.failed_attempts += 1
            except (OSError, InvalidHandshake, ConnectionClosed, asyncio.TimeoutError) as e:
                log.warning("ws_disconnected", error=type(e).__name__)
                self.failed_attempts += 1
            finally:
                self._ws = None
                self.connected.clear()
            if self._stop.is_set():
                break
            await self._backoff()
        for t in list(self._resync_tasks):
            t.cancel()

    async def _session(self, ws: Any) -> None:
        pinger = asyncio.create_task(self._ping_loop(ws))
        try:
            async for raw in ws:
                if self._handle(raw):
                    log.warning("ws_server_shutdown")
                    return
        finally:
            pinger.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pinger

    def _handle(self, raw: str | bytes) -> bool:
        """수신 메시지를 큐에 넣는다. 서버 종료 제어 메시지면 True."""
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        if raw in PONG_MESSAGES:
            return False
        try:
            msg = json.loads(raw)
        except ValueError:
            self.invalid_messages += 1
            return False
        if not isinstance(msg, dict):
            self.invalid_messages += 1
            return False
        kind = msg.get("type")
        if kind in ("PONG", "pong"):
            return False
        if kind == "error":
            err = msg.get("error") if isinstance(msg.get("error"), dict) else {}
            if err.get("code") == CONTROL_SHUTDOWN:
                return True
            log.error("ws_error", code=err.get("code"), message=err.get("message"))
            return False
        if kind == "subscriptions":
            if msg.get("rejected"):
                log.error("ws_subscription_rejected", rejected=msg["rejected"])
            log.info("ws_subscribed", subscribed=msg.get("subscribed"))
            return False
        self.queue.put_nowait(msg)
        return False

    async def _ping_loop(self, ws: Any) -> None:
        while True:
            await asyncio.sleep(self._ping_interval)
            await ws.send(PING_MESSAGE)

    async def _backoff(self) -> None:
        exp = max(self.failed_attempts - 1, 0)
        delay = min(self._backoff_base * (2**exp), self._backoff_max)
        self.last_backoff = delay
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._stop.wait(), timeout=delay)

    def _schedule_resync(self) -> None:
        if self._on_reconnect is None:
            return
        task = asyncio.create_task(self._resync())
        self._resync_tasks.add(task)
        task.add_done_callback(self._resync_tasks.discard)

    async def _resync(self) -> None:
        try:
            await self._on_reconnect()  # type: ignore[misc]
        except Exception as e:
            log.error("ws_resync_failed", error=f"{type(e).__name__}: {e}")
