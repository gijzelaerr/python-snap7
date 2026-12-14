"""Tests for snap7.s7protocol — response parsers with crafted PDUs, error paths."""

import struct
from typing import Any

import pytest

from snap7.s7protocol import (
    S7Protocol,
    S7PDUType,
    S7Function,
    S7UserDataGroup,
    S7UserDataSubfunction,
    get_return_code_description,
    _STOP_PARAMS,
    _HOT_START_PARAMS,
    _COLD_START_PARAMS,
)
from snap7.error import S7ProtocolError
from datetime import datetime


class TestGetReturnCodeDescription:
    def test_known_code(self) -> None:
        assert get_return_code_description(0xFF) == "Success"

    def test_unknown_code(self) -> None:
        assert get_return_code_description(0xAB) == "Unknown error"


class TestParseResponse:
    """Test parse_response() with crafted PDUs."""

    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def _build_ack_data_pdu(
        self,
        func_code: int,
        item_count: int = 1,
        data_section: bytes = b"",
        error_class: int = 0,
        error_code: int = 0,
        sequence: int = 1,
    ) -> bytes:
        """Build a minimal ACK_DATA PDU."""
        params = struct.pack(">BB", func_code, item_count)
        header = struct.pack(
            ">BBHHHHBB",
            0x32,
            S7PDUType.ACK_DATA,
            0x0000,
            sequence,
            len(params),
            len(data_section),
            error_class,
            error_code,
        )
        return header + params + data_section

    def test_pdu_too_short(self) -> None:
        with pytest.raises(S7ProtocolError, match="too short"):
            self.proto.parse_response(b"\x32\x03\x00")

    def test_invalid_protocol_id(self) -> None:
        # Build a valid-length PDU with wrong protocol ID
        pdu = struct.pack(">BBHHHHBB", 0x99, S7PDUType.ACK_DATA, 0, 1, 0, 0, 0, 0)
        with pytest.raises(S7ProtocolError, match="Invalid protocol ID"):
            self.proto.parse_response(pdu)

    def test_unexpected_pdu_type(self) -> None:
        # REQUEST type (0x01) is not a valid response
        pdu = struct.pack(">BBHHHHBB", 0x32, S7PDUType.REQUEST, 0, 1, 0, 0, 0, 0)
        with pytest.raises(S7ProtocolError, match="Expected response PDU"):
            self.proto.parse_response(pdu)

    def test_header_error(self) -> None:
        pdu = struct.pack(">BBHHHHBB", 0x32, S7PDUType.ACK_DATA, 0, 1, 0, 0, 0x05, 0x04)
        with pytest.raises(S7ProtocolError, match="S7 protocol error"):
            self.proto.parse_response(pdu)

    def test_ack_no_data(self) -> None:
        """ACK (type 0x02) PDU with no params or data — write response."""
        pdu = struct.pack(">BBHHHHBB", 0x32, S7PDUType.ACK, 0, 1, 0, 0, 0, 0)
        resp = self.proto.parse_response(pdu)
        assert resp["sequence"] == 1
        assert resp["parameters"] is None
        assert resp["data"] is None

    def test_read_response(self) -> None:
        """ACK_DATA with read parameters and data."""
        data_section = struct.pack(">BBH", 0xFF, 0x04, 16) + b"\xab\xcd"  # 16 bits = 2 bytes
        pdu = self._build_ack_data_pdu(S7Function.READ_AREA, 1, data_section)
        resp = self.proto.parse_response(pdu)
        assert resp["parameters"]["function_code"] == S7Function.READ_AREA
        assert resp["data"]["data"] == b"\xab\xcd"

    def test_write_response_single_byte_data(self) -> None:
        """Write response with single-byte data section (return code only)."""
        data_section = b"\xff"  # success
        pdu = self._build_ack_data_pdu(S7Function.WRITE_AREA, 1, data_section)
        resp = self.proto.parse_response(pdu)
        assert resp["data"]["return_code"] == 0xFF

    def test_setup_comm_response(self) -> None:
        params = struct.pack(">BBHHH", S7Function.SETUP_COMMUNICATION, 0x00, 1, 1, 480)
        header = struct.pack(">BBHHHHBB", 0x32, S7PDUType.ACK_DATA, 0, 1, len(params), 0, 0, 0)
        pdu = header + params
        resp = self.proto.parse_response(pdu)
        assert resp["parameters"]["pdu_length"] == 480

    def test_param_section_extends_beyond_pdu(self) -> None:
        # param_len = 100 but PDU is too short
        header = struct.pack(">BBHHHHBB", 0x32, S7PDUType.ACK_DATA, 0, 1, 100, 0, 0, 0)
        with pytest.raises(S7ProtocolError, match="Parameter section extends beyond PDU"):
            self.proto.parse_response(header)

    def test_data_section_extends_beyond_pdu(self) -> None:
        # data_len = 100 but no data follows
        params = struct.pack(">BB", S7Function.READ_AREA, 1)
        header = struct.pack(">BBHHHHBB", 0x32, S7PDUType.ACK_DATA, 0, 1, len(params), 100, 0, 0)
        pdu = header + params
        with pytest.raises(S7ProtocolError, match="Data section extends beyond PDU"):
            self.proto.parse_response(pdu)

    def test_trailing_bytes_rejected(self) -> None:
        data_section = struct.pack(">BBH", 0xFF, 0x04, 8) + b"\xaa"
        pdu = self._build_ack_data_pdu(S7Function.READ_AREA, 1, data_section) + b"\xbb"
        with pytest.raises(S7ProtocolError, match="trailing bytes"):
            self.proto.parse_response(pdu)

    def test_unknown_function_code(self) -> None:
        pdu = self._build_ack_data_pdu(0xAA, 0)
        resp = self.proto.parse_response(pdu)
        assert resp["parameters"]["function_code"] == 0xAA


