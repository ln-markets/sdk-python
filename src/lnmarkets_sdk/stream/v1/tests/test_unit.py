"""Unit tests for the stream client, against a local WebSocket server."""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import pytest
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import InvalidStatus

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
REFUSED_URL = "ws://127.0.0.1:1"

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
        handler: Handler, process_request: object = None, **config: object
    ) -> AsyncIterator[StreamClient]:
        async with serve(
            handler, "127.0.0.1", 0, process_request=process_request
        ) as server:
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


async def _ignore_client(ws: ServerConnection) -> None:
    """Leave the client unanswered for a while, its close frame included."""
    ws.transport.pause_reading()
    await asyncio.sleep(0.3)
    ws.transport.resume_reading()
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

        monkeypatch.setattr(client._instance, "_url", REFUSED_URL)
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


async def test_gives_up_once_when_an_old_listener_still_runs(stream) -> None:
    connections: list[ServerConnection] = []
    dropped, gave_up, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    failures: list[BaseException] = []

    async def record(ws: ServerConnection) -> None:
        connections.append(ws)
        await ws.wait_closed()

    async def slow_listener(*_: object) -> None:
        client.off("close", slow_listener)
        dropped.set()
        await release.wait()

    def record_failure(error: BaseException) -> None:
        if isinstance(error, ReconnectFailedError):
            failures.append(error)
            gave_up.set()

    async with stream(record, max_reconnect_attempts=0) as client:
        client.on("close", slow_listener)
        client.on("error", record_failure)
        await client.connect()
        connections[0].transport.abort()
        await asyncio.wait_for(dropped.wait(), timeout=2)
        await client.connect()
        connections[1].transport.abort()
        await asyncio.wait_for(gave_up.wait(), timeout=2)
        release.set()
        await asyncio.sleep(0.1)

        assert len(failures) == 1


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
        client._instance._url = REFUSED_URL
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


@pytest.mark.parametrize("release_first", [False, True])
async def test_connect_again_while_a_listener_still_runs(
    stream, release_first: bool
) -> None:
    connections: list[ServerConnection] = []
    listening, release = asyncio.Event(), asyncio.Event()

    async def push(ws: ServerConnection) -> None:
        connections.append(ws)
        await ws.send(_event({}))
        await _pong(ws)

    async def slow_listener(_: object) -> None:
        listening.set()
        await release.wait()

    async with stream(push) as client:
        client.on(TOPIC, slow_listener)
        await client.connect()
        await asyncio.wait_for(listening.wait(), timeout=2)
        await client.close()
        client.off(TOPIC, slow_listener)
        connecting = asyncio.create_task(client.connect())
        if release_first:
            release.set()
        await connecting
        release.set()
        await asyncio.sleep(0.1)

        assert client.state == "connected"
        assert await client.public.ping() == "pong"
        assert len(connections) == 2

    for ws in connections:
        await asyncio.wait_for(ws.wait_closed(), timeout=2)


async def test_connect_inside_a_close_listener(stream) -> None:
    connections = 0

    async def drop_first(ws: ServerConnection) -> None:
        nonlocal connections
        connections += 1
        await (ws.close(1011) if connections == 1 else _pong(ws))

    reconnected = asyncio.Event()

    async with stream(drop_first) as client:

        async def connect_again(code: int, reason: str) -> None:
            client.off("close", connect_again)
            await client.connect()
            reconnected.set()

        client.on("close", connect_again)
        await client.connect()
        await asyncio.wait_for(reconnected.wait(), timeout=2)
        await asyncio.sleep(0.1)

        assert client.state == "connected"
        assert await client.public.ping() == "pong"
        assert connections == 2


@pytest.mark.parametrize("event", ["open", "reconnected"])
async def test_listener_can_close_after_a_reconnect(stream, event: str) -> None:
    finished = asyncio.Event()
    close_codes: list[int] = []
    reconnected: list[str] = []

    async with stream(_first_connection(_close_with(1011))) as client:
        client.on("close", lambda code, _: close_codes.append(code))
        await client.connect()

        async def close_client(*_: object) -> None:
            await client.close()
            await asyncio.sleep(0)
            finished.set()

        client.on(event, close_client)
        client.on("reconnected", lambda _: reconnected.append(client.state))
        await asyncio.wait_for(finished.wait(), timeout=2)
        await asyncio.sleep(0.1)

        assert close_codes == [1011, 1000]
        assert reconnected == ([] if event == "open" else ["disconnected"])
        assert client.state == "disconnected"


