"""USER_DATA replies that s7-lean's conformance corpus rejects and python-snap7 3.8.0 accepted.

The vectors follow s7-lean's ``conformance/v1`` corpus (``management.json`` decoder and
continuation cases, ``operations.json`` single USER_DATA cases). These are differential
tests, not a formal verification of Python.
"""

import struct
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from snap7.async_client import AsyncClient
from snap7.client import Client
from snap7.error import S7ProtocolError
from snap7.s7protocol import S7Protocol, S7UserDataGroup, S7UserDataSubfunction
from snap7.type import Block


def userdata_reply(
    group: int,
    subfunction: int,
    payload: bytes,
    *,
    transport_size: int = 0x09,
    return_code: int = 0xFF,
    sequence_number: int = 0,
    data_unit_reference: int = 0,
    last_data_unit: int = 0,
    reference: int = 1,
) -> bytes:
    """A USER_DATA response PDU, laid out as in the corpus."""
    params = bytes([0x00, 0x01, 0x12, 0x08, 0x12, 0x80 | group, subfunction, sequence_number, data_unit_reference])
    params += bytes([last_data_unit]) + b"\x00\x00"
    data = struct.pack(">BBH", return_code, transport_size, len(payload)) + payload
    return struct.pack(">BBHHHH", 0x32, 0x07, 0, reference, len(params), len(data)) + params + data


@pytest.mark.parametrize("transport_size", [0x00, 0x04, 0x07, 0x0A, 0xFF])
@pytest.mark.parametrize(
    "group,subfunction",
    [(3, 2), (4, 1), (5, 1), (5, 2), (7, 1), (7, 2)],
)
def test_success_reply_requires_octet_string_transport_size(group: int, subfunction: int, transport_size: int) -> None:
    protocol = S7Protocol()
    payload = b"\x00\x10" if transport_size in (0x00, 0x07) else b""
    with pytest.raises(S7ProtocolError, match="transport size"):
        parsed = protocol.parse_response(userdata_reply(group, subfunction, payload, transport_size=transport_size))
        protocol.check_userdata_response(parsed, group, subfunction)


def test_success_reply_with_octet_string_transport_size_is_accepted() -> None:
    protocol = S7Protocol()
    parsed = protocol.parse_response(userdata_reply(4, 1, b"\x00\x10"))
    protocol.check_userdata_response(parsed, S7UserDataGroup.SZL, S7UserDataSubfunction.READ_SZL)


SINGLE_RESPONSE = [
    (S7UserDataGroup.BLOCK_INFO, S7UserDataSubfunction.BLOCK_INFO),
    (S7UserDataGroup.SECURITY, S7UserDataSubfunction.SET_SESSION_PASSWORD),
    (S7UserDataGroup.SECURITY, S7UserDataSubfunction.CLEAR_SESSION_PASSWORD),
    (S7UserDataGroup.TIME, S7UserDataSubfunction.GET_CLOCK),
    (S7UserDataGroup.TIME, S7UserDataSubfunction.SET_CLOCK),
]


@pytest.mark.parametrize("group,subfunction", SINGLE_RESPONSE)
def test_single_response_service_refuses_more_data_flag(group: int, subfunction: int) -> None:
    protocol = S7Protocol()
    parsed = protocol.parse_response(userdata_reply(group, subfunction, b"\x00" * 10, last_data_unit=1))
    with pytest.raises(S7ProtocolError, match="never fragmented"):
        protocol.check_userdata_response(parsed, group, subfunction)


@pytest.mark.parametrize("group,subfunction", SINGLE_RESPONSE[1:3] + SINGLE_RESPONSE[4:])
def test_null_acknowledgement_refuses_more_data_flag(group: int, subfunction: int) -> None:
    """``null-5-1-0-0-1``, ``null-5-2-0-0-1``, ``null-7-2-0-0-1``: 0x0a acknowledgement with the flag set."""
    protocol = S7Protocol()
    parsed = protocol.parse_response(
        userdata_reply(group, subfunction, b"", return_code=0x0A, transport_size=0, last_data_unit=1)
    )
    with pytest.raises(S7ProtocolError, match="never fragmented"):
        protocol.check_userdata_response(parsed, group, subfunction, accept_null_ack=True)


@pytest.mark.parametrize("group,subfunction", SINGLE_RESPONSE[1:3] + SINGLE_RESPONSE[4:])
def test_null_acknowledgement_without_more_data_flag_is_accepted(group: int, subfunction: int) -> None:
    protocol = S7Protocol()
    parsed = protocol.parse_response(userdata_reply(group, subfunction, b"", return_code=0x0A, transport_size=0))
    protocol.check_userdata_response(parsed, group, subfunction, accept_null_ack=True)


@pytest.mark.parametrize("group,subfunction", [(3, 2), (4, 1)])
def test_fragmented_services_keep_more_data_flag(group: int, subfunction: int) -> None:
    protocol = S7Protocol()
    parsed = protocol.parse_response(userdata_reply(group, subfunction, b"\x00\x10", last_data_unit=1))
    protocol.check_userdata_response(parsed, group, subfunction)
    assert parsed["parameters"]["last_data_unit"] == 1


