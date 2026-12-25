"""
ISO on TCP connection management (RFC 1006).

Implements TPKT (Transport Service on top of TCP) and COTP (Connection Oriented
Transport Protocol) layers for S7 communication.
"""

import ipaddress
import re
import select
import socket
import struct
import logging
import time
from enum import IntEnum
from typing import Optional, Type, Union
from types import TracebackType

from .error import S7ConnectionError, S7TimeoutError


class TPDUSize(IntEnum):
    """TPDU sizes per ISO 8073 / RFC 905.

    The value is the exponent: actual size = 2^value bytes.
    """

    S_128 = 0x07
    S_256 = 0x08
    S_512 = 0x09
    S_1024 = 0x0A
    S_2048 = 0x0B
    S_4096 = 0x0C
    S_8192 = 0x0D


logger = logging.getLogger(__name__)

# Limits on one S7 PDU that the peer splits over several COTP data TPDUs.
MAX_TSDU_SIZE = 65535
MAX_TSDU_FRAGMENTS = 4096


# S7 routing: the subnet ID and the target's address travel inside the calling and called
# TSAPs of the COTP Connection Request, which grow to 28 bytes each. The layout is libnodave's
# (``_daveConnectPLCTCP``, its ``b4R2`` request):
#
#   calling TSAP: 01, 00, 00, 02, 22 zero bytes, connection type, rack/slot (our local TSAP)
#   called TSAP:  01, 06, address length, 02, subnet ID (6 bytes: first part, 0000, second
#                 part), address padded with zeros to 16 bytes, connection type, rack/slot of
#                 the target
#
# It has not been tried against a real routing CPU here.
ROUTING_TSAP_LENGTH = 28
ROUTING_ADDRESS_FIELD = 16


def parse_subnet_id(subnet: Union[int, str]) -> tuple[int, int]:
    """Return the two parts of an S7 subnet ID.

    STEP 7 and TIA Portal show it as two groups of four hex digits, such as ``"0152-0013"``.
    An ``int`` holds both parts, the first in its high 16 bits: ``0x01520013``.
    """
    if isinstance(subnet, str):
        match = re.fullmatch(r"\s*([0-9A-Fa-f]{1,4})\s*-\s*([0-9A-Fa-f]{1,4})\s*", subnet)
        if match is None:
            raise ValueError(f"S7 subnet ID must look like '0152-0013', got {subnet!r}")
        return int(match.group(1), 16), int(match.group(2), 16)
    if not 0 <= subnet <= 0xFFFFFFFF:
        raise ValueError(f"S7 subnet ID must fit in 32 bits, got {subnet:#x}")
    return subnet >> 16, subnet & 0xFFFF


def routing_address(address: Union[int, str, bytes]) -> bytes:
    """The target's address on its subnet: an MPI/PROFIBUS address (``int``, 0-127),
    an IPv4 address (``str``) or raw bytes (at most 16)."""
    if isinstance(address, bool):
        raise TypeError("routing address must be an int, an IPv4 address string or bytes")
    if isinstance(address, int):
        if not 0 <= address <= 127:
            raise ValueError(f"MPI/PROFIBUS address must be 0-127, got {address}")
        return bytes([address])
    if isinstance(address, str):
        try:
            return ipaddress.IPv4Address(address).packed
        except ValueError:
            raise ValueError(f"not an IPv4 address: {address!r}") from None
    if not 1 <= len(address) <= ROUTING_ADDRESS_FIELD:
        raise ValueError(f"routing address must be 1-{ROUTING_ADDRESS_FIELD} bytes, got {len(address)}")
    return bytes(address)


def build_routing_tsaps(local_tsap: int, subnet: tuple[int, int], address: bytes, target_tsap: int) -> tuple[bytes, bytes]:
    """Return the calling and called TSAP values of a routed Connection Request."""
    calling = bytes([1, 0, 0, 2]) + bytes(22) + struct.pack(">H", local_tsap)
    called = (
        bytes([1, 6, len(address), 2])
        + struct.pack(">HHH", subnet[0], 0, subnet[1])
        + address.ljust(ROUTING_ADDRESS_FIELD, b"\x00")
        + struct.pack(">H", target_tsap)
    )
    return calling, called


