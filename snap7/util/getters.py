import struct
from datetime import timedelta, datetime, date
from typing import Union
from logging import getLogger

#: Buffer types accepted by getter functions.
#: Both :class:`bytearray` and :class:`memoryview` are supported.
Buffer = Union[bytearray, memoryview]

logger = getLogger(__name__)


class BufferTooShortError(ValueError, IndexError, struct.error):
    """The buffer holds fewer bytes than the value needs.

    Getters and setters raise this when ``byte_index`` plus the size of the
    type runs past the end of the buffer. It subclasses :obj:`ValueError`, and
    also :obj:`IndexError` and :obj:`struct.error`, which getters raised for a
    short buffer before, so existing ``except`` clauses still catch it.
    """


def _check_space(buffer: Buffer, byte_index: int, size: int) -> None:
    """Raise :class:`BufferTooShortError` if ``size`` bytes don't fit at ``byte_index``.

    Slicing past the end of a buffer silently returns fewer bytes, and slice
    assignment past the end grows a bytearray, so without this a getter can
    return a wrong value and a setter can change the buffer's length.
    """
    try:
        length = len(buffer)
    except TypeError:
        # A ctypes pointer, such as an S7DataItem's pData after read_multi_vars(),
        # has no length to check against.
        return
    if byte_index + size > length:
        raise BufferTooShortError(f"{size} bytes at index {byte_index} do not fit in a buffer of {length} bytes")


def _check_bit_index(bool_index: int) -> None:
    """Raise :obj:`ValueError` unless ``bool_index`` names one of the 8 bits of a byte."""
    if not 0 <= bool_index <= 7:
        raise ValueError(f"Bit index must be 0-7, got {bool_index}")


def _read_bytes(buffer: Buffer, byte_index: int, size: int) -> bytes:
    """Return ``size`` bytes from ``buffer`` at ``byte_index`` as unsigned bytes.

    Masking handles signed buffers (such as ``c_byte`` arrays or signed
    :class:`memoryview` objects) without writing to the buffer.
    """
    data = buffer[byte_index : byte_index + size]
    if isinstance(data, (bytes, bytearray)) or (isinstance(data, memoryview) and data.format == "B"):
        return bytes(data)  # already unsigned, and much faster than masking each byte of a long string
    return bytes(b & 0xFF for b in data)


def get_bool(bytearray_: Buffer, byte_index: int, bool_index: int) -> bool:
    """Get the boolean value from location in bytearray

    Args:
        bytearray_: buffer data.
        byte_index: byte index to read from.
        bool_index: bit index to read from, 0 (least significant) to 7.

    Returns:
        True if the bit is 1, else 0.

    Raises:
        :obj:`ValueError`: if ``bool_index`` is not between 0 and 7.

    Examples:
        >>> buffer = bytearray([0b00000001])  # Only one byte length
        >>> get_bool(buffer, 0, 0)  # The bit 0 starts at the right.
            True
    """
    _check_space(bytearray_, byte_index, 1)
    _check_bit_index(bool_index)
    index_value = 1 << bool_index
    byte_value = bytearray_[byte_index]
    current_value = byte_value & index_value
    return current_value == index_value


def get_byte(bytearray_: Buffer, byte_index: int) -> int:
    """Get byte value from bytearray.

    Notes:
        WORD 8bit 1bytes Decimal number unsigned B#(0) to B#(255) => 0 to 255

    Args:
        bytearray_: buffer to be read from.
        byte_index: byte index to be read.

    Returns:
        value get from the byte index.
    """
    _check_space(bytearray_, byte_index, 1)
    value: int = bytearray_[byte_index] & 0xFF
    return value


def get_word(bytearray_: Buffer, byte_index: int) -> int:
    """Get word value from bytearray.

    Notes:
        WORD 16bit 2bytes Decimal number unsigned B#(0,0) to B#(255,255) => 0 to 65535

    Args:
        bytearray_: buffer to get the word from.
        byte_index: byte index from where start reading from.

    Returns:
        Word value.

    Examples:
        >>> get_word(bytearray([0, 100]), 0)
            100
    """
    _check_space(bytearray_, byte_index, 2)
    data = bytearray_[byte_index : byte_index + 2]
    # mask, so a signed ctypes buffer (c_byte) reads as unsigned bytes, without writing to the buffer
    value: int = struct.unpack(">H", struct.pack("2B", data[0] & 0xFF, data[1] & 0xFF))[0]
    return value