class TestUserDataParsing:
    """Test USERDATA PDU parsing."""

    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def _build_userdata_response(
        self,
        group: int = S7UserDataGroup.SZL,
        subfunction: int = S7UserDataSubfunction.READ_SZL,
        sequence_number: int = 0,
        last_data_unit: int = 0x00,
        error_code: int = 0,
        data_payload: bytes = b"",
    ) -> bytes:
        """Build a USERDATA response PDU."""
        # Parameter section (12 bytes for response)
        type_group = 0x80 | (group & 0x0F)  # response type
        param_data = struct.pack(
            ">BBBBBBBBBBH",
            0x00,  # Reserved
            0x01,  # Parameter count
            0x12,  # Type header
            0x08,  # Length (response = 8)
            0x12,  # Method (response)
            type_group,
            subfunction,
            sequence_number,
            0x00,  # Data unit reference
            last_data_unit,
            error_code,
        )

        # Data section
        data_section = (
            struct.pack(
                ">BBH",
                0xFF,  # Return code (success)
                0x09,  # Transport size (octet string)
                len(data_payload),
            )
            + data_payload
        )

        header = struct.pack(
            ">BBHHHH",
            0x32,
            S7PDUType.USERDATA,
            0x0000,
            1,
            len(param_data),
            len(data_section),
        )

        return header + param_data + data_section

    def test_userdata_too_short(self) -> None:
        pdu = struct.pack(">BBHH", 0x32, S7PDUType.USERDATA, 0, 1)
        with pytest.raises(S7ProtocolError, match="too short"):
            self.proto.parse_response(pdu)

    def test_userdata_response(self) -> None:
        pdu = self._build_userdata_response(data_payload=b"\x01\x02\x03\x04")
        resp = self.proto.parse_response(pdu)
        assert resp["parameters"]["group"] == S7UserDataGroup.SZL
        assert resp["data"]["data"] == b"\x01\x02\x03\x04"

    def test_userdata_with_error(self) -> None:
        pdu = self._build_userdata_response(error_code=0x8104)
        with pytest.raises(S7ProtocolError, match="0x8104"):
            self.proto.parse_response(pdu)

    def test_userdata_more_data_available(self) -> None:
        pdu = self._build_userdata_response(last_data_unit=0x01, sequence_number=0x05)
        resp = self.proto.parse_response(pdu)
        assert resp["parameters"]["last_data_unit"] == 0x01
        assert resp["parameters"]["sequence_number"] == 0x05

    @pytest.mark.parametrize("group,subfunction", [(3, 1), (4, 2)])
    def test_userdata_rejects_response_for_different_operation(self, group: int, subfunction: int) -> None:
        response = self.proto.parse_response(self._build_userdata_response(group=group, subfunction=subfunction))
        with pytest.raises(S7ProtocolError, match="Unexpected USERDATA response"):
            self.proto.check_userdata_response(response, S7UserDataGroup.SZL, S7UserDataSubfunction.READ_SZL)


class TestUploadRequests:
    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def test_start_upload_request_matches_wire_layout(self) -> None:
        assert self.proto.build_start_upload_request(0x41, 1).hex() == (
            "320100000001001200001d00000000000000095f3041303030303141"
        )

    def test_upload_request_matches_wire_layout(self) -> None:
        assert self.proto.build_upload_request(7).hex() == "320100000001000800001e00000000000007"

    def test_end_upload_request_matches_wire_layout(self) -> None:
        assert self.proto.build_end_upload_request(7).hex() == "320100000001000800001f00000000000007"


