"""
Shared base for the sync Client and async AsyncClient.

Contains pure-computation methods (no I/O) that are identical between
the two implementations.
"""

import inspect
import logging
import struct
import time
from collections.abc import Callable
from contextvars import ContextVar
from datetime import date, timedelta
from functools import wraps
from typing import Any, Optional, TypeVar

from .datatypes import S7Area, S7DataTypes, S7WordLen
from .error import S7ProtocolError

from .type import (
    Area,
    TS7BlockInfo,
    Parameter,
    WordLen,
)

logger = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])


def _report_operation(hook: Callable[[str, float, bool], None], operation: str, started: float, error: bool) -> None:
    try:
        hook(operation, time.monotonic() - started, error)
    except Exception:
        logger.debug("on_operation callback raised an exception", exc_info=True)


def _instrumented(operation: str) -> Callable[[F], F]:
    """Wrap a Client/AsyncClient method to report its duration and outcome to ``self._on_operation``.

    Calls nested inside an already-instrumented call (e.g. ``read_area`` invoked
    from ``read_multi_vars``) run normally but are not reported on their own, so a
    single logical operation is not counted and timed twice.
    """

    def decorator(func: F) -> F:
        if inspect.iscoroutinefunction(func):

            @wraps(func)
            async def async_wrapper(self: "ClientMixin", *args: Any, **kwargs: Any) -> Any:
                hook = self._on_operation
                if hook is None:
                    return await func(self, *args, **kwargs)
                depth = self._operation_depth.get()
                token = self._operation_depth.set(depth + 1)
                started = time.monotonic()
                error = False
                try:
                    return await func(self, *args, **kwargs)
                except Exception:
                    error = True
                    raise
                finally:
                    self._operation_depth.reset(token)
                    if depth == 0:
                        _report_operation(hook, operation, started, error)

            return async_wrapper  # type: ignore[return-value]

        @wraps(func)
        def sync_wrapper(self: "ClientMixin", *args: Any, **kwargs: Any) -> Any:
            hook = self._on_operation
            if hook is None:
                return func(self, *args, **kwargs)
            depth = self._operation_depth.get()
            token = self._operation_depth.set(depth + 1)
            started = time.monotonic()
            error = False
            try:
                return func(self, *args, **kwargs)
            except Exception:
                error = True
                raise
            finally:
                self._operation_depth.reset(token)
                if depth == 0:
                    _report_operation(hook, operation, started, error)

        return sync_wrapper  # type: ignore[return-value]

    return decorator


_BLOCK_HEADER_SIZE = 36
_BLOCK_FOOTER_SIZE = 56


def _block_date(days: int) -> bytes:
    """A block header date (days since 1984-01-01) as Snap7 writes it: ``YYYY/MM/DD``."""
    return (date(1984, 1, 1) + timedelta(days=days)).strftime("%Y/%m/%d").encode("ascii")