def get_int(bytearray_: Buffer, byte_index: int) -> int:
    """Get int value from bytearray.

    Notes:
        Datatype `int` in the PLC is represented in two bytes

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index to start reading from.

    Returns:
        Value read.

    Examples:
        >>> get_int(bytearray([0, 255]), 0)
            255
    """
    _check_space(bytearray_, byte_index, 2)
    data = bytearray_[byte_index : byte_index + 2]
    # mask, so a signed ctypes buffer (c_byte) reads as unsigned bytes, without writing to the buffer
    value: int = struct.unpack(">h", struct.pack("2B", data[0] & 0xFF, data[1] & 0xFF))[0]
    return value


def get_uint(bytearray_: Buffer, byte_index: int) -> int:
    """Get unsigned int value from bytearray.

    Notes:
        Datatype `uint` in the PLC is represented in two bytes
        Maximum posible value is 65535.
        Lower posible value is 0.

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index to start reading from.

    Returns:
        Value read.

    Examples:
        >>> data = bytearray([255, 255])
        >>> get_uint(data, 0)
            65535
    """
    _check_space(bytearray_, byte_index, 2)
    return get_word(bytearray_, byte_index)


def get_real(bytearray_: Buffer, byte_index: int) -> float:
    """Get real value.

    Notes:
        Datatype `real` is represented in 4 bytes in the PLC.
        The packed representation uses the `IEEE 754 binary32`.

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index to reading from.

    Returns:
        Real value.

    Examples:
        >>> data = bytearray(b'B\\xf6\\xa4Z')
        >>> get_real(data, 0)
            123.32099914550781
    """
    _check_space(bytearray_, byte_index, 4)
    real: float = struct.unpack(">f", _read_bytes(bytearray_, byte_index, 4))[0]
    return real


def get_fstring(
    bytearray_: Buffer, byte_index: int, max_length: int, remove_padding: bool = True, encoding: str = "latin-1"
) -> str:
    """Parse space-padded fixed-length string from bytearray

    Notes:
        This function supports fixed-length strings, right-padded with spaces.
        Use the ``encoding`` parameter to decode multi-byte strings (e.g. ``"gbk"``
        for Chinese PLCs or ``"utf-8"``).

    Args:
        bytearray_: buffer from where to get the string.
        byte_index: byte index from where to start reading.
        max_length: the maximum length of the string in bytes.
        remove_padding: whether to remove the right-padding.
        encoding: character encoding used to decode the raw bytes (default ``"latin-1"``).

    Returns:
        String value.

    Examples:
        >>> data = [ord(letter) for letter in "hello world    "]
        >>> get_fstring(data, 0, 15)
        'hello world'
        >>> get_fstring(data, 0, 15, remove_padding=False)
        'hello world    '
    """
    _check_space(bytearray_, byte_index, max_length)
    raw = _read_bytes(bytearray_, byte_index, max_length)
    string = raw.decode(encoding)

    if remove_padding:
        return string.rstrip(" ")
    else:
        return string


def get_string(bytearray_: Buffer, byte_index: int, encoding: str = "latin-1") -> str:
    """Parse string from bytearray

    Notes:
        The first byte of the buffer will contain the max size posible for a string.
        The second byte contains the length of the string that contains.
        Use the ``encoding`` parameter to decode multi-byte strings (e.g. ``"gbk"``
        for Chinese PLCs or ``"utf-8"``).

    Args:
        bytearray_: buffer from where to get the string.
        byte_index: byte index from where to start reading.
        encoding: character encoding used to decode the raw bytes (default ``"latin-1"``).

    Returns:
        String value.

    Examples:
        >>> data = bytearray([254, len("hello world")] + [ord(l) for letter in "hello world"])
        >>> get_string(data, 0)
        'hello world'
    """

    _check_space(bytearray_, byte_index, 2)
    str_length = bytearray_[byte_index + 1] & 0xFF
    max_string_size = bytearray_[byte_index] & 0xFF

    if str_length > max_string_size or max_string_size > 254:
        logger.error("The string is too big for the size encountered in specification")
        logger.error("WRONG SIZED STRING ENCOUNTERED")
        raise TypeError(
            f"String contains {str_length} chars, but max. {max_string_size} chars are expected or is "
            "larger than 254. Bytearray doesn't seem to be a valid string."
        )
    if byte_index + 2 + str_length > len(bytearray_):
        raise BufferTooShortError(
            f"String contains {str_length} chars, but only {len(bytearray_) - byte_index - 2} bytes are in the buffer"
        )
    raw = _read_bytes(bytearray_, byte_index + 2, str_length)
    return raw.decode(encoding)