class TestManagementAndDownloadVectors:
    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def test_list_data_blocks_request(self) -> None:
        assert self.proto.build_list_blocks_of_type_request(0x41).hex() == "320700000001000800060001120411430200ff0900023041"

    def test_get_db_info_request(self) -> None:
        assert (
            self.proto.build_get_block_info_request(0x41, 1).hex()
            == "3207000000010008000c0001120411430300ff0900083041303030303141"
        )

    def test_set_clock_request(self) -> None:
        from datetime import datetime, timezone

        when = datetime(2026, 9, 23, 12, 34, 56, 789000, tzinfo=timezone.utc)
        assert (
            self.proto.build_set_clock_request(when).hex() == "3207000000010008000e0001120411470200ff09000a00192609231234567894"
        )

    def test_set_clock_weekday_is_sunday_based(self) -> None:
        from datetime import datetime, timedelta

        # 2026-09-27 is a Sunday; the S7 weekday nibble is 1=Sunday .. 7=Saturday
        for offset, expected in enumerate([1, 2, 3, 4, 5, 6, 7]):
            when = datetime(2026, 9, 27, 12, 0, 0) + timedelta(days=offset)
            assert self.proto.build_set_clock_request(when)[-1] & 0x0F == expected, when.strftime("%A")

    def test_set_clock_year_range(self) -> None:
        from datetime import datetime

        assert self.proto.build_set_clock_request(datetime(1990, 1, 1))
        assert self.proto.build_set_clock_request(datetime(2089, 12, 31, 23, 59, 59))
        for year in (1989, 2090):
            with pytest.raises(ValueError, match="1990-2089"):
                self.proto.build_set_clock_request(datetime(year, 1, 1))

    def test_compress_request_matches_real_job(self) -> None:
        # Parameter block sent by an engineering tool (CISA icsnpp-s7comm snap7.pcap): _GARB
        request = self.proto.build_compress_request()
        assert request[10:] == bytes.fromhex("28000000000000fd0000055f47415242")

    def test_copy_ram_to_rom_request_matches_real_job(self) -> None:
        # Parameter block sent by an engineering tool (CISA icsnpp-s7comm snap7.pcap): file system EP, _MODU
        request = self.proto.build_copy_ram_to_rom_request()
        assert request[10:] == bytes.fromhex("28000000000000fd00024550055f4d4f4455")

    def test_read_szl_request_matches_real_tool(self) -> None:
        # Captured from a real S7-300 session: SZL id 0x0132 index 4. Bytes 4-5 are the PDU reference.
        real = bytes.fromhex("320700000300000800080001120411440100ff09000401320004")
        request = self.proto.build_read_szl_request(0x0132, 4)
        assert request[:4] + request[6:] == real[:4] + real[6:]

    def test_request_db_download(self) -> None:
        assert self.proto.build_download_request(0x41, 1, bytes(64)).hex() == (
            "320100000001002000001a00010000000000095f30413030303031500d31303030303634303030303238"
        )

    def test_download_response_vectors_and_pdu_boundary(self) -> None:
        assert (
            self.proto.build_download_fragment_response(1, False, b"\xde\xad").hex() == "3203000000010002000600001b01000200fbdead"
        )
        assert (
            self.proto.build_download_fragment_response(1, True, b"\xbe\xef").hex() == "3203000000010002000600001b00000200fbbeef"
        )
        assert self.proto.build_download_ended_response(1).hex() == "3203000000010001000000001c"
        assert len(self.proto.build_download_fragment_response(1, True, bytes(462))) == 480

    @pytest.mark.parametrize("mutation", ["function", "address", "length", "trailing"])
    def test_download_service_request_rejects_mutation(self, mutation: str) -> None:
        address = b"_0A00001P"
        packet = bytearray(struct.pack(">BBHHHH", 0x32, S7PDUType.REQUEST, 0, 7, 18, 0) + b"\x1b" + bytes(7) + b"\x09" + address)
        if mutation == "function":
            packet[10] = 0x1C
        elif mutation == "address":
            packet[-2] = ord("2")
        elif mutation == "length":
            packet[7] = 17
        else:
            packet += b"\x00"
        with pytest.raises(S7ProtocolError):
            self.proto.parse_download_service_request(bytes(packet), 0x1B, 1)


class TestParseStartUploadResponse:
    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def test_valid_response(self) -> None:
        raw_params = bytes((S7Function.START_UPLOAD,)) + bytes(6) + b"\x78" + bytes(3) + b"00100"
        response = {"raw_parameters": raw_params}
        result = self.proto.parse_start_upload_response(response)
        assert result["upload_id"] == 0x78
        assert result["block_length"] == 100

    def test_short_response(self) -> None:
        response = {"raw_parameters": b"\x00\x00\x00"}
        with pytest.raises(S7ProtocolError, match="start-upload"):
            self.proto.parse_start_upload_response(response)

    def test_no_raw_parameters(self) -> None:
        response: dict[str, Any] = {}
        with pytest.raises(S7ProtocolError, match="start-upload"):
            self.proto.parse_start_upload_response(response)

    def test_invalid_length_string(self) -> None:
        raw_params = bytes((S7Function.START_UPLOAD,)) + bytes(6) + b"\x01" + bytes(3) + b"00abc"
        response = {"raw_parameters": raw_params}
        with pytest.raises(S7ProtocolError, match="block length"):
            self.proto.parse_start_upload_response(response)


