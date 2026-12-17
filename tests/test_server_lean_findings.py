"""Server emulator bugs found by s7-lean's differential model of the server (integration/server_fuzz.py)."""

from datetime import datetime

import pytest

from snap7.datatypes import S7Area, S7WordLen
from snap7.s7protocol import S7Protocol
from snap7.server import CPUState, Server
from snap7.type import SrvArea

CLIENT = ("127.0.0.1", 12345)
HEADER = 10  # job PDU header length; USER_DATA headers have the same length


@pytest.fixture
def server() -> Server:
    srv = Server()
    srv.register_area(SrvArea.DB, 12, bytearray(16))
    return srv


def _ack_ok(response: bytes | None) -> bool:
    assert response is not None
    return response[10:12] == b"\x00\x00"


@pytest.mark.server
def test_delete_block_does_not_start_the_cpu(server: Server) -> None:
    server.cpu_state = CPUState.STOP
    response = server._process_request(S7Protocol().build_delete_block_request(0x41, 12), CLIENT)
    assert _ack_ok(response)
    assert server.cpu_state == CPUState.STOP


@pytest.mark.server
def test_hot_start_still_starts_the_cpu(server: Server) -> None:
    server.cpu_state = CPUState.STOP
    response = server._process_request(S7Protocol().build_plc_control_request("hot_start"), CLIENT)
    assert _ack_ok(response)
    assert server.cpu_state == CPUState.RUN


@pytest.mark.server
@pytest.mark.parametrize("century", [0x19, 0x20])
def test_set_clock_accepts_both_centuries(server: Server, century: int) -> None:
    request = bytearray(S7Protocol().build_set_clock_request(datetime(2026, 12, 17, 7, 30, 0)))
    assert request[-9] == 0x19  # the client's century byte
    request[-9] = century
    response = server._process_request(bytes(request), CLIENT)
    assert response is not None
    assert response[HEADER + 10 : HEADER + 12] == b"\x00\x00"  # no parameter error
    assert response[HEADER + 12] == 0x0A  # null acknowledgement


@pytest.mark.server
def test_userdata_error_names_the_request_and_its_error(server: Server) -> None:
    # Block info of a DB that is not registered: function group 3, subfunction 3.
    response = server._process_request(S7Protocol().build_get_block_info_request(0x41, 99), CLIENT)
    assert response is not None
    assert response[HEADER + 5] == 0x83
    assert response[HEADER + 6] == 0x03
    assert response[HEADER + 10 : HEADER + 12] == b"\x81\x04"
    assert response[HEADER + 12 :] == b"\x0a\x00\x00\x00"


@pytest.mark.server
@pytest.mark.parametrize("number", [b" +1_2", b"0001\xd9", b"-0012", b"00 12"])
def test_upload_refuses_block_numbers_that_are_not_ascii_digits(server: Server, number: bytes) -> None:
    request = bytearray(S7Protocol().build_start_upload_request(0x41, 12))
    assert request[HEADER + 12 : HEADER + 17] == b"00012"
    request[HEADER + 12 : HEADER + 17] = number
    response = server._process_request(bytes(request), CLIENT)
    assert response is not None and not _ack_ok(response)


@pytest.mark.server
def test_download_refuses_a_negative_size(server: Server) -> None:
    request = bytearray(S7Protocol().build_download_request(0x41, 12, bytes(4)))
    request[HEADER + 20 : HEADER + 26] = b"-00001"
    response = server._process_request(bytes(request), CLIENT)
    assert response is not None and not _ack_ok(response)
    # No download is left open: the next job is served.
    read = server._process_request(S7Protocol().build_read_request(S7Area.DB, 12, 0, S7WordLen.BYTE, 1), CLIENT)
    assert _ack_ok(read)
    assert read is not None and read[-5:] == b"\xff\x04\x00\x08\x00"
