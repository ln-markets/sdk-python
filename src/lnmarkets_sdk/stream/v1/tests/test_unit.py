"""Unit tests for the stream client, against a local WebSocket server."""

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import pytest
from websockets.asyncio.server import ServerConnection, serve

from lnmarkets_sdk.stream.v1 import (
    ReconnectFailedError,
    StreamClient,
    StreamClientConfig,
    StreamDisconnectedError,
    StreamRequestTimeoutError,
    StreamRpcError,
    StreamValidationException,
    create_signature,
)
from lnmarkets_sdk.stream.v1.models import AuthenticateParams

TOPIC = "futures/inverse/btc_usd/ticker"

type Handler = Callable[[ServerConnection], Awaitable[None]]


class Recorder:
    """Records the lifecycle events of a client in order."""

    def __init__(self, client: StreamClient) -> None:
        self._queue: asyncio.Queue[tuple[object, ...]] = asyncio.Queue()
        for event in ("open", "close", "error", "reconnected"):
            client.on(event, self._listener(event))

    def _listener(self, event: str) -> Callable[..., None]:
        return lambda *args: self._queue.put_nowait((event, *args))

    async def next(self) -> tuple[object, ...]:
        return await asyncio.wait_for(self._queue.get(), timeout=2)

    async def assert_quiet(self) -> None:
        await asyncio.sleep(0.1)
        assert self._queue.empty()


@pytest.fixture
def stream(monkeypatch: pytest.MonkeyPatch):
    """Serve `handler` locally and yield a client that points at it."""
    monkeypatch.setenv("no_proxy", "127.0.0.1")

    @asynccontextmanager
    async def _stream(
        handler: Handler, **config: object
    ) -> AsyncIterator[StreamClient]:
        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setenv("STREAM_V1_API_URL", f"ws://127.0.0.1:{port}")
            options = {"reconnect_interval": 0.01, **config}
            async with StreamClient(StreamClientConfig(**options)) as client:
                yield client

    return _stream


def _result(request: dict[str, object], result: object) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result})


def _event(data: object) -> str:
    params = {"topic": TOPIC, "data": data}
    return json.dumps({"jsonrpc": "2.0", "method": "subscription", "params": params})


async def _stay_open(ws: ServerConnection) -> None:
    await ws.wait_closed()


async def _pong(ws: ServerConnection) -> None:
    async for message in ws:
        await ws.send(_result(json.loads(message), "pong"))


def _first_connection(first: Handler, then: Handler = _stay_open) -> Handler:
    connections = 0

    async def _handler(ws: ServerConnection) -> None:
        nonlocal connections
        connections += 1
        await (first if connections == 1 else then)(ws)

    return _handler


def _close_with(code: int, reason: str = "bye") -> Handler:
    return lambda ws: ws.close(code, reason)


async def test_concurrent_requests_match_responses_by_id(stream) -> None:
    async def answer_in_reverse(ws: ServerConnection) -> None:
        requests = [json.loads(await ws.recv()) for _ in range(3)]
        for request in reversed(requests):
            await ws.send(_result(request, request["method"]))

    async with stream(answer_in_reverse) as client:
        await client.connect()
        results = await asyncio.gather(*(client.request(m) for m in ("a", "b", "c")))

    assert results == ["a", "b", "c"]


async def test_rpc_error_carries_code_and_data(stream) -> None:
    async def fail(ws: ServerConnection) -> None:
        request = json.loads(await ws.recv())
        error = {"code": -32000, "message": "nope", "data": {"code": "FORBIDDEN"}}
        await ws.send(
            json.dumps({"jsonrpc": "2.0", "id": request["id"], "error": error})
        )
        await ws.wait_closed()

    async with stream(fail) as client:
        await client.connect()
        with pytest.raises(StreamRpcError, match="nope") as caught:
            await client.public.ping()

    assert caught.value.code == -32000
    assert caught.value.data == {"code": "FORBIDDEN"}