class TestParseUploadResponse:
    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def test_valid_response(self) -> None:
        response = {
            "raw_parameters": bytes((S7Function.UPLOAD, 0)),
            "raw_data": b"\x00\x05\x00\xfb\x01\x02\x03\x04\x05",
        }
        result, is_last = self.proto.parse_upload_fragment(response)
        assert result == b"\x01\x02\x03\x04\x05"
        assert is_last

    def test_short_data(self) -> None:
        response = {"raw_parameters": bytes((S7Function.UPLOAD, 0)), "raw_data": b"\x00\x02"}
        with pytest.raises(S7ProtocolError, match="truncated"):
            self.proto.parse_upload_response(response)

    def test_empty_response(self) -> None:
        response = {"raw_parameters": bytes((S7Function.UPLOAD, 0)), "raw_data": b""}
        with pytest.raises(S7ProtocolError, match="truncated"):
            self.proto.parse_upload_response(response)

    def test_no_data_key(self) -> None:
        response: dict[str, Any] = {}
        with pytest.raises(S7ProtocolError, match="parameters"):
            self.proto.parse_upload_response(response)

    @pytest.mark.parametrize(
        "parameters,data",
        [
            (bytes((S7Function.END_UPLOAD, 0)), b"\x00\x02\x00\xfb\xde\xad"),
            (bytes((S7Function.UPLOAD, 0)), b"\x00\x03\x00\xfb\xde\xad"),
            (bytes((S7Function.UPLOAD, 0)), b"\x00\x02\x00\xfa\xde\xad"),
        ],
    )
    def test_malformed_response(self, parameters: bytes, data: bytes) -> None:
        with pytest.raises(S7ProtocolError):
            self.proto.parse_upload_response({"raw_parameters": parameters, "raw_data": data})


class TestParseListBlocksResponse:
    def setup_method(self) -> None:
        self.proto = S7Protocol()

    @staticmethod
    def _table(entries: list[tuple[int, int]]) -> dict[str, Any]:
        # Each entry: indicator(0x30) + type + count(2 bytes)
        return {"data": {"data": b"".join(struct.pack(">BBH", 0x30, t, c) for t, c in entries)}}

    _ALL_TYPES = (0x38, 0x41, 0x42, 0x43, 0x44, 0x45, 0x46)

    def test_valid_response(self) -> None:
        counts = {0x38: 5, 0x41: 3, 0x43: 7}
        response = self._table([(t, counts.get(t, 0)) for t in self._ALL_TYPES])
        result = self.proto.parse_list_blocks_response(response)
        assert result["OBCount"] == 5
        assert result["DBCount"] == 3
        assert result["FCCount"] == 7
        assert result["FBCount"] == 0

    def test_empty_data_rejected(self) -> None:
        with pytest.raises(S7ProtocolError, match="28 bytes"):
            self.proto.parse_list_blocks_response({"data": {"data": b""}})

    def test_no_data_rejected(self) -> None:
        with pytest.raises(S7ProtocolError, match="28 bytes"):
            self.proto.parse_list_blocks_response({})

    def test_partial_table_rejected(self) -> None:
        with pytest.raises(S7ProtocolError, match="28 bytes"):
            self.proto.parse_list_blocks_response(self._table([(0x38, 1)]))

    def test_oversized_table_rejected(self) -> None:
        with pytest.raises(S7ProtocolError, match="28 bytes"):
            self.proto.parse_list_blocks_response(self._table([(t, 0) for t in self._ALL_TYPES] + [(0x41, 1)]))

    def test_duplicate_block_type_rejected(self) -> None:
        entries = [(t, 0) for t in self._ALL_TYPES[:-1]] + [(0x38, 9)]
        with pytest.raises(S7ProtocolError, match="Duplicate"):
            self.proto.parse_list_blocks_response(self._table(entries))

    def test_unknown_block_type_rejected(self) -> None:
        entries = [(t, 0) for t in self._ALL_TYPES[:-1]] + [(0xFF, 99)]
        with pytest.raises(S7ProtocolError, match="entry"):
            self.proto.parse_list_blocks_response(self._table(entries))

    def test_truncated_entry_rejected(self) -> None:
        with pytest.raises(S7ProtocolError, match="28 bytes"):
            self.proto.parse_list_blocks_response({"data": {"data": b"\x30\x41\x00"}})


class TestParseListBlocksOfTypeResponse:
    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def test_valid_response(self) -> None:
        # Each entry: block_num(2) + unknown(1) + lang(1)
        data = struct.pack(">HBB", 1, 0, 0) + struct.pack(">HBB", 5, 0, 0) + struct.pack(">HBB", 100, 0, 0)
        response = {"data": {"data": data}}
        result = self.proto.parse_list_blocks_of_type_response(response)
        assert result == [1, 5, 100]

    def test_empty_data(self) -> None:
        response = {"data": {"data": b""}}
        result = self.proto.parse_list_blocks_of_type_response(response)
        assert result == []

    def test_no_data(self) -> None:
        response: dict[str, Any] = {}
        result = self.proto.parse_list_blocks_of_type_response(response)
        assert result == []

    def test_truncated_entry_rejected(self) -> None:
        with pytest.raises(S7ProtocolError, match="multiple of four"):
            self.proto.parse_list_blocks_of_type_response({"data": {"data": b"\x00\x01\x00"}})