def get_dword(bytearray_: Buffer, byte_index: int) -> int:
    """Gets the dword from the buffer.

    Notes:
        Datatype `dword` consists in 8 bytes in the PLC.
        The maximum value posible is `4294967295`

    Args:
        bytearray_: buffer to read.
        byte_index: byte index from where to start reading.

    Returns:
        Value read.

    Examples:
        >>> data = bytearray(8)
        >>> data[:] = b"\\x12\\x34\\xAB\\xCD"
        >>> get_dword(data, 0)
            4294967295
    """
    _check_space(bytearray_, byte_index, 4)
    dword: int = struct.unpack(">I", _read_bytes(bytearray_, byte_index, 4))[0]
    return dword


def get_dint(bytearray_: Buffer, byte_index: int) -> int:
    """Get dint value from bytearray.

    Notes:
        Datatype `dint` consists in 4 bytes in the PLC.
        Maximum possible value is 2147483647.
        Lower posible value is -2147483648.

    Args:
        bytearray_: buffer to read.
        byte_index: byte index from where to start reading.

    Returns:
        Value read.

    Examples:
        >>> import struct
        >>> data = bytearray(4)
        >>> data[:] = struct.pack(">i", 2147483647)
        >>> get_dint(data, 0)
            2147483647
    """
    _check_space(bytearray_, byte_index, 4)
    dint: int = struct.unpack(">i", _read_bytes(bytearray_, byte_index, 4))[0]
    return dint


def get_udint(bytearray_: Buffer, byte_index: int) -> int:
    """Get unsigned dint value from bytearray.

    Notes:
        Datatype `udint` consists in 4 bytes in the PLC.
        Maximum possible value is 4294967295.
        Minimum posible value is 0.

    Args:
        bytearray_: buffer to read.
        byte_index: byte index from where to start reading.

    Returns:
        Value read.

    Examples:
        >>> import struct
        >>> data = bytearray(4)
        >>> data[:] = struct.pack(">I", 4294967295)
        >>> get_udint(data, 0)
            4294967295
    """
    _check_space(bytearray_, byte_index, 4)
    dint: int = struct.unpack(">I", _read_bytes(bytearray_, byte_index, 4))[0]
    return dint


def get_s5time(bytearray_: Buffer, byte_index: int) -> str:
    """Get S5TIME value from bytearray.

    Notes:
        Datatype `S5TIME` is stored in 2 bytes: bits 12-13 hold the time base
        (0 = 10 ms, 1 = 100 ms, 2 = 1 s, 3 = 10 s) and bits 0-11 hold the
        count as three BCD digits. Bits 14 and 15 are not part of the value
        and are ignored, as the CPU does.

    Args:
        bytearray_: buffer to read.
        byte_index: byte index from where to start reading.

    Returns:
        The duration as the string form of a :class:`~datetime.timedelta`, e.g. ``"0:00:12.300000"``.

    Raises:
        :obj:`ValueError`: if a count digit is not a BCD digit (0-9), or the buffer
            holds fewer than 2 bytes from ``byte_index``.

    Examples:
        >>> get_s5time(bytearray(b"\\x11\\x23"), 0)
            '0:00:12.300000'
    """
    _check_space(bytearray_, byte_index, 2)
    word = int.from_bytes(_read_bytes(bytearray_, byte_index, 2), byteorder="big")
    time_base_ms = (10, 100, 1000, 10000)[(word >> 12) & 0x3]
    digits = ((word >> 8) & 0xF, (word >> 4) & 0xF, word & 0xF)
    if any(digit > 9 for digit in digits):
        raise ValueError(f"S5TIME count {word & 0xFFF:03x} is not BCD")
    count = digits[0] * 100 + digits[1] * 10 + digits[2]
    return str(timedelta(milliseconds=count * time_base_ms))


