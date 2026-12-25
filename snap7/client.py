"""Synchronous client for the classic S7 protocol.

``s7.Client`` and ``snap7.Client`` expose this same implementation. The
``s7`` import name is recommended for new projects.
"""

import copy
import logging
import random
import struct
import sys
import threading
import time
import warnings
from collections.abc import Sequence
from contextvars import ContextVar
from enum import IntEnum
from functools import wraps
from typing import List, Any, Optional, Tuple, Union, Callable, cast, ParamSpec
from datetime import datetime
from ctypes import (
    c_int,
    Array,
    memmove,
    sizeof,
)

from .connection import ISOTCPConnection
from .s7protocol import (
    MAX_USERDATA_FRAGMENTS,
    S7Protocol,
    S7UserDataGroup,
    S7UserDataSubfunction,
    get_return_code_description,
    mc7_code,
)
from .datatypes import S7DataTypes, S7WordLen
from .error import S7Error, S7ConnectionError, S7PacketLostError, S7ProtocolError, S7StalePacketError, S7TimeoutError
from .client_base import ClientMixin, _instrumented
from .log import PLCLoggerAdapter, OperationLogger
from .optimizer import ReadItem, ReadPacket, sort_items, merge_items, packetize, extract_results
from .rate_limiter import RateLimitAlgorithm, RateLimitBehavior, RequestRateLimiter
from .tags import Tag, decode_tag, encode_tag

from .szl import (
    diagnostic_buffer_records,
    szl_list_ids,
    parse_cp_info_szl,
    parse_cpu_info_szl,
    parse_cpu_state_szl,
    parse_order_code_szl,
    parse_process_image_partitions_szl,
    parse_protection_szl,
)
from .type import (
    Area,
    Block,
    BlocksList,
    ForceEntry,
    ProcessImagePartition,
    S7CpuInfo,
    TS7BlockInfo,
    S7DataItem,
    S7CpInfo,
    S7OrderCode,
    S7Protection,
    S7SZL,
    S7SZLList,
    WordLen,
    Parameter,
    CDataArrayType,
)

_VALID_AREA_VALUES: frozenset[int] = frozenset(a.value for a in Area)

logger = logging.getLogger(__name__)

# Native Snap7 code for a reply that does not fit in the caller's buffer (errCliPartialDataRead).
_PARTIAL_DATA_READ = 0x02100000


class _AsyncOp(IntEnum):
    """Operation codes that native Snap7 passes to the async callback (``s7op*`` in ``s7_micro_client.h``)."""

    READ_AREA = 1
    WRITE_AREA = 2
    DB_GET = 5
    UPLOAD = 6
    DOWNLOAD = 7
    LIST_BLOCKS_OF_TYPE = 11
    READ_SZL_LIST = 12
    READ_SZL = 13
    COPY_RAM_TO_ROM = 22
    COMPRESS = 23
    DB_FILL = 28


_P = ParamSpec("_P")


def _async_job(op_code: _AsyncOp) -> Callable[[Callable[_P, int]], Callable[_P, int]]:
    """Call the callback from ``Client.set_as_callback`` after the wrapped ``as_*`` method succeeded."""

    def decorator(func: Callable[_P, int]) -> Callable[_P, int]:
        @wraps(func)
        def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> int:
            result = func(*args, **kwargs)
            callback = cast("Client", args[0])._async_callback
            if callback is not None:
                try:
                    callback(int(op_code), result)
                except Exception:
                    # The operation itself succeeded, so a failing callback must not make it look failed.
                    logger.exception("Async callback failed")
            return result

        return wrapper

    return decorator


# Old private names; ha-s7 releases up to 0.1.4 import these from here.
_decode_tag = decode_tag
_encode_tag = encode_tag


class _OptimizationPlan:
    """Cached optimization plan for repeated read_multi_vars calls with the same layout."""

    def __init__(self, cache_key: tuple[int, ...], packets: list[ReadPacket], read_items: list[ReadItem]):
        self.cache_key = cache_key
        self.packets = packets
        self.read_items = read_items