async def test_close_fails_pending_requests_at_once(stream) -> None:
    async with stream(_ignore_client) as client:
        await client.connect()
        request = asyncio.create_task(client.public.ping())
        await asyncio.sleep(0.01)
        closing = asyncio.create_task(client.close())

        with pytest.raises(StreamDisconnectedError):
            await asyncio.wait_for(request, timeout=0.1)
        assert not closing.done()

        await closing


@pytest.mark.parametrize("connect_again", [False, True])
@pytest.mark.parametrize("cancel_first", [False, True])
async def test_second_close_waits_for_the_connection(
    stream, cancel_first: bool, connect_again: bool
) -> None:
    async with stream(_first_connection(_ignore_client)) as client:
        await client.connect()
        first = asyncio.create_task(client.close())
        await asyncio.sleep(0.01)
        if cancel_first:
            first.cancel()
        if connect_again:
            await client.connect()
        second = asyncio.create_task(client.close())
        await asyncio.sleep(0.05)
        assert not second.done()

        await asyncio.wait_for(second, timeout=2)


@pytest.mark.parametrize("connect_again", [False, True])
async def test_close_during_the_handshake(stream, connect_again: bool) -> None:
    connections: list[ServerConnection] = []
    release = asyncio.Event()

    async def hold_handshake(*_: object) -> None:
        await release.wait()

    async def record(ws: ServerConnection) -> None:
        connections.append(ws)
        await _pong(ws)

    async with stream(record, process_request=hold_handshake) as client:
        events = Recorder(client)
        first = asyncio.create_task(client.connect())
        await asyncio.sleep(0.02)
        handshake = client._instance._handshake
        await client.close()
        assert handshake.done()
        second = asyncio.create_task(client.connect()) if connect_again else None

        with pytest.raises(StreamDisconnectedError):
            await asyncio.wait_for(first, timeout=0.1)
        await asyncio.sleep(0)
        assert client.state == ("connecting" if connect_again else "disconnected")
        release.set()
        if second is not None:
            await second
            assert await events.next() == ("open",)
            assert await client.public.ping() == "pong"
        await events.assert_quiet()
        assert client.state == ("connected" if connect_again else "disconnected")
        still_open = [ws for ws in connections if ws.close_code is None]
        assert len(still_open) == connect_again


async def _next_handshake_done(client: StreamClient) -> None:
    """Return before the client itself sees that its next handshake is done."""
    instance = client._instance
    previous = instance._handshake
    while instance._handshake is previous or not instance._handshake.done():  # noqa: ASYNC110
        await asyncio.sleep(0)


@pytest.mark.parametrize("accept", [False, True])
async def test_close_just_after_the_handshake(stream, accept: bool) -> None:
    connections: list[ServerConnection] = []

    def respond(ws: ServerConnection, _: object) -> object:
        return None if accept else ws.respond(503, "down")

    async def record(ws: ServerConnection) -> None:
        connections.append(ws)
        await ws.wait_closed()

    async with stream(record, process_request=respond) as client:
        events = Recorder(client)
        connecting = asyncio.create_task(client.connect())
        await _next_handshake_done(client)
        await client.close()
        assert [ws.close_code for ws in connections] == ([1000] if accept else [])

        with pytest.raises(StreamDisconnectedError):
            await asyncio.wait_for(connecting, timeout=2)
        await events.assert_quiet()
        assert client.state == "disconnected"


async def test_connect_cancelled_just_after_the_handshake(stream) -> None:
    connections: list[ServerConnection] = []

    async def record(ws: ServerConnection) -> None:
        connections.append(ws)
        await ws.wait_closed()

    async with stream(record) as client:
        connecting = asyncio.create_task(client.connect())
        await _next_handshake_done(client)
        connecting.cancel()
        await asyncio.wait([connecting])
        await client.close()

        assert connecting.cancelled()
        assert [ws.close_code for ws in connections] == [1000]


async def test_close_just_after_a_reconnect_handshake(stream) -> None:
    connections: list[ServerConnection] = []

    async def record(ws: ServerConnection) -> None:
        connections.append(ws)
        await (ws.close(1011) if len(connections) == 1 else ws.wait_closed())

    async with stream(record) as client:
        await client.connect()
        await _next_handshake_done(client)
        assert client.state == "reconnecting"
        await client.close()

        assert client._instance._reconnect_task.done()
        assert [ws.close_code for ws in connections] == [1011, 1000]
        assert client.state == "disconnected"


