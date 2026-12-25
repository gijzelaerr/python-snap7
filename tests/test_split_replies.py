"""A PLC may split one S7 PDU over several COTP data TPDUs; only the last has the EOT bit set (ISO 8073)."""

import asyncio
import socket
import struct
import threading
from collections.abc import Callable
from typing import Any

import pytest

from snap7.async_client import AsyncClient, AsyncISOTCPConnection
from snap7.client import Client
from snap7.connection import MAX_TSDU_FRAGMENTS, MAX_TSDU_SIZE, ISOTCPConnection
from snap7.error import S7ConnectionError, S7TimeoutError
from snap7.server import Server, ServerISOConnection
from snap7.type import SrvArea

from .conftest import get_free_tcp_port

pytestmark = pytest.mark.client


def tpdu(data: bytes, last: bool) -> bytes:
    """One TPKT frame with one COTP data TPDU."""
    return struct.pack(">BBHBBB", 3, 0, len(data) + 7, 2, 0xF0, 0x80 if last else 0x00) + data


def send_quietly(sock: socket.socket, stream: bytes) -> None:
    try:
        sock.sendall(stream)
    except OSError:
        pass  # the receiver gave up on the stream


def receive_sync(stream: bytes, count: int = 1) -> tuple[list[bytes], ISOTCPConnection]:
    ours, peer = socket.socketpair()
    peer.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)  # as small as on macOS, on every platform
    with ours, peer:
        # From a thread: the stream can be larger than the socket buffers, which are small on macOS.
        threading.Thread(target=send_quietly, args=(peer, stream), daemon=True).start()
        conn = ISOTCPConnection("127.0.0.1")
        conn.socket = ours
        conn.connected = True
        conn.set_receive_timeout(0.2)
        try:
            return [conn.receive_data() for _ in range(count)], conn
        except Exception as e:
            e.connection = conn
            raise


def receive_async(stream: bytes, count: int = 1) -> tuple[list[bytes], AsyncISOTCPConnection]:
    async def run() -> tuple[list[bytes], AsyncISOTCPConnection]:
        conn = AsyncISOTCPConnection("127.0.0.1")
        conn._reader = asyncio.StreamReader()
        conn._reader.feed_data(stream)
        conn.connected = True
        conn.set_receive_timeout(0.2)
        try:
            return [await conn.receive_data() for _ in range(count)], conn
        except Exception as e:
            e.connection = conn
            raise

    return asyncio.run(run())


Receive = Callable[..., tuple[list[bytes], Any]]


@pytest.mark.parametrize("receive", [receive_sync, receive_async])
class TestReceiveData:
    def test_fragments_are_joined(self, receive: Receive) -> None:
        stream = tpdu(b"ab", False) + tpdu(b"", False) + tpdu(b"cd", True) + tpdu(b"next", True)
        received, conn = receive(stream, 2)
        assert received == [b"abcd", b"next"]
        assert conn.connected

    def test_missing_last_fragment_ends_the_connection(self, receive: Receive) -> None:
        with pytest.raises((S7ConnectionError, S7TimeoutError)) as error:
            receive(tpdu(b"ab", False))
        assert not error.value.connection.connected

    def test_invalid_later_fragment_ends_the_connection(self, receive: Receive) -> None:
        with pytest.raises(S7ConnectionError, match="Expected COTP DT") as error:
            receive(tpdu(b"ab", False) + struct.pack(">BBHBBB", 3, 0, 7, 2, 0xD0, 0x80))
        assert not error.value.connection.connected

    def test_size_is_limited(self, receive: Receive) -> None:
        part = bytes(MAX_TSDU_SIZE // 8)
        with pytest.raises(S7ConnectionError, match="exceeds") as error:
            receive(tpdu(part, False) * 9)
        assert not error.value.connection.connected

    def test_number_of_fragments_is_limited(self, receive: Receive) -> None:
        with pytest.raises(S7ConnectionError, match="exceeds") as error:
            receive(tpdu(b"", False) * (MAX_TSDU_FRAGMENTS + 1))
        assert not error.value.connection.connected


def split_send(self: ServerISOConnection, data: bytes) -> None:
    """Send a reply in TPDUs of at most 16 data bytes."""
    parts = [data[i : i + 16] for i in range(0, len(data), 16)]
    for i, part in enumerate(parts):
        self.socket.sendall(tpdu(part, i == len(parts) - 1))


def test_clients_read_from_a_plc_that_splits_its_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ServerISOConnection, "send_data", split_send)
    port = get_free_tcp_port()
    server = Server()
    server.register_area(SrvArea.DB, 1, bytearray(range(100)))
    server.start(tcp_port=port)

    async def read_async() -> bytearray:
        async with AsyncClient() as client:
            await client.connect("127.0.0.1", 0, 1, port)
            return await client.db_read(1, 0, 100)

    try:
        with Client() as client:
            client.connect("127.0.0.1", 0, 1, port)
            assert client.db_read(1, 0, 100) == bytearray(range(100))
        assert asyncio.run(read_async()) == bytearray(range(100))
    finally:
        server.stop()
        server.destroy()