class TestParseGetBlockInfoResponse:
    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def test_short_data(self) -> None:
        response = {"data": {"data": b"\x00" * 10}}
        with pytest.raises(S7ProtocolError, match="78 bytes"):
            self.proto.parse_get_block_info_response(response)

    def test_valid_data(self) -> None:
        raw_data = bytearray(78)
        raw_data[1] = 0x41  # block_type = DB
        raw_data[9] = 0x01  # flags
        raw_data[10] = 0x05  # lang
        struct.pack_into(">H", raw_data, 12, 42)  # block_number
        struct.pack_into(">I", raw_data, 14, 1024)  # load_size
        struct.pack_into(">H", raw_data, 34, 100)  # sbb_length
        struct.pack_into(">H", raw_data, 38, 50)  # local_data
        struct.pack_into(">H", raw_data, 40, 200)  # mc7_size
        raw_data[66] = 0x03  # version
        struct.pack_into(">H", raw_data, 68, 0xABCD)  # checksum

        response = {"data": {"data": bytes(raw_data)}}
        result = self.proto.parse_get_block_info_response(response)
        assert result["block_type"] == 0x41
        assert result["block_number"] == 42
        assert result["mc7_size"] == 200
        assert result["load_size"] == 1024
        assert result["checksum"] == 0xABCD
        assert result["version"] == 0x03

    def test_no_data(self) -> None:
        response: dict[str, Any] = {}
        with pytest.raises(S7ProtocolError, match="78 bytes"):
            self.proto.parse_get_block_info_response(response)


class TestParseReadSZLResponse:
    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def test_first_fragment(self) -> None:
        raw_data = struct.pack(">HH", 0x0011, 0x0000) + b"\x01\x02\x03"
        response = {"data": {"data": raw_data}}
        result = self.proto.parse_read_szl_response(response, first_fragment=True)
        assert result["szl_id"] == 0x0011
        assert result["szl_index"] == 0x0000
        assert result["data"] == b"\x01\x02\x03"

    def test_first_fragment_short_data(self) -> None:
        response = {"data": {"data": b"\x00\x01"}}
        result = self.proto.parse_read_szl_response(response, first_fragment=True)
        assert result["szl_id"] == 0
        assert result["data"] == b""

    def test_followup_fragment(self) -> None:
        response = {"data": {"data": b"\xaa\xbb\xcc"}}
        result = self.proto.parse_read_szl_response(response, first_fragment=False)
        assert result["data"] == b"\xaa\xbb\xcc"
        assert result["szl_id"] == 0

    def test_empty_data(self) -> None:
        response: dict[str, Any] = {}
        result = self.proto.parse_read_szl_response(response)
        assert result["data"] == b""


class TestParseResponseHeaderError:
    def _ack_data(self, error_class: int, error_code: int) -> bytes:
        params = bytes([4, 1])
        data = bytes([0xFF, 4, 0, 0x20, 0x11, 0x22, 0x33, 0x44])
        return struct.pack(">BBHHHHBB", 0x32, 3, 0, 1, len(params), len(data), error_class, error_code) + params + data

    def test_error_code_with_class_zero_is_rejected(self) -> None:
        with pytest.raises(S7ProtocolError, match="0x20") as exc_info:
            S7Protocol().parse_response(self._ack_data(0, 0x20))
        assert exc_info.value.error_code == 0x0020

    def test_error_class_is_still_rejected(self) -> None:
        with pytest.raises(S7ProtocolError):
            S7Protocol().parse_response(self._ack_data(0x81, 0x04))

    def test_zero_error_word_is_accepted(self) -> None:
        from snap7.datatypes import S7WordLen

        proto = S7Protocol()
        response = proto.parse_response(self._ack_data(0, 0))
        assert proto.extract_read_data(response, S7WordLen.BYTE, 4) == [0x11, 0x22, 0x33, 0x44]


class TestUserdataNullAck:
    # Captured from a real S7-300 (Wireshark sample s7comm_reading_setting_plc_time.pcap, frame 44)
    SET_CLOCK_ACK = bytes.fromhex("320700000c00000c00040001120812870201000000000a000000")

    def test_null_ack_accepted_for_set_clock(self) -> None:
        proto = S7Protocol()
        response = proto.parse_response(self.SET_CLOCK_ACK)
        proto.check_userdata_response(response, S7UserDataGroup.TIME, S7UserDataSubfunction.SET_CLOCK, accept_null_ack=True)

    def test_null_ack_rejected_by_default(self) -> None:
        proto = S7Protocol()
        response = proto.parse_response(self.SET_CLOCK_ACK)
        with pytest.raises(S7ProtocolError, match="0x0a"):
            proto.check_userdata_response(response, S7UserDataGroup.TIME, S7UserDataSubfunction.SET_CLOCK)

    def test_null_ack_with_parameter_error_rejected(self) -> None:
        pdu = bytearray(self.SET_CLOCK_ACK)
        pdu[20:22] = bytes([0x81, 0x04])  # parameter error code
        with pytest.raises(S7ProtocolError):
            S7Protocol().parse_response(bytes(pdu))

    def test_other_return_codes_still_rejected_with_null_ack(self) -> None:
        pdu = bytearray(self.SET_CLOCK_ACK)
        pdu[22] = 0x05  # address out of range
        with pytest.raises(S7ProtocolError):
            S7Protocol().parse_response(bytes(pdu))