async def test_cancelled_reconnect_stops_even_if_a_listener_catches_it(stream) -> None:
    failed = asyncio.Event()

    async def catch_cancellation(_: BaseException) -> None:
        failed.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(1)

    async with stream(_close_with(1011)) as client:
        client.on("error", catch_cancellation)
        await client.connect()
        client._instance._url = REFUSED_URL
        await asyncio.wait_for(failed.wait(), timeout=2)
        failed.clear()
        client._instance._reconnect_task.cancel()
        await asyncio.sleep(0.1)

        assert not failed.is_set()
        assert client.state == "disconnected"


async def test_cancelled_connect_can_be_repeated(stream) -> None:
    release = asyncio.Event()

    async def hold_handshake(*_: object) -> None:
        await release.wait()

    async with stream(_pong, process_request=hold_handshake) as client:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(client.connect(), timeout=0.02)
        assert client.state == "disconnected"

        release.set()
        await client.connect()
        assert await client.public.ping() == "pong"


async def test_connect_cancelled_in_an_open_listener_can_be_repeated(stream) -> None:
    connections: list[ServerConnection] = []

    async def record(ws: ServerConnection) -> None:
        connections.append(ws)
        await _pong(ws)

    async def slow_listener() -> None:
        await asyncio.sleep(1)

    async with stream(record) as client:
        client.on("open", slow_listener)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(client.connect(), timeout=0.05)
        await asyncio.sleep(0.1)
        assert client.state == "disconnected"
        assert [ws.close_code for ws in connections] == [1000]

        client.off("open", slow_listener)
        await client.connect()
        assert await client.public.ping() == "pong"


@pytest.mark.parametrize("reconnected", [False, True])
async def test_connect_cancelled_after_a_drop_can_be_repeated(
    stream, reconnected: bool
) -> None:
    connections: list[ServerConnection] = []
    dropped, reopened = asyncio.Event(), asyncio.Event()

    async def record(ws: ServerConnection) -> None:
        connections.append(ws)
        await (ws.close(1011) if len(connections) == 1 else _pong(ws))

    async def slow_listener() -> None:
        client.off("open", slow_listener)
        client.on("open", reopened.set)
        await asyncio.sleep(1)

    interval = 0.01 if reconnected else 0.1
    async with stream(record, reconnect_interval=interval) as client:
        client.on("open", slow_listener)
        client.on("close", lambda *_: dropped.set())
        connecting = asyncio.create_task(client.connect())
        await asyncio.wait_for((reopened if reconnected else dropped).wait(), 2)
        await asyncio.sleep(0.01)
        assert client.state == ("connected" if reconnected else "reconnecting")
        connecting.cancel()
        await asyncio.wait([connecting])
        assert client.state == "disconnected"

        await client.connect()
        await asyncio.sleep(0.15)
        assert await client.public.ping() == "pong"
        still_open = [ws for ws in connections if ws.close_code is None]
        assert len(still_open) == 1


@pytest.mark.parametrize("accept", [False, True])
async def test_cancelling_an_old_connect_keeps_a_newer_handshake(
    stream, accept: bool
) -> None:
    dropped, connecting, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hold_second(ws: ServerConnection, _: object) -> object:
        if not dropped.is_set() or connecting.is_set():
            return None
        connecting.set()
        await release.wait()
        return None if accept else ws.respond(503, "down")

    async def slow_open_listener() -> None:
        client.off("open", slow_open_listener)
        await asyncio.sleep(1)

    async def slow_close_listener(*_: object) -> None:
        client.off("close", slow_close_listener)
        dropped.set()
        await release.wait()

    async with stream(
        _first_connection(_close_with(1011), _pong), process_request=hold_second
    ) as client:
        client.on("open", slow_open_listener)
        client.on("close", slow_close_listener)
        first = asyncio.create_task(client.connect())
        await asyncio.wait_for(dropped.wait(), timeout=2)
        second = asyncio.create_task(client.connect())
        await asyncio.wait_for(connecting.wait(), timeout=2)
        first.cancel()
        await asyncio.wait([first])
        release.set()
        await asyncio.wait([second])
        await asyncio.sleep(0.1)

        assert (second.exception() is None) == accept
        assert client.state == ("connected" if accept else "disconnected")