def get_dt(bytearray_: Buffer, byte_index: int) -> str:
    """Get  DATE_AND_TIME Value from bytearray as ISO 8601 formatted Date String
    Notes:
        Datatype `DATE_AND_TIME` consists in 8 bytes in the PLC.
    Args:
        bytearray_: buffer to read.
        byte_index: byte index from where to start writing.
    Examples:
        >>> data = bytearray(8)
        >>> data[:] = [32, 7, 18, 23, 50, 2, 133, 65]  #'2020-07-12T17:32:02.854000'
        >>> get_dt(data,0)
            '2020-07-12T17:32:02.854000'
    """
    return get_date_time_object(bytearray_, byte_index).isoformat(timespec="microseconds")


def get_date_time_object(bytearray_: Buffer, byte_index: int) -> datetime:
    """Get  DATE_AND_TIME Value from bytearray as python datetime object
    Notes:
        Datatype `DATE_AND_TIME` consists in 8 bytes in the PLC.
    Args:
        bytearray_: buffer to read.
        byte_index: byte index from where to start writing.
    Examples:
        >>> data = bytearray(8)
        >>> data[:] = [32, 7, 18, 23, 50, 2, 133, 65]  #date '2020-07-12 17:32:02.854'
        >>> get_date_time_object(data,0)
            datetime.datetime(2020, 7, 12, 17, 32, 2, 854000)
    """

    _check_space(bytearray_, byte_index, 8)

    def bcd_to_byte(byte: int) -> int:
        byte &= 0xFF
        return (byte >> 4) * 10 + (byte & 0xF)

    year = bcd_to_byte(bytearray_[byte_index])
    # between 1990 and  2089, only last two digits are saved in DB 90 - 89
    year = 2000 + year if year < 90 else 1900 + year
    month = bcd_to_byte(bytearray_[byte_index + 1])
    day = bcd_to_byte(bytearray_[byte_index + 2])
    hour = bcd_to_byte(bytearray_[byte_index + 3])
    min_ = bcd_to_byte(bytearray_[byte_index + 4])
    sec = bcd_to_byte(bytearray_[byte_index + 5])
    # plc save miliseconds in two bytes with the most signifanct byte used only
    # in the last byte for microseconds the other for weekday
    # * 1000 because pythoin datetime needs microseconds not milli
    microsec = (bcd_to_byte(bytearray_[byte_index + 6]) * 10 + bcd_to_byte((bytearray_[byte_index + 7] & 0xFF) >> 4)) * 1000

    return datetime(year, month, day, hour, min_, sec, microsec)


def get_time(bytearray_: Buffer, byte_index: int) -> str:
    """Get time value from bytearray.

    Notes:
        Datatype `time` consists in 4 bytes in the PLC.
        Maximum possible value is T#24D_20H_31M_23S_647MS(2147483647).
        Lower posible value is T#-24D_20H_31M_23S_648MS(-2147483648).

    Args:
        bytearray_: buffer to read.
        byte_index: byte index from where to start reading.

    Returns:
        Value read.

    Examples:
        >>> import struct
        >>> data = bytearray(4)
        >>> data[:] = struct.pack(">i", 2147483647)
        >>> get_time(data, 0)
            '24:20:31:23.647'
    """
    _check_space(bytearray_, byte_index, 4)
    data_bytearray = _read_bytes(bytearray_, byte_index, 4)
    bits = 32
    sign = 1
    byte_str = data_bytearray.hex()
    val = int(byte_str, 16)
    if (val & (1 << (bits - 1))) != 0:
        sign = -1  # if sign bit is set e.g., 8bit: 128-255
        val -= 1 << bits  # compute negative value
        val *= sign

    milli_seconds = val % 1000
    seconds = val // 1000
    minutes = seconds // 60
    hours = minutes // 60
    days = hours // 24

    sign_str = "" if sign >= 0 else "-"
    time_str = f"{sign_str}{days!s}:{hours % 24!s}:{minutes % 60!s}:{seconds % 60!s}.{milli_seconds:03d}"

    return time_str


