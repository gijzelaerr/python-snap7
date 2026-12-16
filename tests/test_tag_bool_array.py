"""BOOL arrays in tags are packed bit by bit, as Array of Bool is in a DB.

``DB1.DBX0.0:BOOL[8]`` is bits 0.0 to 0.7, not bit 0 of bytes 0 to 7, and writing it
keeps every other bit of the bytes it covers.
"""

import pytest

from snap7.client import Client
from snap7.server import Server
from snap7.tags import Tag, decode_tag, encode_tag
from snap7.type import SrvArea

from .conftest import get_free_tcp_port


@pytest.mark.parametrize(
    ("address", "size"),
    [
        ("DB1.DBX0.0:BOOL", 1),
        ("DB1.DBX0.0:BOOL[8]", 1),
        ("DB1.DBX0.3:BOOL[5]", 1),
        ("DB1.DBX0.3:BOOL[6]", 2),
        ("DB1.DBX2.7:BOOL[10]", 3),
    ],
)
def test_size(address: str, size: int) -> None:
    assert Tag.from_string(address).size == size


def test_decode_bits_of_one_byte() -> None:
    tag = Tag.from_string("DB1.DBX0.0:BOOL[8]")
    assert decode_tag(tag, bytearray([0b10101010])) == [False, True, False, True, False, True, False, True]


def test_decode_across_bytes() -> None:
    tag = Tag.from_string("DB1.DBX0.6:BOOL[4]")
    assert decode_tag(tag, bytearray([0b01000000, 0b00000010])) == [True, False, False, True]


def test_encode_keeps_other_bits() -> None:
    tag = Tag.from_string("DB1.DBX0.6:BOOL[4]")
    buf = bytearray([0b00111111, 0b11111100])
    encode_tag(tag, buf, [True, True, True, True])
    assert buf == bytearray([0xFF, 0xFF])


def test_encode_wrong_count() -> None:
    with pytest.raises(ValueError):
        encode_tag(Tag.from_string("DB1.DBX0.0:BOOL[3]"), bytearray(1), [True])


def test_client_round_trip() -> None:
    port = get_free_tcp_port()
    server = Server()
    db = bytearray(range(10, 20))
    server.register_area(SrvArea.DB, 1, db)
    server.start(tcp_port=port)
    try:
        client = Client()
        client.connect("127.0.0.1", 0, 1, port)
        client.write_tag("DB1.DBX1.4:BOOL[8]", [True] * 8)
        after = client.db_read(1, 0, 10)
        assert after[0] == 10 and after[3:] == bytearray(range(13, 20))
        assert after[1] == 11 | 0xF0 and after[2] == 12 | 0x0F
        assert client.read_tag("DB1.DBX1.4:BOOL[8]") == [True] * 8
        client.disconnect()
    finally:
        server.stop()
