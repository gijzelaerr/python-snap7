"""The sync client matches each reply to the request it answers, also after a heartbeat probe or a failed parallel read."""

import struct
from collections.abc import Generator
from typing import cast

import pytest

from snap7.client import Client
from snap7.connection import ISOTCPConnection
from snap7.error import S7ProtocolError, S7TimeoutError
from snap7.server import Server
from snap7.type import SrvArea

from .conftest import get_free_tcp_port

pytestmark = pytest.mark.client


@pytest.fixture
def client() -> Generator[Client]:
    port = get_free_tcp_port()
    server = Server()
    server.register_area(SrvArea.DB, 1, bytearray(range(100)))
    server.start(tcp_port=port)
    client = Client()
    client.connect("127.0.0.1", 0, 1, port)
    cast(ISOTCPConnection, client.connection).set_receive_timeout(0.5)
    yield client
    client.disconnect()
    server.stop()
    server.destroy()


def read_requests(client: Client, count: int) -> list[tuple[int, bytes]]:
    return [(i, client.protocol.build_multi_read_request([(0x84, 1, i, 1)])) for i in range(count)]


def test_heartbeat_probe_between_building_and_sending(client: Client) -> None:
    """The heartbeat thread can use the connection after a request is built and before it is sent."""
    [(_, request)] = read_requests(client, 1)
    client._heartbeat_probe()
    response = client._send_receive(request)
    assert response["sequence"] == struct.unpack(">H", request[4:6])[0]


def test_error_reply_in_a_parallel_read_leaves_no_replies_behind(client: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    """The error is raised after the other replies are read, so the next request gets its own reply."""
    conn = cast(ISOTCPConnection, client.connection)
    receive = conn.receive_data
    replies = 0

    def refuse_first() -> bytes:
        nonlocal replies
        replies += 1
        reply = receive()
        return reply[:10] + b"\x81\x04" + reply[12:] if replies == 1 else reply

    monkeypatch.setattr(conn, "receive_data", refuse_first)
    with pytest.raises(S7ProtocolError, match="S7 protocol error"):
        client._send_receive_parallel(read_requests(client, 6))
    assert replies == 6
    assert client.db_read(1, 0, 4) == bytearray([0, 1, 2, 3])
    assert replies == 7


def test_timeout_in_a_parallel_read_ends_the_connection(client: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    """As after any other timeout: a late reply must not meet a later request."""
    conn = cast(ISOTCPConnection, client.connection)
    monkeypatch.setattr(conn, "data_available", lambda timeout=0.0: False)
    with pytest.raises(S7TimeoutError):
        client._send_receive_parallel(read_requests(client, 6))
    assert not conn.connected