class TestParseGetClockResponse:
    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def test_valid_bcd_time(self) -> None:
        # BCD: reserved, year=24, month=03, day=15, hour=10, minute=30, second=45, dow=6(Saturday)
        raw_data = struct.pack(">BBBBBBBB", 0x00, 0x24, 0x03, 0x15, 0x10, 0x30, 0x45, 0x06)
        response = {"data": {"data": raw_data}}
        result = self.proto.parse_get_clock_response(response)
        assert result.year == 2024
        assert result.month == 3
        assert result.day == 15
        assert result.hour == 10
        assert result.minute == 30
        assert result.second == 45

    def test_year_90_is_1990(self) -> None:
        raw_data = struct.pack(">BBBBBBBB", 0x00, 0x90, 0x01, 0x01, 0x00, 0x00, 0x00, 0x01)
        response = {"data": {"data": raw_data}}
        result = self.proto.parse_get_clock_response(response)
        assert result.year == 1990

    def test_ten_byte_native_layout(self) -> None:
        # reserved, century, then 1990-01-01 00:00:00 (year, month, day, hour, minute, second, ms/weekday)
        raw_data = bytes([0x00, 0x19, 0x90, 0x01, 0x01, 0x00, 0x00, 0x00, 0x00, 0x01])
        result = self.proto.parse_get_clock_response({"data": {"data": raw_data}})
        assert result == datetime(1990, 1, 1, 0, 0, 0)

    def test_ten_byte_with_milliseconds_and_century(self) -> None:
        raw_data = bytes([0x00, 0x20, 0x26, 0x10, 0x07, 0x12, 0x30, 0x45, 0x12, 0x34])
        result = self.proto.parse_get_clock_response({"data": {"data": raw_data}})
        assert result == datetime(2026, 10, 7, 12, 30, 45, 123000)

    def test_ten_byte_invalid_milliseconds_rejected(self) -> None:
        raw_data = bytes([0x00, 0x20, 0x26, 0x10, 0x07, 0x12, 0x30, 0x45, 0xFF, 0x04])
        with pytest.raises(S7ProtocolError, match="invalid BCD"):
            self.proto.parse_get_clock_response({"data": {"data": raw_data}})

    @pytest.mark.parametrize("digit", range(0xA, 0x10))
    def test_ten_byte_invalid_millisecond_ones_digit_rejected(self, digit: int) -> None:
        raw_data = bytes([0x00, 0x20, 0x26, 0x10, 0x07, 0x12, 0x30, 0x45, 0x12, digit << 4 | 0x03])
        with pytest.raises(S7ProtocolError, match="invalid BCD"):
            self.proto.parse_get_clock_response({"data": {"data": raw_data}})

    def test_short_data_rejected(self) -> None:
        response = {"data": {"data": b"\x00\x01"}}
        with pytest.raises(S7ProtocolError, match="ten bytes"):
            self.proto.parse_get_clock_response(response)

    def test_invalid_bcd_date_rejected(self) -> None:
        # Month=99 is invalid
        raw_data = struct.pack(">BBBBBBBB", 0x00, 0x24, 0x99, 0x15, 0x10, 0x30, 0x45, 0x06)
        response = {"data": {"data": raw_data}}
        with pytest.raises(S7ProtocolError, match="invalid BCD"):
            self.proto.parse_get_clock_response(response)


class TestParseParameterEdgeCases:
    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def test_empty_parameters(self) -> None:
        result = self.proto._parse_parameters(b"")
        assert result == {}

    def test_read_response_params_too_short(self) -> None:
        with pytest.raises(S7ProtocolError, match="too short"):
            self.proto._parse_read_response_params(b"\x04")

    def test_write_response_params_too_short(self) -> None:
        with pytest.raises(S7ProtocolError, match="too short"):
            self.proto._parse_write_response_params(b"\x05")

    def test_setup_comm_params_too_short(self) -> None:
        with pytest.raises(S7ProtocolError, match="too short"):
            self.proto._parse_setup_comm_response_params(b"\xf0\x00\x00")


