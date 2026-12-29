"""Internal stream-v1 transport — not part of public API.

Mirrors the role of `rest_v3._internal.BaseClient`: the low-level transport
that grouped client classes delegate to.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import secrets
from collections.abc import Awaitable, Callable
from types import UnionType
from typing import Any, cast

import orjson
import websockets
from websockets.asyncio.client import ClientConnection

from .models import (
    ConnectionState,
    JsonRpcResponseFrame,
    ReconnectFailedError,
    StreamClientConfig,
    StreamDisconnectedError,
    StreamRequestTimeoutError,
    StreamRpcError,
)
from .utils import get_websocket_url, parse_payload

REQUEST_TIMEOUT_MS = 10_000

Listener = Callable[..., object | Awaitable[object]]


def _is_cancelled() -> bool:
    """Whether the current task is cancelled, and not only one that it awaits."""
    task = asyncio.current_task()
    return task is None or task.cancelling() > 0


class StreamInstance:
    """Low-level WebSocket transport for stream-v1.

    Responsibilities:
    - Connection state machine (disconnected/connecting/connected/reconnecting)
    - JSON-RPC 2.0 request/response correlation with per-request timeout
    - Subscription event dispatch via `on(topic, listener)`
    - Lifecycle events: `open`, `close`, `error`, `reconnected`
    - Auto-reconnect with attempt counter and `ReconnectFailedError`

    Like `rest_v3._internal.BaseClient`, this is not a public class — use
    `StreamClient` from `lnmarkets_sdk.stream.v1.client`.
    """

    def __init__(self, config: StreamClientConfig | None = None) -> None:
        if config is None:
            config = StreamClientConfig()
        self._config = config
        env_url = os.environ.get("STREAM_V1_API_URL")
        self._url = env_url or get_websocket_url(config.network, config.hostname)

        self._ws: ClientConnection | None = None
        # Tasks that close() waits for.
        self._closing: set[asyncio.Task[Any]] = set()
        # The handshake in progress. close() clears it to take it over.
        self._handshake: asyncio.Task[ClientConnection] | None = None
        # Set once connect() succeeds, so a failed one leaves the last session to
        # reconnect. Cleared by close(). A receive loop from another session must not
        # reconnect.
        self._session: object | None = None
        self._state: ConnectionState = "disconnected"
        self._reconnect_task: asyncio.Task[None] | None = None
        self._receive_task: asyncio.Task[None] | None = None
        self._reconnect_attempts = 0
        self._pending: dict[str, asyncio.Future[object]] = {}
        self._listeners: dict[str, list[Listener]] = {}

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    @property
    def state(self) -> ConnectionState:
        return self._state

    async def __aenter__(self) -> StreamInstance:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def connect(self) -> None:
        if self._state != "disconnected":
            msg = f"Cannot connect(): state is '{self._state}'"
            raise RuntimeError(msg)
        await self._open_websocket(object(), is_reconnect=False)

    async def close(self) -> None:
        self._stop()
        if self._closing:
            await asyncio.wait(self._closing)

    # ------------------------------------------------------------------
    # JSON-RPC request
    # ------------------------------------------------------------------

    async def request[T](
        self,
        method: str,
        params: Any | None = None,
        response_model: type[T] | UnionType | None = None,
    ) -> T:
        """Send a JSON-RPC request, await its result, optionally validate."""
        if self._state != "connected" or self._ws is None:
            raise StreamDisconnectedError("request")

        request_id = secrets.token_hex(8)
        loop = asyncio.get_running_loop()
        future: asyncio.Future[object] = loop.create_future()
        self._pending[request_id] = future

        frame: dict[str, object] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            frame["params"] = params

        try:
            await self._ws.send(orjson.dumps(frame).decode("utf-8"))
        except Exception:
            self._pending.pop(request_id, None)
            raise

        try:
            result = await asyncio.wait_for(future, timeout=REQUEST_TIMEOUT_MS / 1000)
        except TimeoutError:
            self._pending.pop(request_id, None)
            raise StreamRequestTimeoutError(method) from None

        return parse_payload(result, response_model)

    # ------------------------------------------------------------------
    # Event emitter
    # ------------------------------------------------------------------

    def on(self, event: str, listener: Listener) -> None:
        self._listeners.setdefault(event, []).append(listener)

    def off(self, event: str, listener: Listener) -> None:
        listeners = self._listeners.get(event)
        if listeners and listener in listeners:
            listeners.remove(listener)
            if not listeners:
                del self._listeners[event]

    def remove_all_listeners(self, event: str | None = None) -> None:
        if event is None:
            self._listeners.clear()
        else:
            self._listeners.pop(event, None)

    async def _emit(self, event: str, *args: object) -> None:
        for listener in list(self._listeners.get(event, [])):
            try:
                result = listener(*args)
                if inspect.isawaitable(result):
                    await result
            except (Exception, asyncio.CancelledError) as error:
                if isinstance(error, asyncio.CancelledError) and _is_cancelled():
                    raise
                if event != "error":
                    await self._emit("error", error)

    # ------------------------------------------------------------------
    # Internal: WebSocket lifecycle
    # ------------------------------------------------------------------

    async def _open_websocket(self, session: object, *, is_reconnect: bool) -> None:
        self._state = "reconnecting" if is_reconnect else "connecting"
        handshake = asyncio.ensure_future(websockets.connect(self._url))
        self._handshake = handshake
        try:
            ws = await handshake
        except asyncio.CancelledError:
            if self._handshake is handshake:
                self._abandon_handshake()
                self._state = "disconnected"
            elif not _is_cancelled():
                raise StreamDisconnectedError("connect") from None
            raise
        except Exception as error:
            if self._handshake is not handshake:
                raise StreamDisconnectedError("connect") from error
            self._handshake = None
            self._state = "disconnected"
            await self._emit("error", error)
            # Only continue auto-reconnect chain on retry failures.
            # Initial connect() failure must not leave an orphan reconnect task.
            if is_reconnect:
                await self._schedule_reconnect(session)
            raise
        if self._handshake is not handshake:
            raise StreamDisconnectedError("connect")

        self._handshake = None
        self._session = session
        self._ws = ws
        attempts = self._reconnect_attempts
        self._state = "connected"
        self._reconnect_attempts = 0

        self._receive_task = asyncio.create_task(self._receive_loop(ws, session))
        try:
            await self._emit("open")
            if is_reconnect and self._ws is ws:
                await self._emit("reconnected", {"attempts": attempts})
        except asyncio.CancelledError:
            if self._session is session:
                self._session = None
                # A newer connect() may be in progress: leave it alone.
                if self.state != "connecting":
                    self._stop()
            raise

    def _stop(self) -> None:
        """End the session and whatever it is doing. `_closing` holds what remains."""
        self._session = None
        # In any other state, this task may be running the listener that called close().
        if self._state == "reconnecting" and self._reconnect_task is not None:
            self._reconnect_task.cancel()
            self._wait_on_close(self._reconnect_task)
        self._abandon_handshake()
        # The receive loop then leaves the state alone, which may belong to a new
        # connection by the time the loop ends.
        self._drop_connection()

    def _abandon_handshake(self) -> None:
        handshake, self._handshake = self._handshake, None
        if handshake is None:
            return
        if handshake.cancel():
            self._wait_on_close(handshake)
        elif not handshake.cancelled() and handshake.exception() is None:
            self._start_closing(handshake.result())

    def _start_closing(self, ws: ClientConnection) -> None:
        """Close in a task, so that cancelling the caller does not leave it open."""
        self._wait_on_close(asyncio.create_task(ws.close()))

    def _wait_on_close(self, task: asyncio.Task[Any]) -> None:
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def _drop_connection(self) -> None:
        """Close the current connection, if any, and fail its pending requests."""
        ws, self._ws = self._ws, None
        self._state = "disconnected"
        for future in self._pending.values():
            if not future.done():
                future.set_exception(StreamDisconnectedError("pending request"))
        self._pending.clear()
        if ws is not None:
            self._start_closing(ws)

    async def _receive_loop(self, ws: ClientConnection, session: object) -> None:
        try:
            async for raw in ws:
                # orjson.loads accepts both str and bytes — skip decode hop.
                await self._on_message(raw)
        except websockets.ConnectionClosed:
            pass  # reported below, like a normal close, which ends the loop
        except asyncio.CancelledError:
            # The event loop may be shutting down: do not wait for a close handshake.
            ws.transport.abort()
            await ws.wait_closed()
            raise
        except Exception as error:
            await self._emit("error", error)
        finally:
            dropped = self._ws is ws
            if dropped:
                self._drop_connection()
            await self._emit("close", ws.close_code or 1006, ws.close_reason or "")
            if dropped:
                await self._schedule_reconnect(session)

    async def _on_message(self, payload: str | bytes) -> None:
        try:
            parsed = orjson.loads(payload)
        except orjson.JSONDecodeError as error:
            await self._emit("error", ValueError(f"Malformed message: {error}"))
            return

        if not isinstance(parsed, dict):
            await self._emit("error", ValueError("Unknown JSON-RPC frame"))
            return
        frame = cast(dict[str, object], parsed)

        # Subscription frames are hot path — skip pydantic, use dict access.
        # Frame shape: {"jsonrpc":"2.0","method":"subscription","params":{"topic":str,"data":...}}
        if frame.get("method") == "subscription":
            params = frame.get("params")
            if not isinstance(params, dict):
                await self._emit("error", ValueError("Malformed subscription frame"))
                return
            sub_params = cast(dict[str, object], params)
            topic = sub_params.get("topic")
            if not isinstance(topic, str):
                await self._emit(
                    "error", ValueError("Subscription frame missing topic")
                )
                return
            await self._emit(topic, sub_params.get("data"))
            return

        if isinstance(frame.get("id"), str):
            try:
                response = JsonRpcResponseFrame.model_validate(frame)
            except Exception as error:
                await self._emit("error", error)
                return
            future = self._pending.pop(response.id, None)
            if future is None or future.done():
                return
            if response.error is not None:
                future.set_exception(
                    StreamRpcError(
                        response.error.code,
                        response.error.message,
                        response.error.data,
                    )
                )
            else:
                future.set_result(response.result)
            return

        await self._emit("error", ValueError("Unknown JSON-RPC frame"))

    async def _schedule_reconnect(self, session: object) -> None:
        if not self._config.reconnect_enabled or _is_cancelled():
            return
        # A connect() in progress makes this reconnect needless, unless it fails.
        while self._handshake is not None:
            await asyncio.wait([self._handshake])
        # A listener may have called connect() or close().
        if self._session is not session:
            return
        if self._reconnect_attempts >= self._config.max_reconnect_attempts:
            self._reconnect_task = asyncio.create_task(
                self._emit("error", ReconnectFailedError(self._reconnect_attempts))
            )
            return
        self._state = "reconnecting"
        self._reconnect_task = asyncio.create_task(self._reconnect_after_delay(session))

    async def _reconnect_after_delay(self, session: object) -> None:
        try:
            await asyncio.sleep(self._config.reconnect_interval)
        except asyncio.CancelledError:
            return
        self._reconnect_attempts += 1
        # error already emitted; reconnect chain managed inside _open_websocket
        with contextlib.suppress(Exception):
            await self._open_websocket(session, is_reconnect=True)


__all__ = ["StreamInstance"]