async def test_cancelling_an_old_connect_keeps_the_new_connection(stream) -> None:
    opened = asyncio.Event()

    async def slow_listener() -> None:
        opened.set()
        await asyncio.sleep(1)

    async with stream(_pong) as client:
        client.on("open", slow_listener)
        first = asyncio.create_task(client.connect())
        await asyncio.wait_for(opened.wait(), timeout=2)
        client.off("open", slow_listener)
        await client.close()
        await client.connect()
        first.cancel()
        await asyncio.wait([first])

        assert await client.public.ping() == "pong"


async def test_connect_cancelled_together_with_close_stays_cancelled(stream) -> None:
    async def hold_handshake(*_: object) -> None:
        await asyncio.sleep(0.1)

    async with stream(_pong, process_request=hold_handshake) as client:
        connecting = asyncio.create_task(client.connect())
        await asyncio.sleep(0.02)
        connecting.cancel()
        await client.close()
        await asyncio.wait([connecting])

        assert connecting.cancelled()


async def test_cancelling_an_old_handshake_keeps_the_new_connection(stream) -> None:
    handshakes = 0

    async def hold_first(*_: object) -> None:
        nonlocal handshakes
        handshakes += 1
        if handshakes == 1:
            await asyncio.sleep(0.1)

    async with stream(_pong, process_request=hold_first) as client:
        first = asyncio.create_task(client.connect())
        await asyncio.sleep(0.02)
        await client.close()
        await client.connect()
        first.cancel()
        await asyncio.wait([first])

        assert client.state == "connected"
        assert await client.public.ping() == "pong"


async def test_reconnected_is_not_emitted_for_a_newer_connection(stream) -> None:
    reopened, release = asyncio.Event(), asyncio.Event()

    async def slow_listener() -> None:
        reopened.set()
        await release.wait()

    async with stream(_first_connection(_close_with(1011))) as client:
        await client.connect()
        client.on("open", slow_listener)
        await asyncio.wait_for(reopened.wait(), timeout=2)
        client.off("open", slow_listener)
        await client.close()
        await client.connect()
        events = Recorder(client)
        release.set()

        await events.assert_quiet()


async def test_cancelled_receive_loop_closes_without_reconnecting(stream) -> None:
    connections: list[ServerConnection] = []

    async def record(ws: ServerConnection) -> None:
        connections.append(ws)
        await _pong(ws)

    async with stream(record) as client:
        await client.connect()
        await client.public.ping()
        client._instance._receive_task.cancel()
        await asyncio.wait_for(connections[0].wait_closed(), timeout=2)
        await asyncio.sleep(0.1)

        assert client.state == "disconnected"
        assert len(connections) == 1


async def test_cancelled_receive_loop_does_not_wait_for_the_server(stream) -> None:
    async with stream(_ignore_client) as client:
        await client.connect()
        await asyncio.sleep(0.02)
        receiving = client._instance._receive_task
        receiving.cancel()
        await asyncio.wait([receiving])

        await asyncio.wait_for(client.close(), timeout=0.1)


async def test_cancelled_reconnect_does_not_start_another(stream) -> None:
    handshakes = 0
    reconnecting = asyncio.Event()

    async def hold_reconnect(*_: object) -> None:
        nonlocal handshakes
        handshakes += 1
        if handshakes > 1:
            reconnecting.set()
            await asyncio.sleep(0.05)

    async with stream(_close_with(1011), process_request=hold_reconnect) as client:
        await client.connect()
        await asyncio.wait_for(reconnecting.wait(), timeout=2)
        client._instance._reconnect_task.cancel()
        await asyncio.sleep(0.1)

        assert client.state == "disconnected"
        assert handshakes == 2


async def test_connect_inside_an_error_listener(stream) -> None:
    connections = 0
    connected = asyncio.Event()

    async def drop_first(ws: ServerConnection) -> None:
        nonlocal connections
        connections += 1
        await (ws.close(1011) if connections == 1 else _pong(ws))

    async with stream(drop_first) as client:
        url = client._instance._url

        async def connect_again(_: BaseException) -> None:
            client.off("error", connect_again)
            client._instance._url = url
            await client.connect()
            connected.set()

        client.on("error", connect_again)
        await client.connect()
        client._instance._url = REFUSED_URL
        await asyncio.wait_for(connected.wait(), timeout=2)
        await asyncio.sleep(0.1)

        assert client.state == "connected"
        assert await client.public.ping() == "pong"
        assert connections == 2