def test_parse_reports_data_unit_reference() -> None:
    parsed = S7Protocol().parse_response(userdata_reply(4, 1, b"\x00\x10", data_unit_reference=0x81))
    assert parsed["parameters"]["data_unit_reference"] == 0x81


def block_list_fragments(changed_reference: int | None) -> list[dict[str, Any]]:
    """Three block-list fragments, the third with another data-unit reference when given (``fragments-3-*-identity``)."""
    protocol = S7Protocol()
    first_reference = 0x81
    references = [first_reference, first_reference, first_reference if changed_reference is None else changed_reference]
    flags = [1, 1, 0]
    return [
        protocol.parse_response(
            userdata_reply(
                3,
                2,
                struct.pack(">HBB", number, 0x22, 0x05),
                sequence_number=index + 1,
                data_unit_reference=reference,
                last_data_unit=flag,
                reference=index + 1,
            )
        )
        for index, (number, reference, flag) in enumerate(zip((1, 2, 3), references, flags))
    ]


@pytest.mark.parametrize("changed_reference", [0x00, 0x82])
def test_block_list_refuses_fragment_with_another_data_unit_reference(changed_reference: int) -> None:
    client = Client()
    with (
        patch.object(client, "get_connected", return_value=True),
        patch.object(client, "_send_receive", side_effect=block_list_fragments(changed_reference)),
    ):
        with pytest.raises(S7ProtocolError, match="data-unit reference"):
            client.list_blocks_of_type(Block.OB, 100)


def test_block_list_accepts_constant_data_unit_reference() -> None:
    client = Client()
    with (
        patch.object(client, "get_connected", return_value=True),
        patch.object(client, "_send_receive", side_effect=block_list_fragments(None)),
    ):
        assert client.list_blocks_of_type(Block.OB, 100) == [1, 2, 3]


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_reference", [0x00, 0x82])
async def test_async_block_list_refuses_fragment_with_another_data_unit_reference(changed_reference: int) -> None:
    client = AsyncClient()
    with (
        patch.object(client, "get_connected", return_value=True),
        patch.object(client, "_send_receive", AsyncMock(side_effect=block_list_fragments(changed_reference))),
    ):
        with pytest.raises(S7ProtocolError, match="data-unit reference"):
            await client.list_blocks_of_type(Block.OB, 100)


@pytest.mark.asyncio
async def test_async_block_list_accepts_constant_data_unit_reference() -> None:
    client = AsyncClient()
    with (
        patch.object(client, "get_connected", return_value=True),
        patch.object(client, "_send_receive", AsyncMock(side_effect=block_list_fragments(None))),
    ):
        assert await client.list_blocks_of_type(Block.OB, 100) == [1, 2, 3]


def szl_fragments(changed_reference: int | None) -> list[dict[str, Any]]:
    """Three SZL fragments, the third with another data-unit reference when given (``fragments-3-*-identity``)."""
    protocol = S7Protocol()
    first_reference = 0x81
    references = [first_reference, first_reference, first_reference if changed_reference is None else changed_reference]
    payloads = [b"\x00\x11\x00\x00" + b"\x01\x02", b"\x03\x04", b"\x05\x06"]
    flags = [1, 1, 0]
    return [
        protocol.parse_response(
            userdata_reply(
                4,
                1,
                payload,
                sequence_number=index + 1,
                data_unit_reference=reference,
                last_data_unit=flag,
                reference=index + 1,
            )
        )
        for index, (payload, reference, flag) in enumerate(zip(payloads, references, flags))
    ]


@pytest.mark.parametrize("changed_reference", [0x00, 0x82])
def test_szl_refuses_fragment_with_another_data_unit_reference(changed_reference: int) -> None:
    client = Client()
    with (
        patch.object(client, "get_connected", return_value=True),
        patch.object(client, "_send_receive", side_effect=szl_fragments(changed_reference)),
    ):
        with pytest.raises(S7ProtocolError, match="data-unit reference"):
            client.read_szl(0x0011, 0)


def test_szl_accepts_constant_data_unit_reference() -> None:
    client = Client()
    with (
        patch.object(client, "get_connected", return_value=True),
        patch.object(client, "_send_receive", side_effect=szl_fragments(None)),
    ):
        szl = client.read_szl(0x0011, 0)
    assert szl.Header.LengthDR == 6
    assert bytes(szl.Data[:6]) == b"\x01\x02\x03\x04\x05\x06"


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_reference", [0x00, 0x82])
async def test_async_szl_refuses_fragment_with_another_data_unit_reference(changed_reference: int) -> None:
    client = AsyncClient()
    with (
        patch.object(client, "get_connected", return_value=True),
        patch.object(client, "_send_receive", AsyncMock(side_effect=szl_fragments(changed_reference))),
    ):
        with pytest.raises(S7ProtocolError, match="data-unit reference"):
            await client.read_szl(0x0011, 0)


@pytest.mark.asyncio
async def test_async_szl_accepts_constant_data_unit_reference() -> None:
    client = AsyncClient()
    with (
        patch.object(client, "get_connected", return_value=True),
        patch.object(client, "_send_receive", AsyncMock(side_effect=szl_fragments(None))),
    ):
        szl = await client.read_szl(0x0011, 0)
    assert szl.Header.LengthDR == 6
    assert bytes(szl.Data[:6]) == b"\x01\x02\x03\x04\x05\x06"
