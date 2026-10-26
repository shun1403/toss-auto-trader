import asyncio
import json

import pytest
from websockets.asyncio.server import serve

from toss_trader.ws_client import PING_MESSAGE, WsClient, build_subscriptions


class MockServer:
    """테스트용 WS 서버. 연결마다 받은 메시지를 기록하고, 스크립트대로 보낸다."""

    def __init__(self):
        self.connections = []  # 각 연결에서 받은 메시지 목록
        self.headers = []
        self.script = []  # 연결별 동작: async fn(ws, received)
        self.server = None

    async def handler(self, ws):
        received = []
        self.connections.append(received)
        self.headers.append(dict(ws.request.headers))
        idx = len(self.connections) - 1
        action = self.script[idx] if idx < len(self.script) else None
        reader = asyncio.create_task(self._read(ws, received))
        try:
            if action:
                await action(ws, received)
            else:
                await ws.wait_closed()
        finally:
            reader.cancel()

    async def _read(self, ws, received):
        async for msg in ws:
            received.append(msg)

    async def __aenter__(self):
        self.server = await serve(self.handler, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()


async def wait_for(cond, timeout=3.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        if loop.time() > end:
            raise AssertionError("조건 대기 시간 초과")
        await asyncio.sleep(0.01)


def trade_frame(price):
    return json.dumps({"type": "message", "topic": "trade:kr:496080",
                       "data": {"price": str(price), "volume": "1", "timestamp": "2026-11-03T14:59:59+09:00",
                                "currency": "KRW"}})


def make_client(url, **kw):
    reconnects = []

    async def on_reconnect():
        reconnects.append(1)

    async def token():
        return "tok-ws"

    client = WsClient(
        url,
        token_provider=token,
        subscriptions=build_subscriptions(["496080"], account_seq=17),
        on_reconnect=on_reconnect,
        ping_interval=kw.pop("ping_interval", 60),
        backoff_base=0.01,
        backoff_max=0.05,
        connect_kwargs={"proxy": None},
        **kw,
    )
    return client, reconnects


def test_build_subscriptions():
    subs = build_subscriptions(["496080", "495050"], account_seq=17)
    assert subs == [{"type": "trade:kr", "codes": ["496080", "495050"]},
                    {"type": "orderbook:kr", "codes": ["496080", "495050"]},
                    {"type": "personal:order", "codes": ["17"]}]
    assert build_subscriptions([], account_seq=None) == []  # 빈 codes는 서버가 거부


async def test_subscribes_on_connect_with_auth_and_queues_messages():
    async with MockServer() as srv:

        async def script(ws, received):
            await wait_for(lambda: received)
            await ws.send(trade_frame(26105))
            await ws.wait_closed()

        srv.script = [script]
        client, _ = make_client(srv.url)
        task = asyncio.create_task(client.run())
        try:
            msg = await asyncio.wait_for(client.queue.get(), 3)
            assert msg["topic"] == "trade:kr:496080"
            first = json.loads(srv.connections[0][0])
            assert isinstance(first, list) and {"type": "personal:order", "codes": ["17"]} in first
            assert srv.headers[0]["authorization"] == "Bearer tok-ws"
        finally:
            await client.stop()
            await task


async def test_reconnects_resubscribes_and_resyncs_after_drop():
    async with MockServer() as srv:

        async def drop(ws, received):
            await wait_for(lambda: received)
            await ws.close()

        srv.script = [drop]
        client, reconnects = make_client(srv.url)
        task = asyncio.create_task(client.run())
        try:
            await wait_for(lambda: len(srv.connections) >= 2 and srv.connections[1])
            assert srv.connections[1][0] == srv.connections[0][0]  # 전체 구독 재선언
            await wait_for(lambda: reconnects)
            assert client.reconnect_count >= 1
        finally:
            await client.stop()
            await task


async def test_server_shutdown_message_triggers_reconnect():
    async with MockServer() as srv:

        async def shutdown(ws, received):
            await wait_for(lambda: received)
            await ws.send(json.dumps({"type": "error", "error": {"code": "server-shutdown", "message": "재연결"}}))
            await ws.wait_closed()

        srv.script = [shutdown]
        client, reconnects = make_client(srv.url)
        task = asyncio.create_task(client.run())
        try:
            await wait_for(lambda: len(srv.connections) >= 2 and srv.connections[1])
            await wait_for(lambda: reconnects)
            assert client.queue.empty()  # 제어 메시지는 큐에 넣지 않는다
        finally:
            await client.stop()
            await task


async def test_sends_ping_periodically():
    async with MockServer() as srv:
        client, _ = make_client(srv.url, ping_interval=0.05)
        task = asyncio.create_task(client.run())
        try:
            await wait_for(lambda: srv.connections and srv.connections[0].count(PING_MESSAGE) >= 2)
        finally:
            await client.stop()
            await task


async def test_receive_loop_does_not_block_on_slow_consumer():
    async with MockServer() as srv:

        async def burst(ws, received):
            await wait_for(lambda: received)
            for i in range(2000):
                await ws.send(trade_frame(i))
            await ws.wait_closed()

        srv.script = [burst]
        client, _ = make_client(srv.url)
        task = asyncio.create_task(client.run())
        try:
            await wait_for(lambda: client.queue.qsize() >= 2000, timeout=5)
        finally:
            await client.stop()
            await task


async def test_invalid_json_is_counted_not_fatal():
    async with MockServer() as srv:

        async def junk(ws, received):
            await wait_for(lambda: received)
            await ws.send("not json")
            await ws.send(trade_frame(1))
            await ws.wait_closed()

        srv.script = [junk]
        client, _ = make_client(srv.url)
        task = asyncio.create_task(client.run())
        try:
            msg = await asyncio.wait_for(client.queue.get(), 3)
            assert msg["data"]["price"] == "1"
            assert client.invalid_messages == 1
        finally:
            await client.stop()
            await task


async def test_ack_and_error_frames_are_not_queued():
    async with MockServer() as srv:

        async def frames(ws, received):
            await wait_for(lambda: received)
            await ws.send(json.dumps({"type": "subscriptions", "subscribed": ["trade:kr:496080"], "rejected": [
                {"target": "orderbook:kr:999999", "code": "stock-not-found", "message": "없음"}]}))
            await ws.send(json.dumps({"type": "error", "error": {"code": "rate-limit-exceeded", "message": "x"}}))
            await ws.send(json.dumps({"type": "pong"}))
            await ws.send(trade_frame(7))
            await ws.wait_closed()

        srv.script = [frames]
        client, _ = make_client(srv.url)
        task = asyncio.create_task(client.run())
        try:
            msg = await asyncio.wait_for(client.queue.get(), 3)
            assert msg["data"]["price"] == "7" and client.queue.empty()
            assert client.reconnect_count == 0  # 일반 error 프레임으로는 재연결하지 않는다
        finally:
            await client.stop()
            await task


async def test_backoff_grows_while_server_unavailable():
    client, _ = make_client("ws://127.0.0.1:9")  # 연결 거부되는 포트
    task = asyncio.create_task(client.run())
    await wait_for(lambda: client.failed_attempts >= 3)
    await client.stop()
    await task
    assert client.last_backoff == pytest.approx(0.05, abs=0.03)
