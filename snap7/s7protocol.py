"""
S7 protocol implementation.

Handles S7 PDU encoding/decoding and protocol operations.
"""

import struct
import logging
from datetime import datetime
from typing import List, Dict, Any, Optional, Tuple
from enum import IntEnum

from .datatypes import S7Area, S7WordLen, S7DataTypes
from .error import S7ProtocolError, S7StalePacketError, S7PacketLostError, get_protocol_error_message
from .type import BlocksList, TS7BlockInfo

logger = logging.getLogger(__name__)


class S7Function(IntEnum):
    """S7 protocol function codes."""

    READ_AREA = 0x04
    WRITE_AREA = 0x05
    REQUEST_DOWNLOAD = 0x1A
    DOWNLOAD_BLOCK = 0x1B
    DOWNLOAD_ENDED = 0x1C
    START_UPLOAD = 0x1D
    UPLOAD = 0x1E
    END_UPLOAD = 0x1F
    PLC_CONTROL = 0x28
    PLC_STOP = 0x29
    SETUP_COMMUNICATION = 0xF0


class S7PDUType(IntEnum):
    """S7 PDU type codes."""

    REQUEST = 0x01
    ACK = 0x02  # Acknowledge without data (e.g., write responses)
    ACK_DATA = 0x03  # Acknowledge with data (e.g., read responses)
    USERDATA = 0x07


class S7UserDataGroup(IntEnum):
    """S7 USER_DATA type groups (from s7_types.h)."""

    PROGRAMMER = 0x01  # grProgrammer
    CYCLIC_DATA = 0x02  # grCyclicData
    BLOCK_INFO = 0x03  # grBlocksInfo
    SZL = 0x04  # grSZL
    SECURITY = 0x05  # grPassword
    TIME = 0x07  # grClock


class S7UserDataSubfunction(IntEnum):
    """S7 USER_DATA subfunctions."""

    # Block info subfunctions
    LIST_ALL = 0x01  # SFun_ListAll
    LIST_BLOCKS_OF_TYPE = 0x02  # SFun_ListBoT
    BLOCK_INFO = 0x03  # SFun_BlkInfo

    # SZL subfunctions
    READ_SZL = 0x01  # SFun_ReadSZL
    SYSTEM_STATE = 0x02  # System state request

    # Security subfunctions
    SET_SESSION_PASSWORD = 0x01
    CLEAR_SESSION_PASSWORD = 0x02

    # Clock subfunctions
    GET_CLOCK = 0x01
    SET_CLOCK = 0x02


# Most replies a client accepts for one USERDATA answer, such as an SZL or a block list.
MAX_USERDATA_FRAGMENTS = 1000

# USER_DATA services whose reply is never fragmented: block info, session passwords and the
# clock. In the public captures every clock, set-clock and block-info reply has the
# last-data-unit flag clear; only SZL and block-list replies set it.
_SINGLE_RESPONSE_SERVICES = frozenset(
    {
        (S7UserDataGroup.BLOCK_INFO, S7UserDataSubfunction.BLOCK_INFO),
        (S7UserDataGroup.SECURITY, S7UserDataSubfunction.SET_SESSION_PASSWORD),
        (S7UserDataGroup.SECURITY, S7UserDataSubfunction.CLEAR_SESSION_PASSWORD),
        (S7UserDataGroup.TIME, S7UserDataSubfunction.GET_CLOCK),
        (S7UserDataGroup.TIME, S7UserDataSubfunction.SET_CLOCK),
    }
)


# S7 data section return codes with human-readable descriptions
S7_RETURN_CODES: Dict[int, str] = {
    0x00: "Reserved",
    0x01: "Hardware error",
    0x03: "Accessing the object not allowed",
    0x05: "Invalid address",
    0x06: "Data type not supported",
    0x07: "Data type inconsistent",
    0x0A: "Object does not exist",
    0x10: "Invalid block type number",
    0x11: "Block not found in storage medium",
    0x12: "Block already exists",
    0x13: "Block is protected",
    0x14: "Block download without proper block first",
    0x19: "Block download sequence error",
    0x1A: "Insufficient working memory",
    0x1B: "Insufficient load memory",
    0x1C: "Not enough work retentive data (instance DBs)",
    0x1D: "Interface error",
    0x1E: "Delete block refused",
    0x20: "Invalid parameter",
    0x21: "PG resource error (max connections reached)",
    0xFF: "Success",
}


def get_return_code_description(return_code: int) -> str:
    """Get human-readable description for S7 return code."""
    if return_code in S7_RETURN_CODES:
        return S7_RETURN_CODES[return_code]
    return "Unknown error"


# PLC control PI service parameter byte sequences (from snap7 C library).
# Stop: function(0x29) + 5 reserved + PI length(9) + "P_PROGRAM"
_STOP_PARAMS = bytes.fromhex("29000000000009") + b"P_PROGRAM"
# Hot start: function(0x28) + 7 reserved + block count(0) + pad(0) + PI length(9) + "P_PROGRAM"
_HOT_START_PARAMS = bytes.fromhex("28000000000000fd000009") + b"P_PROGRAM"
# Cold start: same as hot start but with block "C " before PI service
_COLD_START_PARAMS = bytes.fromhex("28000000000000fd0002432009") + b"P_PROGRAM"
# Compress: function(0x28) + 7 reserved + block count(0) + PI length(5) + "_GARB" (as native Snap7 TReqFunCompress)
_COMPRESS_PARAMS = bytes.fromhex("28000000000000fd000005") + b"_GARB"
# Copy RAM to ROM: like compress but with file system "EP" before PI service "_MODU" (native TReqFunCopyRamToRom)
_COPY_RAM_TO_ROM_PARAMS = bytes.fromhex("28000000000000fd0002455005") + b"_MODU"