async def test_manual_connect_is_not_a_reconnect(stream) -> None:
    async with stream(
        _first_connection(_close_with(1011)), max_reconnect_attempts=1
    ) as client:
        url = client._instance._url
        events = Recorder(client)
        await client.connect()
        client._instance._url = REFUSED_URL
        while not isinstance((await events.next())[-1], ReconnectFailedError):
            pass

        with pytest.raises(OSError):
            await client.connect()
        assert (await events.next())[0] == "error"
        await events.assert_quiet()

        client._instance._url = url
        await client.connect()
        assert await events.next() == ("open",)
        await events.assert_quiet()


async def test_old_listener_does_not_revive_a_failed_connect(stream) -> None:
    listening, release = asyncio.Event(), asyncio.Event()

    async def push(ws: ServerConnection) -> None:
        await ws.send(_event({}))
        await ws.wait_closed()

    async def slow_listener(_: object) -> None:
        listening.set()
        await release.wait()

    async with stream(push) as client:
        client.on(TOPIC, slow_listener)
        events = Recorder(client)
        await client.connect()
        assert await events.next() == ("open",)
        await asyncio.wait_for(listening.wait(), timeout=2)
        await client.close()
        client._instance._url = REFUSED_URL
        with pytest.raises(OSError):
            await client.connect()
        assert (await events.next())[0] == "error"
        release.set()

        assert await events.next() == ("close", 1000, "")
        await events.assert_quiet()
        assert client.state == "disconnected"


async def test_failed_connect_after_close_does_not_reconnect(stream) -> None:
    dropped, release = asyncio.Event(), asyncio.Event()

    async def slow_listener(*_: object) -> None:
        dropped.set()
        await release.wait()

    async with stream(_close_with(1011)) as client:
        client.on("close", slow_listener)
        await client.connect()
        await asyncio.wait_for(dropped.wait(), timeout=2)
        await client.close()
        client._instance._url = REFUSED_URL
        with pytest.raises(OSError):
            await client.connect()
        events = Recorder(client)
        release.set()

        await events.assert_quiet()
        assert client.state == "disconnected"


async def test_reconnects_when_connect_fails_inside_a_close_listener(stream) -> None:
    reconnected = asyncio.Event()

    async with stream(_first_connection(_close_with(1011), _pong)) as client:
        url = client._instance._url

        async def connect_again(*_: object) -> None:
            client.off("close", connect_again)
            client._instance._url = REFUSED_URL
            try:
                await client.connect()
            finally:
                client._instance._url = url

        client.on("close", connect_again)
        client.on("reconnected", lambda _: reconnected.set())
        await client.connect()
        await asyncio.wait_for(reconnected.wait(), timeout=2)

        assert await client.public.ping() == "pong"


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("event", ["close", "error"])
async def test_reconnects_when_connect_fails_after_a_slow_listener(
    stream, event: str, cancel: bool
) -> None:
    connections: list[ServerConnection] = []
    listening, release_listener = asyncio.Event(), asyncio.Event()
    connecting, refuse = asyncio.Event(), asyncio.Event()
    reconnected = asyncio.Event()

    async def record(ws: ServerConnection) -> None:
        connections.append(ws)
        await _pong(ws)

    async def hold_then_refuse(ws: ServerConnection, _: object) -> object:
        if not connections or refuse.is_set():
            return None
        connecting.set()
        await refuse.wait()
        return ws.respond(503, "down")

    async def slow_listener(*_: object) -> None:
        client.off(event, slow_listener)
        listening.set()
        await release_listener.wait()

    async with stream(record, process_request=hold_then_refuse) as client:
        url = client._instance._url
        client.on(event, slow_listener)
        client.on("reconnected", lambda _: reconnected.set())
        await client.connect()
        if event == "error":
            client._instance._url = REFUSED_URL
        connections[0].transport.abort()
        await asyncio.wait_for(listening.wait(), timeout=2)
        client._instance._url = url
        manual = asyncio.create_task(client.connect())
        await asyncio.wait_for(connecting.wait(), timeout=2)
        release_listener.set()
        await asyncio.sleep(0.02)
        if cancel:
            manual.cancel()
        refuse.set()
        await asyncio.wait([manual])
        assert manual.cancelled() or manual.exception() is not None

        await asyncio.wait_for(reconnected.wait(), timeout=2)
        assert await client.public.ping() == "pong"
        assert len(connections) == 2


