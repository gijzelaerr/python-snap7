"""SZL 0x0025 (assignment of process image partitions to OBs): record layout and header."""

import struct

import pytest

from snap7.client import Client
from snap7.error import S7ProtocolError
from snap7.szl import parse_process_image_partitions_szl
from snap7.type import ProcessImagePartition, S7SZL


def make_szl(payload: bytes) -> S7SZL:
    """Build an SZL the way read_szl() does: the payload keeps its partial-list header."""
    szl = S7SZL()
    szl.Header.LengthDR = len(payload)
    szl.Header.NDR = 1
    for i, b in enumerate(payload):
        szl.Data[i] = b
    return szl


def test_records_follow_partial_list_header() -> None:
    # PIP 0 -> OB 1 (inputs and outputs), PIP 3 -> OB 61 via SYNC_PI/SYNC_PO.
    payload = struct.pack(">HH", 4, 2) + bytes([0, 0x03, 1, 0]) + bytes([3, 0x0C, 61, 0])
    assert parse_process_image_partitions_szl(make_szl(payload)) == [
        ProcessImagePartition(partition=0, usage=0x03, ob=1),
        ProcessImagePartition(partition=3, usage=0x0C, ob=61),
    ]


def test_reserved_byte_and_trailing_bytes_ignored() -> None:
    payload = struct.pack(">HH", 4, 1) + bytes([1, 0x01, 1, 0xAA]) + b"\x00\x00"
    assert parse_process_image_partitions_szl(make_szl(payload)) == [ProcessImagePartition(1, 0x01, 1)]


def test_no_records() -> None:
    assert parse_process_image_partitions_szl(make_szl(struct.pack(">HH", 4, 0))) == []


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\x00\x04\x00",
        struct.pack(">HH", 8, 1) + bytes(8),
        struct.pack(">HH", 4, 2) + bytes(4),
        struct.pack(">HH", 4, 1) + bytes(3),
    ],
)
def test_malformed_replies_rejected(payload: bytes) -> None:
    with pytest.raises(S7ProtocolError):
        parse_process_image_partitions_szl(make_szl(payload))


def test_ob_selects_szl_0225() -> None:
    client = Client()
    payload = struct.pack(">HH", 4, 1) + bytes([2, 0x03, 35, 0])
    calls: list[tuple[int, int]] = []

    def read_szl(ssl_id: int, index: int = 0) -> S7SZL:
        calls.append((ssl_id, index))
        return make_szl(payload)

    client.read_szl = read_szl
    assert client.read_process_image_partitions() == [ProcessImagePartition(2, 0x03, 35)]
    assert client.read_process_image_partitions(ob=35) == [ProcessImagePartition(2, 0x03, 35)]
    assert calls == [(0x0025, 0), (0x0225, 35)]
    with pytest.raises(ValueError):
        client.read_process_image_partitions(ob=-1)