def get_usint(bytearray_: Buffer, byte_index: int) -> int:
    """Get the unsigned small int from the bytearray

    Notes:
        Datatype `usint` (Unsigned small int) consists on 1 byte in the PLC.
        Maximum posible value is 255.
        Lower posible value is 0.

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index from where to start reading.

    Returns:
        Value read.

    Examples:
        >>> data = bytearray([255])
        >>> get_usint(data, 0)
            255
    """
    _check_space(bytearray_, byte_index, 1)
    data = bytearray_[byte_index] & 0xFF
    packed = struct.pack("B", data)
    value: int = struct.unpack(">B", packed)[0]
    return value


def get_sint(bytearray_: Buffer, byte_index: int) -> int:
    """Get the small int

    Notes:
        Datatype `sint` (Small int) consists in 1 byte in the PLC.
        Maximum value posible is 127.
        Lowest value posible is -128.

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index from where to start reading.

    Returns:
        Value read.

    Examples:
        >>> data = bytearray([127])
        >>> get_sint(data, 0)
            127
    """
    _check_space(bytearray_, byte_index, 1)
    data = bytearray_[byte_index] & 0xFF
    packed = struct.pack("B", data)
    value: int = struct.unpack(">b", packed)[0]
    return value


def get_lint(bytearray_: Buffer, byte_index: int) -> int:
    """Get the long int

    THIS VALUE IS NEITHER TESTED NOR VERIFIED BY A REAL PLC AT THE MOMENT

    Notes:
        Datatype `lint` (long int) consists in 8 bytes in the PLC.
        Maximum value posible is +9223372036854775807
        Lowest value posible is -9223372036854775808

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index from where to start reading.

    Returns:
        Value read.

    Examples:
        read lint value (here as example 12345) from DB1.10 of a PLC
        >>> from snap7 import Client
        >>> data = Client().db_read(db_number=1, start=10, size=8)
        >>> get_lint(data, 0)
        12345
    """

    _check_space(bytearray_, byte_index, 8)
    lint = struct.unpack(">q", _read_bytes(bytearray_, byte_index, 8))[0]
    return int(lint)


def get_lreal(bytearray_: Buffer, byte_index: int) -> float:
    """Get the long real

    Datatype `lreal` (long real) consists in 8 bytes in the PLC.
    Negative Range: -1.7976931348623158e+308 to -2.2250738585072014e-308
    Positive Range: +2.2250738585072014e-308 to +1.7976931348623158e+308
    Zero: ±0

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index from where to start reading.

    Returns:
        The real value.

    Examples:
        read lreal value (here as example 12345.12345) from DB1.10 of a PLC
        >>> from snap7 import Client
        >>> data = Client().db_read(db_number=1, start=10, size=8)
        >>> get_lreal(data, 0)
        12345.12345
    """
    _check_space(bytearray_, byte_index, 8)
    return float(struct.unpack(">d", _read_bytes(bytearray_, byte_index, 8))[0])


def get_lword(bytearray_: Buffer, byte_index: int) -> int:
    """Get the long word

    Notes:
        Datatype `lword` (long word) consists in 8 bytes in the PLC.
        Maximum value is 18446744073709551615 (0xFFFFFFFFFFFFFFFF).
        Minimum value is 0.

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index from where to start reading.

    Returns:
        Value read.

    Examples:
        >>> data = bytearray(b"\\x00\\x00\\x00\\x00\\x00\\x00\\xAB\\xCD")
        >>> get_lword(data, 0)
        43981
    """
    _check_space(bytearray_, byte_index, 8)
    lword: int = struct.unpack(">Q", _read_bytes(bytearray_, byte_index, 8))[0]
    return lword


def get_ulint(bytearray_: Buffer, byte_index: int) -> int:
    """Get ulint value from bytearray.

    Notes:
        Datatype `int` in the PLC is represented in 8 bytes

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index to start reading from.

    Returns:
        Value read.

    Examples:
        Read 8 Bytes raw from DB1.10, where an ulint value is stored. Return Python compatible value.
        >>> from snap7 import Client
        >>> data = Client().db_read(db_number=1, start=10, size=8)
        >>> get_ulint(data, 0)
        12345
    """
    _check_space(bytearray_, byte_index, 8)
    lint: int = struct.unpack(">Q", _read_bytes(bytearray_, byte_index, 8))[0]
    return lint


