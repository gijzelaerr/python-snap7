"""auto_reconnect must not send a write again once the PLC may have carried it out.

A proxy between the client and the emulator drops the connection when the
emulator's acknowledgement of the first write comes back, after another party
has written the same byte. Sending the write again on the new connection would
undo that other write and still report success (found by s7-lean's Replay.tla).
"""

import socket
import struct
import threading
from collections.abc import Callable, Generator

import pytest

from snap7.client import Client
from snap7.error import S7ConnectionError
from snap7.server import Server
from snap7.type import SrvArea

from .conftest import get_free_tcp_port

pytestmark = pytest.mark.client


def _read_frame(sock: socket.socket) -> bytes:
    header = b""
    while len(header) < 4:
        chunk = sock.recv(4 - len(header))
        if not chunk:
            raise ConnectionError("closed")
        header += chunk
    length = struct.unpack(">H", header[2:4])[0]
    body = b""
    while len(body) < length - 4:
        chunk = sock.recv(length - 4 - len(body))
        if not chunk:
            raise ConnectionError("closed")
        body += chunk
    return header + body


def _is_write_ack(frame: bytes) -> bool:
    # TPKT (4) and COTP DT (3), then the S7 header: 0x32, ACK_DATA (0x03), function 0x05 at byte 12.
    s7 = frame[7:]
    return len(s7) > 12 and s7[0] == 0x32 and s7[1] == 0x03 and s7[12] == 0x05


class _AckDroppingProxy:
    """Forwards connections to the emulator and drops the first one carrying a write acknowledgement."""

    def __init__(self, target_port: int, on_drop: Callable[[], None]) -> None:
        self._target_port = target_port
        self._on_drop = on_drop
        self.dropped = False
        self.connections = 0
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
            self.connections += 1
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

    def _down(self, upstream: socket.socket, client: socket.socket) -> None:
        try:
            while True:
                frame = _read_frame(upstream)
                if not self.dropped and _is_write_ack(frame):
                    self.dropped = True
                    self._on_drop()
                    client.shutdown(socket.SHUT_RDWR)
                    client.close()
                    upstream.close()
                    return
                client.sendall(frame)
        except (OSError, ConnectionError):
            pass

    def close(self) -> None:
        for sock in self._sockets:
            sock.close()


@pytest.fixture
def emulator() -> Generator[tuple[int, bytearray]]:
    port = get_free_tcp_port()
    db = bytearray(4)
    server = Server()
    server.register_area(SrvArea.DB, 1, db)
    server.start(tcp_port=port)
    yield port, db
    server.stop()
    server.destroy()


def test_write_whose_ack_was_lost_is_not_sent_again(emulator: tuple[int, bytearray]) -> None:
    port, db = emulator

    def other_party_writes() -> None:
        other = Client()
        other.connect("127.0.0.1", 0, 1, port)
        other.db_write(1, 0, bytearray(b"O"))
        other.disconnect()

    proxy = _AckDroppingProxy(port, other_party_writes)
    client = Client(auto_reconnect=True, max_retries=2, retry_delay=0.05)
    client.connect("127.0.0.1", 0, 1, proxy.port)
    try:
        with pytest.raises(S7ConnectionError, match="not sent again"):
            client.db_write(1, 0, bytearray(b"C"))
        assert bytes(db[:1]) == b"O"
        # The connection was restored, so the next operation works.
        assert proxy.connections == 2
        assert client.db_read(1, 0, 1) == bytearray(b"O")
    finally:
        client.disconnect()
        proxy.close()


def test_read_whose_reply_was_lost_is_sent_again(emulator: tuple[int, bytearray]) -> None:
    port, db = emulator
    db[0] = 0x2A
    proxy = _AckDroppingProxy(port, lambda: None)
    proxy.dropped = True  # forward everything; drop the connection by hand below
    client = Client(auto_reconnect=True, max_retries=2, retry_delay=0.05)
    client.connect("127.0.0.1", 0, 1, proxy.port)
    try:
        if client.connection is not None and client.connection.socket is not None:
            client.connection.socket.shutdown(socket.SHUT_RDWR)
        assert client.db_read(1, 0, 1) == bytearray(b"\x2a")
    finally:
        client.disconnect()
        proxy.close()
