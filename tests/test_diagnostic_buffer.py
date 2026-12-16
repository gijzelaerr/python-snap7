"""SZL 0x00A0 (diagnostic buffer) parsing: record layout and the partial-list header."""

import struct
from datetime import datetime
from unittest.mock import patch

import pytest

from snap7.client import Client
from snap7.error import S7ProtocolError
from snap7.szl import diagnostic_buffer_records
from snap7.type import S7SZL

INFO = bytes([0xFF, 0x84, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01])
RECORD = struct.pack(">H", 0x4302) + INFO + bytes([0x26, 0x10, 0x07, 0x12, 0x30, 0x45, 0x00, 0x02])


def make_szl(payload: bytes) -> S7SZL:
    """Build an SZL the way read_szl() does."""
    szl = S7SZL()
    szl.Header.LengthDR = len(payload)
    for i, b in enumerate(payload):
        szl.Data[i] = b
    return szl


def test_records_skip_partial_list_header() -> None:
    szl = make_szl(struct.pack(">HH", 20, 2) + RECORD + RECORD)
    assert diagnostic_buffer_records(szl) == RECORD + RECORD


def test_read_diagnostic_buffer_sync() -> None:
    szl = make_szl(struct.pack(">HH", 20, 1) + RECORD)
    client = Client()
    with patch.object(client, "read_szl", return_value=szl):
        entries = client.read_diagnostic_buffer()
    assert entries == [{"event_id": 0x4302, "timestamp": datetime(2026, 10, 7, 12, 30, 45), "info": INFO.hex()}]


def test_high_bytes_and_last_century() -> None:
    record = struct.pack(">H", 0xA0FF) + bytes([0x80] * 10) + bytes([0x99, 0x12, 0x31, 0x23, 0x59, 0x59, 0x99, 0x97])
    szl = make_szl(struct.pack(">HH", 20, 1) + record)
    entries = Client._parse_diagnostic_buffer(diagnostic_buffer_records(szl))
    assert entries[0]["event_id"] == 0xA0FF
    assert entries[0]["timestamp"] == datetime(1999, 12, 31, 23, 59, 59)


@pytest.mark.parametrize(
    "payload",
    [
        b"\x00\x14",
        struct.pack(">HH", 28, 1) + bytes(28),
        struct.pack(">HH", 20, 2) + RECORD,
    ],
    ids=["no header", "wrong record length", "fewer records than announced"],
)
def test_malformed_replies_are_refused(payload: bytes) -> None:
    with pytest.raises(S7ProtocolError):
        diagnostic_buffer_records(make_szl(payload))