def get_tod(bytearray_: Buffer, byte_index: int) -> timedelta:
    _check_space(bytearray_, byte_index, 4)
    time_val = timedelta(milliseconds=int.from_bytes(_read_bytes(bytearray_, byte_index, 4), byteorder="big"))
    if time_val.days >= 1:
        raise ValueError("Time_Of_Date can't be extracted from bytearray. Bytearray contains unexpected values.")
    return time_val


def get_date(bytearray_: Buffer, byte_index: int = 0) -> date:
    _check_space(bytearray_, byte_index, 2)
    date_val = date(1990, 1, 1) + timedelta(days=int.from_bytes(_read_bytes(bytearray_, byte_index, 2), byteorder="big"))
    if date_val > date(2168, 12, 31):
        raise ValueError("date_val is higher than specification allows.")
    return date_val


def get_ltime(bytearray_: Buffer, byte_index: int) -> timedelta:
    """Get LTIME value from bytearray.

    Notes:
        Datatype `LTIME` consists of 8 bytes (64-bit signed integer) representing
        nanoseconds. Used in S7-1500 PLCs.

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index from where to start reading.

    Returns:
        timedelta value, truncated towards zero to whole microseconds.

    Examples:
        >>> data = bytearray(8)
        >>> data[:] = b'\\x00\\x00\\x00\\x00\\x3b\\x9a\\xca\\x00'  # 1 second in nanoseconds
        >>> get_ltime(data, 0)
        datetime.timedelta(seconds=1)
    """
    _check_space(bytearray_, byte_index, 8)
    nanoseconds: int = struct.unpack(">q", _read_bytes(bytearray_, byte_index, 8))[0]
    # timedelta holds microseconds; drop the sub-microsecond part towards zero, so that
    # -1500 ns reads as -1 us like 1500 ns reads as 1 us (floor division would give -2 us).
    microseconds = abs(nanoseconds) // 1000
    return timedelta(microseconds=-microseconds if nanoseconds < 0 else microseconds)


