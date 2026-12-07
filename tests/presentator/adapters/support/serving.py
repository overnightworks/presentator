"""One owned peer that serves an app on a socket the test binds and stops with it."""

from __future__ import annotations

import asyncio
import re
import socket
import threading
from contextlib import (
    AbstractAsyncContextManager,
    asynccontextmanager,
    contextmanager,
    suppress,
)
from dataclasses import dataclass
from typing import TYPE_CHECKING, override

import uvicorn
from wsproto.utilities import LocalProtocolError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator

    from fastapi import FastAPI

type Served = Callable[[], AbstractAsyncContextManager[str]]


def loopback_listener() -> socket.socket:
    """Bind a loopback TCP socket on a port the system picks."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    return listener


def origin_of(listener: socket.socket) -> str:
    """The origin a client reaches this listener at."""
    host, port = listener.getsockname()
    return f"http://{host}:{port}"


class _AnnouncingServer(uvicorn.Server):
    """A uvicorn server that says when it has started, so a stop never beats it."""

    started_up: asyncio.Event

    @override
    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        self.started_up.set()


class Serving:
    """Serve ``app`` on a bound ``listener`` for the length of an ``async with``."""

    def __init__(self, app: FastAPI, listener: socket.socket) -> None:
        """Hold the app and the socket it will serve on."""
        self._app = app
        self._listener = listener
        self._server: _AnnouncingServer | None = None
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> None:
        """Start serving, and return once the socket is accepting."""
        self._listener.listen()
        self._listener.settimeout(0.0)
        server = _AnnouncingServer(
            uvicorn.Config(
                self._app, log_level="error", proxy_headers=False, ws="wsproto"
            ),
        )
        server.started_up = asyncio.Event()
        self._server = server
        self._task = asyncio.create_task(server.serve(sockets=[self._listener]))
        await asyncio.wait(
            [self._task, asyncio.create_task(server.started_up.wait())],
            return_when=asyncio.FIRST_COMPLETED,
        )

    async def __aexit__(self, *_error: object) -> None:
        """Stop serving."""
        assert self._server is not None
        assert self._task is not None
        # Uvicorn closes a connection whose peer already left, which wsproto refuses.
        with suppress(LocalProtocolError):
            await self._server.shutdown(sockets=[self._listener])
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task


@asynccontextmanager
async def a_loopback_server(app: FastAPI) -> AsyncGenerator[str]:
    """Serve `app` on a loopback port for the block; yield its origin."""
    listener = loopback_listener()
    origin = origin_of(listener)
    async with Serving(app, listener):
        yield origin


@contextmanager
def a_served_origin(serving: Served) -> Generator[str]:
    """Run `serving` from a thread of its own, for a caller with a loop of its own."""
    ready = threading.Event()
    served: list[str] = []
    failed: list[BaseException] = []
    stops: list[Callable[[], object]] = []

    async def serve() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        stops.append(lambda: loop.call_soon_threadsafe(stop.set))
        async with serving() as origin:
            served.append(origin)
            ready.set()
            await stop.wait()

    def run() -> None:
        try:
            asyncio.run(serve())
        except BaseException as error:
            failed.append(error)
            ready.set()
            raise

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    ready.wait(10)
    try:
        assert served, failed
        yield served[0]
    finally:
        stops[0]()
        thread.join(10)


def _content_length_of(head: bytes) -> int:
    matched = re.search(rb"content-length: *(\d+)", head, re.IGNORECASE)
    return int(matched[1]) if matched else 0


@dataclass(frozen=True, slots=True)
class RawPeer:
    """Answers whatever bytes a scenario gives on every connection, then closes."""

    answer: bytes

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        # The whole request is read first, so closing cannot reset the client's
        # socket before it has taken the answer.
        head = await reader.readuntil(b"\r\n\r\n")
        await reader.readexactly(_content_length_of(head))
        writer.write(self.answer)
        await writer.drain()
        writer.close()

    @asynccontextmanager
    async def serving(self) -> AsyncGenerator[str]:
        """Serve for the block; yield the origin a client reaches it at."""
        listener = loopback_listener()
        origin = origin_of(listener)
        listener.listen()
        listener.settimeout(0.0)
        server = await asyncio.start_server(self._serve, sock=listener)
        async with server:
            yield origin


@asynccontextmanager
async def nobody_listens() -> AsyncGenerator[str]:
    """Yield an origin nothing listens on, in a server's place."""
    yield a_closed_port_origin()


@asynccontextmanager
async def never_answers() -> AsyncGenerator[str]:
    """Yield an origin that takes connections and requests and never answers."""

    async def hold(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Reading to the end lets the server close once the client has gone.
        await reader.read()
        writer.close()

    listener = loopback_listener()
    origin = origin_of(listener)
    listener.listen()
    listener.settimeout(0.0)
    server = await asyncio.start_server(hold, sock=listener)
    async with server:
        yield origin


def a_closed_port_origin() -> str:
    """An origin nothing listens on."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        host, port = probe.getsockname()
    return f"http://{host}:{port}"
