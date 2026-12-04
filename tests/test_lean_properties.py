"""Properties proved in the lean-s7 model, checked against python-snap7.

lean-s7 (https://github.com/gijzelaerr/lean-s7) is a Lean 4 model of the classic S7
client. Its theorems about chunk plans, request budgets, value codecs and bit updates
are stated here as Hypothesis properties over python-snap7's own code. Each test's
docstring names the Lean theorem it mirrors. This is testing, not a proof about Python.

python-snap7 is deliberately more conservative than the model in places: a write chunk
holds at most ``pdu - 35`` payload bytes (the model allows ``pdu - 28``, the exact
request overhead) and a counter or timer read carries at most 8191 bytes (the model
allows 65535). The tests therefore check python-snap7's chunks against the model's
budget as an upper bound, not for equality with the model's plan.

The chunk tests replace only the transport: requests are built and replies parsed by
the real client code, and the fake peer answers each request with exactly what it asked
for.
"""

import asyncio
import math
import struct
from collections.abc import Callable
from ctypes import POINTER, c_uint8, cast
from datetime import timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from snap7.client import Client
from snap7.datatypes import S7Area, S7WordLen
from snap7.error import S7Error
from snap7.s7protocol import S7Protocol
from snap7.tags import parse_tag
from snap7.type import Area, S7DataItem, WordLen
from snap7.util import getters, setters
from snap7.util.getters import BufferTooShortError
from tests.test_lean_regressions import Peer, client_for

pytestmark = pytest.mark.hypothesis

# LeanS7.S7.maxSectionSize, and the byte-transport length limit maxSectionSize / 8.
MAX_SECTION = 65535
BYTE_TRANSPORT_LIMIT = MAX_SECTION // 8
# The S7 address field is 24 bits wide.
MAX_WIRE_ADDRESS = 0xFFFFFF

READ_REQUEST_SIZE = 24  # 10-byte job header + 14-byte parameters
WRITE_REQUEST_OVERHEAD = 28  # 10-byte job header + 14-byte parameters + 4-byte data header
READ_REPLY_OVERHEAD = 18  # 12-byte ack header + 2-byte parameters + 4-byte data header

ELEMENT_ADDRESSED = (Area.CT, Area.TM)
WIDTH = {WordLen.Byte: 1, WordLen.Word: 2, WordLen.DWord: 4, WordLen.Real: 4, WordLen.Counter: 2, WordLen.Timer: 2}


def _word_len(area: Area, word_len: WordLen | None) -> WordLen:
    if word_len is not None:
        return word_len
    return {Area.CT: WordLen.Counter, Area.TM: WordLen.Timer}.get(area, WordLen.Byte)


def _length_limit(area: Area) -> int:
    """The payload length limit of the area's data transport size (LeanS7.MultiValidation)."""
    return MAX_SECTION if area in ELEMENT_ADDRESSED else BYTE_TRANSPORT_LIMIT


def lean_read_budget(pdu: int, area: Area) -> int:
    """``MultiValidation.readMaximum`` scaled to payload bytes."""
    return 0 if pdu < 24 else min(MAX_SECTION, min(pdu - READ_REPLY_OVERHEAD, _length_limit(area)))


def lean_write_budget(pdu: int, area: Area) -> int:
    """``MultiValidation.writeMaximum`` scaled to payload bytes."""
    return min(MAX_SECTION, min(pdu - WRITE_REQUEST_OVERHEAD, _length_limit(area)))


def _element_step(area: Area, width: int) -> int:
    """How far the start address moves per element: numbers for CT/TM, bytes otherwise."""
    return 1 if area in ELEMENT_ADDRESSED else width


def _request_start(area: Area, request: bytes) -> int:
    """The start address of a request, in the units the public API uses."""
    address = int.from_bytes(request[21:24], "big")
    return address if area in ELEMENT_ADDRESSED else address // 8


def _element_bytes(element: int, width: int) -> bytes:
    """Distinct content for every element, so misordered or shifted chunks are visible."""
    return bytes((element * width + i) % 251 for i in range(width))


def _read_peer(area: Area, start: int, width: int) -> Peer:
    step = _element_step(area, width)

    def reply(request: bytes) -> tuple[bytes, bytes]:
        count = int.from_bytes(request[16:18], "big")
        first = (_request_start(area, request) - start) // step
        payload = b"".join(_element_bytes(first + i, width) for i in range(count))
        if area in ELEMENT_ADDRESSED:
            header = b"\xff\x09" + struct.pack(">H", len(payload))
        else:
            header = b"\xff\x04" + struct.pack(">H", len(payload) * 8)
        return b"\x04\x01", header + payload

    return Peer(reply)


def _run_read(asynchronous: bool, area: Area, word_len: WordLen | None, start: int, size: int, pdu: int) -> tuple[bytes, Peer]:
    width = WIDTH[_word_len(area, word_len)]
    peer = _read_peer(area, start, width)
    client = client_for(peer, asynchronous, pdu)
    if isinstance(client, Client):
        data = client.read_area(area, 1, start, size, word_len)
    else:
        async_client = client

        async def go() -> bytearray:
            return await async_client.read_area(area, 1, start, size)

        data = asyncio.run(go())
    return bytes(data), peer