def get_ltod(bytearray_: Buffer, byte_index: int) -> timedelta:
    """Get LTOD (Long Time of Day) value from bytearray.

    Notes:
        Datatype `LTOD` consists of 8 bytes (64-bit unsigned integer) representing
        nanoseconds since midnight. Used in S7-1500 PLCs.
        Range: 0 to 86399999999999 ns.

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index from where to start reading.

    Returns:
        timedelta value representing time of day.
    """
    _check_space(bytearray_, byte_index, 8)
    nanoseconds: int = struct.unpack(">Q", _read_bytes(bytearray_, byte_index, 8))[0]
    result = timedelta(microseconds=nanoseconds // 1000)
    if result.days >= 1:
        raise ValueError("LTOD value exceeds 24 hours")
    return result


def get_ldt(bytearray_: Buffer, byte_index: int) -> datetime:
    """Get LDT (Long Date and Time) value from bytearray.

    Notes:
        Datatype `LDT` consists of 8 bytes (64-bit unsigned integer) representing
        nanoseconds since 1970-01-01 00:00:00 UTC. Used in S7-1500 PLCs.

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index from where to start reading.

    Returns:
        datetime value.
    """
    _check_space(bytearray_, byte_index, 8)
    nanoseconds: int = struct.unpack(">Q", _read_bytes(bytearray_, byte_index, 8))[0]
    epoch = datetime(1970, 1, 1)
    return epoch + timedelta(microseconds=nanoseconds // 1000)


def get_dtl(bytearray_: Buffer, byte_index: int) -> datetime:
    """Get DTL (Date and Time Long) value from bytearray.

    Notes:
        Datatype ``DTL`` consists of 12 bytes in the PLC:
        - Bytes 0-1: Year (uint16, big-endian)
        - Byte 2: Month (1-12)
        - Byte 3: Day (1-31)
        - Byte 4: Weekday (1=Sunday, 7=Saturday)
        - Byte 5: Hour (0-23)
        - Byte 6: Minute (0-59)
        - Byte 7: Second (0-59)
        - Bytes 8-11: Nanoseconds (uint32, big-endian)

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index from where to start reading.

    Returns:
        datetime value (microsecond precision; sub-microsecond nanoseconds are truncated).
    """
    _check_space(bytearray_, byte_index, 12)
    nanoseconds = struct.unpack(">I", _read_bytes(bytearray_, byte_index + 8, 4))[0]
    microsecond = nanoseconds // 1000

    time_to_datetime = datetime(
        year=int.from_bytes(_read_bytes(bytearray_, byte_index, 2), byteorder="big"),
        month=int(bytearray_[byte_index + 2]),
        day=int(bytearray_[byte_index + 3]),
        hour=int(bytearray_[byte_index + 5]),
        minute=int(bytearray_[byte_index + 6]),
        second=int(bytearray_[byte_index + 7]),
        microsecond=microsecond,
    )
    if time_to_datetime >= datetime(2555, 1, 1):
        raise ValueError("date_val is higher than specification allows.")
    return time_to_datetime


def get_char(bytearray_: Buffer, byte_index: int) -> str:
    """Get char value from bytearray.

    Notes:
        Datatype `char` in the PLC is represented in 1 byte. It has to be in ASCII-format.

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index to start reading from.

    Returns:
        Value read.

    Examples:
        Read 1 Byte raw from DB1.10, where a char value is stored. Return Python compatible value.
        >>> from snap7 import Client
        >>> data = Client().db_read(db_number=1, start=10, size=1)
        >>> get_char(data, 0)
        'C'
    """
    _check_space(bytearray_, byte_index, 1)
    char = chr(bytearray_[byte_index] & 0xFF)
    return char


def get_wchar(bytearray_: Buffer, byte_index: int) -> str:
    """Get wchar value from bytearray.

    Datatype `wchar` in the PLC is represented in 2 bytes. It has to be in utf-16-be format.

    Args:
        bytearray_: buffer to read from.
        byte_index: byte index to start reading from.

    Returns:
        Value read.

    Examples:
        Read 2 Bytes raw from DB1.10, where a wchar value is stored. Return Python compatible value.
        >>> from snap7 import Client
        >>> data = Client().db_read(db_number=1, start=10, size=2)
        >>> get_wchar(data, 0)
        'C'
    """
    _check_space(bytearray_, byte_index, 2)
    if bytearray_[byte_index] == 0:
        return chr(bytearray_[byte_index + 1] & 0xFF)
    return _read_bytes(bytearray_, byte_index, 2).decode("utf-16-be")


def get_wstring(bytearray_: Buffer, byte_index: int) -> str:
    """Parse wstring from bytearray

    Notes:
        Byte 0 and 1 contains the max size posible for a string (2 Byte value).
        byte 2 and 3 contains the length of the string that contains (2 Byte value).
        The other bytes contain WCHARs (2Byte) in utf-16-be style.

    Args:
        bytearray_: buffer from where to get the string.
        byte_index: byte index from where to start reading.

    Returns:
        String value.

    Examples:
        Read from DB1.10 22, where the WSTRING is stored, the raw 22 Bytes and convert them to a python string
        >>> from snap7 import Client
        >>> data = Client().db_read(db_number=1, start=10, size=22)
        >>> get_wstring(data, 0)
        'hello world'
    """
    # Byte 0 + 1 --> total length of wstring, should be bytearray_ - 4
    # Byte 2, 3 --> used length of wstring
    _check_space(bytearray_, byte_index, 4)
    wstring_start = byte_index + 4

    max_wstring_chars = struct.unpack(">H", _read_bytes(bytearray_, byte_index, 2))[0]
    wstr_chars = struct.unpack(">H", _read_bytes(bytearray_, byte_index + 2, 2))[0]

    if wstr_chars > max_wstring_chars or max_wstring_chars > 16382:
        logger.error("The wstring is too big for the size encountered in specification")
        logger.error("WRONG SIZED STRING ENCOUNTERED")
        raise TypeError(
            f"WString contains {wstr_chars} chars, but max {max_wstring_chars} chars are "
            f"expected or is larger than 16382. Bytearray doesn't seem to be a valid string."
        )

    wstr_bytes = wstr_chars * 2
    if wstring_start + wstr_bytes > len(bytearray_):
        raise BufferTooShortError(
            f"WString contains {wstr_chars} chars, but only {len(bytearray_) - wstring_start} bytes are in the buffer"
        )
    return _read_bytes(bytearray_, wstring_start, wstr_bytes).decode("utf-16-be")