async def test_reconnects_when_an_error_listener_fails_to_connect(stream) -> None:
    handshakes: list[str] = []
    dropped, reconnected = asyncio.Event(), asyncio.Event()

    async def refuse_two(ws: ServerConnection, _: object) -> object:
        handshakes.append("start")
        if handshakes.count("start") not in (2, 3):
            return None
        await asyncio.sleep(0.03)
        handshakes.append("refuse")
        return ws.respond(503, "down")

    async def slow_listener(*_: object) -> None:
        dropped.set()
        await asyncio.sleep(0.01)

    async def connect_again(_: BaseException) -> None:
        client.off("error", connect_again)
        await client.connect()

    async with stream(
        _first_connection(_close_with(1011), _pong), process_request=refuse_two
    ) as client:
        client.on("close", slow_listener)
        client.on("error", connect_again)
        client.on("reconnected", lambda _: reconnected.set())
        await client.connect()
        await asyncio.wait_for(dropped.wait(), timeout=2)
        with pytest.raises(InvalidStatus):
            await client.connect()

        await asyncio.wait_for(reconnected.wait(), timeout=2)
        assert await client.public.ping() == "pong"
        assert handshakes == ["start", *["start", "refuse"] * 2, "start"]


async def test_gives_up_when_an_error_listener_calls_connect(stream) -> None:
    failures: list[BaseException] = []
    gave_up = asyncio.Event()
    retrying = False

    async with stream(_close_with(1011), max_reconnect_attempts=2) as client:

        async def connect_again(error: BaseException) -> None:
            nonlocal retrying
            if isinstance(error, ReconnectFailedError):
                failures.append(error)
                gave_up.set()
            elif not retrying:
                retrying = True
                with contextlib.suppress(OSError):
                    await client.connect()
                retrying = False

        client.on("error", connect_again)
        await client.connect()
        client._instance._url = REFUSED_URL
        await asyncio.wait_for(gave_up.wait(), timeout=2)
        await asyncio.sleep(0.1)

        assert len(failures) == 1
        assert client.state == "disconnected"


async def test_slow_listeners_do_not_start_two_reconnects(stream) -> None:
    connections: list[ServerConnection] = []
    dropped, release_close = asyncio.Event(), asyncio.Event()
    failed, release_error = asyncio.Event(), asyncio.Event()

    async def record(ws: ServerConnection) -> None:
        connections.append(ws)
        await _pong(ws)

    async def slow_close_listener(*_: object) -> None:
        client.off("close", slow_close_listener)
        dropped.set()
        await release_close.wait()

    async def slow_error_listener(_: BaseException) -> None:
        failed.set()
        await release_error.wait()

    async with stream(record, reconnect_interval=0.05) as client:
        url = client._instance._url
        client.on("close", slow_close_listener)
        client.on("error", slow_error_listener)
        await client.connect()
        connections[0].transport.abort()
        await asyncio.wait_for(dropped.wait(), timeout=2)
        await client.connect()
        client._instance._url = REFUSED_URL
        connections[1].transport.abort()
        await asyncio.wait_for(failed.wait(), timeout=2)

        client._instance._url = url
        release_close.set()
        await asyncio.sleep(0.01)
        release_error.set()
        await asyncio.sleep(0.2)

        assert await client.public.ping() == "pong"
        assert len(connections) == 3


async def test_listener_that_awaits_a_cancelled_task(stream) -> None:
    async def push(ws: ServerConnection) -> None:
        await ws.send(_event({}))
        await _pong(ws)

    async def await_cancelled(_: object) -> None:
        task = asyncio.create_task(asyncio.sleep(1))
        task.cancel()
        await task

    async with stream(push) as client:
        client.on(TOPIC, await_cancelled)
        events = Recorder(client)
        await client.connect()

        assert await events.next() == ("open",)
        event, error = await events.next()
        assert event == "error"
        assert isinstance(error, asyncio.CancelledError)
        assert await client.public.ping() == "pong"


async def test_connect_again_after_close(stream) -> None:
    async with stream(_pong) as client:
        await client.connect()
        await client.close()
        await client.connect()

        assert await client.public.ping() == "pong"
