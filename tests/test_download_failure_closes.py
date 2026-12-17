"""A download that fails after the PLC started it closes the connection.

Once the PLC has acknowledged REQUEST_DOWNLOAD it drives the transfer, and
until it ends the PLC refuses every other job on that connection (0x8104). A
proxy corrupts the emulator's first DOWNLOAD_BLOCK request so the client's
download fails. The client must not leave the connection open with the PLC's
download still running (found by s7-lean's Transfer.tla, TransferBug.cfg).
"""

import socket
import struct
import threading
from collections.abc import Generator

import pytest

from snap7.async_client import AsyncClient
from snap7.client import Client
from snap7.error import S7Error
from snap7.server import Server
from snap7.type import SrvArea

from .conftest import get_free_tcp_port

pytestmark = pytest.mark.client


def _read_frame(sock: socket.socket) -> bytes:
    data = b""
    while len(data) < 4:
        chunk = sock.recv(4 - len(data))
        if not chunk:
            raise ConnectionError("closed")
        data += chunk
    length = struct.unpack(">H", data[2:4])[0]
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise ConnectionError("closed")
        data += chunk
    return data


def _is_fragment_request(frame: bytes) -> bool:
    # TPKT (4) and COTP DT (3), then the S7 job header (10 bytes) and the DOWNLOAD_BLOCK function 0x1B.
    s7 = frame[7:]
    return len(s7) > 10 and s7[0] == 0x32 and s7[1] == 0x01 and s7[10] == 0x1B


class _CorruptingProxy:
    """Forwards connections to the emulator and spoils the function byte of its first fragment request."""

    def __init__(self, target_port: int) -> None:
        self._target_port = target_port
        self.corrupted = False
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
            threading.Thread(target=self._up, args=(client, upstream), daemon=True).start()
            threading.Thread(target=self._down, args=(upstream, client), daemon=True).start()

    @staticmethod
    def _up(client: socket.socket, upstream: socket.socket) -> None:
        try:
            while data := client.recv(65536):
                upstream.sendall(data)
        except OSError:
            pass
        finally:
            try:
                upstream.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def _down(self, upstream: socket.socket, client: socket.socket) -> None:
        try:
            while True:
                frame = bytearray(_read_frame(upstream))
                if not self.corrupted and _is_fragment_request(bytes(frame)):
                    self.corrupted = True
                    frame[7 + 10] = 0x00
                client.sendall(frame)
        except (OSError, ConnectionError):
            pass
        finally:
            try:
                client.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def close(self) -> None:
        for sock in self._sockets:
            sock.close()


@pytest.fixture
def proxy() -> Generator[_CorruptingProxy]:
    port = get_free_tcp_port()
    server = Server()
    server.register_area(SrvArea.DB, 1, bytearray(64))
    server.start(tcp_port=port)
    p = _CorruptingProxy(port)
    yield p
    p.close()
    server.stop()
    server.destroy()


def test_failed_download_closes_the_connection(proxy: _CorruptingProxy) -> None:
    client = Client()
    client.connect("127.0.0.1", 0, 1, proxy.port)
    try:
        with pytest.raises(S7Error):
            client.download(bytearray(range(40)), 1)
        assert proxy.corrupted
        assert not client.get_connected()
        # A new connection has no download open, so the PLC answers again.
        client.disconnect()
        client.connect("127.0.0.1", 0, 1, proxy.port)
        assert client.db_read(1, 0, 4) == bytearray(4)
    finally:
        client.disconnect()


def test_failed_download_with_auto_reconnect_recovers(proxy: _CorruptingProxy) -> None:
    client = Client(auto_reconnect=True, max_retries=2, retry_delay=0.05)
    client.connect("127.0.0.1", 0, 1, proxy.port)
    try:
        with pytest.raises(S7Error):
            client.download(bytearray(range(40)), 1)
        assert client.db_read(1, 0, 4) == bytearray(4)
    finally:
        client.disconnect()


async def test_failed_async_download_closes_the_connection(proxy: _CorruptingProxy) -> None:
    client = AsyncClient()
    await client.connect("127.0.0.1", 0, 1, proxy.port)
    try:
        with pytest.raises(S7Error):
            await client.download(bytearray(range(40)), 1)
        assert proxy.corrupted
        assert not client.get_connected()
        await client.disconnect()
        await client.connect("127.0.0.1", 0, 1, proxy.port)
        assert await client.db_read(1, 0, 4) == bytearray(4)
    finally:
        await client.disconnect()
