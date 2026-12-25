"""Tests for S7 routing support (multi-subnet PLC access).

A routed Connection Request carries the target's S7 subnet ID and address inside 28-byte
calling and called TSAPs, as libnodave's ``_daveConnectPLCTCP`` builds them (its ``b4R2``
request). Until 3.x python-snap7 sent them as COTP parameters 0xC6 and 0xC7 instead, which
ISO 8073 defines as additional option selection and alternative protocol classes, and sent no
target address at all.
"""

import struct
from ctypes import c_char

import pytest

from snap7.client import Client
from snap7.connection import ISOTCPConnection, build_routing_tsaps, parse_subnet_id, routing_address
from snap7.server import Server
from snap7.type import SrvArea

from .conftest import get_free_tcp_port

ROUTING_TEST_PORT = 11102


def parse_params(pdu: bytes) -> dict[int, bytes]:
    params: dict[int, bytes] = {}
    offset = 7
    while offset + 2 <= len(pdu):
        code, length = pdu[offset], pdu[offset + 1]
        params[code] = pdu[offset + 2 : offset + 2 + length]
        offset += 2 + length
    assert offset == len(pdu)
    return params


@pytest.mark.routing
class TestRoutingArguments:
    def test_subnet_id_text(self) -> None:
        assert parse_subnet_id("0152-0013") == (0x0152, 0x0013)
        assert parse_subnet_id(" 52 - 1a ") == (0x0052, 0x001A)

    def test_subnet_id_int(self) -> None:
        assert parse_subnet_id(0x01520013) == (0x0152, 0x0013)
        assert parse_subnet_id(0x0001) == (0, 1)

    @pytest.mark.parametrize("subnet", ["0152", "0152-00133", "x-1", -1, 0x1_0000_0000])
    def test_bad_subnet_id(self, subnet: object) -> None:
        with pytest.raises(ValueError):
            parse_subnet_id(subnet)  # type: ignore[arg-type]

    def test_addresses(self) -> None:
        assert routing_address(2) == b"\x02"
        assert routing_address("192.168.10.7") == bytes([192, 168, 10, 7])
        assert routing_address(b"\x01\x02") == b"\x01\x02"

    @pytest.mark.parametrize("address", [128, -1, "192.168.10", "host.example", b"", bytes(17)])
    def test_bad_addresses(self, address: object) -> None:
        with pytest.raises(ValueError):
            routing_address(address)  # type: ignore[arg-type]

    def test_bool_address_refused(self) -> None:
        with pytest.raises(TypeError):
            routing_address(True)


@pytest.mark.routing
class TestRoutedConnectionRequest:
    def test_libnodave_layout_mpi(self) -> None:
        """Byte for byte the request libnodave sends for subnet 0152-0013, MPI address 1, PG, rack 0 slot 2."""
        conn = ISOTCPConnection("127.0.0.1", local_tsap=0x0100, remote_tsap=0x0102)
        conn.set_routing("0152-0013", dest_rack=0, dest_slot=2, dest_address=1)
        expected = bytes(
            [69, 0xE0, 0x00, 0x00, 0x00, 0x01, 0x00]
            + [0xC1, 28, 1, 0, 0, 2] + [0] * 22 + [0x01, 0x00]
            + [0xC2, 28, 1, 6, 1, 2, 0x01, 0x52, 0x00, 0x00, 0x00, 0x13, 0x01] + [0] * 15 + [0x01, 0x02]
            + [0xC0, 1, 0x0A]
        )  # fmt: skip
        assert conn._build_cotp_cr() == expected

    def test_ip_target_and_connection_type(self) -> None:
        conn = ISOTCPConnection("127.0.0.1")
        conn.set_routing(0x00260011, dest_rack=1, dest_slot=3, dest_address="10.0.0.5", connection_type=3)
        params = parse_params(conn._build_cotp_cr())
        called = params[ISOTCPConnection.COTP_PARAM_CALLED_TSAP]
        assert len(called) == 28
        assert called[:4] == bytes([1, 6, 4, 2])
        assert called[4:10] == bytes([0x00, 0x26, 0x00, 0x00, 0x00, 0x11])
        assert called[10:26] == bytes([10, 0, 0, 5]) + bytes(12)
        assert struct.unpack(">H", called[26:])[0] == 0x0300 | (1 << 5) | 3

    def test_no_iso_option_parameters(self) -> None:
        """Routing must not use ISO 8073's 0xC6 (option selection) or 0xC7 (protocol classes)."""
        conn = ISOTCPConnection("127.0.0.1")
        conn.set_routing("0001-0002", 0, 2, 4)
        params = parse_params(conn._build_cotp_cr())
        assert set(params) == {0xC0, 0xC1, 0xC2}

    def test_standard_cr_unchanged(self) -> None:
        conn = ISOTCPConnection("127.0.0.1", local_tsap=0x0100, remote_tsap=0x0102)
        assert conn._build_cotp_cr() == bytes([17, 0xE0, 0, 0, 0, 1, 0, 0xC1, 2, 0x01, 0x00, 0xC2, 2, 0x01, 0x02, 0xC0, 1, 0x0A])

    def test_build_routing_tsaps_lengths(self) -> None:
        calling, called = build_routing_tsaps(0x0100, (1, 2), b"\x07", 0x0102)
        assert len(calling) == len(called) == 28

    def test_async_connection_sends_the_same_request(self) -> None:
        """The asyncio connection builds the routed TSAPs from the same helper."""
        from snap7.async_client import AsyncISOTCPConnection

        conn = AsyncISOTCPConnection("127.0.0.1")
        conn.set_routing("0152-0013", 0, 2, 1)
        assert (conn._subnet_id, conn._routing_address, conn._routing_tsap) == ((0x0152, 0x0013), b"\x01", 0x0102)