class ClientMixin:
    """Methods shared between Client and AsyncClient.

    Every method here is pure computation — no socket or asyncio I/O.
    Both Client and AsyncClient inherit from this mixin so the logic
    lives in one place.

    Subclasses must provide the following attributes (set in __init__):
        host, local_tsap, remote_tsap, connection_type, session_password,
        pdu_length, connected, _exec_time, _last_error, _params, _on_operation,
        _operation_depth
    """

    # Declared for type checkers — concrete values set by subclass __init__
    host: str
    local_tsap: int
    remote_tsap: int
    connection_type: int
    session_password: Optional[str]
    pdu_length: int
    connected: bool
    _exec_time: int
    _last_error: int
    _params: dict[Parameter, int]
    _on_operation: Optional[Callable[[str, float, bool], None]]
    _operation_depth: ContextVar[int]

    def get_pdu_length(self) -> int:
        """Get negotiated PDU length.

        Returns:
            PDU length in bytes
        """
        return self.pdu_length

    def get_exec_time(self) -> int:
        """Get last operation execution time.

        Returns:
            Execution time in milliseconds
        """
        return self._exec_time

    def get_last_error(self) -> int:
        """Get last error code.

        Returns:
            Last error code
        """
        return self._last_error

    def error_text(self, error_code: int) -> str:
        """Get error text for error code.

        Args:
            error_code: Error code to look up

        Returns:
            Human-readable error text
        """
        error_texts = {
            0: "OK",
            0x0001: "Invalid resource",
            0x0002: "Invalid handle",
            0x0003: "Not connected",
            0x0004: "Connection error",
            0x0005: "Data error",
            0x0006: "Timeout",
            0x0007: "Function not supported",
            0x0008: "Invalid PDU size",
            0x0009: "Invalid PLC answer",
            0x000A: "Invalid CPU state",
            0x01E00000: "CPU : Invalid password",
            0x00D00000: "CPU : Invalid value supplied",
            0x02600000: "CLI : Cannot change this param now",
        }
        return error_texts.get(error_code, f"Unknown error: {error_code}")

    def get_pg_block_info(self, data: bytearray) -> TS7BlockInfo:
        """Get block info from a whole block, as ``full_upload()`` returns it (``Cli_GetPgBlockInfo``).

        A block is a 36-byte header, its MC7 code and a 56-byte footer. The header holds the flags (byte 3),
        language (4), sub block type (5), number (6), load memory size (8), code and interface dates (days since
        1984-01-01 at 20 and 26), SBB, local data and MC7 sizes (28, 32 and 34); the footer holds the author,
        family and name (at 20, 28 and 36 from its start). The checksum and version are not in a block, so they
        are 0, as in Snap7.

        Args:
            data: The whole block, header and footer included

        Returns:
            Block information structure

        Raises:
            S7ProtocolError: if the load memory size in the header is not the block's size, or no footer follows
                the MC7 code (Snap7's ``errCliInvalidBlockSize``)
        """
        block = bytes(data)
        if len(block) < _BLOCK_HEADER_SIZE:
            raise S7ProtocolError(f"block of {len(block)} bytes is shorter than its {_BLOCK_HEADER_SIZE}-byte header")
        load_size = struct.unpack_from(">I", block, 8)[0]
        if load_size != len(block):
            raise S7ProtocolError(f"block header gives a load size of {load_size} bytes, the block has {len(block)}")
        mc7_size = struct.unpack_from(">H", block, 34)[0]
        if _BLOCK_HEADER_SIZE + mc7_size + _BLOCK_FOOTER_SIZE > len(block):
            raise S7ProtocolError(f"block of {len(block)} bytes has no footer after its {mc7_size} bytes of MC7 code")

        block_info = TS7BlockInfo()
        block_info.BlkType = block[5]
        block_info.BlkNumber = struct.unpack_from(">H", block, 6)[0]
        block_info.BlkLang = block[4]
        block_info.BlkFlags = block[3]
        block_info.MC7Size = mc7_size
        block_info.LoadSize = load_size
        # Snap7 reads these 16-bit fields as 32-bit ones and so returns them shifted left by 16 bits.
        block_info.LocalData = struct.unpack_from(">H", block, 32)[0]
        block_info.SBBLength = struct.unpack_from(">H", block, 28)[0]
        block_info.CheckSum = 0
        block_info.Version = 0
        block_info.CodeDate = _block_date(struct.unpack_from(">H", block, 20)[0])
        block_info.IntfDate = _block_date(struct.unpack_from(">H", block, 26)[0])
        footer = block[len(block) - _BLOCK_FOOTER_SIZE :]
        block_info.Author = footer[20:28]
        block_info.Family = footer[28:36]
        block_info.Header = footer[36:44]
        return block_info

    def set_connection_params(self, address: str, local_tsap: int, remote_tsap: int) -> None:
        """Set connection parameters.

        Args:
            address: PLC IP address
            local_tsap: Local TSAP
            remote_tsap: Remote TSAP
        """
        self.host = address
        self.local_tsap = local_tsap
        self.remote_tsap = remote_tsap
        logger.debug(f"Connection params set: {address}, TSAP {local_tsap:04x}/{remote_tsap:04x}")

    def set_connection_type(self, connection_type: int) -> None:
        """Set connection type.

        Args:
            connection_type: Connection type (1=PG, 2=OP, 3=S7Basic)
        """
        self.connection_type = connection_type
        logger.debug(f"Connection type set to {connection_type}")

    def get_param(self, param: Parameter) -> int:
        """Get client parameter.

        Args:
            param: Parameter number

        Returns:
            Parameter value
        """
        # Non-client parameters raise exception
        non_client = [
            Parameter.LocalPort,
            Parameter.WorkInterval,
            Parameter.MaxClients,
            Parameter.BSendTimeout,
            Parameter.BRecvTimeout,
            Parameter.RecoveryTime,
            Parameter.KeepAliveTime,
        ]
        if param in non_client:
            raise RuntimeError(f"Parameter {param} not valid for client")

        # Use actual values for TSAP parameters
        if param == Parameter.SrcTSap:
            return self.local_tsap

        return int(self._params.get(param, 0))

    def set_param(self, param: Parameter, value: int) -> int:
        """Set client parameter.

        Args:
            param: Parameter number
            value: Parameter value

        Returns:
            0 on success
        """
        # RemotePort cannot be changed while connected
        if param == Parameter.RemotePort and self.connected:
            raise RuntimeError("Cannot change RemotePort while connected")

        if param == Parameter.PDURequest:
            self.pdu_length = value

        if param == Parameter.RecvTimeout:
            if value <= 0:
                raise ValueError(f"RecvTimeout must be a positive number of milliseconds, got {value}")
            connection = getattr(self, "connection", None)
            if connection is not None:
                connection.set_receive_timeout(value / 1000)

        self._params[param] = value
        logger.debug(f"Set param {param}={value}")
        return 0

    def _receive_timeout(self) -> float:
        """How long to wait for a reply, in seconds: ``Parameter.RecvTimeout``."""
        return int(self._params[Parameter.RecvTimeout]) / 1000

    def _max_read_size(self) -> int:
        """Maximum payload bytes for a single read request.

        Calculated as PDU length minus overhead:
        12 bytes S7 header + 2 bytes param + 4 bytes data header = 18 bytes.

        Returns at least 1 to prevent infinite loops in chunked reads
        when the server negotiates an implausibly small PDU.
        """
        return max(1, self.pdu_length - 18)

    def _max_write_size(self) -> int:
        """Maximum payload bytes for a single write request.

        Calculated as PDU length minus overhead:
        12 bytes S7 header + 14 bytes param + 4 bytes data header + 5 bytes padding = 35 bytes.

        Returns at least 1 to prevent infinite loops in chunked writes
        when the server negotiates an implausibly small PDU.
        """
        return max(1, self.pdu_length - 35)

    def _read_chunk_count(self, word_len: S7WordLen) -> int:
        """Convert the response byte budget to whole requested elements."""
        width = S7DataTypes.get_size_bytes(word_len)
        count = min(self.pdu_length - 18, 8191) // width
        if self.pdu_length < 24 or count < 1:
            raise S7ProtocolError("Negotiated PDU cannot hold one read element")
        # Represent each BIT as one byte in the public API, one bit per request.
        return 1 if word_len == S7WordLen.BIT else count

    def _write_chunk_bytes(self, word_len: S7WordLen, size: int) -> int:
        """Keep write chunks aligned to elements and within the PDU budget."""
        width = S7DataTypes.get_size_bytes(word_len)
        if size % width:
            raise ValueError("Write data length must be a multiple of the element width")
        chunk = min(self.pdu_length - 35, 8191) // width * width
        if chunk < width:
            raise S7ProtocolError("Negotiated PDU cannot hold one write element")
        return 1 if word_len == S7WordLen.BIT else chunk

    @staticmethod
    def _element_address_step(word_len: S7WordLen) -> int:
        """BIT and timer/counter starts use indices; other starts use bytes."""
        if word_len in (S7WordLen.BIT, S7WordLen.TIMER, S7WordLen.COUNTER):
            return 1
        return S7DataTypes.get_size_bytes(word_len)

    @staticmethod
    def _item_word_len(area: Area, word_len: Optional[WordLen] = None) -> S7WordLen:
        """The word length of a multi-variable item, decided by the area as in ``read_area`` and ``write_area``."""
        if word_len is not None:
            return S7WordLen(word_len)
        if area == Area.TM:
            return S7WordLen.TIMER
        if area == Area.CT:
            return S7WordLen.COUNTER
        return S7WordLen.BYTE

    @classmethod
    def _check_item_range(cls, area: Area, start: int, count: int, word_len: Optional[WordLen] = None) -> None:
        """Raise :obj:`ValueError` if a read item of ``count`` elements does not fit the 24-bit address field.

        Multi-variable calls check every item before sending any request.
        """
        S7DataTypes.check_address_range(start, cls._item_word_len(area, word_len), count)

    @classmethod
    def _check_write_item_range(cls, area: Area, start: int, data_len: int, word_len: Optional[WordLen] = None) -> None:
        """Raise :obj:`ValueError` if a write item of ``data_len`` bytes does not fit the 24-bit address field."""
        s7_word_len = cls._item_word_len(area, word_len)
        width = S7DataTypes.get_size_bytes(s7_word_len)
        S7DataTypes.check_address_range(start, s7_word_len, -(-data_len // width))

    def _map_area(self, area: Area) -> S7Area:
        """Map library area enum to native S7 area."""
        area_mapping = {
            Area.PE: S7Area.PE,
            Area.PA: S7Area.PA,
            Area.MK: S7Area.MK,
            Area.DB: S7Area.DB,
            Area.CT: S7Area.CT,
            Area.TM: S7Area.TM,
        }

        if area not in area_mapping:
            raise S7ProtocolError(f"Unsupported area: {area}")

        return area_mapping[area]
