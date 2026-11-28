"""Parameter.RecvTimeout sets how long the client waits for a reply.

A proxy between the client and the emulator holds the emulator's replies back
for a while, as a slow link or a busy PLC does.
"""

import asyncio
import socket
import threading
import time
from collections.abc import Generator

import pytest

from snap7.async_client import AsyncClient
from snap7.client import Client
from snap7.error import S7TimeoutError
from snap7.server import Server
from snap7.type import Parameter, SrvArea

from .conftest import get_free_tcp_port

pytestmark = pytest.mark.client

REPLY_DELAY = 0.6  # seconds


class _DelayingProxy:
    """Forwards one client connection to the emulator, holding replies back while ``delay`` is set."""

    def __init__(self, target_port: int) -> None:
        self.delay = 0.0
        self._target_port = target_port
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._sockets: list[socket.socket] = [self._listener]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            upstream = socket.create_connection(("127.0.0.1", self._target_port))
            self._sockets += [client, upstream]
            threading.Thread(target=self._pipe, args=(client, upstream, False), daemon=True).start()
            threading.Thread(target=self._pipe, args=(upstream, client, True), daemon=True).start()

    def _pipe(self, source: socket.socket, sink: socket.socket, is_reply: bool) -> None:
        try:
            while data := source.recv(65536):
                if is_reply and self.delay:
                    time.sleep(self.delay)
                sink.sendall(data)
        except OSError:
            pass

    def close(self) -> None:
        for sock in self._sockets:
            sock.close()


@pytest.fixture(scope="module")
def emulator() -> Generator[int]:
    port = get_free_tcp_port()
    server = Server()
    server.register_area(SrvArea.DB, 1, bytearray(range(16)))
    server.start(tcp_port=port)
    yield port
    server.stop()
    server.destroy()


@pytest.fixture
def proxy(emulator: int) -> Generator[_DelayingProxy]:
    p = _DelayingProxy(emulator)
    yield p
    p.close()


def test_default_matches_the_reply_wait() -> None:
    assert Client().get_param(Parameter.RecvTimeout) == 5000
    assert AsyncClient().get_param(Parameter.RecvTimeout) == 5000


@pytest.mark.parametrize("value", [0, -1])
def test_a_non_positive_timeout_is_refused(value: int) -> None:
    with pytest.raises(ValueError):
        Client().set_param(Parameter.RecvTimeout, value)


def test_set_before_connecting_limits_the_reply_wait(proxy: _DelayingProxy) -> None:
    client = Client()
    client.set_param(Parameter.RecvTimeout, 200)
    client.connect("127.0.0.1", 0, 1, proxy.port)
    try:
        proxy.delay = REPLY_DELAY
        start = time.monotonic()
        with pytest.raises(S7TimeoutError):
            client.db_read(1, 0, 4)
        assert time.monotonic() - start < REPLY_DELAY
    finally:
        client.disconnect()


def test_set_while_connected_limits_the_next_reply_wait(proxy: _DelayingProxy) -> None:
    client = Client()
    client.connect("127.0.0.1", 0, 1, proxy.port)
    try:
        client.set_param(Parameter.RecvTimeout, 200)
        proxy.delay = REPLY_DELAY
        with pytest.raises(S7TimeoutError):
            client.db_read(1, 0, 4)
    finally:
        client.disconnect()


def test_a_long_enough_timeout_waits_for_a_late_reply(proxy: _DelayingProxy) -> None:
    client = Client()
    client.set_param(Parameter.RecvTimeout, 3000)
    client.connect("127.0.0.1", 0, 1, proxy.port)
    try:
        proxy.delay = REPLY_DELAY
        assert client.db_read(1, 0, 4) == bytearray([0, 1, 2, 3])
    finally:
        client.disconnect()


def test_auto_reconnect_keeps_the_timeout(proxy: _DelayingProxy) -> None:
    client = Client(auto_reconnect=True, max_retries=3, retry_delay=0.1)
    client.set_param(Parameter.RecvTimeout, 200)
    client.connect("127.0.0.1", 0, 1, proxy.port)
    try:
        proxy.delay = REPLY_DELAY
        with pytest.raises(S7TimeoutError):
            client.db_read(1, 0, 4)
        proxy.delay = 0
        time.sleep(REPLY_DELAY)  # let the late reply reach the old connection
        assert client.db_read(1, 0, 4) == bytearray([0, 1, 2, 3])
        assert client.connection is not None and client.connection.timeout == 0.2
    finally:
        client.disconnect()


async def test_async_set_before_connecting_limits_the_reply_wait(proxy: _DelayingProxy) -> None:
    client = AsyncClient()
    client.set_param(Parameter.RecvTimeout, 200)
    await client.connect("127.0.0.1", 0, 1, proxy.port)
    try:
        proxy.delay = REPLY_DELAY
        start = asyncio.get_running_loop().time()
        with pytest.raises(S7TimeoutError):
            await client.db_read(1, 0, 4)
        assert asyncio.get_running_loop().time() - start < REPLY_DELAY
    finally:
        await client.disconnect()


async def test_async_set_while_connected_limits_the_next_reply_wait(proxy: _DelayingProxy) -> None:
    client = AsyncClient()
    await client.connect("127.0.0.1", 0, 1, proxy.port)
    try:
        client.set_param(Parameter.RecvTimeout, 200)
        proxy.delay = REPLY_DELAY
        with pytest.raises(S7TimeoutError):
            await client.db_read(1, 0, 4)
    finally:
        await client.disconnect()