class TestParseDataSection:
    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def test_single_byte(self) -> None:
        result = self.proto._parse_data_section(b"\xff")
        assert result["return_code"] == 0xFF

    def test_two_three_bytes_raw(self) -> None:
        result = self.proto._parse_data_section(b"\xaa\xbb")
        assert result["raw_data"] == b"\xaa\xbb"

    def test_octet_string_transport(self) -> None:
        # Transport size 0x09 = octet string (byte length)
        data = struct.pack(">BBH", 0xFF, 0x09, 3) + b"\x01\x02\x03"
        result = self.proto._parse_data_section(data)
        assert result["data"] == b"\x01\x02\x03"

    def test_byte_transport_bit_length(self) -> None:
        # Transport size 0x04 = byte (bit length)
        data = struct.pack(">BBH", 0xFF, 0x04, 24) + b"\x01\x02\x03"  # 24 bits = 3 bytes
        result = self.proto._parse_data_section(data)
        assert result["data"] == b"\x01\x02\x03"


class TestExtractReadData:
    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def test_no_data_in_response(self) -> None:
        with pytest.raises(S7ProtocolError, match="No data"):
            self.proto.extract_read_data({}, None, 0)  # type: ignore[arg-type]

    def test_non_success_return_code(self) -> None:
        response = {"data": {"return_code": 0x05, "data": b""}}
        with pytest.raises(S7ProtocolError, match="Read operation failed"):
            self.proto.extract_read_data(response, None, 0)  # type: ignore[arg-type]

    def test_success(self) -> None:
        from snap7.datatypes import S7WordLen

        response = {
            "parameters": {"function_code": 4, "item_count": 1},
            "data": {"return_code": 0xFF, "transport_size": 4, "data_length": 24, "data": b"\x01\x02\x03"},
        }
        result = self.proto.extract_read_data(response, S7WordLen.BYTE, 3)
        assert result == [1, 2, 3]


class TestCheckWriteResponse:
    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def test_header_error(self) -> None:
        with pytest.raises(S7ProtocolError, match="Write operation failed"):
            self.proto.check_write_response({"error_code": 0x8104})

    def test_data_section_error(self) -> None:
        with pytest.raises(S7ProtocolError, match="Write operation failed"):
            self.proto.check_write_response(
                {
                    "parameters": {"function_code": 5, "item_count": 1},
                    "raw_data": b"\x05",
                    "error_code": 0,
                    "data": {"return_code": 0x05},
                }
            )

    def test_success_with_data(self) -> None:
        # Should not raise
        self.proto.check_write_response(
            {
                "parameters": {"function_code": 5, "item_count": 1},
                "raw_data": b"\xff",
                "error_code": 0,
                "data": {"return_code": 0xFF},
            }
        )

    def test_success_without_data(self) -> None:
        # A bare ACK does not acknowledge a WRITE item.
        with pytest.raises(S7ProtocolError):
            self.proto.check_write_response({"error_code": 0})


class TestValidatePDUReference:
    def setup_method(self) -> None:
        self.proto = S7Protocol()
        self.proto.sequence = 5

    def test_matching(self) -> None:
        # Should not raise
        self.proto.validate_pdu_reference(5)

    def test_stale(self) -> None:
        from snap7.error import S7StalePacketError

        with pytest.raises(S7StalePacketError):
            self.proto.validate_pdu_reference(3)

    def test_lost(self) -> None:
        from snap7.error import S7PacketLostError

        with pytest.raises(S7PacketLostError):
            self.proto.validate_pdu_reference(7)


class TestPlcControlParams:
    """Verify PLC control PDUs use the correct PI service format."""

    def test_stop_params_match_c_library(self) -> None:
        expected = bytes.fromhex("29000000000009") + b"P_PROGRAM"
        assert _STOP_PARAMS == expected
        assert len(_STOP_PARAMS) == 16

    def test_hot_start_params_match_c_library(self) -> None:
        expected = bytes.fromhex("28000000000000fd000009") + b"P_PROGRAM"
        assert _HOT_START_PARAMS == expected
        assert len(_HOT_START_PARAMS) == 20

    def test_cold_start_params_match_c_library(self) -> None:
        expected = bytes.fromhex("28000000000000fd0002432009") + b"P_PROGRAM"
        assert _COLD_START_PARAMS == expected
        assert len(_COLD_START_PARAMS) == 22

    def test_stop_request_contains_p_program(self) -> None:
        proto = S7Protocol()
        request = proto.build_plc_control_request("stop")
        assert b"P_PROGRAM" in request

    def test_hot_start_request_contains_p_program(self) -> None:
        proto = S7Protocol()
        request = proto.build_plc_control_request("hot_start")
        assert b"P_PROGRAM" in request

    def test_cold_start_contains_cold_flag(self) -> None:
        proto = S7Protocol()
        request = proto.build_plc_control_request("cold_start")
        assert b"P_PROGRAM" in request
        assert b"C " in request

    def test_invalid_operation(self) -> None:
        proto = S7Protocol()
        with pytest.raises(ValueError, match="Unknown PLC control operation"):
            proto.build_plc_control_request("invalid")