def _run_write(asynchronous: bool, area: Area, word_len: WordLen | None, start: int, data: bytes, pdu: int) -> Peer:
    peer = Peer(lambda _: (b"\x05\x01", b"\xff"))
    client = client_for(peer, asynchronous, pdu)
    if isinstance(client, Client):
        client.write_area(area, 1, start, bytearray(data), word_len)
    else:
        async_client = client

        async def go() -> int:
            return await async_client.write_area(area, 1, start, bytearray(data))

        asyncio.run(go())
    return peer


# Sync clients take a word length; the async client derives it from the area.
TRANSFER_SHAPES = st.one_of(
    st.tuples(st.booleans(), st.sampled_from([Area.DB, Area.MK, Area.PE, Area.PA, Area.CT, Area.TM]), st.none()),
    st.tuples(st.just(False), st.just(Area.DB), st.sampled_from([WordLen.Word, WordLen.DWord, WordLen.Real])),
)


@st.composite
def read_plans(draw: st.DrawFn) -> tuple[bool, Area, WordLen | None, int, int, int]:
    asynchronous, area, word_len = draw(TRANSFER_SHAPES)
    width = WIDTH[_word_len(area, word_len)]
    pdu = draw(st.one_of(st.integers(24 + width, 960), st.integers(961, MAX_SECTION)))
    size = draw(st.integers(1, 3000))
    if area in ELEMENT_ADDRESSED:
        start = draw(st.integers(0, MAX_WIRE_ADDRESS + 1 - size))
    else:
        start = draw(st.integers(0, (MAX_WIRE_ADDRESS + 1) // 8 - size * width))
    return asynchronous, area, word_len, start, size, pdu


@st.composite
def write_plans(draw: st.DrawFn) -> tuple[bool, Area, WordLen | None, int, bytes, int]:
    asynchronous, area, word_len = draw(TRANSFER_SHAPES)
    width = WIDTH[_word_len(area, word_len)]
    pdu = draw(st.one_of(st.integers(35 + width, 960), st.integers(961, MAX_SECTION)))
    count = draw(st.integers(1, 1500))
    data = draw(st.binary(min_size=count * width, max_size=count * width))
    if area in ELEMENT_ADDRESSED:
        start = draw(st.integers(0, MAX_WIRE_ADDRESS + 1 - count))
    else:
        start = draw(st.integers(0, (MAX_WIRE_ADDRESS + 1) // 8 - count * width))
    return asynchronous, area, word_len, start, data, pdu


# ---------------------------------------------------------------------------
# Chunk plans of read_area and write_area
# ---------------------------------------------------------------------------


@settings(max_examples=150, deadline=None)
@given(read_plans())
def test_read_chunks_cover_range_in_order_within_budget(plan: tuple[bool, Area, WordLen | None, int, int, int]) -> None:
    """Mirrors ``Chunking.counts_sum``, ``Chunking.counts_bounds``, ``Chunking.counts_byte_sum``,
    ``Chunking.ReadAssembly.append_data`` / ``complete_size``, ``MultiValidation.chunkRanges_elements``,
    ``MultiValidation.chunkRanges_bounds``, ``MultiValidation.chunkRanges_area`` and
    ``MultiValidation.counterTimer_chunk_addresses``.

    The requests of a chunked read are nonempty, each within the model's read budget, ask for
    consecutive elements from ``start`` with no gap or overlap (counter and timer addresses advance
    by numbers, not bytes), keep the area and DB number, and the assembled result is exactly the
    requested elements in order.
    """
    asynchronous, area, word_len, start, size, pdu = plan
    wl = _word_len(area, word_len)
    width = WIDTH[wl]
    data, peer = _run_read(asynchronous, area, word_len, start, size, pdu)

    step = _element_step(area, width)
    consumed = 0
    for request in peer.requests:
        count = int.from_bytes(request[16:18], "big")
        assert request[10] == 0x04  # READ_AREA
        assert request[15] == wl
        assert request[20] == S7Area[area.name]
        assert int.from_bytes(request[18:20], "big") == (1 if area == Area.DB else 0)
        assert _request_start(area, request) == start + consumed * step
        assert 0 < count * width <= lean_read_budget(pdu, area)
        assert len(request) == READ_REQUEST_SIZE <= pdu
        assert READ_REPLY_OVERHEAD + count * width <= pdu
        consumed += count
    assert consumed == size
    assert data == b"".join(_element_bytes(i, width) for i in range(size))


@settings(max_examples=150, deadline=None)
@given(write_plans())
def test_write_chunks_reassemble_payload_within_budget(plan: tuple[bool, Area, WordLen | None, int, bytes, int]) -> None:
    """Mirrors ``Chunking.writeSlices_complete``, ``Chunking.writeSlices_eq_extract``,
    ``Chunking.counts_sum``, ``Chunking.counts_bounds``, ``MultiValidation.chunkRanges_elements``
    and ``MultiValidation.chunkRanges_bounds``.

    The write requests are nonempty, each within the model's write budget and the negotiated PDU,
    address consecutive elements from ``start``, and their data sections concatenate to exactly
    the payload.
    """
    asynchronous, area, word_len, start, data, pdu = plan
    wl = _word_len(area, word_len)
    width = WIDTH[wl]
    peer = _run_write(asynchronous, area, word_len, start, data, pdu)

    step = _element_step(area, width)
    consumed = 0
    sent = b""
    for request in peer.requests:
        count = int.from_bytes(request[16:18], "big")
        chunk = request[WRITE_REQUEST_OVERHEAD:]
        assert request[10] == 0x05  # WRITE_AREA
        assert request[15] == wl
        assert request[20] == S7Area[area.name]
        assert _request_start(area, request) == start + consumed * step
        assert len(chunk) == count * width
        assert 0 < len(chunk) <= lean_write_budget(pdu, area)
        assert len(request) == WRITE_REQUEST_OVERHEAD + len(chunk) <= pdu
        consumed += count
        sent += chunk
    assert sent == data
    assert consumed * width == len(data)


@settings(max_examples=100, deadline=None)
@given(read_plans())
def test_read_that_fits_is_one_request(plan: tuple[bool, Area, WordLen | None, int, int, int]) -> None:
    """Mirrors ``Chunking.counts_single``: a transfer that fits one request is planned as one chunk.

    "Fits" uses python-snap7's own read maximum, which is at most the model's.
    """
    asynchronous, area, word_len, start, size, pdu = plan
    width = WIDTH[_word_len(area, word_len)]
    maximum = min(pdu - READ_REPLY_OVERHEAD, BYTE_TRANSPORT_LIMIT) // width
    size = min(size, maximum)
    _, peer = _run_read(asynchronous, area, word_len, start, size, pdu)
    assert len(peer.requests) == 1
    assert int.from_bytes(peer.requests[0][16:18], "big") == size


@settings(max_examples=100, deadline=None)
@given(
    st.sampled_from([S7Area.DB, S7Area.MK, S7Area.PE, S7Area.PA, S7Area.CT, S7Area.TM]),
    st.integers(0, 65535),
    st.integers(1, 65535),
    st.data(),
)
def test_read_request_size_and_fields(area: S7Area, db_number: int, count: int, data: st.DataObject) -> None:
    """Mirrors the request size behind the ``MultiValidation.readMaximum`` definition (no read below a
    24-byte PDU)
    and ``S7.validateMemoryRange_invariants``: a read request is 24 bytes, carries the count, start
    and area unchanged, and a DB number only for the DB area. The start is drawn so that the whole
    range fits the 24-bit address field, as ``validateMemoryRange`` requires.
    """
    word_len = {S7Area.CT: S7WordLen.COUNTER, S7Area.TM: S7WordLen.TIMER}.get(area, S7WordLen.BYTE)
    if area in (S7Area.CT, S7Area.TM):
        start = data.draw(st.integers(0, MAX_WIRE_ADDRESS + 1 - count))
    else:
        start = data.draw(st.integers(0, (MAX_WIRE_ADDRESS + 1) // 8 - count))
    request = S7Protocol().build_read_request(area, db_number, start, word_len, count)
    assert len(request) == READ_REQUEST_SIZE
    assert int.from_bytes(request[16:18], "big") == count
    assert int.from_bytes(request[18:20], "big") == (db_number if area == S7Area.DB else 0)
    assert request[20] == area
    expected_address = start if area in (S7Area.CT, S7Area.TM) else start * 8
    assert int.from_bytes(request[21:24], "big") == expected_address


@settings(max_examples=100, deadline=None)
@given(st.sampled_from([S7Area.DB, S7Area.MK, S7Area.CT, S7Area.TM]), st.integers(1, 1000), st.data())
def test_write_request_size(area: S7Area, count: int, data: st.DataObject) -> None:
    """Mirrors the request size behind the ``MultiValidation.writeMaximum`` definition: a write request
    is 28 bytes
    plus its payload, so a payload of ``pdu - 28`` bytes is the most one request can carry.
    """
    word_len = {S7Area.CT: S7WordLen.COUNTER, S7Area.TM: S7WordLen.TIMER}.get(area, S7WordLen.BYTE)
    width = 2 if area in (S7Area.CT, S7Area.TM) else 1
    payload = data.draw(st.binary(min_size=count * width, max_size=count * width))
    request = S7Protocol().build_write_request(area, 1, 0, word_len, payload)
    assert len(request) == WRITE_REQUEST_OVERHEAD + len(payload)
    assert request[WRITE_REQUEST_OVERHEAD:] == payload
    assert int.from_bytes(request[16:18], "big") == count


ADDRESS_LIMIT_CASES = [
    pytest.param(Area.DB, (MAX_WIRE_ADDRESS + 1) // 8, 1, id="db-start-past-24-bit-bit-address"),
    pytest.param(Area.DB, (MAX_WIRE_ADDRESS + 1) // 8 - 100, 1000, id="db-chunked-transfer-crosses-limit"),
    pytest.param(Area.CT, MAX_WIRE_ADDRESS + 1, 1, id="counter-number-past-24-bits"),
    # The first chunk fits; a later one does not. Nothing may be sent.
    pytest.param(Area.DB, (MAX_WIRE_ADDRESS + 1) // 8 - 1000, 2000, id="db-later-chunk-crosses-limit"),
    pytest.param(Area.TM, MAX_WIRE_ADDRESS - 10, 1000, id="timer-later-chunk-crosses-limit"),
    pytest.param(Area.DB, -1, 1, id="db-negative-start"),
]

# Any error raised before IO counts as a rejection.
REJECTION = (ValueError, OverflowError, IndexError, S7Error)


@pytest.mark.parametrize("operation", ["read", "write"])
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("area,start,size", ADDRESS_LIMIT_CASES)
def test_no_address_is_truncated(asynchronous: bool, operation: str, area: Area, start: int, size: int) -> None:
    """Mirrors ``S7.validateMemoryRange_invariants`` and the range check in the
    ``MultiValidation.range`` definition: a range whose addresses do not fit the 24-bit address
    field is rejected before any request is sent, so no request addresses a different location
    than the one asked for.
    """
    width = 2 if area in ELEMENT_ADDRESSED else 1
    if operation == "read":
        peer = _read_peer(area, start, width)
    else:
        peer = Peer(lambda _: (b"\x05\x01", b"\xff"))
    client = client_for(peer, asynchronous, 240)

    async def transfer() -> object:
        if operation == "read":
            if isinstance(client, Client):
                return client.read_area(area, 1, start, size)
            return await client.read_area(area, 1, start, size)
        data = bytearray(size * width)
        if isinstance(client, Client):
            return client.write_area(area, 1, start, data)
        return await client.write_area(area, 1, start, data)

    with pytest.raises(ValueError, match="24-bit S7 address field|non-negative"):
        asyncio.run(transfer())
    assert peer.requests == []


@pytest.mark.parametrize("operation", ["read", "write"])
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    "area,start,size",
    [
        pytest.param(Area.DB, (MAX_WIRE_ADDRESS + 1) // 8 - 1, 1, id="db-last-byte"),
        pytest.param(Area.DB, (MAX_WIRE_ADDRESS + 1) // 8 - 500, 500, id="db-chunked-up-to-last-byte"),
        pytest.param(Area.CT, MAX_WIRE_ADDRESS, 1, id="counter-last-number"),
    ],
)
def test_range_ending_at_the_last_address_is_sent(asynchronous: bool, operation: str, area: Area, start: int, size: int) -> None:
    """The boundary of ``S7.validateMemoryRange``: a range whose last element is the last address
    that fits the 24-bit field is accepted, and the chunks cover it up to that address.
    """
    width = 2 if area in ELEMENT_ADDRESSED else 1
    if operation == "read":
        data, peer = _run_read(asynchronous, area, None, start, size, 240)
        assert data == b"".join(_element_bytes(i, width) for i in range(size))
    else:
        peer = _run_write(asynchronous, area, None, start, bytes(size * width), 240)
    assert _request_start(area, peer.requests[0]) == start
    step = _element_step(area, width)
    last = _request_start(area, peer.requests[-1]) + int.from_bytes(peer.requests[-1][16:18], "big") * step - 1
    assert last == start + size * step - 1


OUT_OF_RANGE_START = (MAX_WIRE_ADDRESS + 1) // 8


@pytest.mark.parametrize("asynchronous", [False, True])
def test_multi_var_read_checks_every_item_before_sending(asynchronous: bool) -> None:
    """Extends ``S7.validateMemoryRange_invariants`` to multi-variable reads: when the second
    item does not fit, nothing is sent, not even the first.
    """
    peer = _read_peer(Area.DB, 0, 1)
    client = client_for(peer, asynchronous, 240)
    items = [
        {"area": Area.DB, "db_number": 1, "start": 0, "size": 4},
        {"area": Area.DB, "db_number": 1, "start": OUT_OF_RANGE_START, "size": 4},
    ]

    async def go() -> object:
        if isinstance(client, Client):
            return client.read_multi_vars(items)
        return await client.read_multi_vars(items)

    with pytest.raises(ValueError, match="24-bit S7 address field"):
        asyncio.run(go())
    assert peer.requests == []


def test_optimized_multi_var_read_checks_every_item_before_sending() -> None:
    """Extends ``S7.validateMemoryRange_invariants`` to the read optimizer: with the optimizer off
    and on, items far apart become separate requests, and none is sent.
    """
    for use_optimizer in (False, True):
        peer = _read_peer(Area.DB, 0, 1)
        client = client_for(peer, False, 240)
        assert isinstance(client, Client)
        client.use_optimizer = use_optimizer
        items = [
            {"area": Area.DB, "db_number": 1, "start": 0, "size": 4},
            {"area": Area.MK, "db_number": 0, "start": 0, "size": 4},
            {"area": Area.DB, "db_number": 2, "start": OUT_OF_RANGE_START - 2, "size": 4},
        ]
        with pytest.raises(ValueError, match="24-bit S7 address field"):
            client.read_multi_vars(items)
        assert peer.requests == []


def test_optimized_multi_var_read_checks_counters_as_element_numbers() -> None:
    """The optimizer leaves counters and timers out and reads them as elements, so the up-front
    check uses the element rule for them: a counter whose last number does not fit the address
    field is rejected before anything is sent, with the error of the request that would be built.
    """
    peer = _read_peer(Area.DB, 0, 1)
    client = client_for(peer, False, 240)
    assert isinstance(client, Client)
    client.use_optimizer = True
    items = [
        {"area": Area.DB, "db_number": 1, "start": 0, "size": 4},
        {"area": Area.MK, "db_number": 0, "start": 0, "size": 4},
        {"area": Area.CT, "db_number": 0, "start": MAX_WIRE_ADDRESS, "size": 2},
    ]
    with pytest.raises(ValueError, match="element number"):
        client.read_multi_vars(items)
    assert peer.requests == []


def test_optimized_multi_var_read_sends_counters_and_timers_as_elements() -> None:
    """A counter number that fits as an element number but not as a byte address is read, with the
    counter word length; the byte-addressed items still go through the optimizer.
    """
    requests: list[bytes] = []

    def reply(request: bytes) -> tuple[bytes, bytes]:
        requests.append(request)
        count = request[11]
        if count == 1:
            length = int.from_bytes(request[16:18], "big")
            width = 2 if request[15] in (WordLen.Counter, WordLen.Timer) else 1
            payload = bytes(length * width)
            header = (
                b"\xff\x09" + struct.pack(">H", len(payload)) if width == 2 else b"\xff\x04" + struct.pack(">H", len(payload) * 8)
            )
            return b"\x04\x01", header + payload
        data = b""
        for i in range(count):
            spec = request[12 + 12 * i : 24 + 12 * i]
            payload = bytes(int.from_bytes(spec[4:6], "big"))
            data += b"\xff\x04" + struct.pack(">H", len(payload) * 8) + payload
            if i < count - 1 and len(payload) % 2:
                data += b"\x00"
        return bytes((0x04, count)), data

    client = client_for(Peer(reply), False, 240)
    assert isinstance(client, Client)
    client.use_optimizer = True
    client.multi_read_max_gap = 0
    items = [
        {"area": Area.DB, "db_number": 1, "start": 0, "size": 4},
        {"area": Area.CT, "db_number": 0, "start": OUT_OF_RANGE_START, "size": 2},
        {"area": Area.MK, "db_number": 0, "start": 0, "size": 3},
        {"area": Area.TM, "db_number": 0, "start": 7, "size": 1},
    ]
    _, results = client.read_multi_vars(items)
    assert [len(r) for r in results] == [4, 4, 3, 2]
    singles = {(r[15], int.from_bytes(r[16:18], "big"), int.from_bytes(r[21:24], "big")) for r in requests if r[11] == 1}
    assert singles == {(WordLen.Counter, 2, OUT_OF_RANGE_START), (WordLen.Timer, 1, 7)}
    multi = [r for r in requests if r[11] > 1]
    assert len(multi) == 1
    assert {multi[0][12 + 12 * i + 8] for i in range(multi[0][11])} == {S7Area.DB, S7Area.MK}


def test_ctypes_multi_var_read_checks_every_item_before_sending() -> None:
    """The ctypes form of a multi-variable read is checked as a whole too: nothing is sent."""
    peer = _read_peer(Area.DB, 0, 1)
    client = client_for(peer, False, 240)
    assert isinstance(client, Client)
    items = (S7DataItem * 2)()
    for item, start in zip(items, (0, OUT_OF_RANGE_START)):
        item.Area = Area.DB
        item.WordLen = WordLen.Byte
        item.DBNumber = 1
        item.Start = start
        item.Amount = 1
    with pytest.raises(ValueError, match="24-bit S7 address field"):
        client.read_multi_vars(items)
    assert peer.requests == []


@pytest.mark.parametrize("asynchronous", [False, True])
def test_multi_var_write_checks_every_item_before_sending(asynchronous: bool) -> None:
    """Extends ``S7.validateMemoryRange_invariants`` to multi-variable writes: when the second
    item does not fit, nothing is written, not even the first.
    """
    peer = Peer(lambda _: (b"\x05\x01", b"\xff"))
    client = client_for(peer, asynchronous, 240)
    items = [
        {"area": Area.DB, "db_number": 1, "start": 0, "data": bytearray(4)},
        {"area": Area.DB, "db_number": 1, "start": OUT_OF_RANGE_START - 2, "data": bytearray(4)},
    ]

    async def go() -> object:
        if isinstance(client, Client):
            return client.write_multi_vars(items)
        return await client.write_multi_vars(items)

    with pytest.raises(ValueError, match="24-bit S7 address field"):
        asyncio.run(go())
    assert peer.requests == []


def test_ctypes_multi_var_write_checks_every_item_before_sending() -> None:
    """The ctypes form of a multi-variable write is checked as a whole too: nothing is written."""
    peer = Peer(lambda _: (b"\x05\x01", b"\xff"))
    client = client_for(peer, False, 240)
    assert isinstance(client, Client)
    buffer = (c_uint8 * 2)()
    items = []
    for start in (0, OUT_OF_RANGE_START - 1):
        item = S7DataItem()
        item.Area = Area.DB
        item.WordLen = WordLen.Word
        item.DBNumber = 1
        item.Start = start
        item.Amount = 1
        item.pData = cast(buffer, POINTER(c_uint8))
        items.append(item)
    with pytest.raises(ValueError, match="24-bit S7 address field"):
        client.write_multi_vars(items)
    assert peer.requests == []


# ---------------------------------------------------------------------------
# Value codecs at arbitrary offsets inside a larger buffer
# ---------------------------------------------------------------------------

Setter = Callable[[bytearray, int, int], object]
Getter = Callable[[bytearray, int], int]

INTEGER_CODECS: list[tuple[str, Setter, Getter, str]] = [
    ("BYTE", setters.set_byte, getters.get_byte, ">B"),
    ("USINT", setters.set_usint, getters.get_usint, ">B"),
    ("SINT", setters.set_sint, getters.get_sint, ">b"),
    ("WORD", setters.set_word, getters.get_word, ">H"),
    ("UINT", setters.set_uint, getters.get_uint, ">H"),
    ("INT", setters.set_int, getters.get_int, ">h"),
    ("DWORD", setters.set_dword, getters.get_dword, ">I"),
    ("UDINT", setters.set_udint, getters.get_udint, ">I"),
    ("DINT", setters.set_dint, getters.get_dint, ">i"),
    ("LWORD", setters.set_lword, getters.get_lword, ">Q"),
    ("ULINT", setters.set_ulint, getters.get_ulint, ">Q"),
    ("LINT", setters.set_lint, getters.get_lint, ">q"),
]


def _range_of(fmt: str) -> tuple[int, int]:
    bits = struct.calcsize(fmt) * 8
    if fmt[1].islower():
        return -(1 << (bits - 1)), (1 << (bits - 1)) - 1
    return 0, (1 << bits) - 1


@pytest.mark.util
@pytest.mark.parametrize("name,setter,getter,fmt", INTEGER_CODECS, ids=[c[0] for c in INTEGER_CODECS])
@settings(max_examples=100, deadline=None)
@given(prefix=st.binary(max_size=40), suffix=st.binary(max_size=40), data=st.data())
def test_integer_round_trip_surrounded(
    name: str, setter: Setter, getter: Getter, fmt: str, prefix: bytes, suffix: bytes, data: st.DataObject
) -> None:
    """Mirrors ``Value.getUInt16_putUInt16_surrounded``, ``getInt16_putInt16_surrounded``,
    ``getUInt32_putUInt32_surrounded``, ``getInt32_putInt32_surrounded``,
    ``getUInt64_putUInt64_surrounded``, ``getInt64_putInt64_surrounded`` and
    ``Value.getUInt8_putUInt8`` / ``getInt8_putInt8``.

    At any offset in a larger buffer, the setter writes the big-endian two's-complement encoding,
    leaves every other byte unchanged, and the getter returns the value.
    """
    low, high = _range_of(fmt)
    value = data.draw(st.integers(low, high))
    size = struct.calcsize(fmt)
    buffer = bytearray(prefix + bytes(size) + suffix)
    setter(buffer, len(prefix), value)
    assert bytes(buffer) == prefix + struct.pack(fmt, value) + suffix
    assert getter(buffer, len(prefix)) == value


@pytest.mark.util
@settings(max_examples=300, deadline=None)
@given(prefix=st.binary(max_size=20), suffix=st.binary(max_size=20), bits=st.integers(0, 0xFFFFFFFF))
def test_real_round_trip_preserves_bits(prefix: bytes, suffix: bytes, bits: int) -> None:
    """Mirrors ``Value.getReal_putReal_surrounded_bits`` and ``Value.getReal_putReal_bits``: REAL
    decoding returns the encoded bit pattern, at any offset, without touching other bytes.

    Bits are compared exactly for every non-NaN pattern (including -0.0, infinities and
    subnormals). A NaN only has to stay a NaN: passing a binary32 NaN through a Python float may
    set its quiet bit.
    """
    encoded = struct.pack(">I", bits)
    value = struct.unpack(">f", encoded)[0]
    buffer = bytearray(prefix + bytes(4) + suffix)
    setters.set_real(buffer, len(prefix), value)
    assert buffer[: len(prefix)] == prefix and buffer[len(prefix) + 4 :] == suffix
    decoded = getters.get_real(buffer, len(prefix))
    if math.isnan(value):
        assert math.isnan(decoded)
    else:
        assert buffer[len(prefix) : len(prefix) + 4] == encoded
        assert struct.pack(">f", decoded) == encoded


@pytest.mark.util
@settings(max_examples=300, deadline=None)
@given(prefix=st.binary(max_size=20), suffix=st.binary(max_size=20), bits=st.integers(0, 0xFFFFFFFFFFFFFFFF))
def test_lreal_round_trip_preserves_bits(prefix: bytes, suffix: bytes, bits: int) -> None:
    """Mirrors ``Value.getLReal_putLReal_surrounded_bits`` and ``Value.getLReal_putLReal_bits``:
    LREAL decoding returns exactly the encoded 64-bit pattern, NaN payloads included, at any
    offset, without touching other bytes.
    """
    encoded = struct.pack(">Q", bits)
    value = struct.unpack(">d", encoded)[0]
    buffer = bytearray(prefix + bytes(8) + suffix)
    setters.set_lreal(buffer, len(prefix), value)
    assert bytes(buffer) == prefix + encoded + suffix
    assert struct.pack(">d", getters.get_lreal(buffer, len(prefix))) == encoded


LATIN1 = st.characters(min_codepoint=0, max_codepoint=0xFF)
# WSTRING in python-snap7 is limited to the Basic Multilingual Plane; surrogates are not text.
BMP = st.characters(max_codepoint=0xFFFF, exclude_categories=["Cs"])


@pytest.mark.util
@settings(max_examples=200, deadline=None)
@given(prefix=st.binary(max_size=20), suffix=st.binary(max_size=20), data=st.data())
def test_string_round_trip_surrounded(prefix: bytes, suffix: bytes, data: st.DataObject) -> None:
    """Mirrors ``Value.decodeString_encodeString_surrounded``, ``Value.encodeString_size`` and
    ``Value.encodeString_capacity_bound``.

    Every Latin-1 STRING that fits a capacity of at most 254 round trips at any offset. The field
    is the 2-byte header ``[capacity, length]`` and ``capacity`` reserved bytes; nothing outside it
    changes. (python-snap7 pads with spaces where the model pads with zeros; the padding is not
    part of the value.)
    """
    capacity = data.draw(st.integers(0, 254))
    value = data.draw(st.text(LATIN1, max_size=capacity))
    filler = data.draw(st.binary(min_size=capacity + 2, max_size=capacity + 2))
    buffer = bytearray(prefix + filler + suffix)
    offset = len(prefix)
    setters.set_string(buffer, offset, value, capacity)
    assert buffer[:offset] == prefix and buffer[offset + capacity + 2 :] == suffix
    assert buffer[offset : offset + 2] == bytes([capacity, len(value)])
    assert buffer[offset + 2 : offset + 2 + len(value)] == value.encode("latin-1")
    assert getters.get_string(buffer, offset) == value


@pytest.mark.util
@given(capacity=st.integers(255, 1000))
def test_string_capacity_above_254_rejected(capacity: int) -> None:
    """Mirrors ``Value.encodeString_capacity_bound``: no STRING capacity above 254 is encoded."""
    with pytest.raises(ValueError):
        setters.set_string(bytearray(capacity + 2), 0, "", capacity)


@pytest.mark.util
@given(value=st.text(min_size=1, max_size=10).filter(lambda text: any(ord(c) > 0xFF for c in text)))
def test_string_non_latin1_rejected(value: str) -> None:
    """Mirrors the ``invalidCharacter`` branch of the ``Value.encodeString`` definition: a STRING
    character above
    U+00FF has no Latin-1 byte and is rejected rather than replaced.
    """
    with pytest.raises(UnicodeEncodeError):
        setters.set_string(bytearray(256), 0, value, 254)


@pytest.mark.util
@settings(max_examples=200, deadline=None)
@given(prefix=st.binary(max_size=20), suffix=st.binary(max_size=20), data=st.data())
def test_wstring_round_trip_surrounded(prefix: bytes, suffix: bytes, data: st.DataObject) -> None:
    """Mirrors ``Value.decodeWString_encodeWString_surrounded`` and
    ``Value.encodeWString_capacity_bound``, restricted to the Basic Multilingual Plane, which is
    all python-snap7's WSTRING supports (the model also round trips surrogate pairs).

    The value round trips at any offset in a buffer that holds the full field
    ``4 + 2 * capacity`` bytes, and nothing outside that field changes.
    """
    capacity = data.draw(st.integers(0, 300))
    value = data.draw(st.text(BMP, max_size=capacity))
    filler = data.draw(st.binary(min_size=4 + 2 * capacity, max_size=4 + 2 * capacity))
    buffer = bytearray(prefix + filler + suffix)
    offset = len(prefix)
    setters.set_wstring(buffer, offset, value, capacity)
    assert buffer[:offset] == prefix and buffer[offset + 4 + 2 * capacity :] == suffix
    assert buffer[offset : offset + 4] == struct.pack(">HH", capacity, len(value))
    assert getters.get_wstring(buffer, offset) == value


@pytest.mark.util
@given(capacity=st.integers(16383, 20000))
def test_wstring_capacity_above_16382_rejected(capacity: int) -> None:
    """Mirrors ``Value.encodeWString_capacity_bound``: no WSTRING capacity above 16382 is encoded."""
    with pytest.raises(ValueError):
        setters.set_wstring(bytearray(4 + 2 * capacity), 0, "", capacity)


@pytest.mark.util
def test_wstring_needs_room_for_the_value_only() -> None:
    """A deliberate difference from ``Value.encodeWString_size``, which writes the whole
    ``4 + 2 * capacity`` field. ``set_wstring`` doesn't pad, and its default capacity is 16382, so it
    only needs room for the header and the value (see PR 975). ``set_string`` pads to its
    capacity and needs the whole field.
    """
    with pytest.raises(BufferTooShortError):
        setters.set_string(bytearray(10), 0, "ab", 100)
    buffer = bytearray(10)
    setters.set_wstring(buffer, 0, "ab", 100)
    assert getters.get_wstring(buffer, 0) == "ab"


# ---------------------------------------------------------------------------
# Bit updates
# ---------------------------------------------------------------------------


@pytest.mark.util
@settings(max_examples=300, deadline=None)
@given(
    prefix=st.binary(max_size=10),
    byte=st.integers(0, 255),
    suffix=st.binary(max_size=10),
    index=st.integers(0, 7),
    enabled=st.booleans(),
)
def test_set_bool_changes_only_the_target_bit(prefix: bytes, byte: int, suffix: bytes, index: int, enabled: bool) -> None:
    """Mirrors ``Value.getBit_setBit_surrounded``, ``Value.getBit_setBit_preserves_other_surrounded``
    and ``Value.getBit_putUInt8_surrounded``.

    After setting one bit, reading it returns the value written, the other seven bits of the byte
    read as before, and every surrounding byte is unchanged.
    """
    buffer = bytearray(prefix + bytes([byte]) + suffix)
    offset = len(prefix)
    before = [getters.get_bool(buffer, offset, other) for other in range(8)]
    setters.set_bool(buffer, offset, index, enabled)
    assert getters.get_bool(buffer, offset, index) == enabled
    for other in range(8):
        if other != index:
            assert getters.get_bool(buffer, offset, other) == before[other]
    assert buffer[:offset] == prefix and buffer[offset + 1 :] == suffix
    mask = 1 << index
    assert buffer[offset] == ((byte | mask) if enabled else (byte & ~mask & 0xFF))


@pytest.mark.util
@given(byte=st.integers(0, 255), index=st.integers(0, 7), first=st.booleans(), last=st.booleans())
def test_set_bool_idempotent_and_last_write_wins(byte: int, index: int, first: bool, last: bool) -> None:
    """Mirrors ``Value.setBit_idempotent`` and ``Value.setBit_overwrite``: repeating a bit update
    changes nothing, and the last value written to a bit wins whatever was written before.
    """
    once = bytearray([byte])
    setters.set_bool(once, 0, index, last)
    twice = bytearray(once)
    setters.set_bool(twice, 0, index, last)
    assert twice == once

    overwritten = bytearray([byte])
    setters.set_bool(overwritten, 0, index, first)
    setters.set_bool(overwritten, 0, index, last)
    assert overwritten == once


@pytest.mark.util
@pytest.mark.parametrize("index", [8, 15, 64, -1])
def test_get_bool_rejects_invalid_bit_index(index: int) -> None:
    """Mirrors ``Value.getBit_invalid_index``: a bit index of 8 or more is rejected."""
    with pytest.raises(ValueError, match="Bit index must be 0-7"):
        getters.get_bool(bytearray(b"\xff"), 0, index)


@pytest.mark.util
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("index", [8, 15, 64, -1])
def test_set_bool_rejects_invalid_bit_index(index: int, enabled: bool) -> None:
    """Mirrors ``Value.setBit_invalid_index``: every bit update with an index of 8 or more is
    rejected, whatever value is written, and the buffer is left unchanged.
    """
    for byte in (0x00, 0xFF):
        buffer = bytearray([byte])
        with pytest.raises(ValueError, match="Bit index must be 0-7"):
            setters.set_bool(buffer, 0, index, enabled)
        assert buffer == bytearray([byte])


@pytest.mark.parametrize("operation", ["read", "write"])
@pytest.mark.parametrize("asynchronous", [False, True])
def test_db_bool_rejects_invalid_bit_index_before_sending(asynchronous: bool, operation: str) -> None:
    """``db_read_bool`` and ``db_write_bool`` check the bit index before they read the byte."""
    peer = _read_peer(Area.DB, 0, 1)
    client = client_for(peer, asynchronous, 240)

    async def transfer() -> object:
        if operation == "read":
            if isinstance(client, Client):
                return client.db_read_bool(1, 0, 8)
            return await client.db_read_bool(1, 0, 8)
        if isinstance(client, Client):
            client.db_write_bool(1, 0, 8, True)
        else:
            await client.db_write_bool(1, 0, 8, True)
        return None

    with pytest.raises(ValueError, match="Bit index must be 0-7"):
        asyncio.run(transfer())
    assert peer.requests == []


@pytest.mark.parametrize("address", ["DB1.DBX0.8:BOOL", "%DB1.DBX0.9:BOOL", "M10.8:BOOL", "DB1,X0.8", "M7.9"])
def test_bool_tag_rejects_invalid_bit_index(address: str) -> None:
    """A BOOL tag with a bit index outside 0-7 is rejected when it is parsed, in both dialects."""
    with pytest.raises(ValueError, match="Bit index must be 0-7"):
        parse_tag(address, strict=False)


@pytest.mark.parametrize("command", ["read", "write"], ids=["read-command", "write-command"])
def test_cli_rejects_invalid_bit_index(command: str) -> None:
    """The CLI refuses a bit index outside 0-7 before it connects."""
    pytest.importorskip("click")
    from click.testing import CliRunner

    from snap7.cli import main

    args = [command, "192.0.2.1", "--db", "1", "--offset", "0", "--type", "bool", "--bit", "8"]
    if command == "write":
        args += ["--value", "true"]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 2
    assert "0<=x<=7" in result.output


# ---------------------------------------------------------------------------
# S5TIME timer words
# ---------------------------------------------------------------------------


def _lean_timer_milliseconds(word: int) -> int | None:
    """``Value.timerMilliseconds``: three BCD digits in bits 0-11 times the base in bits 12-13."""
    digits = ((word >> 8) & 0xF, (word >> 4) & 0xF, word & 0xF)
    if any(digit > 9 for digit in digits):
        return None
    base = (10, 100, 1000, 10000)[(word >> 12) & 0x3]
    return (digits[0] * 100 + digits[1] * 10 + digits[2]) * base


@pytest.mark.util
def test_get_s5time_matches_timer_milliseconds_for_every_word() -> None:
    """Mirrors the definitions ``Value.timerMilliseconds``, ``Value.timerBaseMs`` and ``Value.bcd3``
    (definitions checked against real CPU replies, not theorems) exhaustively:
    for all 65536 words, ``get_s5time`` returns the BCD count times the time base, ignores bits
    14 and 15, and rejects a word whose count is not three BCD digits.
    """
    for word in range(0x10000):
        expected = _lean_timer_milliseconds(word)
        buffer = word.to_bytes(2, "big")
        if expected is None:
            with pytest.raises(ValueError):
                getters.get_s5time(bytearray(buffer), 0)
        else:
            assert getters.get_s5time(bytearray(buffer), 0) == str(timedelta(milliseconds=expected))