class S7Protocol:
    """
    S7 protocol implementation.

    Handles encoding and decoding of S7 PDUs for communication with Siemens PLCs.
    """

    def __init__(self) -> None:
        self.sequence = 0  # Message sequence counter

    def _next_sequence(self) -> int:
        """Get next sequence number for S7 PDU."""
        self.sequence = (self.sequence + 1) & 0xFFFF
        return self.sequence

    def validate_pdu_reference(self, response_sequence: int, expected: Optional[int] = None) -> None:
        """Validate the PDU reference number from a response.

        Compares the response sequence number against the expected sequence.

        Args:
            response_sequence: Sequence number from the response PDU.
            expected: Sequence number of the request; the last one issued if not given.

        Raises:
            ~snap7.error.S7StalePacketError: If response is older than expected (stale).
            ~snap7.error.S7PacketLostError: If response is ahead of expected (packet loss).
        """
        if expected is None:
            expected = self.sequence
        if response_sequence < expected:
            raise S7StalePacketError(f"Stale packet: expected sequence {expected}, got {response_sequence}")
        elif response_sequence > expected:
            raise S7PacketLostError(f"Packet lost: expected sequence {expected}, got {response_sequence}")

    def build_read_request(self, area: S7Area, db_number: int, start: int, word_len: S7WordLen, count: int) -> bytes:
        """
        Build S7 read request PDU.

        Args:
            area: Memory area to read from
            db_number: DB number (for DB area)
            start: Start address/offset
            word_len: Data word length
            count: Number of items to read

        Returns:
            Complete S7 PDU
        """
        # S7 Header (12 bytes)
        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.REQUEST,  # PDU type
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            0x000E,  # Parameter length (14 bytes)
            0x0000,  # Data length (no data for read)
        )

        # Parameter section (14 bytes)
        parameters = struct.pack(
            ">BBB",
            S7Function.READ_AREA,  # Function code
            0x01,  # Item count
            0x12,  # Variable specification
        )

        # Add address specification
        address_spec = S7DataTypes.encode_address(area, db_number, start, word_len, count)
        parameters += address_spec[1:]  # Skip first byte (already included as 0x12)

        return header + parameters

    def build_multi_read_request(self, items: List[Tuple[int, int, int, int]]) -> bytes:
        """Build S7 multi-variable read request PDU.

        Encodes multiple address specifications into a single READ_AREA request
        so the PLC can return all data in one response.

        Args:
            items: List of (area, db_number, start_offset, byte_length) tuples.

        Returns:
            Complete S7 PDU.
        """
        item_count = len(items)

        # Build N * 12-byte address specifications
        addr_spec_parts: list[bytes] = []
        for area_code, db_number, start_offset, byte_length in items:
            addr_spec_parts.append(
                S7DataTypes.encode_address(S7Area(area_code), db_number, start_offset, S7WordLen.BYTE, byte_length)
            )

        # Parameter: function_code(1) + item_count(1) + N * address_spec(12)
        param_data = struct.pack(">BB", S7Function.READ_AREA, item_count) + b"".join(addr_spec_parts)
        param_len = len(param_data)

        # S7 Header (12 bytes)
        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.REQUEST,  # PDU type
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            param_len,  # Parameter length
            0x0000,  # Data length (no data for read)
        )

        return header + param_data

    def extract_multi_read_data(self, response: Dict[str, Any], block_count: int) -> List[bytearray]:
        """Extract per-block data from a multi-variable read response.

        Parses the raw data section which contains N items, each with:
          - return_code (1 byte)
          - transport_size (1 byte)
          - bit_length (2 bytes, big-endian)
          - data (bit_length / 8 bytes)
          - fill byte (1 byte if byte_length is odd and not the last item)

        Args:
            response: Parsed S7 response from :meth:`parse_response`.
            block_count: Expected number of data items.

        Returns:
            List of bytearrays, one per block.

        Raises:
            ~snap7.error.S7ProtocolError: If any item has a non-success return code.
        """
        raw = response.get("raw_data", b"")
        if not raw:
            raise S7ProtocolError("No raw data in multi-read response")
        self._validate_area_response(response, S7Function.READ_AREA, block_count)

        results: List[bytearray] = []
        offset = 0

        for i in range(block_count):
            if offset + 4 > len(raw):
                raise S7ProtocolError(f"Multi-read response truncated at item {i}")

            return_code = raw[offset]
            transport_size = raw[offset + 1]
            bit_length = struct.unpack(">H", raw[offset + 2 : offset + 4])[0]
            offset += 4

            if return_code != 0xFF:
                desc = get_return_code_description(return_code)
                raise S7ProtocolError(f"Multi-read item {i} failed: {desc} (0x{return_code:02x})")

            # Transport size 0x04 means bit length, others mean byte length
            if transport_size == 0x04:
                byte_length = bit_length // 8
            else:
                byte_length = bit_length

            if offset + byte_length > len(raw):
                raise S7ProtocolError(f"Multi-read data truncated at item {i}")

            results.append(bytearray(raw[offset : offset + byte_length]))
            offset += byte_length

            # Fill byte for even alignment (not after the last item)
            if i < block_count - 1 and byte_length % 2 != 0:
                offset += 1

        return results

    def build_write_request(self, area: S7Area, db_number: int, start: int, word_len: S7WordLen, data: bytes) -> bytes:
        """
        Build S7 write request PDU.

        Args:
            area: Memory area to write to
            db_number: DB number (for DB area)
            start: Start address/offset
            word_len: Data word length
            data: Data to write

        Returns:
            Complete S7 PDU
        """
        # Calculate count from data length
        item_size = S7DataTypes.get_size_bytes(word_len, 1)
        if len(data) % item_size:
            raise ValueError("Write data length must be a multiple of the element width")
        count = len(data) // item_size

        # Parameter length: function + item count + address spec
        param_len = 3 + 11  # 14 bytes total

        # Data length: transport size + data
        data_len = 4 + len(data)  # Transport size (4 bytes) + actual data

        # S7 Header
        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.REQUEST,  # PDU type
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            param_len,  # Parameter length
            data_len,  # Data length
        )

        # Parameter section
        parameters = struct.pack(
            ">BBB",
            S7Function.WRITE_AREA,  # Function code
            0x01,  # Item count
            0x12,  # Variable specification
        )

        # Add address specification
        address_spec = S7DataTypes.encode_address(area, db_number, start, word_len, count)
        parameters += address_spec[1:]  # Skip first byte

        # Map word_len to data section transport size
        # Data section uses different transport size codes than address specification:
        # - 0x03 = BIT
        # - 0x04 = BYTE/WORD/DWORD (byte-oriented data)
        # - 0x05 = INT/DINT
        # - 0x07 = REAL
        # - 0x09 = OCTET STRING (CHAR, COUNTER, TIMER)
        transport_size_map = {
            S7WordLen.BIT: 0x03,
            S7WordLen.BYTE: 0x04,
            S7WordLen.CHAR: 0x09,
            S7WordLen.WORD: 0x04,
            S7WordLen.INT: 0x05,
            S7WordLen.DWORD: 0x04,
            S7WordLen.DINT: 0x05,
            S7WordLen.REAL: 0x07,
            S7WordLen.COUNTER: 0x09,
            S7WordLen.TIMER: 0x09,
            # S7-200 counters and timers (word lengths 0x1E and 0x1F) go as byte data with a length in bits,
            # not as an octet string like S7-300/400 counters and timers: libnodave 0.8.5.1, the only other
            # implementation that writes them, does the same (nodave.c, daveAddVarToWriteRequest: da[1] = 4
            # for every area but daveTimer and daveCounter). Not yet confirmed on an S7-200.
            S7WordLen.COUNTER_200: 0x04,
            S7WordLen.TIMER_200: 0x04,
        }
        transport_size = transport_size_map.get(word_len, 0x04)

        # BIT values occupy one byte each; BYTE/WORD/INT lengths are in bits.
        data_length = len(data) if transport_size in (0x03, 0x07, 0x09) else len(data) * 8

        # Data section
        data_section = (
            struct.pack(
                ">BBH",
                0x00,  # Reserved/Error
                transport_size,  # Transport size (proper S7 data section format)
                data_length,
            )
            + data
        )

        return header + parameters + data_section

    def build_setup_communication_request(self, max_amq_caller: int = 1, max_amq_callee: int = 1, pdu_length: int = 480) -> bytes:
        """
        Build S7 setup communication request.

        This negotiates communication parameters with the PLC.
        """
        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.REQUEST,  # PDU type
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            0x0008,  # Parameter length (8 bytes)
            0x0000,  # Data length
        )

        parameters = struct.pack(
            ">BBHHH",
            S7Function.SETUP_COMMUNICATION,  # Function code
            0x00,  # Reserved
            max_amq_caller,  # Max AMQ caller
            max_amq_callee,  # Max AMQ callee
            pdu_length,  # PDU length
        )

        return header + parameters

    def build_plc_control_request(self, operation: str) -> bytes:
        """
        Build PLC control request using the S7 PI service PDU format.

        Args:
            operation: Control operation ('stop', 'hot_start', 'cold_start', 'compress', 'copy_ram_to_rom')

        Returns:
            Complete S7 PDU for PLC control
        """
        params: dict[str, bytes] = {
            "stop": _STOP_PARAMS,
            "hot_start": _HOT_START_PARAMS,
            "cold_start": _COLD_START_PARAMS,
            "compress": _COMPRESS_PARAMS,
            "copy_ram_to_rom": _COPY_RAM_TO_ROM_PARAMS,
        }

        if operation not in params:
            raise ValueError(f"Unknown PLC control operation: {operation}")

        param_data = params[operation]

        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.REQUEST,  # PDU type
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            0x0000,  # Data length
        )

        return header + param_data

    def check_control_response(self, response: Dict[str, Any]) -> None:
        """
        Check PLC control response for errors.

        Args:
            response: Parsed S7 response

        Raises:
            ~snap7.error.S7ProtocolError: If control operation failed
        """
        # For now, just check that we got a response
        # In a full implementation, we would check specific error codes
        if response.get("error_code", 0) != 0:
            raise S7ProtocolError(f"PLC control failed with error: {response['error_code']}")

    def build_compress_request(self) -> bytes:
        """
        Build PLC control request for memory compression.

        Uses PI service "_GARB" (compress memory), as native Snap7 does.

        Returns:
            Complete S7 PDU for compress request
        """
        return self.build_plc_control_request("compress")

    def build_copy_ram_to_rom_request(self) -> bytes:
        """
        Build PLC control request for copying RAM to ROM.

        Uses PI service "_MODU" with the "EP" file system, as native Snap7 does.

        Returns:
            Complete S7 PDU for copy RAM to ROM request
        """
        return self.build_plc_control_request("copy_ram_to_rom")

    # ========================================================================
    # Block Transfer PDU Builders (Upload/Download)
    # ========================================================================

    def build_start_upload_request(self, block_type: int, block_num: int) -> bytes:
        """
        Build start upload request.

        Args:
            block_type: Block type code (0x38=OB, 0x41=DB, 0x42=SDB, 0x43=FC, 0x44=SFC, 0x45=FB, 0x46=SFB)
            block_num: Block number

        Returns:
            Complete S7 PDU for start upload request
        """
        if not 0 <= block_type <= 0xFF:
            raise ValueError("block_type must fit in one byte")
        if not 0 <= block_num <= 99999:
            raise ValueError("block_num must be between 0 and 99999")

        # TReqFunStartUploadParams: function, six reserved bytes, one-byte
        # upload ID, then the nine-byte block address `_0TNNNNNA`.
        block_addr = b"_0" + bytes((block_type,)) + f"{block_num:05d}".encode("ascii") + b"A"
        param_data = bytes((S7Function.START_UPLOAD,)) + bytes(7) + bytes((len(block_addr),)) + block_addr

        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.REQUEST,  # PDU type
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            0x0000,  # Data length
        )

        return header + param_data

    def build_upload_request(self, upload_id: int) -> bytes:
        """
        Build upload request to get block data.

        Args:
            upload_id: Upload ID from start upload response

        Returns:
            Complete S7 PDU for upload request
        """
        if not 0 <= upload_id <= 0xFF:
            raise ValueError("upload_id must fit in one byte")
        param_data = bytes((S7Function.UPLOAD,)) + bytes(6) + bytes((upload_id,))

        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.REQUEST,  # PDU type
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            0x0000,  # Data length
        )

        return header + param_data

    def build_end_upload_request(self, upload_id: int) -> bytes:
        """
        Build end upload request.

        Args:
            upload_id: Upload ID from start upload response

        Returns:
            Complete S7 PDU for end upload request
        """
        if not 0 <= upload_id <= 0xFF:
            raise ValueError("upload_id must fit in one byte")
        param_data = bytes((S7Function.END_UPLOAD,)) + bytes(6) + bytes((upload_id,))

        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.REQUEST,  # PDU type
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            0x0000,  # Data length
        )

        return header + param_data

    def parse_start_upload_response(self, response: Dict[str, Any]) -> Dict[str, Any]:
        """
        Parse start upload response.

        Returns:
            Dictionary with upload_id and block_length
        """
        raw_params = response.get("raw_parameters", b"")
        if len(raw_params) != 16 or raw_params[0] != S7Function.START_UPLOAD:
            raise S7ProtocolError("Invalid start-upload response parameters")
        try:
            block_length = int(raw_params[11:16].decode("ascii"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise S7ProtocolError("Invalid start-upload block length") from exc
        return {"upload_id": raw_params[7], "block_length": block_length}

    def parse_upload_fragment(
        self,
        response: Dict[str, Any],
        *,
        first_fragment: bool = False,
        include_block_header: bool = False,
    ) -> Tuple[bytes, bool]:
        """Validate and decode one upload response fragment."""
        raw_params = response.get("raw_parameters", b"")
        if len(raw_params) != 2 or raw_params[0] != S7Function.UPLOAD or raw_params[1] not in (0, 1):
            raise S7ProtocolError("Invalid upload response parameters")

        raw_data = response.get("raw_data", b"")
        if len(raw_data) < 4:
            raise S7ProtocolError("Upload response data is truncated")
        declared_length, marker = struct.unpack(">HH", raw_data[:4])
        if marker != 0x00FB:
            raise S7ProtocolError("Invalid upload response data marker")
        if declared_length != len(raw_data) - 4:
            raise S7ProtocolError("Upload response data length mismatch")
        payload = raw_data[4:]
        if first_fragment and not include_block_header:
            compact_header_size = 36
            if len(payload) < compact_header_size:
                raise S7ProtocolError("First upload response is missing its compact block header")
            payload = payload[compact_header_size:]
        return payload, raw_params[1] == 0

    def parse_upload_response(self, response: Dict[str, Any]) -> bytes:
        """
        Parse upload response and extract block data.

        Returns:
            Block data bytes
        """
        payload, _ = self.parse_upload_fragment(response)
        return payload

    def check_end_upload_response(self, response: Dict[str, Any]) -> None:
        """Require a canonical END_UPLOAD acknowledgement."""
        if response.get("raw_parameters", b"") != bytes((S7Function.END_UPLOAD,)):
            raise S7ProtocolError("Invalid end-upload response")
        if response.get("raw_data", b""):
            raise S7ProtocolError("End-upload response must not contain data")

    def build_download_request(self, block_type: int, block_num: int, block_data: bytes) -> bytes:
        """
        Build request download request.

        Args:
            block_type: Block type code
            block_num: Block number
            block_data: Block data to download

        Returns:
            Complete S7 PDU for request download
        """
        if not 0 <= block_type <= 0xFF or not 0 <= block_num <= 99999:
            raise ValueError("Invalid block type or number")
        if len(block_data) > 999999:
            raise ValueError("Block is too large for the download request")
        if len(block_data) >= 36 and block_data[2] == 1 and block_data[4] == 5:
            mc7_size = struct.unpack(">H", block_data[34:36])[0]
        else:
            mc7_size = len(block_data) - 36 if len(block_data) >= 36 else len(block_data)
        if mc7_size > 999999:
            raise ValueError("MC7 size is too large for the download request")

        block_addr = b"_0" + bytes((block_type,)) + f"{block_num:05d}".encode("ascii") + b"P"
        sizes = b"1" + f"{len(block_data):06d}{mc7_size:06d}".encode("ascii")
        param_data = bytes((S7Function.REQUEST_DOWNLOAD, 0, 1)) + bytes(5) + b"\x09" + block_addr + b"\x0d" + sizes

        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.REQUEST,  # PDU type
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            0x0000,  # Data length
        )

        return header + param_data

    @staticmethod
    def parse_download_service_request(pdu: bytes, function: int, block_num: int) -> int:
        """Validate a PLC request for a download slice or completion acknowledgement."""
        if len(pdu) != 28 or pdu[0:2] != bytes((0x32, S7PDUType.REQUEST)):
            raise S7ProtocolError("Invalid PLC download request header")
        sequence, param_len, data_len = struct.unpack(">HHH", pdu[4:10])
        if param_len != 18 or data_len != 0:
            raise S7ProtocolError("Invalid PLC download request lengths")
        params = pdu[10:]
        expected_address = b"_0" + bytes((0x41,)) + f"{block_num:05d}".encode("ascii") + b"P"
        if params[0] != function or params[8] != 9 or params[9:] != expected_address:
            raise S7ProtocolError("Unexpected PLC download request")
        return int(sequence)

    @staticmethod
    def build_download_fragment_response(sequence: int, is_last: bool, data: bytes) -> bytes:
        """Reply to a PLC DOWNLOAD_BLOCK request with one bounded fragment."""
        if not 0 <= sequence <= 0xFFFF or len(data) > 0xFFFF:
            raise ValueError("Invalid download response sequence or payload length")
        parameters = bytes((S7Function.DOWNLOAD_BLOCK, 0 if is_last else 1))
        payload = struct.pack(">HH", len(data), 0x00FB) + data
        header = struct.pack(">BBHHHHH", 0x32, S7PDUType.ACK_DATA, 0, sequence, 2, len(payload), 0)
        return header + parameters + payload

    @staticmethod
    def build_download_ended_response(sequence: int) -> bytes:
        """Acknowledge the PLC's DOWNLOAD_ENDED request."""
        if not 0 <= sequence <= 0xFFFF:
            raise ValueError("Invalid download response sequence")
        return struct.pack(">BBHHHHH", 0x32, S7PDUType.ACK_DATA, 0, sequence, 1, 0, 0) + bytes((S7Function.DOWNLOAD_ENDED,))

    def build_delete_block_request(self, block_type: int, block_num: int) -> bytes:
        """
        Build delete block request.

        Uses PLC_CONTROL with PI service "_DELE" for block deletion.

        Args:
            block_type: Block type code
            block_num: Block number

        Returns:
            Complete S7 PDU for delete block request
        """
        # PI service for delete
        pi_service = b"_DELE"

        # Block specification: type + number + filesystem
        block_spec = f"{block_type:02X}{block_num:05d}P".encode("ascii")

        # Parameter section
        param_data = (
            struct.pack(
                ">BBBBBBBBB",
                S7Function.PLC_CONTROL,  # 0x28
                0x00,  # Reserved
                0x00,  # Reserved
                0x00,  # Reserved
                0x00,  # Reserved
                0x00,  # Reserved
                len(block_spec),  # Block spec length
                len(pi_service),  # PI service length
                0x00,  # Reserved
            )
            + block_spec
            + pi_service
        )

        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.REQUEST,  # PDU type
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            0x0000,  # Data length
        )

        return header + param_data

    # ========================================================================
    # USER_DATA PDU Builders (Chunk 3 of protocol implementation)
    # ========================================================================

    def build_list_blocks_request(self) -> bytes:
        """
        Build USER_DATA request for listing all blocks.

        Returns:
            Complete S7 PDU for list blocks request
        """
        # USER_DATA PDU format:
        # - S7 header (10 bytes)
        # - Parameter section (8 bytes for USER_DATA)
        # - Data section (4 bytes for list blocks)

        # Parameter section for USER_DATA request
        # Format: header + method + type|group + subfunction + seq
        param_data = struct.pack(
            ">BBBBBBBB",
            0x00,  # Reserved
            0x01,  # Parameter count
            0x12,  # Type/length header
            0x04,  # Length of following data
            0x11,  # Method (0x11 = request)
            0x43,  # Type (4=request) | Group (3=grBlocksInfo)
            S7UserDataSubfunction.LIST_ALL,  # Subfunction (0x01 = list all)
            0x00,  # DataRef (0x00 for initial request)
        )

        # Data section: return code placeholder
        data_section = struct.pack(
            ">BBH",
            0x0A,  # Return value (request)
            0x00,  # Transport size
            0x0000,  # Length (0 for request)
        )

        # S7 header for USER_DATA
        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.USERDATA,  # PDU type (0x07)
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            len(data_section),  # Data length
        )

        return header + param_data + data_section

    def build_list_blocks_of_type_request(self, block_type: int) -> bytes:
        """
        Build USER_DATA request for listing blocks of a specific type.

        Args:
            block_type: Block type code (e.g., 0x41 for DB)

        Returns:
            Complete S7 PDU for list blocks of type request
        """
        # Parameter section for USER_DATA request
        param_data = struct.pack(
            ">BBBBBBBB",
            0x00,  # Reserved
            0x01,  # Parameter count
            0x12,  # Type/length header
            0x04,  # Length of following data
            0x11,  # Method (0x11 = request)
            0x43,  # Type (4=request) | Group (3=grBlocksInfo)
            S7UserDataSubfunction.LIST_BLOCKS_OF_TYPE,  # Subfunction (0x02)
            0x00,  # DataRef (0x00 for initial request)
        )

        # Data section: block type (0x30 prefix + type per Snap7 C format)
        data_section = struct.pack(">BBHBB", 0xFF, 0x09, 2, 0x30, block_type)

        # S7 header for USER_DATA
        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.USERDATA,  # PDU type (0x07)
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            len(data_section),  # Data length
        )

        return header + param_data + data_section

    def parse_list_blocks_response(self, response: Dict[str, Any]) -> Dict[str, int]:
        """
        Parse list blocks response and extract block counts.

        Args:
            response: Parsed S7 response

        Returns:
            Dictionary mapping block type names to counts
        """
        result = {
            "OBCount": 0,
            "FBCount": 0,
            "FCCount": 0,
            "SFBCount": 0,
            "SFCCount": 0,
            "DBCount": 0,
            "SDBCount": 0,
        }

        data_info = response.get("data", {})
        raw_data = data_info.get("data", b"")

        # Native Snap7 requires exactly seven four-byte entries (28 bytes)
        if len(raw_data) != 28:
            raise S7ProtocolError("Block-count response must contain exactly seven entries (28 bytes)")

        # Parse block entries (4 bytes each: 0x30 | type | count_hi | count_lo)
        # Block type codes
        type_to_name = {
            0x38: "OBCount",  # Organization Block
            0x41: "DBCount",  # Data Block
            0x42: "SDBCount",  # System Data Block
            0x43: "FCCount",  # Function
            0x44: "SFCCount",  # System Function
            0x45: "FBCount",  # Function Block
            0x46: "SFBCount",  # System Function Block
        }

        seen: set[int] = set()
        for offset in range(0, 28, 4):
            indicator = raw_data[offset]
            block_type = raw_data[offset + 1]
            count = struct.unpack(">H", raw_data[offset + 2 : offset + 4])[0]

            if indicator != 0x30 or block_type not in type_to_name:
                raise S7ProtocolError("Invalid block-count response entry")
            if block_type in seen:
                raise S7ProtocolError("Duplicate block type in block-count response")
            seen.add(block_type)
            result[type_to_name[block_type]] = count

        return result

    def parse_list_blocks_of_type_response(self, response: Dict[str, Any]) -> List[int]:
        """
        Parse list blocks of type response and extract block numbers.

        Args:
            response: Parsed S7 response

        Returns:
            List of block numbers
        """
        result: List[int] = []

        data_info = response.get("data", {})
        raw_data = data_info.get("data", b"")

        if not raw_data:
            return result
        if len(raw_data) % 4 != 0:
            raise S7ProtocolError("Block-list response length is not a multiple of four")

        # Parse block entries (4 bytes each per TDataFunGetBotItem:
        # BlockNum(2) + Unknown(1) + BlockLang(1))
        offset = 0
        while offset + 4 <= len(raw_data):
            block_num = struct.unpack(">H", raw_data[offset : offset + 2])[0]
            result.append(block_num)
            offset += 4

        return result

    def build_get_block_info_request(self, block_type: int, block_num: int) -> bytes:
        """
        Build USER_DATA request for getting block information.

        Args:
            block_type: Block type code (0x38=OB, 0x41=DB, 0x42=SDB, 0x43=FC, 0x44=SFC, 0x45=FB, 0x46=SFB)
            block_num: Block number

        Returns:
            Complete S7 PDU for get block info request
        """
        # Parameter section for USER_DATA block info request
        param_data = struct.pack(
            ">BBBBBBBB",
            0x00,  # Reserved
            0x01,  # Parameter count
            0x12,  # Type/length header
            0x04,  # Length of following data
            0x11,  # Method (0x11 = request)
            0x43,  # Type (4=request) | Group (3=grBlocksInfo)
            S7UserDataSubfunction.BLOCK_INFO,  # Subfunction (0x03)
            0x00,  # DataRef (0x00 for initial request)
        )

        # Data section: [0x30, type, ASCII_num(5), 'A'] per Snap7 C TReqDataBlockInfo
        # Block number is 5-digit zero-padded ASCII (e.g., 1 -> "00001")
        block_num_ascii = f"{block_num:05d}".encode("ascii")
        data_payload = struct.pack(">BB", 0x30, block_type) + block_num_ascii + b"A"
        data_section = struct.pack(">BBH", 0xFF, 0x09, len(data_payload)) + data_payload

        # S7 header for USER_DATA
        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.USERDATA,  # PDU type (0x07)
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            len(data_section),  # Data length
        )

        return header + param_data + data_section

    def parse_get_block_info_response(self, response: Dict[str, Any]) -> Dict[str, Any]:
        """
        Parse get block info response.

        Args:
            response: Parsed S7 response

        Returns:
            Dictionary with block info fields
        """
        result: Dict[str, Any] = {
            "block_type": 0,
            "block_number": 0,
            "block_lang": 0,
            "block_flags": 0,
            "mc7_size": 0,
            "load_size": 0,
            "local_data": 0,
            "sbb_length": 0,
            "checksum": 0,
            "version": 0,
            "code_date": b"",
            "intf_date": b"",
            "author": b"",
            "family": b"",
            "header": b"",
        }

        data_info = response.get("data", {})
        raw_data = data_info.get("data", b"")

        if len(raw_data) != 78:
            raise S7ProtocolError("Block-info response must contain exactly 78 bytes")

        # Parse block info structure per TResDataBlockInfo layout
        result["block_type"] = raw_data[1]
        result["block_flags"] = raw_data[9]
        result["block_lang"] = raw_data[10]
        result["block_number"] = struct.unpack(">H", raw_data[12:14])[0]
        result["load_size"] = struct.unpack(">I", raw_data[14:18])[0]
        result["sbb_length"] = struct.unpack(">H", raw_data[34:36])[0]
        result["local_data"] = struct.unpack(">H", raw_data[38:40])[0]
        result["mc7_size"] = struct.unpack(">H", raw_data[40:42])[0]
        result["version"] = raw_data[66]
        result["checksum"] = struct.unpack(">H", raw_data[68:70])[0]

        # Dates (6 bytes each: ms(2) + days(2) + reserved(2))
        result["code_date"] = raw_data[22:28]
        result["intf_date"] = raw_data[28:34]

        # Strings (8 bytes each)
        result["author"] = raw_data[42:50]
        result["family"] = raw_data[50:58]
        result["header"] = raw_data[58:66]

        return result

    def parse_list_blocks(self, response: Dict[str, Any]) -> BlocksList:
        """Parse list blocks response directly into a :class:`~snap7.type.BlocksList`.

        Consolidates the dict→struct conversion that used to live in both
        the sync and async clients so the field mapping is declared once.
        """
        return build_blocks_list_from_dict(self.parse_list_blocks_response(response))

    def parse_get_block_info(self, response: Dict[str, Any]) -> TS7BlockInfo:
        """Parse block info response directly into a :class:`~snap7.type.TS7BlockInfo`.

        Consolidates the dict→struct conversion that used to live in both
        the sync and async clients.
        """
        return build_block_info_from_dict(self.parse_get_block_info_response(response))

    def build_read_szl_request(self, szl_id: int, szl_index: int) -> bytes:
        """
        Build USER_DATA request for reading SZL (System Status List).

        Args:
            szl_id: SZL identifier
            szl_index: SZL index

        Returns:
            Complete S7 PDU for read SZL request
        """
        # Parameter section for USER_DATA SZL request
        param_data = struct.pack(
            ">BBBBBBBB",
            0x00,  # Reserved
            0x01,  # Parameter count
            0x12,  # Type/length header
            0x04,  # Length of following data
            0x11,  # Method (0x11 = request)
            0x44,  # Type (4=request) | Group (4=grSZL)
            S7UserDataSubfunction.READ_SZL,  # Subfunction (0x01)
            0x00,  # DataRef (0x00 for initial request)
        )

        # Data section: SZL ID and Index
        data_section = struct.pack(
            ">BBHHH",
            0xFF,  # Return value (0xFF, as engineering tools and native Snap7 send for requests carrying data)
            0x09,  # Transport size (octet string)
            0x0004,  # Length (4 bytes for ID + Index)
            szl_id,  # SZL ID
            szl_index,  # SZL Index
        )

        # S7 header for USER_DATA
        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.USERDATA,  # PDU type (0x07)
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            len(data_section),  # Data length
        )

        return header + param_data + data_section

    def build_userdata_followup_request(self, group: int, subfunction: int, sequence_number: int) -> bytes:
        """
        Build USERDATA follow-up request for multi-packet responses.

        Args:
            group: USERDATA group (e.g., 4 for SZL, 3 for block info)
            subfunction: Subfunction code
            sequence_number: Sequence number from the previous response

        Returns:
            Complete S7 PDU for follow-up request
        """
        # Parameter section as sent by engineering tools for continuation requests: 12 bytes, method 0x12,
        # DataRef = sequence_number, followed by last-data-unit and error code fields set to zero
        type_group = 0x40 | (group & 0x0F)  # Type 4 (request) | group
        param_data = struct.pack(
            ">BBBBBBBBBBBB",
            0x00,  # Reserved
            0x01,  # Parameter count
            0x12,  # Type/length header
            0x08,  # Length of following data
            0x12,  # Method (0x12)
            type_group,  # Type | Group
            subfunction,  # Subfunction
            sequence_number,  # DataRef from previous response
            0x00,  # Last data unit
            0x00,  # Reserved
            0x00,  # Error code high
            0x00,  # Error code low
        )

        # Minimal data section for follow-up
        data_section = struct.pack(
            ">BBH",
            0x0A,  # Return value (request)
            0x00,  # Transport size
            0x0000,  # Length (0 bytes)
        )

        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.USERDATA,  # PDU type (0x07)
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            len(data_section),  # Data length
        )

        return header + param_data + data_section

    def parse_read_szl_response(self, response: Dict[str, Any], first_fragment: bool = True) -> Dict[str, Any]:
        """
        Parse read SZL response.

        Args:
            response: Parsed S7 response
            first_fragment: If True (default), parse SZL header (ID+Index).
                If False, treat all data as raw payload (follow-up fragments).

        Returns:
            Dictionary with SZL ID, Index, and data
        """
        result: Dict[str, Any] = {
            "szl_id": 0,
            "szl_index": 0,
            "data": b"",
        }

        data_info = response.get("data", {})
        raw_data = data_info.get("data", b"")

        if first_fragment:
            if len(raw_data) < 4:
                return result

            # Parse SZL header: ID (2) + Index (2)
            result["szl_id"] = struct.unpack(">H", raw_data[0:2])[0]
            result["szl_index"] = struct.unpack(">H", raw_data[2:4])[0]
            result["data"] = raw_data[4:]
        else:
            # Follow-up fragments don't include SZL header
            result["data"] = raw_data

        return result

    def build_get_clock_request(self) -> bytes:
        """
        Build USER_DATA request for reading PLC clock.

        Returns:
            Complete S7 PDU for get clock request
        """
        # Parameter section for USER_DATA clock request
        param_data = struct.pack(
            ">BBBBBBBB",
            0x00,  # Reserved
            0x01,  # Parameter count
            0x12,  # Type/length header
            0x04,  # Length of following data
            0x11,  # Method (0x11 = request)
            0x47,  # Type (4=request) | Group (7=grClock)
            S7UserDataSubfunction.GET_CLOCK,  # Subfunction (0x01)
            0x00,  # DataRef (0x00 for initial request)
        )

        # Data section: empty for get clock
        data_section = struct.pack(
            ">BBH",
            0x0A,  # Return value (request)
            0x00,  # Transport size
            0x0000,  # Length (0 bytes)
        )

        # S7 header for USER_DATA
        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.USERDATA,  # PDU type (0x07)
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            len(data_section),  # Data length
        )

        return header + param_data + data_section

    def build_set_clock_request(self, dt: "datetime") -> bytes:
        """
        Build USER_DATA request for setting PLC clock.

        Args:
            dt: Datetime to set

        Returns:
            Complete S7 PDU for set clock request

        Raises:
            ValueError: If the year is outside 1990-2089, which the two-digit S7 year cannot represent.
        """

        # Convert datetime to BCD format
        # BCD encoding: each decimal digit is stored in a nibble
        def to_bcd(value: int) -> int:
            return ((value // 10) << 4) | (value % 10)

        # The two-digit S7 year maps 90-99 to 1990-1999 and 00-89 to 2000-2089
        if not 1990 <= dt.year <= 2089:
            raise ValueError(f"S7 clock supports years 1990-2089, got {dt.year}")
        year = dt.year % 100
        millisecond = dt.microsecond // 1000
        bcd_time = struct.pack(
            ">BBBBBBBBBB",
            0x00,
            0x19,  # Siemens date/time prefix
            to_bcd(year),
            to_bcd(dt.month),  # Month (BCD)
            to_bcd(dt.day),  # Day (BCD)
            to_bcd(dt.hour),  # Hour (BCD)
            to_bcd(dt.minute),  # Minute (BCD)
            to_bcd(dt.second),  # Second (BCD)
            to_bcd(millisecond // 10),
            ((millisecond % 10) << 4) | (dt.isoweekday() % 7 + 1),  # S7 weekday: 1=Sunday .. 7=Saturday
        )

        # Parameter section for USER_DATA clock request
        param_data = struct.pack(
            ">BBBBBBBB",
            0x00,  # Reserved
            0x01,  # Parameter count
            0x12,  # Type/length header
            0x04,  # Length of following data
            0x11,  # Method (0x11 = request)
            0x47,  # Type (4=request) | Group (7=grClock)
            S7UserDataSubfunction.SET_CLOCK,  # Subfunction (0x02)
            0x00,  # DataRef (0x00 for initial request)
        )

        # Data section with BCD time
        data_section = struct.pack(">BBH", 0xFF, 0x09, len(bcd_time)) + bcd_time

        # S7 header for USER_DATA
        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.USERDATA,  # PDU type (0x07)
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            len(data_section),  # Data length
        )

        return header + param_data + data_section

    def parse_get_clock_response(self, response: Dict[str, Any]) -> "datetime":
        """
        Parse get clock response.

        Args:
            response: Parsed S7 response

        Returns:
            Datetime from PLC
        """
        from datetime import datetime as dt_class

        data_info = response.get("data", {})
        raw_data = data_info.get("data", b"")

        # The S7 clock data is ten bytes: reserved, century (0x19/0x20), then year, month, day,
        # hour, minute, second and milliseconds/weekday. The older eight-byte form (no century byte,
        # no milliseconds) is still accepted.
        if len(raw_data) == 10:
            time_bytes = raw_data[2:]
        elif len(raw_data) == 8:
            time_bytes = raw_data[1:]
        else:
            raise S7ProtocolError("Clock response must contain ten bytes (or eight in the legacy form)")

        def from_bcd(value: int) -> int:
            if value >> 4 > 9 or value & 0x0F > 9:
                raise S7ProtocolError("Clock response contains an invalid BCD timestamp")
            return ((value >> 4) * 10) + (value & 0x0F)

        year = from_bcd(time_bytes[0])
        month = from_bcd(time_bytes[1])
        day = from_bcd(time_bytes[2])
        hour = from_bcd(time_bytes[3])
        minute = from_bcd(time_bytes[4])
        second = from_bcd(time_bytes[5])
        microsecond = 0
        if len(raw_data) == 10:
            # Byte 8: milliseconds hundreds/tens (BCD); high nibble of byte 9: milliseconds ones
            millisecond_ones = time_bytes[7] >> 4
            if millisecond_ones > 9:
                raise S7ProtocolError("Clock response contains an invalid BCD timestamp")
            microsecond = (from_bcd(time_bytes[6]) * 10 + millisecond_ones) * 1000

        # The two-digit S7 year maps 90-99 to 1990-1999 and 00-89 to 2000-2089
        full_year = 2000 + year if year < 90 else 1900 + year

        try:
            return dt_class(full_year, month, day, hour, minute, second, microsecond)
        except ValueError as exc:
            raise S7ProtocolError("Clock response contains an invalid BCD timestamp") from exc

    # ========================================================================
    # Session Password PDU Builders (Security / Function Group 5)
    # ========================================================================

    @staticmethod
    def encode_password(password: str) -> bytes:
        """Encode an S7 session password into the 8-byte wire format.

        Snap7 pads with spaces, XORs with ``0x55``, and chains each byte
        from the encoded byte two positions earlier.

        Args:
            password: Plaintext password (max 8 characters).

        Returns:
            8-byte encoded password block.
        """
        raw = password.encode("ascii")
        if not 1 <= len(raw) <= 8:
            raise ValueError("Session password must contain between one and eight ASCII characters")
        raw = raw.ljust(8, b" ")
        encoded = bytearray(8)
        for i in range(8):
            encoded[i] = raw[i] ^ 0x55 ^ (encoded[i - 2] if i >= 2 else 0)
        return bytes(encoded)

    def build_set_session_password_request(self, encoded_password: bytes) -> bytes:
        """Build USERDATA request to set the session password.

        Uses function group 5 (Security), subfunction 1.

        Args:
            encoded_password: 8-byte encoded password from :meth:`encode_password`.

        Returns:
            Complete S7 PDU.
        """
        # Parameter section for USERDATA security request
        param_data = struct.pack(
            ">BBBBBBBB",
            0x00,  # Reserved
            0x01,  # Parameter count
            0x12,  # Type/length header
            0x04,  # Length of following data
            0x11,  # Method (0x11 = request)
            0x45,  # Type (4=request) | Group (5=grSecurity)
            S7UserDataSubfunction.SET_SESSION_PASSWORD,  # Subfunction (0x01)
            0x00,  # DataRef
        )

        # Data section: encoded password
        if len(encoded_password) != 8:
            raise ValueError("Encoded session password must contain eight bytes")
        data_section = struct.pack(">BBH", 0xFF, 0x09, 8) + encoded_password

        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.USERDATA,  # PDU type (0x07)
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            len(data_section),  # Data length
        )

        return header + param_data + data_section

    def build_clear_session_password_request(self) -> bytes:
        """Build USERDATA request to clear the session password.

        Uses function group 5 (Security), subfunction 2.

        Returns:
            Complete S7 PDU.
        """
        param_data = struct.pack(
            ">BBBBBBBB",
            0x00,  # Reserved
            0x01,  # Parameter count
            0x12,  # Type/length header
            0x04,  # Length of following data
            0x11,  # Method (0x11 = request)
            0x45,  # Type (4=request) | Group (5=grSecurity)
            S7UserDataSubfunction.CLEAR_SESSION_PASSWORD,  # Subfunction (0x02)
            0x00,  # DataRef
        )

        data_section = struct.pack(
            ">BBH",
            0x0A,  # Return value (request)
            0x00,  # Transport size
            0x0000,  # Length (0 bytes)
        )

        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.USERDATA,  # PDU type (0x07)
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            len(param_data),  # Parameter length
            len(data_section),  # Data length
        )

        return header + param_data + data_section

    def check_userdata_response(
        self,
        response: Dict[str, Any],
        expected_group: int | None = None,
        expected_subfunction: int | None = None,
        *,
        accept_null_ack: bool = False,
    ) -> None:
        """Check a USERDATA response for errors.

        Verifies both the parameter-level error code and the data section
        return code.

        Args:
            response: Parsed S7 response from :meth:`parse_response`.
            expected_group: Expected function group, if it should be verified.
            expected_subfunction: Expected subfunction, if it should be verified.
            accept_null_ack: For services that return no data (set clock, session passwords). Real PLCs
                acknowledge these with return code 0x0A, transport size 0 and length 0 next to a zero
                parameter error code, which is then a success.

        Raises:
            ~snap7.error.S7ProtocolError: If the response indicates an error.
        """
        params = response.get("parameters", {})
        if isinstance(params, dict):
            param_error = params.get("error_code", 0)
            if param_error != 0:
                error_msg = get_protocol_error_message(param_error)
                raise S7ProtocolError(f"USERDATA request failed: {error_msg} (0x{param_error:04x})")
            if params.get("last_data_unit", 0) not in (0x00, 0x01):
                raise S7ProtocolError(f"Invalid USERDATA last data unit value 0x{params['last_data_unit']:02x}")
            if expected_group is not None and params.get("group") != expected_group:
                raise S7ProtocolError("Unexpected USERDATA response function group")
            if expected_subfunction is not None and params.get("subfunction") != expected_subfunction:
                raise S7ProtocolError("Unexpected USERDATA response subfunction")
            if (expected_group, expected_subfunction) in _SINGLE_RESPONSE_SERVICES and params.get("last_data_unit", 0) != 0:
                raise S7ProtocolError("USERDATA response announces more data for a service that is never fragmented")
        else:
            raise S7ProtocolError("Missing USERDATA response parameters")

        data_info = response.get("data", {})
        if isinstance(data_info, dict):
            return_code = data_info.get("return_code", 0xFF)
            null_ack = (
                accept_null_ack
                and return_code == 0x0A
                and data_info.get("transport_size", 0) == 0
                and data_info.get("data_length", 0) == 0
            )
            if return_code != 0xFF and not null_ack:
                desc = get_return_code_description(return_code)
                raise S7ProtocolError(f"USERDATA request failed: {desc} (0x{return_code:02x})")
            if return_code == 0xFF and data_info.get("transport_size") != 0x09:
                raise S7ProtocolError(
                    f"Invalid USERDATA response transport size 0x{data_info.get('transport_size', 0):02x} (expected 0x09)"
                )
        else:
            raise S7ProtocolError("Missing USERDATA response data")

    @staticmethod
    def check_data_unit_reference(params: Any, first: Optional[int]) -> None:
        """Require a follow-up USERDATA fragment to keep the first fragment's data-unit reference.

        Every fragmented SZL and block-list conversation in the public captures keeps it
        constant, and Wireshark reassembles fragments by it.

        Raises:
            ~snap7.error.S7ProtocolError: If the fragment carries another data-unit reference.
        """
        if first is None or not isinstance(params, dict):
            return
        if params.get("data_unit_reference") != first:
            raise S7ProtocolError("USERDATA fragment changes the data-unit reference of the conversation")

    def build_cpu_state_request(self) -> bytes:
        """
        Build the request ``get_cpu_state()`` used to send.

        .. deprecated:: 3.5
           This is a read request without an address specification, which is
           not a valid S7 PDU. The clients read SZL 0x0424 instead; see
           :func:`snap7.szl.parse_cpu_state_szl`. Kept for backwards compatibility.

        Returns:
            S7 PDU for the old CPU state query
        """
        header = struct.pack(
            ">BBHHHH",
            0x32,  # Protocol ID
            S7PDUType.REQUEST,  # PDU type
            0x0000,  # Reserved
            self._next_sequence(),  # Sequence
            0x0001,  # Parameter length
            0x0000,  # Data length
        )

        parameters = struct.pack(">B", 0x04)  # READ_AREA function code, nothing else

        return header + parameters

    def extract_cpu_state(self, response: Dict[str, Any]) -> str:
        """
        Return ``"S7CpuStatusRun"`` whatever the response holds.

        .. deprecated:: 3.5
           This never looked at the response. The clients read SZL 0x0424
           instead; see :func:`snap7.szl.parse_cpu_state_szl`. Kept for
           backwards compatibility.

        Args:
            response: Parsed S7 response (ignored)

        Returns:
            Always ``"S7CpuStatusRun"``
        """
        return "S7CpuStatusRun"

    def parse_response(self, pdu: bytes) -> Dict[str, Any]:
        """
        Parse S7 response PDU.

        Args:
            pdu: Complete S7 PDU

        Returns:
            Parsed response data
        """
        if len(pdu) < 10:
            raise S7ProtocolError("PDU too short for S7 response header")

        # First peek at PDU type to determine header size
        pdu_type = pdu[1]

        if pdu_type == S7PDUType.USERDATA:
            # USERDATA PDUs have a 10-byte header (no error_class/error_code in header)
            if len(pdu) < 10:
                raise S7ProtocolError("PDU too short for USERDATA header")
            header = struct.unpack(">BBHHHH", pdu[:10])
            protocol_id, pdu_type, reserved, sequence, param_len, data_len = header
            error_class = 0
            error_code = 0
            offset = 10
        else:
            # ACK/ACK_DATA PDUs have a 12-byte header (with error_class/error_code)
            if len(pdu) < 12:
                raise S7ProtocolError("PDU too short for ACK/ACK_DATA header")
            header = struct.unpack(">BBHHHHBB", pdu[:12])
            protocol_id, pdu_type, reserved, sequence, param_len, data_len, error_class, error_code = header
            offset = 12

        if protocol_id != 0x32:
            raise S7ProtocolError(f"Invalid protocol ID: {protocol_id:#02x}")

        # Accept ACK (write responses), ACK_DATA (read responses), and USERDATA response types
        if pdu_type not in (S7PDUType.ACK, S7PDUType.ACK_DATA, S7PDUType.USERDATA):
            raise S7ProtocolError(f"Expected response PDU, got {pdu_type}")

        # Like native Snap7, treat the whole 16-bit header error word as the failure indicator
        combined_error = (error_class << 8) | error_code
        if combined_error != 0:
            error_msg = get_protocol_error_message(combined_error)
            raise S7ProtocolError(
                f"S7 protocol error (class={error_class:#04x}, code={error_code:#04x}): {error_msg}",
                error_code=combined_error,
            )

        response = {
            "sequence": sequence,
            "param_length": param_len,
            "data_length": data_len,
            "parameters": None,
            "data": None,
            "error_code": combined_error,
        }

        # Parse parameters if present
        if param_len > 0:
            if offset + param_len > len(pdu):
                raise S7ProtocolError("Parameter section extends beyond PDU")

            param_data = pdu[offset : offset + param_len]
            response["raw_parameters"] = param_data
            response["parameters"] = self._parse_parameters(param_data)
            offset += param_len

        # Parse data if present
        if data_len > 0:
            if offset + data_len > len(pdu):
                raise S7ProtocolError("Data section extends beyond PDU")

            data_section = pdu[offset : offset + data_len]
            function_code = (response.get("parameters") or {}).get("function_code")
            if function_code == S7Function.WRITE_AREA:
                # WRITE data is an array of acknowledgement codes, not a READ item header.
                response["data"] = {"return_code": data_section[0]}
            elif function_code == S7Function.UPLOAD:
                response["data"] = {"data": data_section}
            else:
                parameters = response.get("parameters") or {}
                validate_item_length = function_code != S7Function.READ_AREA or parameters.get("item_count") == 1
                response["data"] = self._parse_data_section(
                    data_section,
                    validate_length=validate_item_length,
                )
            response["raw_data"] = data_section
            offset += data_len

        if offset != len(pdu):
            raise S7ProtocolError("S7 response contains trailing bytes")

        if pdu_type == S7PDUType.USERDATA:
            # The null acknowledgement is only a success for no-data services; callers that expect data
            # run check_userdata_response again without accept_null_ack.
            self.check_userdata_response(response, accept_null_ack=True)

        return response

    def _parse_parameters(self, param_data: bytes) -> Dict[str, Any]:
        """Parse S7 parameter section."""
        if len(param_data) < 1:
            return {}

        # Detect USERDATA response parameters:
        # byte 0 = 0x00 (reserved), len >= 12, byte 2 = 0x12, byte 4 = 0x12 (method=response)
        if param_data[0] == 0x00 and len(param_data) >= 5 and param_data[2] == 0x12 and param_data[4] == 0x12:
            if len(param_data) != 12:
                raise S7ProtocolError("USERDATA response parameters must contain exactly 12 bytes")
            return self._parse_userdata_response_params(param_data)

        function_code = param_data[0]

        if function_code == S7Function.READ_AREA:
            return self._parse_read_response_params(param_data)
        elif function_code == S7Function.WRITE_AREA:
            return self._parse_write_response_params(param_data)
        elif function_code == S7Function.SETUP_COMMUNICATION:
            return self._parse_setup_comm_response_params(param_data)
        else:
            return {"function_code": function_code}

    def _parse_read_response_params(self, param_data: bytes) -> Dict[str, Any]:
        """Parse read area response parameters."""
        if len(param_data) < 2:
            raise S7ProtocolError("Read response parameters too short")

        function_code = param_data[0]
        item_count = param_data[1]

        return {"function_code": function_code, "item_count": item_count}

    def _parse_write_response_params(self, param_data: bytes) -> Dict[str, Any]:
        """Parse write area response parameters."""
        if len(param_data) < 2:
            raise S7ProtocolError("Write response parameters too short")

        function_code = param_data[0]
        item_count = param_data[1]

        return {"function_code": function_code, "item_count": item_count}

    def _parse_setup_comm_response_params(self, param_data: bytes) -> Dict[str, Any]:
        """Parse setup communication response parameters."""
        if len(param_data) < 8:
            raise S7ProtocolError("Setup communication response parameters too short")

        function_code, reserved, max_amq_caller, max_amq_callee, pdu_length = struct.unpack(">BBHHH", param_data[:8])

        return {
            "function_code": function_code,
            "max_amq_caller": max_amq_caller,
            "max_amq_callee": max_amq_callee,
            "pdu_length": pdu_length,
        }

    def _parse_userdata_response_params(self, param_data: bytes) -> Dict[str, Any]:
        """Parse USERDATA response parameter section (12 bytes).

        Layout:
            [0]    Reserved (0x00)
            [1]    Parameter count (0x01)
            [2]    Type header (0x12)
            [3]    Length of following data (0x08 for response)
            [4]    Method (0x12 = response)
            [5]    Type (high nibble) | Group (low nibble)
            [6]    Subfunction
            [7]    Sequence number (used as DataRef in follow-up)
            [8]    Data unit reference
            [9]    Last data unit (0x00 = last, 0x01 = more)
            [10-11] Error code
        """
        type_group = param_data[5]
        group = type_group & 0x0F
        subfunction = param_data[6]
        sequence_number = param_data[7]
        data_unit_reference = param_data[8]
        last_data_unit = param_data[9]
        error_code = struct.unpack(">H", param_data[10:12])[0]

        if error_code != 0:
            error_msg = get_protocol_error_message(error_code)
            logger.warning(f"USERDATA response error {error_code:#06x}: {error_msg}")

        return {
            "group": group,
            "subfunction": subfunction,
            "sequence_number": sequence_number,
            "data_unit_reference": data_unit_reference,
            "last_data_unit": last_data_unit,
            "error_code": error_code,
        }

    def _parse_data_section(self, data_section: bytes, *, validate_length: bool = True) -> Dict[str, Any]:
        """Parse S7 data section."""
        if len(data_section) == 1:
            # Simple return code (for write responses)
            return {"return_code": data_section[0], "transport_size": 0, "data_length": 0, "data": b""}
        elif len(data_section) >= 4:
            # Full data header
            return_code = data_section[0]
            transport_size = data_section[1]
            data_length = struct.unpack(">H", data_section[2:4])[0]

            # Extract actual data - length interpretation depends on transport_size
            # Transport size 0x09 (octet string): byte length (USERDATA responses)
            # Transport size 0x00: byte length (USERDATA requests)
            # Transport size 0x04 (byte): bit length (READ_AREA responses)
            if transport_size in (0x00, 0x03, 0x06, 0x07, 0x09):
                # USERDATA uses byte length directly
                byte_length = data_length
            else:
                # READ_AREA responses use bit length
                byte_length = data_length // 8

            if validate_length and 4 + byte_length > len(data_section):
                raise S7ProtocolError("Data item is truncated")
            if validate_length and 4 + byte_length < len(data_section):
                raise S7ProtocolError("Data item contains trailing bytes")
            actual_data = data_section[4 : 4 + byte_length]

            return {"return_code": return_code, "transport_size": transport_size, "data_length": data_length, "data": actual_data}
        else:
            return {"raw_data": data_section}

    def extract_read_data(self, response: Dict[str, Any], word_len: S7WordLen, count: int) -> List[Any]:
        """
        Extract and decode data from read response.

        Args:
            response: Parsed S7 response
            word_len: Expected data word length
            count: Expected number of items

        Returns:
            List of decoded values
        """
        if not response.get("data"):
            raise S7ProtocolError("No data in response")

        data_info = response["data"]
        return_code = data_info.get("return_code", 0)

        if return_code != 0xFF:  # 0xFF = Success
            desc = get_return_code_description(return_code)
            raise S7ProtocolError(f"Read operation failed: {desc} (0x{return_code:02x})")

        raw_data = data_info.get("data", b"")
        self._validate_area_response(response, S7Function.READ_AREA, 1)
        expected = S7DataTypes.get_size_bytes(word_len, count)
        if len(raw_data) != expected:
            raise S7ProtocolError(f"Read response size mismatch: expected {expected} bytes, received {len(raw_data)}")
        transport_size = data_info.get("transport_size")
        expected_length = count if word_len == S7WordLen.BIT else expected
        if transport_size in (0x04, 0x05):
            expected_length = expected * 8
        elif transport_size not in (0x03, 0x06, 0x07, 0x09):
            raise S7ProtocolError("Invalid read response transport size")
        if data_info.get("data_length") != expected_length:
            raise S7ProtocolError("Read response declared length does not match requested size")

        # Return raw bytes directly - caller handles type conversion
        return list(raw_data)

    @staticmethod
    def _validate_area_response(response: Dict[str, Any], function: S7Function, count: int) -> None:
        """Require the response to acknowledge the requested operation and item count."""
        parameters = response.get("parameters") or {}
        if parameters.get("function_code") != function:
            raise S7ProtocolError("Unexpected S7 response function")
        if parameters.get("item_count") != count:
            raise S7ProtocolError("Unexpected S7 response item count")

    def check_write_response(self, response: Dict[str, Any]) -> None:
        """
        Check write operation response for errors.

        Args:
            response: Parsed S7 response

        Raises:
            ~snap7.error.S7ProtocolError: If write operation failed
        """
        # First check for errors in the response header
        # S7-1200/1500 returns error codes in the header for write failures
        header_error = response.get("error_code", 0)
        if header_error != 0:
            error_msg = f"Write operation failed with S7 error code: {header_error:#06x}"
            raise S7ProtocolError(error_msg)

        self._validate_area_response(response, S7Function.WRITE_AREA, 1)
        if len(response.get("raw_data", b"")) != 1:
            raise S7ProtocolError("Write response must contain one item acknowledgement")

        # For successful writes, check the data section return code.
        if response.get("data"):
            data_info = response["data"]
            return_code = data_info.get("return_code", 0)

            if return_code != 0xFF:  # 0xFF = Success
                desc = get_return_code_description(return_code)
                raise S7ProtocolError(f"Write operation failed: {desc} (0x{return_code:02x})")
        else:
            raise S7ProtocolError("Missing write acknowledgement")