class ISOTCPConnection:
    """
    ISO on TCP connection implementation.

    Handles the transport layer for S7 communication including:
    - TCP socket management
    - TPKT framing (RFC 1006)
    - COTP connection setup and data transfer
    - PDU size negotiation
    """

    # COTP PDU types
    COTP_CR = 0xE0  # Connection Request
    COTP_CC = 0xD0  # Connection Confirm
    COTP_DR = 0x80  # Disconnect Request
    COTP_DC = 0xC0  # Disconnect Confirm
    COTP_DT = 0xF0  # Data Transfer
    COTP_ED = 0x10  # Expedited Data
    COTP_AK = 0x60  # Data Acknowledgment
    COTP_EA = 0x20  # Expedited Acknowledgment
    COTP_RJ = 0x50  # Reject
    COTP_ER = 0x70  # Error

    # COTP parameter codes (ISO 8073)
    COTP_PARAM_PDU_SIZE = 0xC0
    COTP_PARAM_CALLING_TSAP = 0xC1
    COTP_PARAM_CALLED_TSAP = 0xC2

    # How long disconnect() waits, after closing its sending side, for the peer to close
    # the connection too before it closes the socket itself (#972).
    DISCONNECT_CLOSE_TIMEOUT = 1.0

    def __init__(
        self,
        host: str,
        port: int = 102,
        local_tsap: int = 0x0100,
        remote_tsap: Union[int, bytes] = 0x0102,
        tpdu_size: TPDUSize = TPDUSize.S_1024,
    ):
        """
        Initialize ISO TCP connection.

        Args:
            host: Target PLC IP address
            port: TCP port (default 102 for S7)
            local_tsap: Local Transport Service Access Point
            remote_tsap: Remote Transport Service Access Point (int for 2-byte TSAP,
                         bytes for variable-length TSAP like b"SIMATIC-ROOT-HMI")
            tpdu_size: TPDU size to request during COTP negotiation
        """
        self.host = host
        self.port = port
        self.local_tsap = local_tsap
        self.remote_tsap = remote_tsap
        self.tpdu_size = tpdu_size
        self.socket: Optional[socket.socket] = None
        self.connected = False
        self.pdu_size = 240  # Default PDU size, negotiated during connection
        self.timeout = 5.0  # Default timeout in seconds

        # Connection parameters
        self.src_ref = 0x0001  # Source reference
        self.dst_ref = 0x0000  # Destination reference (assigned by peer)

        # Routing parameters (set via connect_routed)
        self._routing: bool = False
        self._subnet_id: tuple[int, int] = (0, 0)
        self._routing_address: bytes = b""
        self._routing_tsap: int = 0

    def set_receive_timeout(self, timeout: float) -> None:
        """Set how long a receive waits for data, in seconds, from now on."""
        self.timeout = timeout
        if self.socket is not None:
            self.socket.settimeout(timeout)

    def set_routing(
        self,
        subnet_id: Union[int, str],
        dest_rack: int,
        dest_slot: int,
        dest_address: Union[int, str, bytes],
        connection_type: int = 1,
    ) -> None:
        """Configure S7 routing parameters for multi-subnet access.

        When routing is enabled, the COTP Connection Request carries the target's
        S7 subnet ID and address in extended calling and called TSAPs, which
        instruct the gateway to forward the connection to a PLC on another subnet.

        .. warning:: This method is experimental and may change in future versions.

        Args:
            subnet_id: S7 subnet ID of the target network, as ``"0152-0013"`` or ``0x01520013``
            dest_rack: Rack number of the destination PLC
            dest_slot: Slot number of the destination PLC
            dest_address: Address of the destination PLC on its subnet: an MPI/PROFIBUS
                address (``int``) or an IPv4 address (``str``)
            connection_type: Connection type of the destination TSAP (1 = PG, 2 = OP, 3 = S7 basic)
        """
        self._subnet_id = parse_subnet_id(subnet_id)
        self._routing_address = routing_address(dest_address)
        self._routing_tsap = (connection_type << 8) | (dest_rack << 5) | dest_slot
        self._routing = True

    def connect(self, timeout: float = 5.0) -> None:
        """
        Establish ISO on TCP connection.

        Args:
            timeout: Connection timeout in seconds
        """
        self.timeout = timeout

        try:
            # Step 1: TCP connection
            self._tcp_connect()

            # Step 2: ISO connection (COTP handshake)
            self._iso_connect()

            self.connected = True
            logger.info(f"Connected to {self.host}:{self.port}, PDU size: {self.pdu_size}")

        except Exception as e:
            self.disconnect()
            if isinstance(e, (S7ConnectionError, S7TimeoutError)):
                raise
            else:
                raise S7ConnectionError(f"Connection failed: {e}")

    def disconnect(self) -> None:
        """Disconnect from S7 device."""
        if self.socket:
            try:
                if self.connected:
                    # RFC 1006 releases a connection by closing the TCP connection; no
                    # COTP disconnect request is sent. A CP 343-1 answered such a request
                    # with a reset and kept the connection's resource (#972). Close our
                    # sending side and let the peer close its own before the socket goes.
                    self.socket.shutdown(socket.SHUT_WR)
                    self._await_peer_close()
            except Exception:
                pass  # Ignore errors during disconnect
            finally:
                try:
                    self.socket.close()
                except Exception:
                    pass
                self.socket = None
                self.connected = False
                logger.info(f"Disconnected from {self.host}:{self.port}")

    def send_data(self, data: bytes) -> None:
        """
        Send data over ISO connection.

        Args:
            data: S7 PDU data to send
        """
        if not self.connected or self.socket is None:
            raise S7ConnectionError("Not connected")

        # Wrap data in COTP Data Transfer PDU
        cotp_data = self._build_cotp_dt(data)

        # Wrap in TPKT frame
        tpkt_frame = self._build_tpkt(cotp_data)

        # Send over TCP
        try:
            self.socket.sendall(tpkt_frame)
            logger.debug(f"Sent {len(tpkt_frame)} bytes: {tpkt_frame.hex(' ')}")
        except socket.error as e:
            self.connected = False
            raise S7ConnectionError(f"Send failed: {e}")

    def receive_data(self) -> bytes:
        """
        Receive data from ISO connection.

        The peer may split one S7 PDU over several COTP data TPDUs; they are
        joined up to the one that has the end-of-TSDU bit set.

        Returns:
            S7 PDU data
        """
        if not self.connected:
            raise S7ConnectionError("Not connected")

        fragment, last = self._receive_fragment()
        if last:
            return fragment

        # From here on a failure leaves part of a PDU behind, so it ends the connection.
        data = bytearray(fragment)
        try:
            for _ in range(MAX_TSDU_FRAGMENTS - 1):
                fragment, last = self._receive_fragment()
                data.extend(fragment)
                if len(data) > MAX_TSDU_SIZE:
                    raise S7ConnectionError(f"Split S7 PDU exceeds {MAX_TSDU_SIZE} bytes")
                if last:
                    return bytes(data)
            raise S7ConnectionError(f"Split S7 PDU exceeds {MAX_TSDU_FRAGMENTS} fragments")
        except S7TimeoutError as e:
            self.connected = False
            raise S7ConnectionError("Timeout receiving the rest of a split S7 PDU") from e
        except S7ConnectionError:
            self.connected = False
            raise

    def _receive_fragment(self) -> tuple[bytes, bool]:
        """Receive one COTP data TPDU: its data, and whether it ends the S7 PDU."""
        try:
            # Receive TPKT header (4 bytes)
            tpkt_header = self._recv_exact(4)

            # Parse TPKT header
            version, reserved, length = struct.unpack(">BBH", tpkt_header)

            if version != 3:
                self.connected = False
                raise S7ConnectionError(f"Invalid TPKT version: {version}")

            # Receive remaining data
            remaining = length - 4
            if length < 7:
                self.connected = False
                raise S7ConnectionError("Invalid TPKT length")

            try:
                payload = self._recv_exact(remaining)

            except S7TimeoutError:
                self.connected = False
                raise S7ConnectionError("Timeout receiving payload data")

            # Parse COTP header and extract data
            logger.debug(f"Received TPKT: version={version} length={length} payload ({len(payload)} bytes): {payload.hex(' ')}")
            data = self._parse_cotp_data(payload)
            return data, bool(payload[2] & 0x80)

        except socket.timeout:
            self.connected = False
            raise S7TimeoutError("Receive timeout")
        except socket.error as e:
            self.connected = False
            raise S7ConnectionError(f"Receive failed: {e}")

    def _tcp_connect(self) -> None:
        """Establish TCP connection."""
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # Disable Nagle's algorithm: S7 is request/response with complete PDUs,
        # so buffering only adds latency (confirmed 100-150ms savings on S7-1500).
        self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        # Enable TCP keepalive to detect dead connections during idle periods.
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        # Configure keepalive timing so failures are detected in ~90s of idle
        # rather than the OS default of ~2 hours (Linux: 7200s idle + 9x75s probes).
        # TCP_KEEPIDLE/TCP_KEEPINTVL are available on Linux and macOS 10.15+.
        if hasattr(socket, "TCP_KEEPIDLE"):
            self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 60)
        if hasattr(socket, "TCP_KEEPINTVL"):
            self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
        if hasattr(socket, "TCP_KEEPCNT"):
            self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        self.socket.settimeout(self.timeout)

        try:
            self.socket.connect((self.host, self.port))
            logger.debug(f"TCP connected to {self.host}:{self.port}")
        except socket.error as e:
            raise S7ConnectionError(f"TCP connection failed: {e}")

    def _iso_connect(self) -> None:
        """Establish ISO connection using COTP handshake."""
        if self.socket is None:
            raise S7ConnectionError("Socket not initialized")

        # Send Connection Request
        cr_pdu = self._build_cotp_cr()
        tpkt_frame = self._build_tpkt(cr_pdu)

        self.socket.sendall(tpkt_frame)
        logger.debug("Sent COTP Connection Request")

        # Receive Connection Confirm
        tpkt_header = self._recv_exact(4)
        version, reserved, length = struct.unpack(">BBH", tpkt_header)

        if version != 3:
            raise S7ConnectionError(f"Invalid TPKT version in response: {version}")

        payload = self._recv_exact(length - 4)
        self._parse_cotp_cc(payload)

        logger.debug("Received COTP Connection Confirm")

    def _build_tpkt(self, payload: bytes) -> bytes:
        """
        Build TPKT frame.

        TPKT Header (4 bytes):
        - Version (1 byte): Always 3
        - Reserved (1 byte): Always 0
        - Length (2 bytes): Total frame length including header
        """
        length = len(payload) + 4
        if not 7 <= length <= 65535:
            raise S7ConnectionError("Invalid TPKT length: expected 7..65535 bytes")
        return struct.pack(">BBH", 3, 0, length) + payload

    def _build_cotp_cr(self) -> bytes:
        """
        Build COTP Connection Request PDU.

        COTP CR format:
        - PDU Length: Length of COTP header (excluding this byte)
        - PDU Type: 0xE0 (Connection Request)
        - Destination Reference: 2 bytes
        - Source Reference: 2 bytes
        - Class/Option: 1 byte
        - Parameters: Variable length
        """
        # Basic COTP CR without parameters
        base_pdu = struct.pack(
            ">BBHHB",
            6,  # PDU length (header without parameters)
            self.COTP_CR,  # PDU type
            0x0000,  # Destination reference (0 for CR)
            self.src_ref,  # Source reference
            0x00,  # Class/option (Class 0, no extended formats)
        )

        # Add TSAP parameters
        # Calling TSAP (local) - always 2 bytes
        calling_tsap = struct.pack(">BBH", self.COTP_PARAM_CALLING_TSAP, 2, self.local_tsap)
        # Called TSAP (remote) - can be 2-byte int or variable-length bytes (e.g. "SIMATIC-ROOT-HMI")
        if isinstance(self.remote_tsap, bytes):
            called_tsap = struct.pack(">BB", self.COTP_PARAM_CALLED_TSAP, len(self.remote_tsap)) + self.remote_tsap
        else:
            called_tsap = struct.pack(">BBH", self.COTP_PARAM_CALLED_TSAP, 2, self.remote_tsap)
        # PDU Size parameter (ISO 8073 code, e.g. 0x0A = 1024 bytes)
        pdu_size_param = struct.pack(">BBB", self.COTP_PARAM_PDU_SIZE, 1, self.tpdu_size)

        if self._routing:
            # The target travels in the TSAPs themselves (see build_routing_tsaps)
            calling, called = build_routing_tsaps(self.local_tsap, self._subnet_id, self._routing_address, self._routing_tsap)
            calling_tsap = struct.pack(">BB", self.COTP_PARAM_CALLING_TSAP, len(calling)) + calling
            called_tsap = struct.pack(">BB", self.COTP_PARAM_CALLED_TSAP, len(called)) + called
            logger.debug(
                f"COTP CR with routing: subnet={self._subnet_id[0]:04x}-{self._subnet_id[1]:04x}, "
                f"target TSAP={self._routing_tsap:#06x}"
            )

        parameters = calling_tsap + called_tsap + pdu_size_param

        # Update PDU length to include parameters
        total_length = 6 + len(parameters)
        pdu = struct.pack(">B", total_length) + base_pdu[1:] + parameters

        return pdu

    def _parse_cotp_cc(self, data: bytes) -> None:
        """
        Parse COTP Connection Confirm PDU.

        Extracts the peer's reference and the negotiated PDU size. The CC's
        source reference is the peer's own reference, which every later TPDU
        addressed to it (the DR) carries as its destination reference. Its
        destination reference only echoes ours (#972).
        """
        if len(data) < 7:
            raise S7ConnectionError("Invalid COTP CC: too short")

        pdu_len, pdu_type, dst_ref, src_ref, class_opt = struct.unpack(">BBHHB", data[:7])

        if pdu_type != self.COTP_CC:
            raise S7ConnectionError(f"Expected COTP CC, got {pdu_type:#02x}")

        self.dst_ref = src_ref

        # Parse parameters if present
        if len(data) > 7:
            self._parse_cotp_parameters(data[7:])

    def _parse_cotp_parameters(self, params: bytes) -> None:
        """Parse COTP parameters from Connection Confirm."""
        offset = 0

        while offset < len(params):
            if offset + 2 > len(params):
                break

            param_code = params[offset]
            param_len = params[offset + 1]

            if offset + 2 + param_len > len(params):
                break

            param_data = params[offset + 2 : offset + 2 + param_len]

            if param_code == self.COTP_PARAM_PDU_SIZE:
                # PDU Size parameter
                if param_len == 1:
                    # ISO 8073 code: size = 2^code, valid range 7-13
                    exponent = param_data[0]
                    if 7 <= exponent <= 13:
                        self.pdu_size = 1 << exponent
                    else:
                        logger.warning(f"Invalid COTP PDU size exponent {exponent}, using default")
                elif param_len == 2:
                    # Raw 2-byte value
                    raw = struct.unpack(">H", param_data)[0]
                    if 128 <= raw <= 8192:
                        self.pdu_size = raw
                    else:
                        logger.warning(f"Invalid COTP PDU size {raw}, using default")
                logger.debug(f"Negotiated PDU size: {self.pdu_size}")
            else:
                logger.debug(f"Unsupported COTP parameter: code={param_code:#04x}, length={param_len}")

            offset += 2 + param_len

    def _build_cotp_dt(self, data: bytes) -> bytes:
        """
        Build COTP Data Transfer PDU.

        COTP DT format:
        - PDU Length: 2 (fixed for DT)
        - PDU Type: 0xF0 (Data Transfer)
        - EOT + Number: 0x80 (End of TSDU, sequence number 0)
        - Data: Variable length
        """
        header = struct.pack(">BBB", 2, self.COTP_DT, 0x80)
        return header + data

    def _parse_cotp_data(self, cotp_pdu: bytes) -> bytes:
        """
        Parse COTP Data Transfer PDU and extract S7 data.
        """
        if len(cotp_pdu) < 3:
            raise S7ConnectionError("Invalid COTP DT: too short")

        pdu_len, pdu_type, eot_num = struct.unpack(">BBB", cotp_pdu[:3])

        if pdu_len != 2:
            raise S7ConnectionError("Invalid COTP DT header length")
        if eot_num & 0x7F:
            raise S7ConnectionError("Invalid Class 0 COTP TPDU number")

        if pdu_type != self.COTP_DT:
            raise S7ConnectionError(f"Expected COTP DT, got {pdu_type:#02x}")

        return cotp_pdu[3:]  # Return data portion

    def _await_peer_close(self) -> None:
        """Wait, briefly, for the peer to close the connection after our FIN.

        Returns when the peer closes or resets the connection, or when
        :attr:`DISCONNECT_CLOSE_TIMEOUT` (at most the connection timeout) has passed.
        Data still in flight is discarded.
        """
        if self.socket is None:
            return
        deadline = time.monotonic() + min(self.timeout, self.DISCONNECT_CLOSE_TIMEOUT)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self.socket.settimeout(remaining)
            try:
                if not self.socket.recv(1024):
                    return  # the peer closed the connection
            except (socket.timeout, OSError):
                return

    def _recv_exact(self, size: int) -> bytes:
        """
        Receive exactly the specified number of bytes.

        Args:
            size: Number of bytes to receive

        Returns:
            Received data

        Raises:
            S7ConnectionError: If connection is lost
            S7TimeoutError: If timeout occurs
        """
        if self.socket is None:
            raise S7ConnectionError("Socket not initialized")

        data = bytearray()

        while len(data) < size:
            try:
                chunk = self.socket.recv(size - len(data))
                if not chunk:
                    self.connected = False
                    raise S7ConnectionError("Connection closed by peer")
                data.extend(chunk)
            except socket.timeout as e:
                if len(data) > 0:
                    self.connected = False
                    raise S7ConnectionError(f"Receive error: {e}")
                raise S7TimeoutError("Receive timeout")
            except socket.error as e:
                self.connected = False
                raise S7ConnectionError(f"Receive error: {e}")

        return bytes(data)

    def data_available(self, timeout: float = 0.0) -> bool:
        """Check if data is available to read without blocking.

        Uses ``select()`` to poll the socket for readable data.

        Args:
            timeout: How long to wait in seconds (0.0 = immediate poll).

        Returns:
            True if data is available on the socket.
        """
        if not self.connected or self.socket is None:
            return False
        readable, _, _ = select.select([self.socket], [], [], timeout)
        return bool(readable)

    def check_connection(self) -> bool:
        """Check if the TCP connection is still alive.

        Uses a non-blocking socket peek to detect broken connections.
        """
        if not self.connected or self.socket is None:
            return False

        try:
            original_timeout = self.socket.gettimeout()
            self.socket.settimeout(0)
            try:
                data = self.socket.recv(1, socket.MSG_PEEK)
                if not data:
                    self.connected = False
                    return False
                return True
            except BlockingIOError:
                # No data available but connection is still alive
                return True
            except (socket.error, OSError):
                self.connected = False
                return False
            finally:
                self.socket.settimeout(original_timeout)
        except Exception:
            return False

    def __enter__(self) -> "ISOTCPConnection":
        """Context manager entry."""
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc_val: Optional[BaseException],
        exc_tb: Optional[TracebackType],
    ) -> None:
        """Context manager exit."""
        self.disconnect()