class Client(ClientMixin):
    """Synchronous client for classic S7 communication.

    Supports S7-300, S7-400, S7-1200 and S7-1500 PLCs via the classic S7
    protocol. S7-1200 and S7-1500 access requires PUT/GET to be enabled.

    Examples:
        >>> from s7 import Client
        >>> client = Client()
        >>> client.connect("192.168.1.10", 0, 1)
        >>> data = client.db_read(1, 0, 4)
        >>> client.disconnect()
    """

    MAX_VARS = 20  # Max variables per multi-read/multi-write PDU

    def __init__(
        self,
        lib_location: Optional[str] = None,
        *,
        auto_reconnect: bool = False,
        max_retries: int = 3,
        retry_delay: float = 1.0,
        backoff_factor: float = 2.0,
        max_delay: float = 30.0,
        heartbeat_interval: float = 0,
        max_requests_per_second: float = 0,
        rate_limit_algorithm: RateLimitAlgorithm = "fixed",
        rate_limit_behavior: RateLimitBehavior = "block",
        rate_limit_burst: int | None = None,
        on_disconnect: Optional[Callable[[], None]] = None,
        on_reconnect: Optional[Callable[[], None]] = None,
        on_operation: Optional[Callable[[str, float, bool], None]] = None,
        **kwargs: Any,
    ):
        """
        Initialize S7 client.

        Args:
            lib_location: Ignored. Kept for backwards compatibility.
            auto_reconnect: Enable automatic reconnection on connection loss.
            max_retries: Maximum number of reconnection attempts.
            retry_delay: Initial delay between reconnection attempts in seconds.
            backoff_factor: Multiplier for exponential backoff between retries.
            max_delay: Maximum delay between reconnection attempts in seconds.
            heartbeat_interval: Interval in seconds for heartbeat probes (0=disabled).
            max_requests_per_second: Maximum outbound PLC requests per second (0=disabled).
            rate_limit_algorithm: ``fixed`` for even spacing or ``token_bucket`` for bursts.
            rate_limit_behavior: ``block`` to wait or ``raise`` to reject immediately.
            rate_limit_burst: Token bucket capacity. Defaults to one second of requests.
            on_disconnect: Optional callback invoked when connection is lost.
            on_reconnect: Optional callback invoked after successful reconnection.
            on_operation: Optional callback invoked after each PLC operation with its
                name, duration in seconds, and whether it raised.
            **kwargs: Ignored. Kept for backwards compatibility.
        """
        self.connection: Optional[ISOTCPConnection] = None
        self.protocol = S7Protocol()
        self.connected = False
        self.host = ""
        self.port = 102
        self.rack = 0
        self.slot = 0
        self.pdu_length = 480  # Negotiated PDU length

        # Connection parameters
        self.local_tsap = 0x0100  # Default local TSAP
        self.remote_tsap = 0x0102  # Default remote TSAP
        self.connection_type = 1  # PG

        # Target of connect_routed(), as ISOTCPConnection.set_routing() takes it; None when not routed
        self._route: Optional[tuple[Union[int, str], int, int, Union[int, str, bytes], int]] = None

        # Session password
        self.session_password: Optional[str] = None

        # Execution time tracking
        self._exec_time = 0
        self.last_error = 0

        # Parameter storage
        self._params = {
            Parameter.LocalPort: 0,
            Parameter.RemotePort: 102,
            Parameter.PingTimeout: 750,
            Parameter.SendTimeout: 10,
            Parameter.RecvTimeout: 5000,
            Parameter.SrcRef: 256,
            Parameter.DstRef: 0,
            Parameter.SrcTSap: 256,
            Parameter.PDURequest: 480,
        }

        # Multi-read optimizer state
        self._opt_plan: Optional[_OptimizationPlan] = None
        self.multi_read_max_gap: int = 5
        self.use_optimizer: bool = True
        self.max_parallel: int = 1

        # Async operation state
        self._async_callback: Optional[Callable[[int, int], None]] = None
        self._async_pending = False
        self._async_result: Optional[bytearray] = None
        self._async_error: Optional[int] = None
        self._last_error = 0
        self._exec_time = 0

        # Auto-reconnection settings
        self._auto_reconnect = auto_reconnect
        self._max_retries = max_retries
        self._retry_delay = retry_delay
        self._backoff_factor = backoff_factor
        self._max_delay = max_delay
        self._on_disconnect = on_disconnect
        self._on_reconnect = on_reconnect
        self._on_operation = on_operation
        self._operation_depth: ContextVar[int] = ContextVar("snap7_client_operation_depth", default=0)
        self._rate_limiter = RequestRateLimiter(
            max_requests_per_second,
            algorithm=rate_limit_algorithm,
            behavior=rate_limit_behavior,
            burst_capacity=rate_limit_burst,
        )

        # Heartbeat settings
        self._heartbeat_interval = heartbeat_interval
        self._heartbeat_thread: Optional[threading.Thread] = None
        self._heartbeat_stop_event = threading.Event()
        self._is_alive = False

        # Lock for thread safety during reconnection and heartbeat
        self._reconnect_lock = threading.RLock()

        # Structured logger with PLC context (updated on connect)
        self.logger: PLCLoggerAdapter = PLCLoggerAdapter(logger)

        self.logger.info("S7Client initialized (pure Python implementation)")

    @property
    def is_alive(self) -> bool:
        """Whether the connection is alive according to the last heartbeat probe.

        Returns True if heartbeat is disabled but the client is connected,
        or if the last heartbeat probe succeeded.
        """
        if self._heartbeat_interval <= 0:
            return self.connected
        return self._is_alive

    def _get_connection(self) -> ISOTCPConnection:
        """Get connection, raising if not connected."""
        if self.connection is None:
            raise S7ConnectionError("Not connected to PLC")
        return self.connection

    def _send_data(self, conn: ISOTCPConnection, request: bytes) -> None:
        """Apply the per-client rate limit and send one S7 request PDU."""
        self._rate_limiter.acquire()
        conn.send_data(request)

    @staticmethod
    def _receive(conn: ISOTCPConnection) -> bytes:
        """Receive one PDU. A timeout ends the connection.

        The connection itself stays usable after a timeout that read nothing,
        which is what a partner waiting on an idle link needs. A client is
        waiting for a reply: one that arrives after the timeout would be read
        as the answer to a later request.
        """
        try:
            return conn.receive_data()
        except S7TimeoutError:
            conn.connected = False
            raise

    def _send_receive(self, request: bytes, max_stale_retries: int = 3, sent: Optional[list[bool]] = None) -> dict[str, Any]:
        """Send a request and receive/parse the response with stale packet retry.

        Wraps the repeated send_data -> receive_data -> parse_response pattern
        with PDU reference validation and automatic retry on stale packets.
        Acquires ``_reconnect_lock`` to prevent conflicts with the heartbeat
        thread.

        Args:
            request: Complete S7 PDU to send.
            max_stale_retries: Max times to retry receive on stale packets.
            sent: If given, ``True`` is appended once the whole request has been
                handed to the socket, so a caller can tell a request that never
                left from one the PLC may have carried out.

        Returns:
            Parsed S7 response dict.

        Raises:
            S7PacketLostError: If a packet loss is detected.
            S7ProtocolError: If all retries are exhausted or other protocol error.
        """
        conn = self._get_connection()

        # Not protocol.sequence: a heartbeat probe may have issued a newer one since this request was built.
        expected = struct.unpack(">H", request[4:6])[0]

        with self._reconnect_lock:
            self._send_data(conn, request)
            if sent is not None:
                sent.append(True)

            for attempt in range(max_stale_retries + 1):
                response_data = self._receive(conn)
                response = self.protocol.parse_response(response_data)

                try:
                    self.protocol.validate_pdu_reference(response["sequence"], expected)
                    return response
                except S7StalePacketError:
                    if attempt < max_stale_retries:
                        logger.warning(f"Stale packet (attempt {attempt + 1}/{max_stale_retries}), retrying receive")
                        continue
                    raise S7ProtocolError(f"Max stale packet retries ({max_stale_retries}) exceeded")

        raise S7ProtocolError("Failed to receive valid response")  # Should not reach here

    def _send_receive_with_reconnect(
        self, request_builder: Callable[[], bytes], max_stale_retries: int = 3, *, replay_safe: bool = True
    ) -> dict[str, Any]:
        """Send a request with automatic reconnection on connection loss.

        If auto_reconnect is disabled, behaves identically to _send_receive.
        When enabled, catches connection errors, reconnects, rebuilds the request
        (since the protocol sequence counter may have changed), and retries.

        A request that is not ``replay_safe`` (a write) is only sent again when
        it never left: once it has been sent, the PLC may have carried it out and
        only its acknowledgement was lost, and sending it again would undo any
        write another party made in between. The connection is still restored,
        and S7ConnectionError tells the caller the outcome is unknown.

        Args:
            request_builder: Callable that builds the request bytes. Called again
                after reconnection to get a fresh request with updated sequence.
            max_stale_retries: Max times to retry receive on stale packets.
            replay_safe: Whether sending the request twice has the same effect as
                sending it once.

        Returns:
            Parsed S7 response dict.
        """
        sent: list[bool] = []
        try:
            return self._send_receive(request_builder(), max_stale_retries, sent=sent)
        except (S7ConnectionError, OSError) as e:
            if not self._auto_reconnect:
                raise
            logger.warning(f"Connection lost during operation: {e}")
            self._do_reconnect()
            if sent and not replay_safe:
                raise S7ConnectionError(
                    "Connection lost after the request was sent; it may have been carried out, so it was not "
                    "sent again. The connection has been restored."
                ) from e
            return self._send_receive(request_builder(), max_stale_retries)

    def _do_reconnect(self) -> None:
        """Perform reconnection with exponential backoff and jitter.

        Raises:
            S7ConnectionError: If all reconnection attempts fail.
        """
        with self._reconnect_lock:
            # Check if another thread already reconnected
            if self.connected and self.connection is not None:
                try:
                    if self.connection.check_connection():
                        return
                except Exception:
                    pass

            self._is_alive = False
            if self._on_disconnect is not None:
                try:
                    self._on_disconnect()
                except Exception:
                    logger.debug("on_disconnect callback raised an exception", exc_info=True)

            delay = self._retry_delay
            last_error: Optional[Exception] = None

            for attempt in range(1, self._max_retries + 1):
                logger.info(f"Reconnection attempt {attempt}/{self._max_retries}")

                # Clean up old connection
                try:
                    if self.connection is not None:
                        self.connection.disconnect()
                        self.connection = None
                except Exception:
                    pass
                self.connected = False

                try:
                    # Re-establish connection using stored parameters
                    self.connection = ISOTCPConnection(
                        host=self.host, port=self.port, local_tsap=self.local_tsap, remote_tsap=self.remote_tsap
                    )
                    if self._route is not None:
                        self.connection.set_routing(*self._route)
                    self.connection.connect()
                    self.connection.set_receive_timeout(self._receive_timeout())

                    # Re-create protocol to reset sequence counters
                    self.protocol = S7Protocol()
                    self._setup_communication()

                    self.connected = True
                    self._is_alive = True
                    logger.info(f"Reconnected to {self.host}:{self.port}")

                    if self._on_reconnect is not None:
                        try:
                            self._on_reconnect()
                        except Exception:
                            logger.debug("on_reconnect callback raised an exception", exc_info=True)
                    return
                except Exception as e:
                    last_error = e
                    logger.warning(f"Reconnection attempt {attempt} failed: {e}")

                    if attempt < self._max_retries:
                        # Exponential backoff with jitter
                        jitter = random.uniform(0, delay * 0.1)
                        sleep_time = min(delay + jitter, self._max_delay)
                        logger.debug(f"Waiting {sleep_time:.2f}s before next attempt")
                        time.sleep(sleep_time)
                        delay = min(delay * self._backoff_factor, self._max_delay)

            raise S7ConnectionError(f"Reconnection failed after {self._max_retries} attempts: {last_error}")

    def _start_heartbeat(self) -> None:
        """Start the heartbeat background thread."""
        if self._heartbeat_interval <= 0:
            return

        self._heartbeat_stop_event.clear()
        self._is_alive = True
        self._heartbeat_thread = threading.Thread(target=self._heartbeat_loop, daemon=True, name="s7-heartbeat")
        self._heartbeat_thread.start()
        logger.debug(f"Heartbeat started with interval {self._heartbeat_interval}s")

    def _stop_heartbeat(self) -> None:
        """Stop the heartbeat background thread."""
        self._heartbeat_stop_event.set()
        if self._heartbeat_thread is not None:
            self._heartbeat_thread.join(timeout=self._heartbeat_interval + 2)
            self._heartbeat_thread = None
        logger.debug("Heartbeat stopped")

    def _heartbeat_loop(self) -> None:
        """Background loop that periodically probes the PLC connection."""
        while not self._heartbeat_stop_event.is_set():
            if self._heartbeat_stop_event.wait(timeout=self._heartbeat_interval):
                break  # Stop event was set

            if not self.connected:
                self._is_alive = False
                if self._auto_reconnect:
                    try:
                        self._do_reconnect()
                    except S7ConnectionError:
                        logger.warning("Heartbeat reconnection failed")
                continue

            try:
                with self._reconnect_lock:
                    if self.connected and self.connection is not None:
                        self._heartbeat_probe()
                        self._is_alive = True
            except Exception as e:
                logger.warning(f"Heartbeat probe failed: {e}")
                self._is_alive = False
                self.connected = False

                if self._auto_reconnect:
                    try:
                        self._do_reconnect()
                    except S7ConnectionError:
                        logger.warning("Heartbeat reconnection failed")

    def _heartbeat_probe(self) -> None:
        """Ask the PLC for its CPU state to prove the connection is alive.

        A PLC that answers with a refusal (for example a CPU without
        SZL 0x0424) has still answered, so only a transport failure or a lost
        or stale reply is raised.
        """
        try:
            self.get_cpu_state()
        except (S7PacketLostError, S7StalePacketError):
            raise
        except (S7ProtocolError, RuntimeError) as e:
            logger.debug(f"Heartbeat probe was refused, connection is alive: {e}")

    def connect(self, address: str, rack: int, slot: int, tcp_port: int = 102) -> "Client":
        """
        Connect to S7 PLC.

        Args:
            address: PLC IP address
            rack: Rack number
            slot: Slot number
            tcp_port: TCP port (default 102)

        Returns:
            Self for method chaining
        """
        # Remote TSAP: connection type, rack and slot encoded per S7.
        self.remote_tsap = (self.connection_type << 8) | (rack << 5) | slot
        return self._connect(address, rack, slot, tcp_port)

    def _connect(self, address: str, rack: int, slot: int, tcp_port: int) -> "Client":
        """Establish a connection using the configured local and remote TSAPs.

        LOGO clients supply explicit TSAPs instead of deriving them from a
        rack and slot. Both paths share connection and heartbeat setup.
        """
        self.host = address
        self.port = tcp_port
        self.rack = rack
        self.slot = slot
        self._route = None
        self._params[Parameter.RemotePort] = tcp_port

        try:
            start_time = time.time()

            # Establish ISO on TCP connection
            self.connection = ISOTCPConnection(
                host=address, port=tcp_port, local_tsap=self.local_tsap, remote_tsap=self.remote_tsap
            )

            self.connection.connect()
            self.connection.set_receive_timeout(self._receive_timeout())

            # Setup communication and negotiate PDU length
            self._setup_communication()

            self.connected = True
            self._is_alive = True
            self._exec_time = int((time.time() - start_time) * 1000)
            self.logger.update_context(plc_host=address, rack=rack, slot=slot, protocol="legacy")
            self.logger.info(f"Connected to {address}:{tcp_port} rack {rack} slot {slot}")

            # Start heartbeat if configured
            self._start_heartbeat()

            # Auto-tune parallel dispatch based on PDU size
            if self.use_optimizer:
                self._auto_tune_parallel()

        except Exception as e:
            self.disconnect()
            if isinstance(e, S7Error):
                raise
            else:
                raise S7ConnectionError(f"Connection failed: {e}")

        return self

    def connect_routed(
        self,
        host: str,
        router_rack: int,
        router_slot: int,
        subnet: Union[int, str],
        dest_rack: int,
        dest_slot: int,
        port: int = 102,
        timeout: float = 5.0,
        *,
        dest_address: Union[int, str, bytes],
    ) -> "Client":
        """Connect to an S7 PLC via a routing gateway on another subnet.

        The gateway PLC (identified by *host*, *router_rack*, *router_slot*)
        forwards the connection to the target PLC (identified by *subnet*,
        *dest_rack*, *dest_slot*) through S7 routing parameters embedded in
        the COTP Connection Request.

        .. warning:: This method is experimental and may change in future versions.

        Args:
            host: IP address of the routing gateway PLC
            router_rack: Rack number of the gateway PLC
            router_slot: Slot number of the gateway PLC
            subnet: S7 subnet ID of the target network, as shown in STEP 7 or TIA Portal
                (``"0152-0013"``), or as one 32-bit ``int`` (``0x01520013``)
            dest_rack: Rack number of the destination PLC
            dest_slot: Slot number of the destination PLC
            port: TCP port (default 102)
            timeout: Connection timeout in seconds
            dest_address: Address of the destination PLC on its subnet: an MPI/PROFIBUS
                address (``int``) or an IPv4 address (``str``)

        Returns:
            Self for method chaining
        """
        self.host = host
        self.port = port
        self.rack = router_rack
        self.slot = router_slot
        self._params[Parameter.RemotePort] = port

        # Remote TSAP targets the gateway rack/slot
        self.remote_tsap = (self.connection_type << 8) | (router_rack << 5) | router_slot

        try:
            start_time = time.time()

            self.connection = ISOTCPConnection(
                host=host,
                port=port,
                local_tsap=self.local_tsap,
                remote_tsap=self.remote_tsap,
            )
            self._route = (subnet, dest_rack, dest_slot, dest_address, self.connection_type)
            self.connection.set_routing(*self._route)
            self.connection.connect(timeout=timeout)

            # Setup communication and negotiate PDU length
            self._setup_communication()

            self.connected = True
            self._exec_time = int((time.time() - start_time) * 1000)
            logger.info(
                f"Connected (routed) to {host}:{port} via rack {router_rack} slot {router_slot}, "
                f"subnet {subnet} -> {dest_address!r} rack {dest_rack} slot {dest_slot}"
            )
        except Exception as e:
            self.disconnect()
            if isinstance(e, S7Error):
                raise
            else:
                raise S7ConnectionError(f"Routed connection failed: {e}")

        return self

    def disconnect(self) -> int:
        """Disconnect from S7 PLC.

        Returns:
            0 on success
        """
        # Stop heartbeat first
        self._stop_heartbeat()

        if self.connection:
            self.connection.disconnect()
            self.connection = None

        self.connected = False
        self._is_alive = False
        self._opt_plan = None
        logger.info(f"Disconnected from {self.host}:{self.port}")
        return 0

    def create(self) -> None:
        """Create client instance (no-op for compatibility)."""
        pass

    def destroy(self) -> None:
        """Destroy client instance."""
        self.disconnect()

    def get_connected(self) -> bool:
        """Check if client is connected to PLC.

        Performs an active check on the underlying TCP socket to detect
        broken connections, rather than just checking a cached flag.
        """
        if not self.connected or self.connection is None:
            return False
        return self.connection.check_connection()

    def db_read_array(self, db_number: int, start: int, count: int, fmt: str = ">f") -> list[Any]:
        """Read an array of typed values from a DB.

        Reads *count* consecutive values of the given struct format starting
        at *start* byte offset in DB *db_number*.

        Args:
            db_number: DB number to read from.
            start: Start byte offset.
            count: Number of values to read.
            fmt: :mod:`struct` format for a single value (default ``">f"`` = REAL).

        Returns:
            List of unpacked values.

        Examples:
            Read 10 REAL values starting at DB1.0::

                values = client.db_read_array(1, 0, 10, ">f")

            Read 20 INT values starting at DB1.100::

                values = client.db_read_array(1, 100, 20, ">h")
        """
        item_size = struct.calcsize(fmt)
        total_size = item_size * count
        data = self.db_read(db_number, start, total_size)
        return [struct.unpack_from(fmt, data, i * item_size)[0] for i in range(count)]

    def db_write_array(self, db_number: int, start: int, values: list[Any], fmt: str = ">f") -> int:
        """Write an array of typed values to a DB.

        Packs *values* using the given struct format and writes them
        starting at *start* byte offset in DB *db_number*.

        Args:
            db_number: DB number to write to.
            start: Start byte offset.
            values: List of values to write.
            fmt: :mod:`struct` format for a single value (default ``">f"`` = REAL).

        Returns:
            0 on success.

        Examples:
            Write 10 REAL values starting at DB1.0::

                client.db_write_array(1, 0, [1.0, 2.0, 3.0], ">f")
        """
        item_size = struct.calcsize(fmt)
        data = bytearray(item_size * len(values))
        for i, v in enumerate(values):
            struct.pack_into(fmt, data, i * item_size, v)
        return self.db_write(db_number, start, data)

    def read_tag(self, tag: "Union[Tag, str]", encoding: str = "latin-1") -> Any:
        """Read a typed value by :class:`~snap7.tags.Tag` or address string.

        Accepts a :class:`~snap7.tags.Tag` or a PLC4X-style address string
        (e.g. ``"DB1.DBX0.0:BOOL"``, ``"DB1:10:INT"``, ``"M10.5:BOOL"``).

        Args:
            tag: A :class:`~snap7.tags.Tag` instance or a parseable address string.
            encoding: Character encoding for STRING/FSTRING values (default ``"latin-1"``).
                Use ``"gbk"`` for Chinese PLCs or ``"utf-8"`` for UTF-8 encoded strings.

        Returns:
            The typed value (bool/int/float/datetime/str depending on type).

        Example::

            client.read_tag("DB1.DBX0.0:BOOL")            # bit
            client.read_tag("DB1.DBD4:REAL")              # float
            client.read_tag("DB1:20:STRING[30]")          # variable-length string
            client.read_tag(Tag(Area.DB, 1, 0, "REAL"))   # from Tag instance
            client.read_tag("DB1:34:STRING[10]", encoding="gbk")  # Chinese string
        """
        resolved = Tag.from_string(tag) if isinstance(tag, str) else tag
        if resolved.is_symbolic:
            raise NotImplementedError("Symbolic (LID-based) tag access is not supported by the classic S7 client.")
        data = self.read_area(Area(resolved.area), resolved.db_number, resolved.byte_offset, resolved.size)
        return decode_tag(resolved, bytearray(data), encoding=encoding)

    def write_tag(self, tag: "Union[Tag, str]", value: Any, encoding: str = "latin-1") -> int:
        """Write a typed value by :class:`~snap7.tags.Tag` or address string.

        Args:
            tag: A :class:`~snap7.tags.Tag` instance or a parseable address string.
            value: The value to write (type must match the tag's datatype).
            encoding: Character encoding for STRING/FSTRING values (default ``"latin-1"``).

        Returns:
            0 on success.
        """
        resolved = Tag.from_string(tag) if isinstance(tag, str) else tag
        if resolved.is_symbolic:
            raise NotImplementedError("Symbolic (LID-based) tag access is not supported by the classic S7 client.")
        size = resolved.size
        buf = bytearray(size)
        # For BOOL writes, we need the current bytes to preserve the other bits
        if resolved.datatype.upper() == "BOOL":
            current = self.read_area(Area(resolved.area), resolved.db_number, resolved.byte_offset, size)
            buf[:] = current[:size]
        encode_tag(resolved, buf, value, encoding=encoding)
        return self.write_area(Area(resolved.area), resolved.db_number, resolved.byte_offset, buf)

    def read_tags(self, tags: "Sequence[Union[Tag, str]]", encoding: str = "latin-1") -> list[Any]:
        """Read multiple tags in as few requests as possible.

        Uses the multi-variable read optimizer when available to batch
        reads into minimal PDU exchanges. Any number of tags is accepted;
        tags that do not fit in one request go into further requests.

        Args:
            tags: Sequence of :class:`~snap7.tags.Tag` instances or address strings.
            encoding: Character encoding for STRING/FSTRING values (default ``"latin-1"``).

        Returns:
            List of decoded values in the same order as input.
        """
        resolved = [Tag.from_string(t) if isinstance(t, str) else t for t in tags]
        if any(t.is_symbolic for t in resolved):
            raise NotImplementedError("Symbolic (LID-based) tag access is not supported by the classic S7 client.")
        items = [{"area": Area(t.area), "db_number": t.db_number, "start": t.byte_offset, "size": t.size} for t in resolved]
        _code, data_list = self.read_multi_vars(items)
        return [decode_tag(t, bytearray(d), encoding=encoding) for t, d in zip(resolved, data_list)]

    def db_read(self, db_number: int, start: int, size: int) -> bytearray:
        """
        Read data from DB.

        Args:
            db_number: DB number to read from
            start: Start byte offset
            size: Number of bytes to read

        Returns:
            Data read from DB
        """
        with OperationLogger(self.logger, "db_read", db=db_number, start=start, size=size):
            data = self.read_area(Area.DB, db_number, start, size)
        return data

    def db_write(self, db_number: int, start: int, data: bytearray) -> int:
        """
        Write data to DB.

        Args:
            db_number: DB number to write to
            start: Start byte offset
            data: Data to write

        Returns:
            0 on success
        """
        logger.debug(f"db_write: DB{db_number}, start={start}, size={len(data)}")

        self.write_area(Area.DB, db_number, start, data)
        return 0

    def db_get(self, db_number: int, size: int = 0) -> bytearray:
        """
        Get entire DB.

        Uses get_block_info() to determine the DB size automatically.
        If the PLC does not support get_block_info() or reports an
        incorrect size (common on S7-1200/1500), pass the size parameter
        explicitly.

        Args:
            db_number: DB number to read
            size: DB size in bytes. If 0, the size is determined
                automatically via get_block_info().

        Returns:
            Entire DB contents
        """
        if size <= 0:
            block_info = self.get_block_info(Block.DB, db_number)
            size = block_info.MC7Size if block_info.MC7Size > 0 else 65536
        try:
            return self.db_read(db_number, 0, size)
        except S7Error:
            raise S7Error(
                f"db_get failed for DB{db_number} with auto-detected size {size}. "
                f"Some PLCs (e.g. S7-1200) report incorrect MC7Size in block info. "
                f"Try passing the actual DB size explicitly: client.db_get({db_number}, size=<actual_size>)"
            )

    def db_fill(self, db_number: int, filler: int, size: int = 0) -> int:
        """
        Fill a DB with a filler byte.

        Uses get_block_info() to determine the DB size automatically.
        If the PLC does not support get_block_info() or reports an
        incorrect size (common on S7-1200/1500), pass the size parameter
        explicitly.

        Args:
            db_number: DB number to fill
            filler: Byte value to fill with
            size: DB size in bytes. If 0, the size is determined
                automatically via get_block_info().

        Returns:
            0 on success
        """
        if size <= 0:
            block_info = self.get_block_info(Block.DB, db_number)
            size = block_info.MC7Size if block_info.MC7Size > 0 else 65536
        data = bytearray([filler] * size)
        try:
            return self.db_write(db_number, 0, data)
        except S7Error:
            raise S7Error(
                f"db_fill failed for DB{db_number} with auto-detected size {size}. "
                f"Some PLCs (e.g. S7-1200) report incorrect MC7Size in block info. "
                f"Try passing the actual DB size explicitly: client.db_fill({db_number}, {filler}, size=<actual_size>)"
            )

    @_instrumented("read_area")
    def read_area(self, area: Area, db_number: int, start: int, size: int, word_len: Optional[WordLen] = None) -> bytearray:
        """
        Read data from memory area.

        Automatically splits into multiple requests if size exceeds PDU capacity.

        Args:
            area: Memory area to read from
            db_number: DB number (for DB area only)
            start: Start address
            size: Number of elements of the selected word length (bytes by default).
                BIT values are returned as one byte per bit; TM/CT use two-byte elements.
            word_len: Optional word length override. If None, defaults to area-based logic
                (TIMER for TM, COUNTER for CT, BYTE for others).

        Returns:
            Data read from area
        """
        start_time = time.time()

        # Map area enum to native area
        s7_area = self._map_area(area)

        # Determine word length
        if word_len is not None:
            s7_word_len = S7WordLen(word_len)
        elif area == Area.TM:
            s7_word_len = S7WordLen.TIMER
        elif area == Area.CT:
            s7_word_len = S7WordLen.COUNTER
        else:
            s7_word_len = S7WordLen.BYTE

        max_chunk = self._read_chunk_count(s7_word_len)
        # Check the whole range before any request: a chunked read could otherwise
        # send early chunks before a later one is found not to fit.
        S7DataTypes.check_address_range(start, s7_word_len, size)
        if size <= max_chunk:
            # Single request - use reconnect-aware send/receive
            def build_request() -> bytes:
                return self.protocol.build_read_request(
                    area=s7_area, db_number=db_number, start=start, word_len=s7_word_len, count=size
                )

            response = self._send_receive_with_reconnect(build_request)
            values = self.protocol.extract_read_data(response, s7_word_len, size)
            self._exec_time = int((time.time() - start_time) * 1000)
            return bytearray(values)

        # Split into chunks
        result = bytearray()
        offset = 0
        remaining = size
        while remaining > 0:
            chunk_size = min(remaining, max_chunk)
            chunk_offset = offset * self._element_address_step(s7_word_len)

            def build_chunk_request(o: int = chunk_offset, cs: int = chunk_size) -> bytes:
                return self.protocol.build_read_request(
                    area=s7_area, db_number=db_number, start=start + o, word_len=s7_word_len, count=cs
                )

            response = self._send_receive_with_reconnect(build_chunk_request)
            values = self.protocol.extract_read_data(response, s7_word_len, chunk_size)
            result.extend(values)
            offset += chunk_size
            remaining -= chunk_size

        self._exec_time = int((time.time() - start_time) * 1000)
        return result

    @_instrumented("write_area")
    def write_area(self, area: Area, db_number: int, start: int, data: bytearray, word_len: Optional[WordLen] = None) -> int:
        """
        Write data to memory area.

        Automatically splits into multiple requests if data exceeds PDU capacity.

        Args:
            area: Memory area to write to
            db_number: DB number (for DB area only)
            start: Start address
            data: Data to write
            word_len: Optional word length override. If None, defaults to area-based logic
                (TIMER for TM, COUNTER for CT, BYTE for others).

        Returns:
            0 on success
        """
        start_time = time.time()

        # Map area enum to native area
        s7_area = self._map_area(area)

        # Determine word length
        if word_len is not None:
            s7_word_len = S7WordLen(word_len)
        elif area == Area.TM:
            s7_word_len = S7WordLen.TIMER
        elif area == Area.CT:
            s7_word_len = S7WordLen.COUNTER
        else:
            s7_word_len = S7WordLen.BYTE

        max_chunk = self._write_chunk_bytes(s7_word_len, len(data))
        S7DataTypes.check_address_range(start, s7_word_len, len(data) // S7DataTypes.get_size_bytes(s7_word_len))
        if len(data) <= max_chunk:
            # Single request
            def build_request() -> bytes:
                return self.protocol.build_write_request(
                    area=s7_area, db_number=db_number, start=start, word_len=s7_word_len, data=bytes(data)
                )

            response = self._send_receive_with_reconnect(build_request, replay_safe=False)
            self.protocol.check_write_response(response)
            self._exec_time = int((time.time() - start_time) * 1000)
            return 0

        # Split into chunks
        offset = 0
        remaining = len(data)
        while remaining > 0:
            chunk_size = min(remaining, max_chunk)
            chunk_data = data[offset : offset + chunk_size]
            chunk_offset = offset // S7DataTypes.get_size_bytes(s7_word_len) * self._element_address_step(s7_word_len)

            def build_chunk_request(o: int = chunk_offset, cd: bytes = bytes(chunk_data)) -> bytes:
                return self.protocol.build_write_request(
                    area=s7_area, db_number=db_number, start=start + o, word_len=s7_word_len, data=cd
                )

            response = self._send_receive_with_reconnect(build_chunk_request, replay_safe=False)
            self.protocol.check_write_response(response)
            offset += chunk_size
            remaining -= chunk_size

        self._exec_time = int((time.time() - start_time) * 1000)
        return 0

    @_instrumented("read_multi_vars")
    def read_multi_vars(self, items: Union[List[dict[str, Any]], "Array[S7DataItem]"]) -> Tuple[int, Any]:
        """Read multiple variables in as few requests as possible.

        When given a list of dicts with two or more items, uses the multi-variable
        read optimizer to merge adjacent reads and pack them into minimal PDU
        exchanges.  This significantly reduces the number of round-trips compared
        to reading each variable individually.  A list of dicts may hold any
        number of items: each request carries at most ``MAX_VARS`` address
        specifications and the rest go into further requests.  Counter (CT)
        and timer (TM) items are not optimized: each is read on its own, with
        ``size`` counting counters or timers as in :meth:`read_area`.

        .. warning::

           The read optimizer is **experimental** and may change in future
           versions. Disable it with ``client.use_optimizer = False`` if you
           encounter issues.

        Args:
            items: List of item specifications (dicts with ``area``, ``start``,
                ``size``, and optionally ``db_number``) **or** a ctypes
                ``Array[S7DataItem]``. As in native Snap7, an ``S7DataItem``
                is read with its ``WordLen``: ``Start`` is a bit address for
                ``WordLen.Bit`` and ``Amount`` counts elements of that word
                length, so ``pData`` must hold ``Amount`` elements. Counter
                (CT) and timer (TM) items are always read as counters and
                timers, whatever their ``WordLen``.

        Returns:
            Tuple of (result_code, data) where *data* is either the updated
            ctypes array or a list of bytearrays in the original item order.

        Raises:
            ValueError: If a ctypes array holds more than MAX_VARS items, an
                ``S7DataItem`` has an invalid ``WordLen`` or a negative
                ``Amount``, or an item's range does not fit the 24-bit S7
                address field (checked for every item before any request is
                sent).
        """
        if not items:
            return (0, items)

        # Handle S7DataItem array (ctypes) -- legacy path, one read_area per item.
        # As in native Snap7 (opReadMultiVars), each item's WordLen sets the unit of
        # Start and Amount: a bit address for WordLen.Bit, element counts otherwise.
        # Counter and timer items always use the counter and timer word lengths.
        if hasattr(items, "_type_") and hasattr(items[0], "Area"):
            if len(items) > self.MAX_VARS:
                raise ValueError(f"Too many items: {len(items)} exceeds MAX_VARS ({self.MAX_VARS})")
            s7_items = cast("Array[S7DataItem]", items)
            # Reject every invalid or out-of-range item before the first read is sent.
            word_lens: list[WordLen] = []
            for s7_item in s7_items:
                if s7_item.Area == Area.CT:
                    word_len = WordLen.Counter
                elif s7_item.Area == Area.TM:
                    word_len = WordLen.Timer
                else:
                    try:
                        word_len = WordLen(s7_item.WordLen)
                    except ValueError:
                        raise ValueError(f"Invalid item word length: {s7_item.WordLen}") from None
                if s7_item.Amount < 0:
                    raise ValueError("Item amount must be non-negative")
                self._check_item_range(Area(s7_item.Area), s7_item.Start, s7_item.Amount, word_len)
                word_lens.append(word_len)
            for s7_item, word_len in zip(s7_items, word_lens):
                area = Area(s7_item.Area)
                db_number = s7_item.DBNumber
                start = s7_item.Start
                size = s7_item.Amount
                data = self.read_area(area, db_number, start, size, word_len)
                if s7_item.pData:
                    for i, b in enumerate(data):
                        s7_item.pData[i] = b
            return (0, items)

        # Dict list path -- use optimizer for 2+ items
        dict_items = cast(List[dict[str, Any]], items)

        # The optimizer merges and addresses items as byte ranges, so it only takes
        # byte-addressed areas. Counter and timer items count elements and are read
        # on their own with read_area, which uses the counter and timer word lengths.
        byte_indices = [i for i, d in enumerate(dict_items) if d["area"] not in (Area.CT, Area.TM)]
        optimized = len(byte_indices) > 1 and self.use_optimizer
        byte_index_set = set(byte_indices) if optimized else set()

        # Reject every out-of-range item before the first read is sent, under the
        # rule of the request that will actually be built for it.
        for i, dict_item in enumerate(dict_items):
            check_word_len = WordLen.Byte if i in byte_index_set else None
            self._check_item_range(dict_item["area"], dict_item["start"], dict_item["size"], check_word_len)

        if not optimized:
            # Single item or optimizer disabled: no optimization needed
            results: list[bytearray] = []
            for dict_item in dict_items:
                area = dict_item["area"]
                db_number = dict_item.get("db_number", 0)
                start = dict_item["start"]
                size = dict_item["size"]
                data = self.read_area(area, db_number, start, size)
                results.append(data)
            return (0, results)

        if len(byte_indices) == len(dict_items):
            return self._read_multi_vars_optimized(dict_items)

        _, byte_results = self._read_multi_vars_optimized([dict_items[i] for i in byte_indices])
        merged: list[bytearray] = []
        byte_iter = iter(byte_results)
        for i, dict_item in enumerate(dict_items):
            if i in byte_index_set:
                merged.append(next(byte_iter))
            else:
                merged.append(
                    self.read_area(dict_item["area"], dict_item.get("db_number", 0), dict_item["start"], dict_item["size"])
                )
        return (0, merged)

    # PDU size → max_parallel mapping.  Smaller PDUs indicate older/smaller
    # PLCs with fewer resources, so we stay sequential for safety.
    _PARALLEL_THRESHOLDS: list[Tuple[int, int]] = [
        (960, 8),
        (480, 4),
        (240, 2),
    ]

    def _auto_tune_parallel(self) -> None:
        """Set *max_parallel* based on negotiated PDU size.

        Called automatically after :meth:`connect` when the optimizer is
        enabled.  Larger PDU sizes indicate more capable PLCs that can
        handle multiple in-flight requests.
        """
        for threshold, parallel in self._PARALLEL_THRESHOLDS:
            if self.pdu_length >= threshold:
                self.max_parallel = parallel
                break
        else:
            self.max_parallel = 1
        logger.info(f"Auto-tuned max_parallel={self.max_parallel} (PDU={self.pdu_length})")

    def _send_receive_parallel(self, requests: list[Tuple[int, bytes]]) -> dict[int, dict[str, Any]]:
        """Fire multiple S7 requests back-to-back and collect responses by sequence number.

        All PDUs are sent on the single TCP connection before reading any
        responses.  Responses are matched to requests via the S7 sequence
        number in the header (bytes 4-5).

        .. warning::

           This method is **experimental** and part of the read optimizer.

        Args:
            requests: ``(packet_index, pdu_bytes)`` pairs.

        Returns:
            Dict mapping *packet_index* to the parsed response dict.
        """
        conn = self._get_connection()

        with self._reconnect_lock:
            # Build seq_num → packet_index lookup
            pending: dict[int, int] = {}
            for packet_index, pdu in requests:
                seq = struct.unpack(">H", pdu[4:6])[0]
                pending[seq] = packet_index

            # Send all requests back-to-back
            for _, pdu in requests:
                self._send_data(conn, pdu)

            # Receive responses, matching by sequence number
            results: dict[int, dict[str, Any]] = {}
            error: Optional[S7ProtocolError] = None
            deadline = time.monotonic() + conn.timeout

            while pending:
                wait_time = deadline - time.monotonic()
                if wait_time <= 0 or not conn.data_available(timeout=wait_time):
                    conn.connected = False  # as in _receive: a late reply must not meet a later request
                    raise S7TimeoutError(f"Timeout waiting for {len(pending)} parallel response(s)")

                response_data = self._receive(conn)
                try:
                    response = self.protocol.parse_response(response_data)
                except S7ProtocolError as e:
                    # Read the other replies before raising, so none is left for a later request.
                    if len(response_data) < 6 or pending.pop(struct.unpack(">H", response_data[4:6])[0], None) is None:
                        conn.connected = False
                        raise
                    error = error or e
                    continue
                resp_seq = response["sequence"]

                if resp_seq in pending:
                    results[pending.pop(resp_seq)] = response
                else:
                    logger.warning(f"Discarding unexpected response with sequence {resp_seq}")

            if error is not None:
                raise error

        return results

    def _read_multi_vars_optimized(self, dict_items: List[dict[str, Any]]) -> Tuple[int, List[bytearray]]:
        """Optimized multi-variable read using merge + packetize strategy.

        Args:
            dict_items: List of item dicts (area, db_number, start, size).

        Returns:
            Tuple of (0, list of bytearrays in original order).
        """
        # Build ReadItem list
        read_items: list[ReadItem] = []
        for idx, d in enumerate(dict_items):
            area_val = int(d["area"])
            db_number = d.get("db_number", 0)
            read_items.append(
                ReadItem(
                    area=area_val,
                    db_number=db_number,
                    byte_offset=d["start"],
                    bit_offset=0,
                    byte_length=d["size"],
                    index=idx,
                )
            )

        # Build cache key from the item layout
        cache_key = tuple(val for ri in read_items for val in (ri.area, ri.db_number, ri.byte_offset, ri.byte_length))

        # Reuse cached plan if layout matches
        if self._opt_plan is not None and self._opt_plan.cache_key == cache_key:
            packets = self._opt_plan.packets
        else:
            sorted_ri = sort_items(read_items)
            max_block = self._max_read_size()
            blocks = merge_items(sorted_ri, max_gap=self.multi_read_max_gap, max_block_size=max_block)
            packets = packetize(blocks, self.pdu_length, max_items=self.MAX_VARS)
            self._opt_plan = _OptimizationPlan(cache_key, packets, read_items)

        # Deep-copy blocks from cached packets so we don't mutate cached state
        working_packets = copy.deepcopy(packets)

        # Build every multi-block request before reading anything, so an address
        # that does not fit is rejected before the first request is sent.
        packet_requests: list[Tuple[int, bytes, ReadPacket]] = []
        single_blocks: list[ReadPacket] = []
        for pkt_idx, packet in enumerate(working_packets):
            block_specs = [(blk.area, blk.db_number, blk.start_offset, blk.byte_length) for blk in packet.blocks]

            if len(block_specs) == 1:
                single_blocks.append(packet)
            else:
                request = self.protocol.build_multi_read_request(block_specs)
                packet_requests.append((pkt_idx, request, packet))

        for packet in single_blocks:
            # Single block: use regular read to avoid multi-read overhead
            blk = packet.blocks[0]
            blk.buffer = self.read_area(
                Area(blk.area) if blk.area in _VALID_AREA_VALUES else Area.DB,
                blk.db_number,
                blk.start_offset,
                blk.byte_length,
            )

        # Execute multi-block packets
        if packet_requests:
            if self.max_parallel > 1 and len(packet_requests) > 1:
                self._execute_packets_parallel(packet_requests)
            else:
                self._execute_packets_sequential(packet_requests)

        # Extract per-item results in original order
        results = extract_results(working_packets, len(dict_items))
        return (0, results)

    def _execute_packets_sequential(self, packet_requests: list[Tuple[int, bytes, ReadPacket]]) -> None:
        """Execute multi-block packets one at a time."""
        for _, _request, packet in packet_requests:
            block_specs = [(blk.area, blk.db_number, blk.start_offset, blk.byte_length) for blk in packet.blocks]

            def build_request(specs: list[tuple[int, int, int, int]] = block_specs) -> bytes:
                return self.protocol.build_multi_read_request(specs)

            response = self._send_receive_with_reconnect(build_request)
            block_data_list = self.protocol.extract_multi_read_data(response, len(packet.blocks))
            for blk, buf in zip(packet.blocks, block_data_list):
                blk.buffer = buf

    def _execute_packets_parallel(self, packet_requests: list[Tuple[int, bytes, ReadPacket]]) -> None:
        """Execute multi-block packets using parallel dispatch.

        Sends up to *max_parallel* PDUs back-to-back before reading
        responses, reducing round-trip overhead.  Falls back to
        sequential reconnect-aware execution on connection loss.
        """
        try:
            self._execute_packets_parallel_inner(packet_requests)
        except (S7ConnectionError, OSError) as e:
            if not self._auto_reconnect:
                raise
            logger.warning(f"Connection lost during parallel read: {e}")
            self._do_reconnect()
            self._execute_packets_sequential(packet_requests)

    def _execute_packets_parallel_inner(self, packet_requests: list[Tuple[int, bytes, ReadPacket]]) -> None:
        """Inner parallel dispatch without reconnect handling."""
        for chunk_start in range(0, len(packet_requests), self.max_parallel):
            chunk = packet_requests[chunk_start : chunk_start + self.max_parallel]
            requests = [(pkt_idx, pdu) for pkt_idx, pdu, _ in chunk]
            responses = self._send_receive_parallel(requests)

            for pkt_idx, _, packet in chunk:
                response = responses[pkt_idx]
                block_data_list = self.protocol.extract_multi_read_data(response, len(packet.blocks))
                for blk, buf in zip(packet.blocks, block_data_list):
                    blk.buffer = buf

    @_instrumented("write_multi_vars")
    def write_multi_vars(self, items: Union[List[dict[str, Any]], List[S7DataItem]]) -> int:
        """
        Write multiple variables in a single request.

        Args:
            items: List of item specifications with data (dicts with ``area``,
                ``start``, ``data``, and optionally ``db_number``) **or**
                ``S7DataItem`` objects. As in native Snap7, an ``S7DataItem``
                is written with its ``WordLen``: ``Amount`` counts elements of
                that word length, so ``pData`` must hold ``Amount`` elements.
                Counter (CT) and timer (TM) items are always written as
                counters and timers, two bytes each, whatever their ``WordLen``.

        Returns:
            0 on success

        Raises:
            ValueError: If more than MAX_VARS items are requested, an
                ``S7DataItem`` has an invalid ``WordLen`` or a negative
                ``Amount``, or an item's range does not fit the 24-bit S7 address field (checked for every
                item before any request is sent).
        """
        if not items:
            return 0

        if len(items) > self.MAX_VARS:
            raise ValueError(f"Too many items: {len(items)} exceeds MAX_VARS ({self.MAX_VARS})")

        # Handle S7DataItem list (ctypes)
        if isinstance(items[0], S7DataItem):
            # Reject every invalid item before the first write is sent. As in native
            # Snap7 (opWriteMultiVars), counter and timer items always use the counter
            # and timer word lengths, whatever their WordLen.
            word_lens: list[WordLen] = []
            for s7_item in items:
                if not isinstance(s7_item, S7DataItem):
                    raise TypeError("items must contain either only S7DataItem objects or only dictionaries")
                if s7_item.Area == Area.CT:
                    word_len = WordLen.Counter
                elif s7_item.Area == Area.TM:
                    word_len = WordLen.Timer
                else:
                    try:
                        word_len = WordLen(s7_item.WordLen)
                    except ValueError:
                        raise ValueError(f"Invalid item word length: {s7_item.WordLen}") from None
                if s7_item.Amount < 0:
                    raise ValueError("Item amount must be non-negative")
                self._check_item_range(Area(s7_item.Area), s7_item.Start, s7_item.Amount, word_len)
                word_lens.append(word_len)
            for s7_item, word_len in zip(cast(List[S7DataItem], items), word_lens):
                area = Area(s7_item.Area)
                db_number = s7_item.DBNumber
                start = s7_item.Start
                size = S7DataTypes.get_size_bytes(S7WordLen(word_len), s7_item.Amount)
                if size and not s7_item.pData:
                    raise ValueError("Write item requires a data pointer")

                # Extract all elements from pData, retaining the request datatype.
                data = bytearray(size)
                if s7_item.pData:
                    for i in range(size):
                        data[i] = s7_item.pData[i]

                self.write_area(area, db_number, start, data, word_len)
            return 0

        # Handle dict list
        # Reject every invalid item before the first write is sent.
        for dict_item in items:
            if not isinstance(dict_item, dict):
                raise TypeError("items must contain either only S7DataItem objects or only dictionaries")
            self._check_write_item_range(dict_item["area"], dict_item["start"], len(dict_item["data"]))
        for dict_item in items:
            if not isinstance(dict_item, dict):
                raise TypeError("items must contain either only S7DataItem objects or only dictionaries")
            area = dict_item["area"]
            db_number = dict_item.get("db_number", 0)
            start = dict_item["start"]
            data = dict_item["data"]
            self.write_area(area, db_number, start, data)

        return 0

    def list_blocks(self) -> BlocksList:
        """
        List blocks available in PLC.

        Sends real S7 USER_DATA protocol request to server.

        Returns:
            Block list structure with counts for each block type
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        # Build and send list blocks request
        request = self.protocol.build_list_blocks_request()
        response = self._send_receive(request)
        self.protocol.check_userdata_response(response, S7UserDataGroup.BLOCK_INFO, S7UserDataSubfunction.LIST_ALL)

        # Check for errors in data section
        data_info = response.get("data", {})
        return_code = data_info.get("return_code", 0xFF) if isinstance(data_info, dict) else 0xFF
        if return_code != 0xFF:
            desc = get_return_code_description(return_code)
            raise S7ProtocolError(f"List blocks failed: {desc} (0x{return_code:02x})")

        return self.protocol.parse_list_blocks(response)

    def list_blocks_of_type(self, block_type: Block, max_count: int) -> List[int]:
        """
        List blocks of a specific type.

        Sends real S7 USER_DATA protocol request to server.
        Supports multi-packet responses when the block list doesn't fit in one PDU.

        Args:
            block_type: Type of blocks to list
            max_count: Maximum number of blocks to return

        Returns:
            List of block numbers
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        # Map Block enum to S7 block type codes
        block_type_codes = {
            Block.OB: 0x38,  # Organization Block
            Block.DB: 0x41,  # Data Block
            Block.SDB: 0x42,  # System Data Block
            Block.FC: 0x43,  # Function
            Block.SFC: 0x44,  # System Function
            Block.FB: 0x45,  # Function Block
            Block.SFB: 0x46,  # System Function Block
        }

        type_code = block_type_codes.get(block_type, 0x41)  # Default to DB

        # Build and send list blocks of type request
        request = self.protocol.build_list_blocks_of_type_request(type_code)
        response = self._send_receive(request)
        self.protocol.check_userdata_response(response, S7UserDataGroup.BLOCK_INFO, S7UserDataSubfunction.LIST_BLOCKS_OF_TYPE)

        # Check for errors in data section
        data_info = response.get("data", {})
        return_code = data_info.get("return_code", 0xFF) if isinstance(data_info, dict) else 0xFF
        if return_code != 0xFF:
            desc = get_return_code_description(return_code)
            raise S7ProtocolError(f"List blocks of type failed: {desc} (0x{return_code:02x})")

        # Accumulate raw data across fragments
        accumulated_data = bytearray(data_info.get("data", b"") if isinstance(data_info, dict) else b"")

        # Check for multi-packet response
        params = response.get("parameters", {})
        last_data_unit = params.get("last_data_unit", 0x00) if isinstance(params, dict) else 0x00
        sequence_number = params.get("sequence_number", 0) if isinstance(params, dict) else 0
        data_unit_reference = params.get("data_unit_reference") if isinstance(params, dict) else None
        group = params.get("group", 0x03) if isinstance(params, dict) else 0x03
        subfunction = params.get("subfunction", 0x02) if isinstance(params, dict) else 0x02

        # Accumulate follow-up fragments
        fragments = 1
        while last_data_unit != 0x00:
            if fragments == MAX_USERDATA_FRAGMENTS:
                raise S7ProtocolError(f"USERDATA answer exceeded the fragment limit ({MAX_USERDATA_FRAGMENTS})")
            fragments += 1

            followup = self.protocol.build_userdata_followup_request(group, subfunction, sequence_number)
            response = self._send_receive(followup)
            self.protocol.check_userdata_response(response, S7UserDataGroup.BLOCK_INFO, S7UserDataSubfunction.LIST_BLOCKS_OF_TYPE)

            data_info = response.get("data", {})
            accumulated_data.extend(data_info.get("data", b"") if isinstance(data_info, dict) else b"")

            # Update multi-packet state
            params = response.get("parameters", {})
            self.protocol.check_data_unit_reference(params, data_unit_reference)
            last_data_unit = params.get("last_data_unit", 0x00) if isinstance(params, dict) else 0x00
            sequence_number = params.get("sequence_number", 0) if isinstance(params, dict) else 0

        # Parse block numbers from accumulated data
        combined_response: dict[str, Any] = {"data": {"data": bytes(accumulated_data)}}
        block_numbers = self.protocol.parse_list_blocks_of_type_response(combined_response)

        # Limit to max_count
        return block_numbers[:max_count]

    def get_cpu_info(self) -> S7CpuInfo:
        """Get CPU component identification (SZL 0x001C)."""
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")
        return parse_cpu_info_szl(self.read_szl(0x001C, 0))

    def get_cpu_state(self) -> str:
        """
        Get the CPU operating state by reading SZL 0x0424.

        Returns:
            ``"S7CpuStatusRun"``, ``"S7CpuStatusStop"`` or ``"S7CpuStatusUnknown"``.
            Startup, HOLD and DEFECT are reported as ``"S7CpuStatusStop"``, as
            native Snap7 does.

        Raises:
            S7ConnectionError: If the client is not connected.
            S7ProtocolError: If the PLC refuses SZL 0x0424 or its reply is too short.
        """
        return parse_cpu_state_szl(self.read_szl(0x0424, 0))

    def get_block_info(self, block_type: Block, db_number: int) -> TS7BlockInfo:
        """
        Get block information.

        Sends real S7 USER_DATA protocol request to server.

        Args:
            block_type: Type of block
            db_number: Block number

        Returns:
            Block information structure
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        # Map Block enum to S7 block type code
        block_type_map = {
            Block.OB: 0x38,
            Block.DB: 0x41,
            Block.SDB: 0x42,
            Block.FC: 0x43,
            Block.SFC: 0x44,
            Block.FB: 0x45,
            Block.SFB: 0x46,
        }
        type_code = block_type_map.get(block_type, 0x41)

        # Build and send get block info request
        request = self.protocol.build_get_block_info_request(type_code, db_number)
        response = self._send_receive(request)
        self.protocol.check_userdata_response(response, S7UserDataGroup.BLOCK_INFO, S7UserDataSubfunction.BLOCK_INFO)

        # Check for errors in data section
        data_info = response.get("data", {})
        return_code = data_info.get("return_code", 0xFF) if isinstance(data_info, dict) else 0xFF
        if return_code != 0xFF:
            desc = get_return_code_description(return_code)
            raise S7ProtocolError(f"Get block info failed: {desc} (0x{return_code:02x})")

        return self.protocol.parse_get_block_info(response)

    @_instrumented("upload")
    def upload(self, block_num: int) -> bytearray:
        """
        Upload block from PLC.

        Sends real S7 protocol requests: START_UPLOAD, UPLOAD, END_UPLOAD.

        Args:
            block_num: Block number to upload

        Returns:
            Block data
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        # Block type 0x41 = DB
        block_type = 0x41

        # Step 1: Start upload
        request = self.protocol.build_start_upload_request(block_type, block_num)
        response = self._send_receive(request)

        # Parse upload ID from response
        upload_info = self.protocol.parse_start_upload_response(response)
        upload_id = upload_info["upload_id"]

        # Step 2: Upload all fragments.
        block_data = bytearray()
        for fragment_index in range(1000):
            request = self.protocol.build_upload_request(upload_id)
            response = self._send_receive(request)
            fragment, is_last = self.protocol.parse_upload_fragment(
                response, first_fragment=fragment_index == 0, include_block_header=True
            )
            block_data.extend(fragment)
            if is_last:
                break
        else:
            raise S7ProtocolError("Upload response exceeded fragment limit")

        # Step 3: End upload
        request = self.protocol.build_end_upload_request(upload_id)
        response = self._send_receive(request)
        self.protocol.check_end_upload_response(response)

        code = mc7_code(block_data)
        logger.info(f"Uploaded {len(code)} bytes of MC7 code from block {block_num}")
        return code

    @_instrumented("download")
    def download(self, data: bytearray, block_num: int = -1) -> int:
        """
        Download block to PLC.

        Sends real S7 protocol requests: REQUEST_DOWNLOAD, DOWNLOAD_BLOCK, DOWNLOAD_ENDED.

        Args:
            data: Block data to download
            block_num: Block number (-1 to extract from data)

        Returns:
            0 on success
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        conn = self._get_connection()

        # Block type 0x41 = DB
        block_type = 0x41

        # Extract block number from data if not specified
        if block_num == -1:
            if len(data) >= 8:
                block_num = struct.unpack(">H", data[6:8])[0]
            else:
                block_num = 1  # Default

        with self._reconnect_lock:
            request = self.protocol.build_download_request(block_type, block_num, bytes(data))
            response = self._send_receive(request)
            if response.get("raw_parameters") != bytes((0x1A,)):
                raise S7ProtocolError("Invalid request-download acknowledgement")

            # The PLC has started the download and now drives it. If it fails
            # here, the PLC's download stays open on this connection, and the PLC
            # refuses every other job on it, so the connection is closed.
            try:
                offset = 0
                max_slice = self.pdu_length - 18
                if max_slice <= 0:
                    raise S7ProtocolError("Negotiated PDU is too small for download")
                for _ in range(1000):
                    request_data = self._receive(conn)
                    sequence = self.protocol.parse_download_service_request(request_data, 0x1B, block_num)
                    fragment = bytes(data[offset : offset + max_slice])
                    offset += len(fragment)
                    is_last = offset == len(data)
                    self._send_data(conn, self.protocol.build_download_fragment_response(sequence, is_last, fragment))
                    if is_last:
                        break
                else:
                    raise S7ProtocolError("Download exceeded fragment limit")

                request_data = self._receive(conn)
                sequence = self.protocol.parse_download_service_request(request_data, 0x1C, block_num)
                self._send_data(conn, self.protocol.build_download_ended_response(sequence))
            except BaseException:
                logger.warning("Download failed after the PLC started it; closing the connection")
                conn.disconnect()
                self.connected = False
                raise

        logger.info(f"Downloaded {len(data)} bytes to block {block_num}")
        return 0

    def delete(self, block_type: Block, block_num: int) -> int:
        """Delete a block from PLC.

        Sends real S7 PLC_CONTROL protocol with PI service "_DELE".

        Args:
            block_type: Type of block (DB, OB, FB, FC, etc.)
            block_num: Block number to delete

        Returns:
            0 on success
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        # Map Block enum to S7 block type code
        block_type_map = {
            Block.OB: 0x38,
            Block.DB: 0x41,
            Block.SDB: 0x42,
            Block.FC: 0x43,
            Block.SFC: 0x44,
            Block.FB: 0x45,
            Block.SFB: 0x46,
        }
        type_code = block_type_map.get(block_type, 0x41)

        # Build and send delete request
        request = self.protocol.build_delete_block_request(type_code, block_num)
        response = self._send_receive(request)
        self.protocol.check_control_response(response)

        logger.info(f"Deleted block {block_type.name} {block_num}")
        return 0

    def full_upload(self, block_type: Block, block_num: int) -> Tuple[bytearray, int]:
        """Upload a block from PLC with header and footer info.

        The whole block (including header and footer) is copied into the
        user buffer.

        Sends real S7 protocol requests: START_UPLOAD, UPLOAD, END_UPLOAD.

        Args:
            block_type: Type of block (DB, OB, FB, FC, etc.)
            block_num: Block number to upload

        Returns:
            Tuple of (buffer, size) where buffer contains the complete block
            with headers and size is the actual data length.
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        # Map Block enum to S7 block type code
        block_type_map = {
            Block.OB: 0x38,
            Block.DB: 0x41,
            Block.SDB: 0x42,
            Block.FC: 0x43,
            Block.SFC: 0x44,
            Block.FB: 0x45,
            Block.SFB: 0x46,
        }
        type_code = block_type_map.get(block_type, 0x41)

        # Step 1: Start upload
        request = self.protocol.build_start_upload_request(type_code, block_num)
        response = self._send_receive(request)

        # Parse upload ID from response
        upload_info = self.protocol.parse_start_upload_response(response)
        upload_id = upload_info["upload_id"]

        # Step 2: Upload all fragments.
        block_data = bytearray()
        for fragment_index in range(1000):
            request = self.protocol.build_upload_request(upload_id)
            response = self._send_receive(request)
            fragment, is_last = self.protocol.parse_upload_fragment(
                response, first_fragment=fragment_index == 0, include_block_header=True
            )
            block_data.extend(fragment)
            if is_last:
                break
        else:
            raise S7ProtocolError("Upload response exceeded fragment limit")

        # Step 3: End upload
        request = self.protocol.build_end_upload_request(upload_id)
        response = self._send_receive(request)
        self.protocol.check_end_upload_response(response)

        logger.info(f"Full upload of block {block_type.name} {block_num}: {len(block_data)} bytes")
        return block_data, len(block_data)

    def plc_stop(self) -> int:
        """Stop PLC CPU.

        Returns:
            0 on success
        """
        request = self.protocol.build_plc_control_request("stop")
        response = self._send_receive(request)
        self.protocol.check_control_response(response)
        return 0

    def plc_hot_start(self) -> int:
        """Hot start PLC CPU.

        Returns:
            0 on success
        """
        request = self.protocol.build_plc_control_request("hot_start")
        response = self._send_receive(request)
        self.protocol.check_control_response(response)
        return 0

    def plc_cold_start(self) -> int:
        """Cold start PLC CPU.

        Returns:
            0 on success
        """
        request = self.protocol.build_plc_control_request("cold_start")
        response = self._send_receive(request)
        self.protocol.check_control_response(response)
        return 0

    def get_plc_datetime(self) -> datetime:
        """
        Get PLC date/time.

        Sends real S7 USER_DATA protocol request to server.

        Returns:
            PLC date and time
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        # Build and send get clock request
        request = self.protocol.build_get_clock_request()
        response = self._send_receive(request)
        self.protocol.check_userdata_response(response, S7UserDataGroup.TIME, S7UserDataSubfunction.GET_CLOCK)

        # Parse clock response
        return self.protocol.parse_get_clock_response(response)

    def set_plc_datetime(self, dt: datetime) -> int:
        """
        Set PLC date/time.

        Sends real S7 USER_DATA protocol request to server.

        Args:
            dt: Date and time to set

        Returns:
            0 on success
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        # Build and send set clock request
        request = self.protocol.build_set_clock_request(dt)
        response = self._send_receive(request)
        self.protocol.check_userdata_response(
            response, S7UserDataGroup.TIME, S7UserDataSubfunction.SET_CLOCK, accept_null_ack=True
        )

        logger.info(f"Set PLC datetime to {dt}")
        return 0

    def set_plc_system_datetime(self) -> int:
        """Set PLC time to system time.

        Returns:
            0 on success
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        current_time = datetime.now()
        self.set_plc_datetime(current_time)
        logger.info(f"Set PLC time to current system time: {current_time}")
        return 0

    def compress(self, timeout: int) -> int:
        """
        Compress PLC memory.

        Sends real S7 PLC_CONTROL protocol with PI service "_GARB".

        Args:
            timeout: Timeout in milliseconds (used for receive timeout)

        Returns:
            0 on success
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        # Build and send compress request
        request = self.protocol.build_compress_request()
        response = self._send_receive(request)
        self.protocol.check_control_response(response)

        logger.info(f"Compress PLC memory completed (timeout={timeout}ms)")
        return 0

    def copy_ram_to_rom(self, timeout: int = 0) -> int:
        """
        Copy RAM to ROM.

        Sends real S7 PLC_CONTROL protocol with PI service "_MODU" and file system "EP".

        Args:
            timeout: Timeout in milliseconds (used for receive timeout)

        Returns:
            0 on success
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        # Build and send copy RAM to ROM request
        request = self.protocol.build_copy_ram_to_rom_request()
        response = self._send_receive(request)
        self.protocol.check_control_response(response)

        logger.info(f"Copy RAM to ROM completed (timeout={timeout}ms)")
        return 0

    def get_cp_info(self) -> S7CpInfo:
        """Get communication processor info (SZL 0x0131, index 0x0001).

        Index 0x0001 is the communication-capability record that Snap7 reads. An
        S7-1500 (FW V2.9 and V4.1) refuses index 0 with 0xD402 and answers 0x0001.
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")
        return parse_cp_info_szl(self.read_szl(0x0131, 0x0001))

    def get_order_code(self) -> S7OrderCode:
        """Get module order code and firmware version (SZL 0x0011)."""
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")
        return parse_order_code_szl(self.read_szl(0x0011, 0))

    def get_protection(self) -> S7Protection:
        """Get protection settings (SZL 0x0232, index 0x0004), the record Snap7 reads."""
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")
        return parse_protection_szl(self.read_szl(0x0232, 0x0004))

    # ---------------------------------------------------------------
    # Force I/O
    # ---------------------------------------------------------------

    _FORCE_AREAS: frozenset[int] = frozenset({Area.PE, Area.PA})

    def force_bit(self, area: Area, byte_offset: int, bit: int, value: bool) -> None:
        """Force a single I/O bit in the process image.

        Performs a read-modify-write on the specified byte to set or clear
        the target bit without affecting neighbouring bits. This writes
        directly to the process image, so the value may be overwritten by
        the PLC's scan cycle. It is equivalent to the approach used by
        rs-snap7.

        Only the I/O areas (PE = inputs, PA = outputs) are supported.

        Args:
            area: Memory area (:attr:`~snap7.type.Area.PE` or
                :attr:`~snap7.type.Area.PA`).
            byte_offset: Byte offset within the area.
            bit: Bit number (0-7) within the byte.
            value: Desired bit value.

        Raises:
            ValueError: If *area* is not PE or PA, or *bit* is out of range.
        """
        if area not in self._FORCE_AREAS:
            raise ValueError(f"Force is only supported for PE (inputs) and PA (outputs), got {area!r}")
        if not 0 <= bit <= 7:
            raise ValueError(f"Bit must be 0-7, got {bit}")

        current = self.read_area(area, 0, byte_offset, 1)
        if value:
            current[0] |= 1 << bit
        else:
            current[0] &= ~(1 << bit)
        self.write_area(area, 0, byte_offset, current)
        logger.info(f"Forced {area.name} byte {byte_offset} bit {bit} = {value}")

    def cancel_force(self, area: Area, byte_offset: int, bit: int) -> None:
        """Cancel a forced I/O bit by clearing it in the process image.

        Clears the specified bit. On a real PLC the scan cycle will
        restore the natural I/O state once the force is released; on the
        emulated server the bit stays at 0 until explicitly written.

        Args:
            area: Memory area (:attr:`~snap7.type.Area.PE` or
                :attr:`~snap7.type.Area.PA`).
            byte_offset: Byte offset within the area.
            bit: Bit number (0-7) within the byte.

        Raises:
            ValueError: If *area* is not PE or PA, or *bit* is out of range.
        """
        if area not in self._FORCE_AREAS:
            raise ValueError(f"Cancel force is only supported for PE (inputs) and PA (outputs), got {area!r}")
        if not 0 <= bit <= 7:
            raise ValueError(f"Bit must be 0-7, got {bit}")

        current = self.read_area(area, 0, byte_offset, 1)
        current[0] &= ~(1 << bit)
        self.write_area(area, 0, byte_offset, current)
        logger.info(f"Cancelled force on {area.name} byte {byte_offset} bit {bit}")

    def read_force_table(self) -> list[ForceEntry]:
        """Return an empty list: no S7 CPU reports its forced bits through an SZL.

        .. deprecated::
            This method read SZL 0x0025, which is not a force table: Siemens defines it as the
            assignment of process image partitions to OBs. Use
            :meth:`read_process_image_partitions` for that list. The method no longer sends a
            request and will be removed in a future release.
        """
        warnings.warn(
            "read_force_table() is deprecated: SZL 0x0025 is not a force table; it always returns []. "
            "Use read_process_image_partitions() to read SZL 0x0025.",
            DeprecationWarning,
            stacklevel=2,
        )
        return []

    def read_process_image_partitions(self, ob: Optional[int] = None) -> list[ProcessImagePartition]:
        """Read which process image partitions are assigned to which OBs (SZL 0x0025).

        S7-300 and S7-400 CPUs answer this list; S7-1200 and S7-1500 CPUs refuse it.

        Args:
            ob: Read only the partitions assigned to this OB (SZL 0x0225). By default all
                assigned partitions are read (SZL 0x0025).

        Returns:
            One :class:`~snap7.type.ProcessImagePartition` per assigned partition.

        Raises:
            S7ConnectionError: If not connected.
            S7ProtocolError: If the CPU refuses the list or its reply is malformed.
        """
        if ob is None:
            return parse_process_image_partitions_szl(self.read_szl(0x0025, 0x0000))
        if not 0 <= ob <= 0xFFFF:
            raise ValueError(f"OB number {ob} is out of range")
        return parse_process_image_partitions_szl(self.read_szl(0x0225, ob))

    def set_session_password(self, password: str) -> int:
        """Set the session password to unlock a password-protected PLC.

        Sends an S7 USERDATA request (function group 5, subfunction 1)
        with the encoded password. After a successful call the PLC grants
        higher-privilege access for the duration of this session.

        Args:
            password: Plaintext password (max 8 ASCII characters).

        Returns:
            0 on success.

        Raises:
            ~snap7.error.S7ConnectionError: If not connected.
            ~snap7.error.S7ProtocolError: If the PLC rejects the password.
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        encoded = self.protocol.encode_password(password)

        def build_request() -> bytes:
            return self.protocol.build_set_session_password_request(encoded)

        response = self._send_receive_with_reconnect(build_request)
        self.protocol.check_userdata_response(
            response, S7UserDataGroup.SECURITY, S7UserDataSubfunction.SET_SESSION_PASSWORD, accept_null_ack=True
        )
        logger.info("Session password set successfully")
        return 0

    def clear_session_password(self) -> int:
        """Clear the session password, returning to the default protection level.

        Sends an S7 USERDATA request (function group 5, subfunction 2).

        Returns:
            0 on success.

        Raises:
            ~snap7.error.S7ConnectionError: If not connected.
            ~snap7.error.S7ProtocolError: If the PLC rejects the request.
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        def build_request() -> bytes:
            return self.protocol.build_clear_session_password_request()

        response = self._send_receive_with_reconnect(build_request)
        self.protocol.check_userdata_response(
            response, S7UserDataGroup.SECURITY, S7UserDataSubfunction.CLEAR_SESSION_PASSWORD, accept_null_ack=True
        )
        logger.info("Session password cleared successfully")
        return 0

    def read_szl(self, ssl_id: int, index: int = 0) -> S7SZL:
        """
        Read SZL (System Status List).

        Sends real S7 USER_DATA protocol request to server.
        Supports multi-packet responses where SZL data spans multiple PDUs.

        Args:
            ssl_id: SZL ID
            index: SZL index

        Returns:
            SZL structure with header and data
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        # Build and send read SZL request
        request = self.protocol.build_read_szl_request(ssl_id, index)
        response = self._send_receive(request)
        self.protocol.check_userdata_response(response, S7UserDataGroup.SZL, S7UserDataSubfunction.READ_SZL)

        # Check for errors in data section (for USERDATA - return_code != 0xFF means error)
        data_info = response.get("data", {})
        return_code = data_info.get("return_code", 0xFF) if isinstance(data_info, dict) else 0xFF
        if return_code != 0xFF:
            desc = get_return_code_description(return_code)
            raise RuntimeError(f"Read SZL failed: {desc} (0x{return_code:02x})")

        # Parse first fragment (includes SZL header)
        szl_result = self.protocol.parse_read_szl_response(response)
        accumulated_data = bytearray(szl_result["data"])

        # Check for multi-packet response
        params = response.get("parameters", {})
        last_data_unit = params.get("last_data_unit", 0x00) if isinstance(params, dict) else 0x00
        sequence_number = params.get("sequence_number", 0) if isinstance(params, dict) else 0
        data_unit_reference = params.get("data_unit_reference") if isinstance(params, dict) else None
        group = params.get("group", 0x04) if isinstance(params, dict) else 0x04
        subfunction = params.get("subfunction", 0x01) if isinstance(params, dict) else 0x01

        # Accumulate follow-up fragments
        fragments = 1
        while last_data_unit != 0x00:
            if fragments == MAX_USERDATA_FRAGMENTS:
                raise S7ProtocolError(f"USERDATA answer exceeded the fragment limit ({MAX_USERDATA_FRAGMENTS})")
            fragments += 1

            followup = self.protocol.build_userdata_followup_request(group, subfunction, sequence_number)
            response = self._send_receive(followup)
            self.protocol.check_userdata_response(response, S7UserDataGroup.SZL, S7UserDataSubfunction.READ_SZL)

            # Parse follow-up fragment (no SZL header)
            fragment = self.protocol.parse_read_szl_response(response, first_fragment=False)
            accumulated_data.extend(fragment["data"])

            # Update multi-packet state
            params = response.get("parameters", {})
            self.protocol.check_data_unit_reference(params, data_unit_reference)
            last_data_unit = params.get("last_data_unit", 0x00) if isinstance(params, dict) else 0x00
            sequence_number = params.get("sequence_number", 0) if isinstance(params, dict) else 0

        # Build S7SZL structure
        szl = S7SZL()
        if len(accumulated_data) > len(szl.Data):
            raise S7ProtocolError(f"SZL data of {len(accumulated_data)} bytes exceeds the {len(szl.Data)} bytes S7SZL holds")
        szl.Header.LengthDR = len(accumulated_data)
        szl.Header.NDR = 1

        # Copy data to SZL.Data array
        for i, b in enumerate(accumulated_data[: min(len(accumulated_data), len(szl.Data))]):
            szl.Data[i] = b

        return szl

    def read_szl_list(self) -> bytes:
        """
        Read list of available SZL IDs.

        Sends real S7 USER_DATA protocol request to server.

        Returns:
            SZL list data
        """
        if not self.get_connected():
            raise S7ConnectionError("Not connected to PLC")

        # Read SZL ID 0x0000 to get list of available IDs
        szl = self.read_szl(0x0000, 0)

        # Return raw data
        return szl_list_ids(szl)

    def read_diagnostic_buffer(self) -> list[dict[str, Any]]:
        """Read the PLC diagnostic buffer.

        .. warning:: This method is **experimental** and may change.

        Returns a list of diagnostic entries, newest first. Each entry
        is a dict with keys ``event_id``, ``timestamp``, and ``description``.

        Returns:
            List of diagnostic buffer entries.
        """
        # SZL ID 0x00A0, index 0 = diagnostic buffer
        szl = self.read_szl(0x00A0, 0)
        return self._parse_diagnostic_buffer(diagnostic_buffer_records(szl))

    @classmethod
    def _parse_diagnostic_buffer(cls, raw: bytes) -> list[dict[str, Any]]:
        """Decode SZL 0x00A0 records (without the partial-list header) into diagnostic entries.

        Each 20-byte record is the event ID (2 bytes), the event information (10 bytes)
        and the DATE_AND_TIME time stamp (8 bytes), in that order (Siemens, "SZL-ID
        W#16#xyA0 - Diagnostic buffer").
        """
        entries: list[dict[str, Any]] = []
        entry_size = 20
        offset = 0
        while offset + entry_size <= len(raw):
            event_id = struct.unpack(">H", raw[offset : offset + 2])[0]

            # Event information at offset 2..11
            info = raw[offset + 2 : offset + 12]

            # BCD-encoded DATE_AND_TIME time stamp at offset 12..19
            ts_bytes = raw[offset + 12 : offset + entry_size]
            try:
                ts = cls._parse_bcd_timestamp(ts_bytes)
            except Exception:
                ts = None

            entries.append(
                {
                    "event_id": event_id,
                    "timestamp": ts,
                    "info": info.hex(),
                }
            )
            offset += entry_size

        return entries

    @staticmethod
    def _parse_bcd_timestamp(data: bytes) -> datetime:
        """Parse a BCD-encoded S7 timestamp (8 bytes) to datetime."""

        def bcd(b: int) -> int:
            return (b >> 4) * 10 + (b & 0x0F)

        year = bcd(data[0])
        year += 2000 if year < 90 else 1900
        month = bcd(data[1])
        day = bcd(data[2])
        hour = bcd(data[3])
        minute = bcd(data[4])
        second = bcd(data[5])
        return datetime(year, month, day, hour, minute, second)

    def iso_exchange_buffer(self, data: bytearray) -> bytearray:
        """
        Exchange raw ISO PDU.

        Args:
            data: Raw PDU data

        Returns:
            Response PDU data
        """
        conn = self._get_connection()

        self._send_data(conn, bytes(data))
        response = self._receive(conn)
        return bytearray(response)

    # Convenience methods for specific memory areas

    def ab_read(self, start: int, size: int) -> bytearray:
        """Read from process output area (PA).

        Args:
            start: Start byte offset
            size: Number of bytes to read

        Returns:
            Data read from output area
        """
        return self.read_area(Area.PA, 0, start, size)

    def ab_write(self, start: int, data: bytearray) -> int:
        """Write to process output area (PA).

        Args:
            start: Start byte offset
            data: Data to write

        Returns:
            0 on success
        """
        return self.write_area(Area.PA, 0, start, data)

    def eb_read(self, start: int, size: int) -> bytearray:
        """Read from process input area (PE).

        Args:
            start: Start byte offset
            size: Number of bytes to read

        Returns:
            Data read from input area
        """
        return self.read_area(Area.PE, 0, start, size)

    def eb_write(self, start: int, size: int, data: bytearray) -> int:
        """Write to process input area (PE).

        Args:
            start: Start byte offset
            size: Number of bytes to write (must match len(data))
            data: Data to write

        Returns:
            0 on success
        """
        return self.write_area(Area.PE, 0, start, data[:size])

    def mb_read(self, start: int, size: int) -> bytearray:
        """Read from marker/flag area (MK).

        Args:
            start: Start byte offset
            size: Number of bytes to read

        Returns:
            Data read from marker area
        """
        return self.read_area(Area.MK, 0, start, size)

    def mb_write(self, start: int, size: int, data: bytearray) -> int:
        """Write to marker/flag area (MK).

        Args:
            start: Start byte offset
            size: Number of bytes to write (must match len(data))
            data: Data to write

        Returns:
            0 on success
        """
        return self.write_area(Area.MK, 0, start, data[:size])

    def tm_read(self, start: int, size: int) -> bytearray:
        """Read from timer area (TM).

        Args:
            start: Start offset
            size: Number of timers to read

        Returns:
            Timer data
        """
        return self.read_area(Area.TM, 0, start, size)  # read_area handles word length

    def tm_write(self, start: int, size: int, data: bytearray) -> int:
        """Write to timer area (TM).

        Args:
            start: Start offset
            size: Number of timers to write
            data: Timer data to write

        Returns:
            0 on success
        """
        if len(data) != size * 2:
            raise ValueError(f"Data length {len(data)} doesn't match size {size * 2}")
        try:
            return self.write_area(Area.TM, 0, start, data)
        except S7ProtocolError as e:
            raise RuntimeError(str(e)) from e

    def ct_read(self, start: int, size: int) -> bytearray:
        """Read from counter area (CT).

        Args:
            start: Start offset
            size: Number of counters to read

        Returns:
            Counter data
        """
        return self.read_area(Area.CT, 0, start, size)  # read_area handles word length

    def ct_write(self, start: int, size: int, data: bytearray) -> int:
        """Write to counter area (CT).

        Args:
            start: Start offset
            size: Number of counters to write
            data: Counter data to write

        Returns:
            0 on success
        """
        if len(data) != size * 2:
            raise ValueError(f"Data length {len(data)} doesn't match size {size * 2}")
        return self.write_area(Area.CT, 0, start, data)

    # Typed DB access methods

    def db_read_bool(self, db_number: int, byte_offset: int, bit_offset: int) -> bool:
        """Read a single bit from a DB.

        Args:
            db_number: DB number
            byte_offset: Byte offset within the DB
            bit_offset: Bit offset within the byte (0-7)

        Returns:
            Boolean value
        """
        from .util import get_bool
        from .util.getters import _check_bit_index

        _check_bit_index(bit_offset)
        data = self.db_read(db_number, byte_offset, 1)
        return get_bool(data, 0, bit_offset)

    def db_write_bool(self, db_number: int, byte_offset: int, bit_offset: int, value: bool) -> None:
        """Write a single bit to a DB (preserving other bits in the byte).

        Args:
            db_number: DB number
            byte_offset: Byte offset within the DB
            bit_offset: Bit offset within the byte (0-7)
            value: Boolean value to write
        """
        from .util import set_bool
        from .util.getters import _check_bit_index

        _check_bit_index(bit_offset)
        data = self.db_read(db_number, byte_offset, 1)
        set_bool(data, 0, bit_offset, value)
        self.db_write(db_number, byte_offset, data)

    def db_read_byte(self, db_number: int, offset: int) -> int:
        """Read a BYTE (8-bit unsigned) from a DB."""
        data = self.db_read(db_number, offset, 1)
        return data[0]

    def db_write_byte(self, db_number: int, offset: int, value: int) -> None:
        """Write a BYTE (8-bit unsigned) to a DB."""
        from .util import set_byte

        data = bytearray(1)
        set_byte(data, 0, value)
        self.db_write(db_number, offset, data)

    def db_read_int(self, db_number: int, offset: int) -> int:
        """Read an INT (16-bit signed) from a DB."""
        from .util import get_int

        data = self.db_read(db_number, offset, 2)
        return get_int(data, 0)

    def db_write_int(self, db_number: int, offset: int, value: int) -> None:
        """Write an INT (16-bit signed) to a DB."""
        from .util import set_int

        data = bytearray(2)
        set_int(data, 0, value)
        self.db_write(db_number, offset, data)

    def db_read_uint(self, db_number: int, offset: int) -> int:
        """Read a UINT (16-bit unsigned) from a DB."""
        from .util import get_uint

        data = self.db_read(db_number, offset, 2)
        return get_uint(data, 0)

    def db_write_uint(self, db_number: int, offset: int, value: int) -> None:
        """Write a UINT (16-bit unsigned) to a DB."""
        from .util import set_uint

        data = bytearray(2)
        set_uint(data, 0, value)
        self.db_write(db_number, offset, data)

    def db_read_word(self, db_number: int, offset: int) -> int:
        """Read a WORD (16-bit unsigned) from a DB."""
        data = self.db_read(db_number, offset, 2)
        return (data[0] << 8) | data[1]

    def db_write_word(self, db_number: int, offset: int, value: int) -> None:
        """Write a WORD (16-bit unsigned) to a DB."""
        from .util import set_word

        data = bytearray(2)
        set_word(data, 0, value)
        self.db_write(db_number, offset, data)

    def db_read_dint(self, db_number: int, offset: int) -> int:
        """Read a DINT (32-bit signed) from a DB."""
        from .util import get_dint

        data = self.db_read(db_number, offset, 4)
        return get_dint(data, 0)

    def db_write_dint(self, db_number: int, offset: int, value: int) -> None:
        """Write a DINT (32-bit signed) to a DB."""
        from .util import set_dint

        data = bytearray(4)
        set_dint(data, 0, value)
        self.db_write(db_number, offset, data)

    def db_read_udint(self, db_number: int, offset: int) -> int:
        """Read a UDINT (32-bit unsigned) from a DB."""
        from .util import get_udint

        data = self.db_read(db_number, offset, 4)
        return get_udint(data, 0)

    def db_write_udint(self, db_number: int, offset: int, value: int) -> None:
        """Write a UDINT (32-bit unsigned) to a DB."""
        from .util import set_udint

        data = bytearray(4)
        set_udint(data, 0, value)
        self.db_write(db_number, offset, data)

    def db_read_dword(self, db_number: int, offset: int) -> int:
        """Read a DWORD (32-bit unsigned) from a DB."""
        from .util import get_dword

        data = self.db_read(db_number, offset, 4)
        return get_dword(data, 0)

    def db_write_dword(self, db_number: int, offset: int, value: int) -> None:
        """Write a DWORD (32-bit unsigned) to a DB."""
        from .util import set_dword

        data = bytearray(4)
        set_dword(data, 0, value)
        self.db_write(db_number, offset, data)

    def db_read_real(self, db_number: int, offset: int) -> float:
        """Read a REAL (32-bit float) from a DB."""
        from .util import get_real

        data = self.db_read(db_number, offset, 4)
        return get_real(data, 0)

    def db_write_real(self, db_number: int, offset: int, value: float) -> None:
        """Write a REAL (32-bit float) to a DB."""
        from .util import set_real

        data = bytearray(4)
        set_real(data, 0, value)
        self.db_write(db_number, offset, data)

    def db_read_lreal(self, db_number: int, offset: int) -> float:
        """Read a LREAL (64-bit float) from a DB."""
        from .util import get_lreal

        data = self.db_read(db_number, offset, 8)
        return get_lreal(data, 0)

    def db_write_lreal(self, db_number: int, offset: int, value: float) -> None:
        """Write a LREAL (64-bit float) to a DB."""
        from .util import set_lreal

        data = bytearray(8)
        set_lreal(data, 0, value)
        self.db_write(db_number, offset, data)

    def db_read_string(self, db_number: int, offset: int) -> str:
        """Read an S7 STRING from a DB.

        Reads the 2-byte header to determine max length, then reads the full string.
        """
        from .util import get_string

        header = self.db_read(db_number, offset, 2)
        max_len = header[0]
        data = self.db_read(db_number, offset, 2 + max_len)
        return get_string(data, 0)

    def db_write_string(self, db_number: int, offset: int, value: str, max_length: int = 254) -> None:
        """Write an S7 STRING to a DB.

        Args:
            db_number: DB number
            offset: Byte offset
            value: String to write
            max_length: Maximum string length (default 254)
        """
        from .util import set_string

        data = bytearray(2 + max_length)
        set_string(data, 0, value, max_length)
        actual_size = 2 + max_length
        self.db_write(db_number, offset, data[:actual_size])

    def db_read_wstring(self, db_number: int, offset: int) -> str:
        """Read an S7 WSTRING from a DB.

        Reads the 4-byte header to determine max length, then reads the full string.
        """
        from .util import get_wstring

        header = self.db_read(db_number, offset, 4)
        max_len = (header[0] << 8) | header[1]
        data = self.db_read(db_number, offset, 4 + max_len * 2)
        return get_wstring(data, 0)

    def db_write_wstring(self, db_number: int, offset: int, value: str, max_length: int = 254) -> None:
        """Write an S7 WSTRING to a DB.

        Args:
            db_number: DB number
            offset: Byte offset
            value: String to write
            max_length: Maximum string length in characters (default 254)
        """
        from .util import set_wstring

        data = bytearray(4 + max_length * 2)
        set_wstring(data, 0, value, max_length)
        self.db_write(db_number, offset, data)

    # Async methods

    @_async_job(_AsyncOp.READ_AREA)
    def as_ab_read(self, start: int, size: int, data: CDataArrayType) -> int:
        """Async read from process output area."""
        result = self.ab_read(start, size)
        for i, b in enumerate(result):
            data[i] = b
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.WRITE_AREA)
    def as_ab_write(self, start: int, data: bytearray) -> int:
        """Async write to process output area."""
        self.ab_write(start, data)
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.COMPRESS)
    def as_compress(self, timeout: int) -> int:
        """Async compress PLC memory."""
        self.compress(timeout)
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.COPY_RAM_TO_ROM)
    def as_copy_ram_to_rom(self, timeout: int = 0) -> int:
        """Async copy RAM to ROM."""
        self.copy_ram_to_rom(timeout)
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.READ_AREA)
    def as_ct_read(self, start: int, size: int, data: CDataArrayType) -> int:
        """Async read from counter area."""
        result = self.ct_read(start, size)
        # Copy raw bytes to ctypes buffer
        memmove(data, bytes(result), len(result))
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.WRITE_AREA)
    def as_ct_write(self, start: int, size: int, data: bytearray) -> int:
        """Async write to counter area."""
        self.ct_write(start, size, data)
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.DB_FILL)
    def as_db_fill(self, db_number: int, filler: int) -> int:
        """Async fill DB."""
        self.db_fill(db_number, filler)
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.DB_GET)
    def as_db_get(self, db_number: int, data: CDataArrayType, size: int) -> int:
        """Async get entire DB."""
        result = self.db_get(db_number)
        for i, b in enumerate(result[:size]):
            data[i] = b
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.READ_AREA)
    def as_db_read(self, db_number: int, start: int, size: int, data: CDataArrayType) -> int:
        """Async read from DB."""
        result = self.db_read(db_number, start, size)
        for i, b in enumerate(result):
            data[i] = b
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.WRITE_AREA)
    def as_db_write(self, db_number: int, start: int, size: int, data: CDataArrayType) -> int:
        """Async write to DB."""
        write_data = bytearray(data)[:size]
        self.db_write(db_number, start, write_data)
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.DOWNLOAD)
    def as_download(self, data: bytearray, block_num: int = -1) -> int:
        """Async download block."""
        self.download(data, block_num)
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.READ_AREA)
    def as_eb_read(self, start: int, size: int, data: CDataArrayType) -> int:
        """Async read from input area."""
        result = self.eb_read(start, size)
        for i, b in enumerate(result):
            data[i] = b
        self._async_pending = False
        return 0

    @_async_job(_AsyncOp.WRITE_AREA)
    def as_eb_write(self, start: int, size: int, data: bytearray) -> int:
        """Async write to input area."""
        self.eb_write(start, size, data)
        self._async_pending = False
        return 0

    @_async_job(_AsyncOp.UPLOAD)
    def as_full_upload(self, block_type: Block, block_num: int) -> int:
        """Async full upload of block.

        The method has no buffer argument, so the uploaded block is discarded.
        Use :meth:`full_upload` to get the data.
        """
        self._async_pending = False
        self.full_upload(block_type, block_num)
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.LIST_BLOCKS_OF_TYPE)
    def as_list_blocks_of_type(self, block_type: Block, data: CDataArrayType, count: int) -> int:
        """Async list blocks of type.

        Args:
            block_type: Type of blocks to list
            data: Array of ``c_uint16`` that receives the block numbers
            count: Maximum number of block numbers to store in ``data``

        Returns:
            0 on success

        Raises:
            S7Error: If not all block numbers fit. ``data`` then holds the first ones.
        """
        self._async_pending = False
        capacity = max(0, min(count, sizeof(data) // 2))
        block_numbers = self.list_blocks_of_type(block_type, capacity + 1)
        stored = block_numbers[:capacity]
        memmove(data, struct.pack(f"={len(stored)}H", *stored), len(stored) * 2)
        if len(block_numbers) > capacity:
            raise S7Error(f"Block list is larger than the buffer ({capacity} entries)", _PARTIAL_DATA_READ)
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.READ_AREA)
    def as_mb_read(self, start: int, size: int, data: CDataArrayType) -> int:
        """Async read from marker area."""
        result = self.mb_read(start, size)
        for i, b in enumerate(result):
            data[i] = b
        self._async_pending = False
        return 0

    @_async_job(_AsyncOp.WRITE_AREA)
    def as_mb_write(self, start: int, size: int, data: bytearray) -> int:
        """Async write to marker area."""
        self.mb_write(start, size, data)
        self._async_pending = False
        return 0

    @_async_job(_AsyncOp.READ_AREA)
    def as_read_area(self, area: Area, db_number: int, start: int, size: int, wordlen: WordLen, data: CDataArrayType) -> int:
        """Async read from memory area."""
        result = self.read_area(area, db_number, start, size)
        # Copy raw bytes to ctypes buffer
        memmove(data, bytes(result), len(result))
        self._async_pending = True  # Mark operation as pending for wait_as_completion
        return 0

    @_async_job(_AsyncOp.READ_SZL)
    def as_read_szl(self, ssl_id: int, index: int, szl: S7SZL, size: int) -> int:
        """Async read SZL."""
        result = self.read_szl(ssl_id, index)
        szl.Header = result.Header
        for i in range(min(len(result.Data), len(szl.Data))):
            szl.Data[i] = result.Data[i]
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.READ_SZL_LIST)
    def as_read_szl_list(self, szl_list: S7SZLList, items_count: int) -> int:
        """Async read SZL list."""
        data = self.read_szl_list()
        szl_list.Header.LengthDR = 2
        szl_list.Header.NDR = len(data) // 2
        # Copy raw bytes directly to preserve byte order
        memmove(szl_list.List, data, min(len(data), len(szl_list.List) * 2))
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.READ_AREA)
    def as_tm_read(self, start: int, size: int, data: CDataArrayType) -> int:
        """Async read from timer area."""
        result = self.tm_read(start, size)
        # Copy raw bytes to ctypes buffer
        memmove(data, bytes(result), len(result))
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.WRITE_AREA)
    def as_tm_write(self, start: int, size: int, data: bytearray) -> int:
        """Async write to timer area."""
        self.tm_write(start, size, data)
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.UPLOAD)
    def as_upload(self, block_num: int, data: CDataArrayType, size: int) -> int:
        """Async upload of a DB.

        Args:
            block_num: Number of the DB to upload
            data: Buffer that receives the block data
            size: Maximum number of bytes to store in ``data``

        Returns:
            0 on success

        Raises:
            S7Error: If the block does not fit. ``data`` then holds its first bytes.
        """
        self._async_pending = False
        result = self.upload(block_num)
        capacity = max(0, min(size, sizeof(data)))
        stored = bytes(result[:capacity])
        memmove(data, stored, len(stored))
        if len(result) > capacity:
            raise S7Error(f"DB{block_num} ({len(result)} bytes) is larger than the buffer ({capacity} bytes)", _PARTIAL_DATA_READ)
        self._async_pending = True
        return 0

    @_async_job(_AsyncOp.WRITE_AREA)
    def as_write_area(self, area: Area, db_number: int, start: int, size: int, wordlen: WordLen, data: CDataArrayType) -> int:
        """Async write to memory area."""
        write_data = bytearray(data)[:size]
        self.write_area(area, db_number, start, write_data)
        self._async_pending = True  # Mark operation as pending for wait_as_completion
        return 0

    def check_as_completion(self, status: "c_int") -> int:
        """Check async completion status."""
        # In pure Python, async operations complete immediately
        status.value = 0  # 0 = completed
        return 0

    def wait_as_completion(self, timeout: int) -> int:
        """Wait for async completion.

        Raises:
            RuntimeError: If no async operation is pending or timeout=0
        """
        # In pure Python, async operations complete immediately.
        # If there's no pending operation, raise error for API compatibility
        if not self._async_pending:
            raise RuntimeError(b"CLI : Job Timeout")
        # Simulate timeout behavior when timeout=0 - sometimes timeout on first call
        if timeout == 0:
            self._async_pending = False
            raise RuntimeError(b"CLI : Job Timeout")
        self._async_pending = False
        return 0

    def set_as_callback(self, callback: Callable[[int, int], None]) -> int:
        """Set the callback that is called when an ``as_*`` method has completed.

        The callback runs in the calling thread, before the ``as_*`` method returns.
        It is not called when the method raises. An exception in the callback is
        logged and not raised.

        Args:
            callback: Called with the operation code of native Snap7 (for example 1
                for an area read and 2 for an area write) and the result, which is 0.

        Returns:
            0 on success
        """
        self._async_callback = callback
        return 0

    def _setup_communication(self) -> None:
        """Setup communication and negotiate PDU length."""
        request = self.protocol.build_setup_communication_request(max_amq_caller=1, max_amq_callee=1, pdu_length=self.pdu_length)

        response = self._send_receive(request)

        if response.get("parameters"):
            params = response["parameters"]
            if "pdu_length" in params:
                negotiated = params["pdu_length"]
                if negotiated < 64:
                    logger.warning(f"Server negotiated implausible PDU length {negotiated}, using minimum 240")
                    negotiated = 240
                self.pdu_length = negotiated
                self._params[Parameter.PDURequest] = self.pdu_length
                logger.info(f"Negotiated PDU length: {self.pdu_length}")

    def __enter__(self) -> "Client":
        """Context manager entry."""
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Context manager exit."""
        self.disconnect()

    def __del__(self) -> None:
        # Best-effort cleanup on garbage collection. Prefer disconnect()
        # or a `with` block; during interpreter shutdown module globals
        # may already be None, so we skip finalization and swallow errors.
        if sys.is_finalizing():
            return
        try:
            self.disconnect()
        except Exception:
            pass