class TestParseForceTable:
    """Unit tests for _parse_force_szl (SZL 0x0025 parser)."""

    def test_empty_data(self) -> None:
        from snap7.client import _parse_force_szl

        assert _parse_force_szl(b"") == []

    def test_single_entry(self) -> None:
        from snap7.client import _parse_force_szl
        from snap7.type import ForceEntry

        # PE byte 10, bit 3, value True
        raw = struct.pack(">HHBBxx", 0x0081, 10, 3, 0x01)
        result = _parse_force_szl(raw)
        assert len(result) == 1
        assert result[0] == ForceEntry(area=0x0081, byte_offset=10, bit=3, value=True)

    def test_multiple_entries(self) -> None:
        from snap7.client import _parse_force_szl
        from snap7.type import ForceEntry

        raw = struct.pack(">HHBBxx", 0x0081, 0, 0, 0x01)  # PE byte 0 bit 0 = True
        raw += struct.pack(">HHBBxx", 0x0082, 5, 7, 0x00)  # PA byte 5 bit 7 = False
        result = _parse_force_szl(raw)
        assert len(result) == 2
        assert result[0] == ForceEntry(area=0x0081, byte_offset=0, bit=0, value=True)
        assert result[1] == ForceEntry(area=0x0082, byte_offset=5, bit=7, value=False)

    def test_truncated_data(self) -> None:
        from snap7.client import _parse_force_szl

        # 5 bytes is less than one 8-byte entry
        assert _parse_force_szl(b"\x00\x81\x00\x02\x03") == []


class TestSessionPassword:
    """Tests for session password encoding and PDU building."""

    def setup_method(self) -> None:
        self.proto = S7Protocol()

    def test_encode_password_known_vector(self) -> None:
        """The encoded SECRET vector matches native Snap7 and the Lean corpus."""
        encoded = S7Protocol.encode_password("SECRET")
        assert len(encoded) == 8
        assert encoded == bytes([6, 16, 16, 23, 0, 22, 117, 99])

    def test_encode_password_empty(self) -> None:
        with pytest.raises(ValueError):
            S7Protocol.encode_password("")

    def test_encode_password_max_length(self) -> None:
        """8-character password uses all 8 bytes."""
        encoded = S7Protocol.encode_password("ABCDEFGH")
        assert len(encoded) == 8
        assert encoded[0] == (ord("A") ^ 0x55)

    def test_encode_password_rejects_long(self) -> None:
        with pytest.raises(ValueError):
            S7Protocol.encode_password("ABCDEFGHIJK")

    def test_set_session_password_request_structure(self) -> None:
        """Verify the set session password PDU structure."""
        encoded = self.proto.encode_password("test")
        request = self.proto.build_set_session_password_request(encoded)

        # S7 header
        assert request[0] == 0x32  # Protocol ID
        assert request[1] == 0x07  # USERDATA PDU type

        # Parameter section offset = 10 (USERDATA header)
        # param[4] = 0x11 (method = request)
        assert request[14] == 0x11
        # param[5] = 0x45 (type 4 | group 5 = Security)
        assert request[15] == 0x45
        # param[6] = 0x01 (subfunction = set password)
        assert request[16] == 0x01

        # Data section starts after 10 + 8 = 18
        assert request[18:20] == b"\xff\x09"
        # data[2:4] = length = 8
        data_len = struct.unpack(">H", request[20:22])[0]
        assert data_len == 8
        # data[4:12] = encoded password
        assert request[22:30] == encoded

    def test_clear_session_password_request_structure(self) -> None:
        """Verify the clear session password PDU structure."""
        request = self.proto.build_clear_session_password_request()

        assert request[0] == 0x32  # Protocol ID
        assert request[1] == 0x07  # USERDATA PDU type

        # param[5] = 0x45 (type 4 | group 5 = Security)
        assert request[15] == 0x45
        # param[6] = 0x02 (subfunction = clear password)
        assert request[16] == 0x02

        # Data section length = 0
        data_len = struct.unpack(">H", request[20:22])[0]
        assert data_len == 0

    def test_check_userdata_response_success(self) -> None:
        """Successful USERDATA response should not raise."""
        response: dict[str, Any] = {
            "parameters": {"error_code": 0, "group": 5, "subfunction": 1},
            "data": {"return_code": 0xFF, "transport_size": 0x09},
        }
        self.proto.check_userdata_response(response)  # should not raise

    def test_check_userdata_response_param_error(self) -> None:
        """USERDATA response with parameter error should raise."""
        response: dict[str, Any] = {
            "parameters": {"error_code": 0xD602},
            "data": {"return_code": 0xFF},
        }
        with pytest.raises(S7ProtocolError, match="USERDATA request failed"):
            self.proto.check_userdata_response(response)

    def test_check_userdata_response_data_error(self) -> None:
        """USERDATA response with data-level error should raise."""
        response: dict[str, Any] = {
            "parameters": {"error_code": 0},
            "data": {"return_code": 0x03},  # "Accessing the object not allowed"
        }
        with pytest.raises(S7ProtocolError, match="USERDATA request failed"):
            self.proto.check_userdata_response(response)