def start_server(port: int) -> Server:
    server = Server()
    db_data = bytearray(100)
    server.register_area(SrvArea.DB, 1, (c_char * 100).from_buffer(db_data))
    server.start(tcp_port=port)
    return server


@pytest.mark.routing
@pytest.mark.server
class TestClientConnectRouted:
    def test_connect_routed_to_server(self) -> None:
        """The emulator accepts the routed request and echoes its TSAPs in the Connection Confirm."""
        server = start_server(ROUTING_TEST_PORT)
        try:
            client = Client()
            result = client.connect_routed(
                host="127.0.0.1",
                router_rack=0,
                router_slot=2,
                subnet="0152-0013",
                dest_rack=0,
                dest_slot=3,
                port=ROUTING_TEST_PORT,
                dest_address=2,
            )
            assert result is client
            assert client.get_connected()
            assert client.connection is not None
            assert client.connection._routing_tsap == 0x0103
            assert len(client.db_read(1, 0, 10)) == 10
            client.disconnect()
        finally:
            server.stop()

    def test_reconnect_keeps_the_route(self) -> None:
        """An automatic reconnect asks the gateway for the same target again, not for the gateway itself."""
        port = get_free_tcp_port()
        server = start_server(port)
        client = Client(auto_reconnect=True, max_retries=3, retry_delay=0.1)
        try:
            client.connect_routed("127.0.0.1", 0, 2, "0152-0013", 0, 3, port=port, dest_address=2)
            first = client.connection
            assert first is not None and first.socket is not None
            request = first._build_cotp_cr()
            first.socket.close()
            assert len(client.db_read(1, 0, 10)) == 10
            assert client.connection is not None and client.connection is not first
            assert client.connection._build_cotp_cr() == request
        finally:
            client.disconnect()
            server.stop()

    def test_plain_connect_forgets_the_route(self) -> None:
        port = get_free_tcp_port()
        server = start_server(port)
        client = Client(auto_reconnect=True, max_retries=3, retry_delay=0.1)
        try:
            client.connect_routed("127.0.0.1", 0, 2, "0152-0013", 0, 3, port=port, dest_address=2)
            client.disconnect()
            client.connect("127.0.0.1", 0, 2, port)
            assert client.connection is not None and client.connection.socket is not None
            client.connection.socket.close()
            assert len(client.db_read(1, 0, 10)) == 10
            assert client.connection._routing is False
        finally:
            client.disconnect()
            server.stop()

    def test_dest_address_is_required(self) -> None:
        with pytest.raises(TypeError):
            Client().connect_routed("127.0.0.1", 0, 2, 1, 0, 3)  # type: ignore[call-arg]