# ---------------------------------------------------------------------------
# Dict-to-struct converters shared by sync and async clients.
# Kept at module level so both :class:`snap7.client.Client` and
# :class:`snap7.async_client.AsyncClient` produce identical structs from
# the same protocol parse output (see discussion #700).
# ---------------------------------------------------------------------------


def build_blocks_list_from_dict(counts: Dict[str, int]) -> BlocksList:
    """Populate a :class:`~snap7.type.BlocksList` from the dict returned by ``parse_list_blocks_response``."""
    block_list = BlocksList()
    block_list.OBCount = counts.get("OBCount", 0)
    block_list.FBCount = counts.get("FBCount", 0)
    block_list.FCCount = counts.get("FCCount", 0)
    block_list.SFBCount = counts.get("SFBCount", 0)
    block_list.SFCCount = counts.get("SFCCount", 0)
    block_list.DBCount = counts.get("DBCount", 0)
    block_list.SDBCount = counts.get("SDBCount", 0)
    return block_list


def build_block_info_from_dict(info: Dict[str, Any]) -> TS7BlockInfo:
    """Populate a :class:`~snap7.type.TS7BlockInfo` from the dict returned by ``parse_get_block_info_response``."""
    block_info = TS7BlockInfo()
    block_info.BlkType = info["block_type"]
    block_info.BlkNumber = info["block_number"]
    block_info.BlkLang = info["block_lang"]
    block_info.BlkFlags = info["block_flags"]
    block_info.MC7Size = info["mc7_size"]
    block_info.LoadSize = info["load_size"]
    block_info.LocalData = info["local_data"]
    block_info.SBBLength = info["sbb_length"]
    block_info.CheckSum = info["checksum"]
    block_info.Version = info["version"]

    if info["code_date"]:
        block_info.CodeDate = info["code_date"][:10]
    if info["intf_date"]:
        block_info.IntfDate = info["intf_date"][:10]
    if info["author"]:
        block_info.Author = info["author"][:8]
    if info["family"]:
        block_info.Family = info["family"][:8]
    if info["header"]:
        block_info.Header = info["header"][:8]

    return block_info


def mc7_code(block: bytes | bytearray) -> bytearray:
    """Return the MC7 code of an uploaded block.

    A block starts with the 36-byte compact block header, whose last two bytes give the MC7
    code size, and has the MC7 code right after it; a footer (and, for code blocks, more
    information) follows the code.

    Raises:
        S7ProtocolError: If the block is shorter than its header or than the MC7 size it declares.
    """
    if len(block) < 36:
        raise S7ProtocolError(f"Uploaded block is shorter than its 36-byte header: {len(block)} bytes")
    size = struct.unpack(">H", bytes(block[34:36]))[0]
    if 36 + size > len(block):
        raise S7ProtocolError(f"Uploaded block declares {size} bytes of MC7 code but holds {len(block) - 36}")
    return bytearray(block[36 : 36 + size])
