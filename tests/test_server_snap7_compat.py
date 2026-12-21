"""Server behaviour a Snap7 client relies on: SZL 0x0000 and 0x00A0, and blocks with a footer.

Snap7 (davenardella/snap7) refuses to download, or parse with ``Cli_GetPgBlockInfo``, a block that
has no footer after its MC7 code, and reads SZL 0x0000 and 0x00A0 with their partial-list headers.
"""

import struct
from datetime import datetime
from typing import Iterator

import pytest

from snap7.client import Client
from snap7.server import Server
from snap7.type import Block, SrvArea
from tests.conftest import get_free_tcp_port

pytestmark = pytest.mark.server


@pytest.fixture
def client() -> Iterator[Client]:
    server = Server()
    server.register_area(SrvArea.DB, 1, bytearray(range(100)))
    server.register_area(SrvArea.DB, 2, bytearray(16))
    port = get_free_tcp_port()
    server.start(tcp_port=port)
    client = Client()
    try:
        client.connect("127.0.0.1", 0, 1, port)
        yield client
    finally:
        client.disconnect()
        client.destroy()
        server.stop()
        server.destroy()


def test_szl_list_has_its_header_and_names_the_diagnostic_buffer(client: Client) -> None:
    szl = client.read_szl(0x0000, 0)
    payload = bytes(szl.Data[: szl.Header.LengthDR])
    assert payload[:4] == struct.pack(">HH", 2, 7)
    ids = client.read_szl_list()
    assert [struct.unpack(">H", ids[i : i + 2])[0] for i in range(0, len(ids), 2)] == [
        0x0000,
        0x0011,
        0x001C,
        0x00A0,
        0x0131,
        0x0232,
        0x0424,
    ]


def test_diagnostic_buffer(client: Client) -> None:
    assert client.read_diagnostic_buffer() == [{"event_id": 0x4302, "timestamp": datetime(2024, 1, 1), "info": bytes(10).hex()}]


def test_full_upload_ends_with_a_footer(client: Client) -> None:
    block, size = client.full_upload(Block.DB, 1)
    assert size == len(block) == 36 + 100 + 56
    assert struct.unpack(">I", block[8:12])[0] == size
    assert struct.unpack(">H", block[34:36])[0] == 100
    assert block[36:136] == bytearray(range(100))
    assert client.upload(1) == bytearray(range(100))


def test_uploaded_block_downloads_back(client: Client) -> None:
    """An uploaded block is larger than its DB; downloading it stores its MC7 code, not the header."""
    block, _ = client.full_upload(Block.DB, 1)
    client.db_write(1, 0, bytearray(100))
    assert client.download(block, block_num=1) == 0
    assert client.db_read(1, 0, 100) == bytearray(range(100))


def test_block_too_large_for_the_db_is_refused(client: Client) -> None:
    block, _ = client.full_upload(Block.DB, 1)
    with pytest.raises(Exception):
        client.download(block, block_num=2)
    assert client.db_read(2, 0, 16) == bytearray(16)


def test_raw_bytes_still_download_as_they_are(client: Client) -> None:
    data = bytearray(i % 251 for i in range(50))
    assert client.download(data, block_num=1) == 0
    assert client.db_read(1, 0, 50) == data


@pytest.mark.parametrize(
    "payload",
    [b"\x00\x02", struct.pack(">HH", 4, 1) + bytes(4), struct.pack(">HH", 2, 3) + bytes(4)],
    ids=["no header", "wrong record length", "fewer IDs than announced"],
)
def test_malformed_szl_lists_are_refused(payload: bytes) -> None:
    from snap7.error import S7ProtocolError
    from snap7.szl import szl_list_ids
    from snap7.type import S7SZL

    szl = S7SZL()
    szl.Header.LengthDR = len(payload)
    for i, b in enumerate(payload):
        szl.Data[i] = b
    with pytest.raises(S7ProtocolError):
        szl_list_ids(szl)


@pytest.mark.parametrize(
    "block",
    [bytes(35), bytes(34) + struct.pack(">H", 5) + bytes(4)],
    ids=["shorter than the header", "shorter than its MC7 size"],
)
def test_malformed_uploaded_blocks_are_refused(block: bytes) -> None:
    from snap7.error import S7ProtocolError
    from snap7.s7protocol import mc7_code

    with pytest.raises(S7ProtocolError):
        mc7_code(block)