async def test_invalid_result_raises_validation_exception(stream) -> None:
    async with stream(_pong) as client:
        await client.connect()
        with pytest.raises(StreamValidationException):
            await client.auth.whoami()


async def test_request_times_out(stream, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("lnmarkets_sdk.stream.v1._internal.REQUEST_TIMEOUT_MS", 20)

    async with stream(_stay_open) as client:
        await client.connect()
        with pytest.raises(StreamRequestTimeoutError, match="ping"):
            await client.public.ping()


async def test_request_requires_a_connection(stream) -> None:
    async with stream(_pong) as client:
        with pytest.raises(StreamDisconnectedError):
            await client.public.ping()


async def test_connect_twice_is_rejected(stream) -> None:
    async with stream(_stay_open) as client:
        await client.connect()
        with pytest.raises(RuntimeError, match="connected"):
            await client.connect()


async def test_authenticate_signs_timestamp_and_nonce(stream) -> None:
    received: dict[str, dict[str, object]] = {}

    async def record(ws: ServerConnection) -> None:
        request = json.loads(await ws.recv())
        received.update(request)
        await ws.send(_result(request, None))

    async with stream(record) as client:
        await client.connect()
        with pytest.raises(StreamValidationException):
            await client.auth.authenticate(
                AuthenticateParams(key="k", secret="s", passphrase="p")
            )

    params = received["params"]
    assert received["method"] == "authenticate"
    assert set(params) == {"key", "signature", "timestamp", "passphrase", "nonce"}
    assert params["signature"] == create_signature(
        "s", params["timestamp"], params["nonce"]
    )


async def test_topic_events_reach_sync_and_async_listeners(stream) -> None:
    async def push(ws: ServerConnection) -> None:
        await ws.send(_event({"n": 1}))
        await ws.send(_event({"n": 2}))
        await ws.wait_closed()

    seen: list[tuple[str, object]] = []
    done = asyncio.Event()

    async def async_listener(data: dict[str, object]) -> None:
        await asyncio.sleep(0)
        seen.append(("async", data["n"]))
        if data["n"] == 2:
            done.set()

    def removed(_: object) -> None:
        raise AssertionError("listener was removed")

    async with stream(push) as client:
        client.on(TOPIC, lambda data: seen.append(("sync", data["n"])))
        client.on(TOPIC, async_listener)
        client.on(TOPIC, removed)
        client.off(TOPIC, removed)
        await client.connect()
        await asyncio.wait_for(done.wait(), timeout=2)

    assert seen == [("sync", 1), ("async", 1), ("sync", 2), ("async", 2)]


async def test_listener_failure_emits_error_and_keeps_the_connection(stream) -> None:
    failure = ValueError("boom")

    async def push(ws: ServerConnection) -> None:
        await ws.send(_event({}))
        await _pong(ws)

    def fail(_: object) -> None:
        raise failure

    async with stream(push) as client:
        client.on(TOPIC, fail)
        events = Recorder(client)
        await client.connect()

        assert await events.next() == ("open",)
        assert await events.next() == ("error", failure)
        assert await client.public.ping() == "pong"


@pytest.mark.parametrize(
    "message",
    [
        "not json",
        "[]",
        "{}",
        '{"method": "subscription"}',
        '{"method": "subscription", "params": {}}',
    ],
)
async def test_unknown_message_emits_error(stream, message: str) -> None:
    async def push(ws: ServerConnection) -> None:
        await ws.send(message)
        await ws.wait_closed()

    async with stream(push) as client:
        events = Recorder(client)
        await client.connect()

        assert await events.next() == ("open",)
        event, error = await events.next()
        assert event == "error"
        assert isinstance(error, ValueError)
        assert client.state == "connected"


@pytest.mark.parametrize(
    ("server_code", "close_event"),
    [
        (1000, ("close", 1000, "bye")),
        (1001, ("close", 1001, "bye")),
        (1011, ("close", 1011, "bye")),
        (4001, ("close", 4001, "bye")),
    ],
)
async def test_reconnects_when_the_server_closes(
    stream, server_code: int, close_event: tuple[object, ...]
) -> None:
    async with stream(_first_connection(_close_with(server_code))) as client:
        events = Recorder(client)
        await client.connect()

        assert await events.next() == ("open",)
        assert await events.next() == close_event
        assert await events.next() == ("open",)
        assert await events.next() == ("reconnected", {"attempts": 1})
        assert client.state == "connected"


async def test_attempts_restart_after_a_successful_reconnect(stream) -> None:
    connections = 0

    async def drop_twice(ws: ServerConnection) -> None:
        nonlocal connections
        connections += 1
        await (ws.close(1011) if connections <= 2 else ws.wait_closed())

    async with stream(drop_twice) as client:
        events = Recorder(client)
        await client.connect()
        assert await events.next() == ("open",)
        for _ in range(2):
            assert (await events.next())[0] == "close"
            assert await events.next() == ("open",)
            assert await events.next() == ("reconnected", {"attempts": 1})


async def test_close_cancels_a_pending_reconnect(stream) -> None:
    async with stream(_close_with(1011), reconnect_interval=0.05) as client:
        events = Recorder(client)
        await client.connect()
        assert await events.next() == ("open",)
        assert (await events.next())[0] == "close"
        await asyncio.sleep(0)
        assert client.state == "reconnecting"

        await client.close()

        await events.assert_quiet()
        assert client.state == "disconnected"


async def test_dropped_connection_rejects_pending_requests(stream) -> None:
    async def drop(ws: ServerConnection) -> None:
        await ws.recv()
        ws.transport.abort()

    async with stream(drop, reconnect_enabled=False) as client:
        events = Recorder(client)
        await client.connect()
        with pytest.raises(StreamDisconnectedError):
            await client.public.ping()

        assert await events.next() == ("open",)
        assert await events.next() == ("close", 1006, "")
        await events.assert_quiet()
        assert client.state == "disconnected"


async def test_gives_up_after_max_reconnect_attempts(
    stream, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with stream(_stay_open, max_reconnect_attempts=2) as client:
        events = Recorder(client)
        await client.connect()
        assert await events.next() == ("open",)

        monkeypatch.setattr(client._instance, "_url", "ws://127.0.0.1:1")
        assert client._instance._ws is not None
        client._instance._ws.transport.abort()

        assert (await events.next())[0] == "close"
        for _ in range(2):
            event, error = await events.next()
            assert event == "error"
            assert isinstance(error, OSError)
        event, error = await events.next()
        assert event == "error"
        assert isinstance(error, ReconnectFailedError)
        assert error.attempts == 2
        assert client.state == "disconnected"


async def test_listener_can_close_after_giving_up(stream) -> None:
    closed = asyncio.Event()

    async with stream(_close_with(1011), max_reconnect_attempts=0) as client:

        async def close_on_give_up(error: BaseException) -> None:
            assert isinstance(error, ReconnectFailedError)
            await client.close()
            await asyncio.sleep(0)
            closed.set()

        client.on("error", close_on_give_up)
        await client.connect()
        await asyncio.wait_for(closed.wait(), timeout=2)

    assert client.state == "disconnected"


async def test_failed_first_connect_raises_without_reconnecting(stream) -> None:
    async with stream(_stay_open) as client:
        client._instance._url = "ws://127.0.0.1:1"
        events = Recorder(client)
        with pytest.raises(OSError):
            await client.connect()

        assert (await events.next())[0] == "error"
        await events.assert_quiet()
        assert client.state == "disconnected"


async def test_close_does_not_reconnect(stream) -> None:
    async with stream(_stay_open) as client:
        events = Recorder(client)
        await client.connect()
        await client.close()

        assert await events.next() == ("open",)
        assert await events.next() == ("close", 1000, "")
        await events.assert_quiet()
        assert client.state == "disconnected"


async def test_connect_again_after_close(stream) -> None:
    async with stream(_pong) as client:
        await client.connect()
        await client.close()
        await client.connect()

        assert await client.public.ping() == "pong"
