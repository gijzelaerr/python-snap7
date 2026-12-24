import logging
import struct
import time
from typing import Any, Optional, Tuple
from unittest.mock import MagicMock, patch

import pytest
import unittest
from ctypes import (
    c_uint8,
    c_uint16,
    c_int32,
    c_int,
    POINTER,
    sizeof,
    create_string_buffer,
    cast,
    pointer,
    Array,
)
from datetime import datetime, timedelta
from typing import cast as typing_cast

from snap7.util import get_real, get_int, set_int
from snap7.error import check_error, S7Error, S7ProtocolError, S7StalePacketError, S7PacketLostError
from snap7.s7protocol import S7Protocol
from snap7.server import Server
from snap7.client import Client
from snap7.type import SrvArea
from snap7.type import (
    S7DataItem,
    S7SZL,
    S7SZLList,
    buffer_type,
    buffer_size,
    Area,
    WordLen,
    Block,
    Parameter,
    CDataArrayType,
)

logging.basicConfig(level=logging.WARNING)

ip = "127.0.0.1"
tcpport = 1102
db_number = 1
rack = 1
slot = 1


def _prepare_as_read_area(area: Area, size: int) -> Tuple[WordLen, CDataArrayType]:
    wordlen = area.wordlen()
    usrdata = (wordlen.ctype * size)()
    return wordlen, usrdata


def _prepare_as_write_area(area: Area, data: bytearray) -> Tuple[WordLen, CDataArrayType]:
    if area not in Area:
        raise ValueError(f"{area} is not implemented in types")
    elif area == Area.TM:
        word_len = WordLen.Timer
    elif area == Area.CT:
        word_len = WordLen.Counter
    else:
        word_len = WordLen.Byte
    type_ = WordLen.Byte.ctype
    cdata = (type_ * len(data)).from_buffer_copy(data)
    return word_len, cdata


# noinspection PyTypeChecker,PyCallingNonCallable
@pytest.mark.client
class TestClient(unittest.TestCase):
    server: Server = None  # type: ignore

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = Server()
        # Register memory areas (same as mainloop)
        cls.server.register_area(SrvArea.DB, 0, bytearray(600))
        cls.server.register_area(SrvArea.DB, 1, bytearray(600))
        cls.server.register_area(SrvArea.PA, 0, bytearray(100))
        cls.server.register_area(SrvArea.PA, 1, bytearray(100))
        cls.server.register_area(SrvArea.PE, 0, bytearray(100))
        cls.server.register_area(SrvArea.PE, 1, bytearray(100))
        cls.server.register_area(SrvArea.MK, 0, bytearray(100))
        cls.server.register_area(SrvArea.MK, 1, bytearray(100))
        cls.server.register_area(SrvArea.TM, 0, bytearray(100))
        cls.server.register_area(SrvArea.TM, 1, bytearray(100))
        cls.server.register_area(SrvArea.CT, 0, bytearray(100))
        cls.server.register_area(SrvArea.CT, 1, bytearray(100))
        cls.server.start(tcp_port=tcpport)

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.server:
            cls.server.stop()
            cls.server.destroy()

    def setUp(self) -> None:
        self.client = Client()
        self.client.connect(ip, rack, slot, tcpport)

    def tearDown(self) -> None:
        self.client.disconnect()
        self.client.destroy()

    def test_db_read(self) -> None:
        size = 40
        start = 0
        db = 1
        data = bytearray(40)
        self.client.db_write(db_number=db, start=start, data=data)
        result = self.client.db_read(db_number=db, start=start, size=size)
        self.assertEqual(data, result)

    def test_db_write(self) -> None:
        size = 40
        data = bytearray(size)
        self.client.db_write(db_number=1, start=0, data=data)

    def test_db_get(self) -> None:
        self.client.db_get(db_number=db_number)

    def test_read_multi_vars(self) -> None:
        db = 1

        # build and write test values
        test_value_1 = 129.5
        test_bytes_1 = bytearray(struct.pack(">f", test_value_1))
        self.client.db_write(db, 0, test_bytes_1)

        test_value_2 = -129.5
        test_bytes_2 = bytearray(struct.pack(">f", test_value_2))
        self.client.db_write(db, 4, test_bytes_2)

        test_value_3 = 123
        test_bytes_3 = bytearray([0, 0])
        set_int(test_bytes_3, 0, test_value_3)
        self.client.db_write(db, 8, test_bytes_3)

        test_values = [test_value_1, test_value_2, test_value_3]

        # build up our requests
        data_items = (S7DataItem * 3)()

        # build up our requests
        data_items = (S7DataItem * 3)()

        data_items[0].Area = c_int32(Area.DB.value)
        data_items[0].WordLen = c_int32(WordLen.Byte.value)
        data_items[0].Result = c_int32(0)
        data_items[0].DBNumber = c_int32(db)
        data_items[0].Start = c_int32(0)
        data_items[0].Amount = c_int32(4)  # reading a REAL, 4 bytes

        data_items[1].Area = c_int32(Area.DB.value)
        data_items[1].WordLen = c_int32(WordLen.Byte.value)
        data_items[1].Result = c_int32(0)
        data_items[1].DBNumber = c_int32(db)
        data_items[1].Start = c_int32(4)
        data_items[1].Amount = c_int32(4)  # reading a REAL, 4 bytes

        data_items[2].Area = c_int32(Area.DB.value)
        data_items[2].WordLen = c_int32(WordLen.Byte.value)
        data_items[2].Result = c_int32(0)
        data_items[2].DBNumber = c_int32(db)
        data_items[2].Start = c_int32(8)
        data_items[2].Amount = c_int32(2)  # reading an INT, 2 bytes

        # create buffers to receive the data
        # use the Amount attribute on each item to size the buffer
        for di in data_items:
            # create the buffer
            dataBuffer = create_string_buffer(di.Amount)
            # get a pointer to the buffer
            pBuffer = cast(pointer(dataBuffer), POINTER(c_uint8))
            di.pData = pBuffer

        result, data_items = self.client.read_multi_vars(data_items)

        result_values = []
        # function to cast bytes to match data_types[] above
        byte_to_value = [get_real, get_real, get_int]

        # unpack and test the result of each read
        for i, di in enumerate(data_items):
            btv = byte_to_value[i]
            value = btv(di.pData, 0)
            result_values.append(value)

        self.assertEqual(result_values[0], test_values[0])
        self.assertEqual(result_values[1], test_values[1])
        self.assertEqual(result_values[2], test_values[2])

    def test_read_multi_vars_optimizer_counters_and_timers(self) -> None:
        """With the optimizer on, counter and timer items read the same elements as without it."""
        self.client.db_write(1, 0, bytearray(b"\xaa\xbb\xcc\xdd"))
        self.client.ct_write(3, 2, bytearray(b"\x01\x02\x03\x04"))
        self.client.tm_write(5, 1, bytearray(b"\x05\x06"))
        layouts = [
            # A counter and a timer next to a DB item: one multi-item request.
            [
                {"area": Area.DB, "db_number": 1, "start": 0, "size": 4},
                {"area": Area.CT, "db_number": 0, "start": 3, "size": 2},
                {"area": Area.TM, "db_number": 0, "start": 5, "size": 1},
            ],
            # Two adjacent counters that the optimizer would merge into one block.
            [
                {"area": Area.CT, "db_number": 0, "start": 3, "size": 1},
                {"area": Area.CT, "db_number": 0, "start": 4, "size": 1},
            ],
        ]
        for items in layouts:
            self.client.use_optimizer = False
            _, expected = self.client.read_multi_vars(items)
            self.client.use_optimizer = True
            _, optimized = self.client.read_multi_vars(items)
            self.assertEqual(expected, optimized)
        self.assertEqual(
            [bytearray(b"\xaa\xbb\xcc\xdd"), bytearray(b"\x01\x02\x03\x04"), bytearray(b"\x05\x06")],
            self.client.read_multi_vars(layouts[0])[1],
        )

    def test_read_multi_vars_ctypes_uses_word_len(self) -> None:
        """Amount counts elements of the item's WordLen, as in native Cli_ReadMultiVars."""
        db = 1
        payload = bytearray(range(1, 25))
        self.client.db_write(db, 100, payload)

        # (WordLen, Start, Amount, expected bytes)
        specs = [
            (WordLen.Word, 100, 2, payload[0:4]),
            (WordLen.DWord, 104, 2, payload[4:12]),
            (WordLen.Real, 112, 2, payload[12:20]),
            (WordLen.Byte, 120, 4, payload[20:24]),
        ]
        data_items = (S7DataItem * len(specs))()
        buffers = []
        for di, (word_len, start, amount, expected) in zip(data_items, specs):
            di.Area = c_int32(Area.DB.value)
            di.WordLen = c_int32(word_len.value)
            di.DBNumber = c_int32(db)
            di.Start = c_int32(start)
            di.Amount = c_int32(amount)
            buffer = create_string_buffer(len(expected))
            buffers.append(buffer)
            di.pData = cast(pointer(buffer), POINTER(c_uint8))

        result, data_items = self.client.read_multi_vars(data_items)
        self.assertEqual(0, result)
        for di, (_, _, _, expected) in zip(data_items, specs):
            self.assertEqual(bytes(expected), bytes(di.pData[: len(expected)]))

    def test_read_multi_vars_ctypes_counters_and_timers(self) -> None:
        """As in native Cli_ReadMultiVars, CT and TM items are read as counters and timers whatever their WordLen."""
        self.client.ct_write(3, 2, bytearray(b"\x01\x02\x03\x04"))
        self.client.tm_write(5, 1, bytearray(b"\x05\x06"))
        # (Area, WordLen, Start, Amount, expected bytes)
        specs = [
            (Area.CT, WordLen.Byte, 3, 2, b"\x01\x02\x03\x04"),
            (Area.TM, 0, 5, 1, b"\x05\x06"),
        ]
        data_items = (S7DataItem * len(specs))()
        buffers = []
        for di, (area, word_len, start, amount, expected) in zip(data_items, specs):
            di.Area = c_int32(area.value)
            di.WordLen = c_int32(word_len)
            di.Start = c_int32(start)
            di.Amount = c_int32(amount)
            buffer = create_string_buffer(len(expected))
            buffers.append(buffer)
            di.pData = cast(pointer(buffer), POINTER(c_uint8))

        result, data_items = self.client.read_multi_vars(data_items)
        self.assertEqual(0, result)
        for di, (_, _, _, _, expected) in zip(data_items, specs):
            self.assertEqual(expected, bytes(di.pData[: len(expected)]))

    def test_upload(self) -> None:
        """Test uploading a block from PLC using real S7 protocol."""
        # Write some data to DB1 first
        test_data = bytearray([0x11, 0x22, 0x33, 0x44])
        self.client.db_write(db_number, 0, test_data)

        # Upload DB1 - should return the data we wrote
        result = self.client.upload(db_number)
        self.assertIsInstance(result, bytearray)
        # The uploaded data should contain what we wrote
        self.assertEqual(result[0:4], test_data)

    def test_as_upload(self) -> None:
        self.client.db_write(db_number, 0, bytearray([0x11, 0x22, 0x33, 0x44]))
        expected = self.client.upload(db_number)
        _buffer = typing_cast(Array[c_int32], buffer_type())
        self.assertEqual(0, self.client.as_upload(db_number, _buffer, sizeof(_buffer)))
        self.assertEqual(0, self.client.wait_as_completion(500))
        self.assertEqual(bytes(_buffer)[: len(expected)], bytes(expected))

    def test_as_upload_small_buffer(self) -> None:
        self.client.db_write(db_number, 0, bytearray([0x11, 0x22, 0x33, 0x44]))
        # The second size is larger than the buffer itself: nothing may be written past its end.
        for size in (2, 600):
            backing = (c_uint8 * 8)(*[0xEE] * 8)
            data = (c_uint8 * 2).from_buffer(backing)
            with self.assertRaises(S7Error) as caught:
                self.client.as_upload(db_number, data, size)
            self.assertEqual(caught.exception.error_code, 0x02100000)
            self.assertEqual(list(backing), [0x11, 0x22] + [0xEE] * 6)
            self.assertRaises(RuntimeError, self.client.wait_as_completion, 500)

    def test_download(self) -> None:
        """Test downloading a block to PLC using real S7 protocol."""
        # Download data to DB1
        data = bytearray([0xAA, 0xBB, 0xCC, 0xDD])
        result = self.client.download(block_num=db_number, data=data)
        self.assertEqual(result, 0)

        # Verify by reading it back
        read_data = self.client.db_read(db_number, 0, 4)
        self.assertEqual(read_data, data)

    def test_read_area(self) -> None:
        amount = 1
        start = 1

        # Test read_area with a DB
        area = Area.DB
        dbnumber = 1
        data = bytearray(b"\x11")
        self.client.write_area(area, dbnumber, start, data)
        res = self.client.read_area(area, dbnumber, start, amount)
        self.assertEqual(data, bytearray(res))

        # Test read_area with a TM
        area = Area.TM
        dbnumber = 0
        data = bytearray(b"\x12\x34")
        self.client.write_area(area, dbnumber, start, data)
        res = self.client.read_area(area, dbnumber, start, amount)
        self.assertEqual(data, bytearray(res))

        # Test read_area with a CT
        area = Area.CT
        dbnumber = 0
        data = bytearray(b"\x13\x35")
        self.client.write_area(area, dbnumber, start, data)
        res = self.client.read_area(area, dbnumber, start, amount)
        self.assertEqual(data, bytearray(res))

    def test_write_area(self) -> None:
        # Test write area with a DB
        area = Area.DB
        dbnumber = 1
        start = 1
        data = bytearray(b"\x11")
        self.client.write_area(area, dbnumber, start, data)
        res = self.client.read_area(area, dbnumber, start, 1)
        self.assertEqual(data, bytearray(res))

        # Test write area with a TM
        area = Area.TM
        dbnumber = 0
        timer = bytearray(b"\x12\x00")
        self.client.write_area(area, dbnumber, start, timer)
        res = self.client.read_area(area, dbnumber, start, 1)
        self.assertEqual(timer, bytearray(res))

        # Test write area with a CT
        area = Area.CT
        dbnumber = 0
        timer = bytearray(b"\x13\x00")
        self.client.write_area(area, dbnumber, start, timer)
        res = self.client.read_area(area, dbnumber, start, 1)
        self.assertEqual(timer, bytearray(res))

    def test_list_blocks(self) -> None:
        self.client.list_blocks()

    def test_list_blocks_of_type(self) -> None:
        self.client.list_blocks_of_type(Block.DB, 10)

    def test_get_block_info(self) -> None:
        self.client.get_block_info(Block.DB, 1)

    def test_get_cpu_state(self) -> None:
        self.client.get_cpu_state()

    def test_set_session_password(self) -> None:
        password = "abcdefgh"  # noqa: S105
        self.client.set_session_password(password)

    def test_clear_session_password(self) -> None:
        self.client.clear_session_password()

    def test_set_connection_params(self) -> None:
        self.client.set_connection_params("10.0.0.2", 10, 10)

    def test_set_connection_type(self) -> None:
        self.client.set_connection_type(1)
        self.client.set_connection_type(2)
        self.client.set_connection_type(3)
        self.client.set_connection_type(20)

    def test_get_connected(self) -> None:
        self.client.get_connected()

    def test_ab_read(self) -> None:
        start = 1
        size = 1
        data = bytearray(size)
        self.client.ab_write(start=start, data=data)
        self.client.ab_read(start=start, size=size)

    def test_ab_write(self) -> None:
        start = 1
        size = 10
        data = bytearray(size)
        result = self.client.ab_write(start=start, data=data)
        self.assertEqual(0, result)

    def test_as_ab_read(self) -> None:
        expected = b"\x10\x01"
        self.client.ab_write(0, bytearray(expected))

        type_ = WordLen.Byte.ctype
        buffer = (type_ * 2)()
        self.client.as_ab_read(0, 2, buffer)
        result = self.client.wait_as_completion(500)
        self.assertEqual(0, result)
        self.assertEqual(expected, bytearray(buffer))

    def test_as_ab_write(self) -> None:
        data = b"\x01\x11"
        response = self.client.as_ab_write(0, bytearray(data))
        result = self.client.wait_as_completion(500)
        self.assertEqual(0, response)
        self.assertEqual(0, result)
        self.assertEqual(data, self.client.ab_read(0, 2))

    def test_compress(self) -> None:
        time_ = 1000
        self.client.compress(time_)

    def test_as_compress(self) -> None:
        time_ = 1000
        response = self.client.as_compress(time_)
        result = self.client.wait_as_completion(500)
        self.assertEqual(0, response)
        self.assertEqual(0, result)

    def test_set_param(self) -> None:
        values = (
            (Parameter.PingTimeout, 800),
            (Parameter.SendTimeout, 15),
            (Parameter.RecvTimeout, 3500),
            (Parameter.SrcRef, 128),
            (Parameter.DstRef, 128),
            (Parameter.SrcTSap, 128),
            (Parameter.PDURequest, 470),
        )
        for param, value in values:
            self.client.set_param(param, value)

        self.assertRaises(Exception, self.client.set_param, Parameter.RemotePort, 1)

    def test_get_param(self) -> None:
        expected = (
            (Parameter.RemotePort, tcpport),
            (Parameter.PingTimeout, 750),
            (Parameter.SendTimeout, 10),
            (Parameter.RecvTimeout, 5000),
            (Parameter.SrcRef, 256),
            (Parameter.DstRef, 0),
            (Parameter.SrcTSap, 256),
            (Parameter.PDURequest, 480),
        )
        for param, value in expected:
            self.assertEqual(self.client.get_param(param), value)

        non_client = (
            Parameter.LocalPort,
            Parameter.WorkInterval,
            Parameter.MaxClients,
            Parameter.BSendTimeout,
            Parameter.BRecvTimeout,
            Parameter.RecoveryTime,
            Parameter.KeepAliveTime,
        )

        # invalid param for client
        for param in non_client:
            self.assertRaises(Exception, self.client.get_param, param)

    def test_as_copy_ram_to_rom(self) -> None:
        response = self.client.as_copy_ram_to_rom(timeout=2)
        self.client.wait_as_completion(2000)
        self.assertEqual(0, response)

    def test_as_ct_read(self) -> None:
        # Cli_AsCTRead
        expected = b"\x10\x01"
        self.client.ct_write(0, 1, bytearray(expected))
        type_ = WordLen.Counter.ctype
        buffer = (type_ * 1)()
        self.client.as_ct_read(0, 1, buffer)
        self.client.wait_as_completion(500)
        self.assertEqual(expected, bytearray(buffer))

    def test_as_ct_write(self) -> None:
        # Cli_CTWrite
        data = b"\x01\x11"
        response = self.client.as_ct_write(0, 1, bytearray(data))
        result = self.client.wait_as_completion(500)
        self.assertEqual(0, response)
        self.assertEqual(0, result)
        self.assertEqual(data, self.client.ct_read(0, 1))

    def test_as_db_fill(self) -> None:
        filler = 31
        expected = bytearray(filler.to_bytes(1, byteorder="big") * 100)
        self.client.as_db_fill(1, filler)
        self.client.wait_as_completion(500)
        self.assertEqual(expected, self.client.db_read(1, 0, 100))

    def test_as_db_get(self) -> None:
        _buffer = typing_cast(Array[c_int], buffer_type())
        self.client.as_db_get(db_number, _buffer, buffer_size)
        self.client.wait_as_completion(500)
        result = bytearray(_buffer)[:buffer_size]
        self.assertEqual(buffer_size, len(result))

    def test_as_db_read(self) -> None:
        size = 40
        start = 0
        db = 1
        expected = bytearray(40)
        self.client.db_write(db_number=db, start=start, data=expected)

        type_ = WordLen.Byte.ctype
        data = (type_ * size)()
        self.client.as_db_read(db, start, size, data)
        self.client.wait_as_completion(500)
        self.assertEqual(data, expected)

    def test_as_db_write(self) -> None:
        size = 40
        data = bytearray(size)
        type_ = WordLen.Byte.ctype
        size = len(data)
        result = (type_ * size).from_buffer_copy(data)
        self.client.as_db_write(db_number=1, start=0, size=size, data=result)
        self.client.wait_as_completion(500)
        self.assertEqual(data, result)

    def test_as_download(self) -> None:
        """Test async download to PLC."""
        data = bytearray([0x55, 0x66, 0x77, 0x88])
        result = self.client.as_download(block_num=db_number, data=data)
        self.assertEqual(result, 0)

    def test_plc_stop(self) -> None:
        self.client.plc_stop()

    def test_plc_hot_start(self) -> None:
        self.client.plc_hot_start()

    def test_plc_cold_start(self) -> None:
        self.client.plc_cold_start()

    def test_get_pdu_length(self) -> None:
        pduRequested = self.client.get_param(Parameter.PDURequest)
        pduSize = self.client.get_pdu_length()
        self.assertEqual(pduSize, pduRequested)

    def test_get_cpu_info(self) -> None:
        expected = (
            ("ModuleTypeName", "CPU 315-2 PN/DP"),
            ("SerialNumber", "S C-C2UR28922012"),
            ("ASName", "SNAP7-SERVER"),
            ("Copyright", "Original Siemens Equipment"),
            ("ModuleName", "CPU 315-2 PN/DP"),
        )
        cpuInfo = self.client.get_cpu_info()
        for param, value in expected:
            self.assertEqual(getattr(cpuInfo, param).decode("utf-8"), value)

    def test_db_write_with_byte_literal_does_not_throw(self) -> None:
        data = b"\xde\xad\xbe\xef"

        try:
            self.client.db_write(db_number=1, start=0, data=bytearray(data))
        except TypeError as e:
            self.fail(str(e))

    def test_get_plc_time(self) -> None:
        self.assertAlmostEqual(datetime.now().replace(microsecond=0), self.client.get_plc_datetime(), delta=timedelta(seconds=1))

    def test_set_plc_datetime(self) -> None:
        new_dt = datetime(2011, 1, 1, 1, 1, 1, 0)
        self.client.set_plc_datetime(new_dt)
        # Can't actually set datetime in emulated PLC, get_plc_datetime always returns system time.
        # self.assertEqual(new_dt, self.client.get_plc_datetime())

    def test_wait_as_completion_pass(self, timeout: int = 1000) -> None:
        # Cli_WaitAsCompletion
        # prepare Server with values
        area = Area.DB
        dbnumber = 1
        size = 1
        start = 1
        data = bytearray(size)
        self.client.write_area(area, dbnumber, start, data)
        # start as_request and test
        wordlen, usrdata = _prepare_as_read_area(area, size)
        self.client.as_read_area(area, dbnumber, start, size, wordlen, usrdata)
        self.client.wait_as_completion(timeout)
        self.assertEqual(bytearray(usrdata), data)

    def test_wait_as_completion_timeout(self, timeout: int = 0, tries: int = 500) -> None:
        # Cli_WaitAsCompletion
        # prepare Server
        area = Area.DB
        dbnumber = 1
        size = 1
        start = 1
        wordlen, data = _prepare_as_read_area(area, size)
        self.client.write_area(area, dbnumber, start, bytearray(data))
        # start as_request and wait for zero seconds to try trigger timeout
        for i in range(tries):
            self.client.as_read_area(area, dbnumber, start, size, wordlen, data)
            res = None
            try:
                res = self.client.wait_as_completion(timeout)
                check_error(res)
            except RuntimeError as s7_err:
                if not s7_err.args[0] == b"CLI : Job Timeout":
                    self.fail(f"While waiting another error appeared: {s7_err}")
                # Wait for a thread to finish
                time.sleep(0.1)
                return
            except BaseException:
                self.fail(f"While waiting another error appeared:>>>>>>>> {res}")

        self.fail(
            f"After {tries} tries, no timout could be envoked by snap7. Either tests are passing to fast or"
            f"a problem is existing in the method. Fail test."
        )

    def test_check_as_completion(self, timeout: int = 5) -> None:
        # Cli_CheckAsCompletion
        check_status = c_int(-1)
        pending_checked = False
        # preparing Server values
        data = bytearray(b"\x01\xff")
        size = len(data)
        area = Area.DB
        db = 1
        start = 1
        self.client.write_area(area, db, start, data)

        # start as_request and test
        wordlen, cdata = _prepare_as_read_area(area, size)
        self.client.as_read_area(area, db, start, size, wordlen, cdata)
        for _ in range(10):
            self.client.check_as_completion(check_status)
            if check_status.value == 0:
                self.assertEqual(data, bytearray(cdata))
                break
            pending_checked = True
            time.sleep(1)
        else:
            self.fail(f"TimeoutError - Process pends for more than {timeout} seconds")
        if pending_checked is False:
            logging.warning("Pending was never reached, because Server was to fast, but request to server was successfull.")

    def test_as_read_area(self) -> None:
        amount = 1
        start = 1

        # Test read_area with a DB
        area = Area.DB
        dbnumber = 1
        data = bytearray(b"\x11")
        self.client.write_area(area, dbnumber, start, data)
        wordlen, usrdata = _prepare_as_read_area(area, amount)
        self.client.as_read_area(area, dbnumber, start, amount, wordlen, usrdata)
        self.client.wait_as_completion(1000)
        self.assertEqual(bytearray(usrdata), data)

        # Test read_area with a TM
        area = Area.TM
        dbnumber = 0
        data = bytearray(b"\x12\x34")
        self.client.write_area(area, dbnumber, start, data)
        wordlen, usrdata = _prepare_as_read_area(area, amount)
        self.client.as_read_area(area, dbnumber, start, amount, wordlen, usrdata)
        self.client.wait_as_completion(1000)
        self.assertEqual(bytearray(usrdata), data)

        # Test read_area with a CT
        area = Area.CT
        dbnumber = 0
        data = bytearray(b"\x13\x35")
        self.client.write_area(area, dbnumber, start, data)
        wordlen, usrdata = _prepare_as_read_area(area, amount)
        self.client.as_read_area(area, dbnumber, start, amount, wordlen, usrdata)
        self.client.wait_as_completion(1000)
        self.assertEqual(bytearray(usrdata), data)

    def test_as_write_area(self) -> None:
        # Test write area with a DB
        area = Area.DB
        dbnumber = 1
        size = 1
        start = 1
        data = bytearray(b"\x11")
        wordlen, cdata = _prepare_as_write_area(area, data)
        self.client.as_write_area(area, dbnumber, start, size, wordlen, cdata)
        self.client.wait_as_completion(1000)
        res = self.client.read_area(area, dbnumber, start, 1)
        self.assertEqual(data, bytearray(res))

        # Test write area with a TM
        area = Area.TM
        dbnumber = 0
        size = 2
        timer = bytearray(b"\x12\x00")
        wordlen, cdata = _prepare_as_write_area(area, timer)
        self.client.as_write_area(area, dbnumber, start, size, wordlen, cdata)
        self.client.wait_as_completion(1000)
        res2 = self.client.read_area(area, dbnumber, start, 1)
        self.assertEqual(timer, bytearray(res2))

        # Test write area with a CT
        area = Area.CT
        dbnumber = 0
        size = 2
        timer = bytearray(b"\x13\x00")
        wordlen, cdata = _prepare_as_write_area(area, timer)
        self.client.as_write_area(area, dbnumber, start, size, wordlen, cdata)
        self.client.wait_as_completion(1000)
        res3 = self.client.read_area(area, dbnumber, start, 1)
        self.assertEqual(timer, bytearray(res3))

    def test_as_eb_read(self) -> None:
        # Cli_AsEBRead
        type_ = WordLen.Byte.ctype
        buffer = (type_ * 1)()
        response = self.client.as_eb_read(0, 1, buffer)
        self.assertEqual(0, response)
        self.assertRaises(RuntimeError, self.client.wait_as_completion, 500)

    def test_as_eb_write(self) -> None:
        # Cli_AsEBWrite
        response = self.client.as_eb_write(0, 1, bytearray(b"\x00"))
        self.assertEqual(0, response)
        self.assertRaises(RuntimeError, self.client.wait_as_completion, 500)

    def test_as_full_upload(self) -> None:
        # Cli_AsFullUpload
        with patch.object(self.client, "full_upload", wraps=self.client.full_upload) as full_upload:
            self.assertEqual(0, self.client.as_full_upload(Block.DB, 1))
        full_upload.assert_called_once_with(Block.DB, 1)
        self.assertEqual(0, self.client.wait_as_completion(500))

    def test_as_list_blocks_of_type(self) -> None:
        expected = self.client.list_blocks_of_type(Block.DB, 10)
        self.assertIn(1, expected)
        data = (c_uint16 * 10)()
        self.assertEqual(0, self.client.as_list_blocks_of_type(Block.DB, data, 10))
        self.assertEqual(0, self.client.wait_as_completion(500))
        self.assertEqual(list(data)[: len(expected)], expected)

    def test_as_list_blocks_of_type_small_buffer(self) -> None:
        expected = self.client.list_blocks_of_type(Block.DB, 10)
        self.assertGreater(len(expected), 1)
        # The second count is larger than the buffer itself: nothing may be written past its end.
        for count in (1, 10):
            backing = (c_uint16 * 4)(*[0xEEEE] * 4)
            data = (c_uint16 * 1).from_buffer(backing)
            with self.assertRaises(S7Error) as caught:
                self.client.as_list_blocks_of_type(Block.DB, data, count)
            self.assertEqual(caught.exception.error_code, 0x02100000)
            self.assertEqual(list(backing), [expected[0]] + [0xEEEE] * 3)
            self.assertRaises(RuntimeError, self.client.wait_as_completion, 500)

    def test_as_mb_read(self) -> None:
        # Cli_AsMBRead
        type_ = WordLen.Byte.ctype
        data = (type_ * 1)()
        self.client.as_mb_read(0, 1, data)
        bytearray(data)
        self.assertRaises(RuntimeError, self.client.wait_as_completion, 500)

    def test_as_mb_write(self) -> None:
        # Cli_AsMBWrite
        response = self.client.as_mb_write(0, 1, bytearray(b"\x00"))
        self.assertEqual(0, response)
        self.assertRaises(RuntimeError, self.client.wait_as_completion, 500)

    def test_as_read_szl(self) -> None:
        # Cli_AsReadSZL - uses real SZL protocol
        ssl_id = 0x001C  # CPU info
        index = 0x0000
        s7_szl = S7SZL()
        self.client.as_read_szl(ssl_id, index, s7_szl, sizeof(s7_szl))
        self.client.wait_as_completion(100)
        # Should have valid data
        self.assertTrue(s7_szl.Header.LengthDR > 0)

    def test_as_read_szl_list(self) -> None:
        # Cli_AsReadSZLList - uses real SZL protocol
        szl_list = S7SZLList()
        items_count = sizeof(szl_list)
        self.client.as_read_szl_list(szl_list, items_count)
        self.client.wait_as_completion(500)
        # Should have some SZL IDs in the list
        result = bytearray(szl_list.List)[:10]
        self.assertTrue(len(result) >= 4)  # At least 2 SZL IDs

    def test_as_tm_read(self) -> None:
        expected = b"\x10\x01"
        self.client.tm_write(0, 1, bytearray(expected))
        type_ = WordLen.Timer.ctype
        buffer = (type_ * 1)()
        self.client.as_tm_read(0, 1, buffer)
        self.client.wait_as_completion(500)
        self.assertEqual(expected, bytearray(buffer))

    def test_as_tm_write(self) -> None:
        data = b"\x10\x01"
        response = self.client.as_tm_write(0, 1, bytearray(data))
        result = self.client.wait_as_completion(500)
        self.assertEqual(0, response)
        self.assertEqual(0, result)
        self.assertEqual(data, self.client.tm_read(0, 1))

    def test_copy_ram_to_rom(self) -> None:
        # Cli_CopyRamToRom
        self.assertEqual(0, self.client.copy_ram_to_rom(timeout=2))

    def test_ct_read(self) -> None:
        # Cli_CTRead
        data = b"\x10\x01"
        self.client.ct_write(0, 1, bytearray(data))
        result = self.client.ct_read(0, 1)
        self.assertEqual(data, result)

    def test_ct_write(self) -> None:
        # Cli_CTWrite
        data = b"\x01\x11"
        self.assertEqual(0, self.client.ct_write(0, 1, bytearray(data)))
        self.assertRaises(ValueError, self.client.ct_write, 0, 2, bytes(1))

    def test_db_fill(self) -> None:
        # Cli_DBFill
        filler = 31
        expected = bytearray(filler.to_bytes(1, byteorder="big") * 100)
        self.client.db_fill(1, filler)
        self.assertEqual(expected, self.client.db_read(1, 0, 100))

    def test_eb_read(self) -> None:
        # Cli_EBRead - reads process inputs (PE area)
        response = self.client.eb_read(0, 1)
        self.assertTrue(isinstance(response, bytearray))
        self.assertEqual(1, len(response))

    def test_eb_write(self) -> None:
        # Cli_EBWrite - writes to process inputs (PE area)
        response = self.client.eb_write(0, 1, bytearray(b"\x00"))
        self.assertEqual(0, response)

    def test_error_text(self) -> None:
        # Cli_ErrorText
        CPU_INVALID_PASSWORD = 0x01E00000
        CPU_INVLID_VALUE = 0x00D00000
        CANNOT_CHANGE_PARAM = 0x02600000
        self.assertEqual("CPU : Invalid password", self.client.error_text(CPU_INVALID_PASSWORD))
        self.assertEqual("CPU : Invalid value supplied", self.client.error_text(CPU_INVLID_VALUE))
        self.assertEqual("CLI : Cannot change this param now", self.client.error_text(CANNOT_CHANGE_PARAM))

    def test_get_cp_info(self) -> None:
        # Cli_GetCpInfo - now uses real SZL protocol
        result = self.client.get_cp_info()
        # Server returns SZL 0x0131 data: MaxPdu=480, MaxConnections=32, etc.
        self.assertEqual(480, result.MaxPduLength)
        self.assertEqual(32, result.MaxConnections)
        self.assertEqual(12, result.MaxMpiRate)
        self.assertEqual(12, result.MaxBusRate)

    def test_get_cp_info_and_protection_read_snap7_szl_indexes(self) -> None:
        # Snap7 reads SZL 0x0131 index 0x0001 and 0x0232 index 0x0004; an S7-1500 refuses index 0
        # of 0x0131 with 0xD402 and answers 0x0001.
        from unittest.mock import call, patch

        with patch.object(self.client, "read_szl", wraps=self.client.read_szl) as spy:
            self.client.get_cp_info()
            self.client.get_protection()
        self.assertEqual([call(0x0131, 0x0001), call(0x0232, 0x0004)], spy.call_args_list)

    def test_get_exec_time(self) -> None:
        # Cli_GetExecTime
        response = self.client.get_exec_time()
        self.assertTrue(isinstance(response, int))

    def test_get_last_error(self) -> None:
        # Cli_GetLastError
        self.assertEqual(0, self.client.get_last_error())

    def test_get_order_code(self) -> None:
        # Cli_GetOrderCode - uses real SZL protocol
        result = self.client.get_order_code()
        self.assertIn(b"6ES7", result.OrderCode)
        self.assertEqual(3, result.V1)
        self.assertEqual(3, result.V2)
        self.assertEqual(0, result.V3)

    def test_get_protection(self) -> None:
        # Cli_GetProtection - now uses real SZL protocol
        result = self.client.get_protection()
        # Server returns SZL 0x0232 data: all fields indicate "no protection"
        self.assertEqual(1, result.sch_schal)  # No password required
        self.assertEqual(0, result.sch_par)
        self.assertEqual(0, result.sch_rel)
        self.assertEqual(0, result.bart_sch)
        self.assertEqual(0, result.anl_sch)

    # ---------------------------------------------------------------
    # Force I/O
    # ---------------------------------------------------------------

    def test_force_bit_pe(self) -> None:
        """Force a single input bit and verify it reads back correctly."""
        # Clear the byte first
        self.client.write_area(Area.PE, 0, 0, bytearray([0x00]))
        # Force bit 3 to True
        self.client.force_bit(Area.PE, 0, 3, True)
        data = self.client.read_area(Area.PE, 0, 0, 1)
        self.assertTrue(data[0] & (1 << 3))
        # Other bits should still be 0
        self.assertEqual(data[0] & ~(1 << 3), 0)

    def test_force_bit_pa(self) -> None:
        """Force a single output bit and verify it reads back correctly."""
        self.client.write_area(Area.PA, 0, 0, bytearray([0x00]))
        self.client.force_bit(Area.PA, 0, 5, True)
        data = self.client.read_area(Area.PA, 0, 0, 1)
        self.assertTrue(data[0] & (1 << 5))

    def test_force_bit_preserves_other_bits(self) -> None:
        """Forcing one bit must not disturb other bits in the byte."""
        self.client.write_area(Area.PE, 0, 0, bytearray([0b10100101]))
        self.client.force_bit(Area.PE, 0, 1, True)
        data = self.client.read_area(Area.PE, 0, 0, 1)
        self.assertEqual(data[0], 0b10100111)

    def test_force_bit_clear(self) -> None:
        """Force a bit to False (clear it)."""
        self.client.write_area(Area.PE, 0, 0, bytearray([0xFF]))
        self.client.force_bit(Area.PE, 0, 4, False)
        data = self.client.read_area(Area.PE, 0, 0, 1)
        self.assertEqual(data[0], 0xFF & ~(1 << 4))

    def test_cancel_force(self) -> None:
        """Cancel force clears the bit in the process image."""
        self.client.write_area(Area.PA, 0, 0, bytearray([0x00]))
        self.client.force_bit(Area.PA, 0, 2, True)
        data = self.client.read_area(Area.PA, 0, 0, 1)
        self.assertTrue(data[0] & (1 << 2))
        # Cancel - bit should be cleared
        self.client.cancel_force(Area.PA, 0, 2)
        data = self.client.read_area(Area.PA, 0, 0, 1)
        self.assertFalse(data[0] & (1 << 2))

    def test_cancel_force_preserves_other_bits(self) -> None:
        """Cancelling a force must not disturb other bits."""
        self.client.write_area(Area.PE, 0, 0, bytearray([0b11111111]))
        self.client.cancel_force(Area.PE, 0, 6)
        data = self.client.read_area(Area.PE, 0, 0, 1)
        self.assertEqual(data[0], 0xFF & ~(1 << 6))

    def test_force_bit_invalid_area(self) -> None:
        """Force should reject non-I/O areas."""
        with self.assertRaises(ValueError):
            self.client.force_bit(Area.MK, 0, 0, True)
        with self.assertRaises(ValueError):
            self.client.force_bit(Area.DB, 0, 0, True)

    def test_cancel_force_invalid_area(self) -> None:
        """Cancel force should reject non-I/O areas."""
        with self.assertRaises(ValueError):
            self.client.cancel_force(Area.MK, 0, 0)

    def test_force_bit_invalid_bit(self) -> None:
        """Force should reject bit numbers outside 0-7."""
        with self.assertRaises(ValueError):
            self.client.force_bit(Area.PE, 0, 8, True)
        with self.assertRaises(ValueError):
            self.client.force_bit(Area.PE, 0, -1, True)

    def test_read_force_table_is_deprecated(self) -> None:
        """read_force_table warns and returns no entries: SZL 0x0025 is not a force table."""
        with self.assertWarns(DeprecationWarning):
            self.assertEqual(self.client.read_force_table(), [])

    def test_read_process_image_partitions_refused(self) -> None:
        """The emulator, like an S7-1200/1500, refuses SZL 0x0025."""
        with self.assertRaises(S7ProtocolError):
            self.client.read_process_image_partitions()

    def test_get_pg_block_info(self) -> None:
        valid_db_block = (
            b"pp\x01\x01\x05\n\x00c\x00\x00\x00t\x00\x00\x00\x00\x01\x8d\xbe)2\xa1\x01"
            b"\x85V\x1f2\xa1\x00*\x00\x00\x00\x00\x00\x02\x01\x0f\x05c\x00#\x00\x00\x00"
            b"\x11\x04\x10\x01\x04\x01\x04\x01\x04\x01\x04\x01\x04\x01\x04\x01\x04\x01"
            b"\x04\x01\x04\x01\x04\x01\x04\x01\x04\x01\x04\x01\x04\x01\x04\x01\x04\x00"
            b"\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
            b"\x00\x00\x00\x00\x00\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
        )
        block_info = self.client.get_pg_block_info(bytearray(valid_db_block))
        self.assertEqual(10, block_info.BlkType)
        self.assertEqual(99, block_info.BlkNumber)
        self.assertEqual(5, block_info.BlkLang)
        self.assertEqual(1, block_info.BlkFlags)
        self.assertEqual(2, block_info.MC7Size)
        self.assertEqual(116, block_info.LoadSize)
        # Snap7 returns 42 << 16 (2752512): it reads the 16-bit field as a 32-bit one.
        self.assertEqual(42, block_info.SBBLength)
        self.assertEqual(0, block_info.LocalData)
        self.assertEqual(b"2019/06/27", block_info.CodeDate)
        self.assertEqual(b"2019/06/27", block_info.IntfDate)
        self.assertEqual(b"", block_info.Author)

    def test_get_pg_block_info_of_an_uploaded_block(self) -> None:
        block, size = self.client.full_upload(Block.DB, 1)
        block_info = self.client.get_pg_block_info(block)
        self.assertEqual(0x0A, block_info.BlkType)  # the sub block type of a DB
        self.assertEqual(1, block_info.BlkNumber)
        self.assertEqual(size, block_info.LoadSize)
        self.assertEqual(size - 36 - 56, block_info.MC7Size)

    def test_get_pg_block_info_reads_the_footer(self) -> None:
        footer = bytes(20) + b"AUTHOR\x00\x00" + b"FAMILY12" + b"NAME" + bytes(4) + bytes(12)
        header = bytearray(36)
        header[8:12] = (36 + 4 + 56).to_bytes(4, "big")
        header[34:36] = (4).to_bytes(2, "big")
        block_info = self.client.get_pg_block_info(header + bytes(4) + footer)
        self.assertEqual(b"AUTHOR", block_info.Author)
        self.assertEqual(b"FAMILY12", block_info.Family)
        self.assertEqual(b"NAME", block_info.Header)
        self.assertEqual(b"1984/01/01", block_info.CodeDate)

    def test_get_pg_block_info_refuses_malformed_blocks(self) -> None:
        def block(size: int, load_size: int, mc7_size: int) -> bytearray:
            data = bytearray(size)
            if size >= 36:
                data[8:12] = load_size.to_bytes(4, "big")
                data[34:36] = mc7_size.to_bytes(2, "big")
            return data

        for data in (block(35, 35, 0), block(100, 99, 8), block(100, 100, 9), block(92, 92, 0)[:91]):
            with self.assertRaises(S7ProtocolError):
                self.client.get_pg_block_info(data)
        self.client.get_pg_block_info(block(100, 100, 8))

    def test_iso_exchange_buffer(self) -> None:
        # Cli_IsoExchangeBuffer
        self.client.db_write(1, 0, bytearray(b"\x11"))
        # PDU read DB1 1.0 BYTE
        data = b"\x32\x01\x00\x00\x01\x00\x00\x0e\x00\x00\x04\x01\x12\x0a\x10\x02\x00\x01\x00\x01\x84\x00\x00\x00"
        # PDU response
        expected = bytearray(b"2\x03\x00\x00\x01\x00\x00\x02\x00\x05\x00\x00\x04\x01\xff\x04\x00\x08\x11")
        self.assertEqual(expected, self.client.iso_exchange_buffer(bytearray(data)))

    def test_mb_read(self) -> None:
        # Cli_MBRead - reads marker area (MK)
        response = self.client.mb_read(0, 10)
        self.assertTrue(isinstance(response, bytearray))
        self.assertEqual(10, len(response))

    def test_mb_write(self) -> None:
        # Cli_MBWrite - writes to marker area (MK)
        response = self.client.mb_write(0, 1, bytearray(b"\x00"))
        self.assertEqual(0, response)

    def test_read_szl(self) -> None:
        # Test read_szl with real protocol - server returns SZL 0x001C (CPU info)
        ssl_id = 0x001C
        response = self.client.read_szl(ssl_id)
        # S7SZLHeader only has LengthDR and NDR fields
        self.assertEqual(1, response.Header.NDR)  # Server returns 1 record
        self.assertTrue(response.Header.LengthDR > 0)  # Has data
        # Data should contain CPU info string somewhere in the record
        cpu_data = bytes(response.Data[: response.Header.LengthDR])
        self.assertIn(b"CPU", cpu_data)

        # Test reading SZL 0x0011 (order code)
        ssl_id = 0x0011
        response = self.client.read_szl(ssl_id)
        # Order code should be in the data
        order_code = bytes(response.Data[:20]).rstrip(b"\x00")
        self.assertIn(b"6ES7", order_code)

        # read_szl_invalid_id - should raise error
        ssl_id = 0xFFFF
        index = 0xFFFF
        self.assertRaises(S7ProtocolError, self.client.read_szl, ssl_id)
        self.assertRaises(S7ProtocolError, self.client.read_szl, ssl_id, index)

    def test_read_szl_list(self) -> None:
        # Cli_ReadSZLList - returns list of available SZL IDs
        result = self.client.read_szl_list()
        # Should contain some SZL IDs (server returns 0x0000, 0x0011, 0x001C, 0x0131, 0x0232)
        self.assertTrue(len(result) >= 4)  # At least 2 SZL IDs (2 bytes each)

    def test_set_plc_system_datetime(self) -> None:
        # Cli_SetPlcSystemDateTime
        self.assertEqual(0, self.client.set_plc_system_datetime())

    def test_tm_read(self) -> None:
        # Cli_TMRead
        data = b"\x10\x01"
        self.client.tm_write(0, 1, bytearray(data))
        result = self.client.tm_read(0, 1)
        self.assertEqual(data, result)

    def test_tm_write(self) -> None:
        # Cli_TMWrite
        data = b"\x10\x01"
        self.assertEqual(0, self.client.tm_write(0, 1, bytearray(data)))
        self.assertEqual(data, self.client.tm_read(0, 1))
        self.assertRaises(RuntimeError, self.client.tm_write, 0, 100, bytes(200))
        self.assertRaises(ValueError, self.client.tm_write, 0, 2, bytes(2))

    def test_write_multi_vars(self) -> None:
        # Cli_WriteMultiVars
        items_count = 3
        items = []
        areas = [Area.DB, Area.CT, Area.TM]
        expected_list = []
        for i in range(items_count):
            item = S7DataItem()
            item.Area = c_int32(areas[i].value)
            wordlen = WordLen.Byte
            item.WordLen = c_int32(wordlen.value)
            item.DBNumber = c_int32(1)
            item.Start = c_int32(0)
            # Counter and timer items are written as counters and timers whatever
            # their WordLen, so Amount 2 is two of them: four bytes, as for the DB item.
            item.Amount = c_int32(4 if areas[i] == Area.DB else 2)
            data = (i + 1).to_bytes(1, byteorder="big") * 4
            array_class = c_uint8 * len(data)
            cdata = array_class.from_buffer_copy(data)
            item.pData = cast(cdata, POINTER(array_class)).contents
            items.append(item)
            expected_list.append(data)
        result = self.client.write_multi_vars(items)
        self.assertEqual(0, result)
        self.assertEqual(expected_list[0], self.client.db_read(db_number=1, start=0, size=4))
        self.assertEqual(expected_list[1], self.client.ct_read(0, 2))
        self.assertEqual(expected_list[2], self.client.tm_read(0, 2))

    def test_set_as_callback(self) -> None:
        events: list[Tuple[int, int]] = []
        data = (c_uint8 * 4)()
        self.client.as_db_read(1, 0, 4, data)  # no callback set
        self.assertEqual(0, self.client.set_as_callback(lambda op_code, op_result: events.append((op_code, op_result))))
        self.client.as_db_read(1, 0, 4, data)
        self.client.as_db_write(1, 0, 4, data)
        self.client.as_mb_read(0, 1, data)
        self.client.as_full_upload(Block.DB, 1)
        self.client.as_list_blocks_of_type(Block.DB, (c_uint16 * 10)(), 10)
        self.client.db_read(1, 0, 4)  # not an as_* method
        # Operation codes of native Snap7: ReadArea, WriteArea, ReadArea, Upload, ListBlocksOfType.
        self.assertEqual(events, [(1, 0), (2, 0), (1, 0), (6, 0), (11, 0)])

    def test_set_as_callback_not_called_on_error(self) -> None:
        callback = MagicMock()
        self.client.set_as_callback(callback)
        with self.assertRaises(S7Error):
            self.client.as_upload(1, (c_uint8 * 2)(), 2)
        callback.assert_not_called()

    def test_set_as_callback_exception_is_logged(self) -> None:
        self.client.set_as_callback(MagicMock(side_effect=ValueError("boom")))
        with self.assertLogs("snap7.client", level="ERROR"):
            self.assertEqual(0, self.client.as_db_read(1, 0, 4, (c_uint8 * 4)()))
        self.assertEqual(0, self.client.wait_as_completion(500))

    def test_context_manager(self) -> None:
        """Test client as context manager."""
        with Client() as client:
            client.connect(ip, rack, slot, tcpport)
            self.assertTrue(client.get_connected())
            data = client.db_read(1, 0, 4)
            self.assertEqual(len(data), 4)
        # Should be disconnected after context exit
        self.assertFalse(client.get_connected())


@pytest.mark.client
class TestClientBeforeConnect(unittest.TestCase):
    """
    Test suite of items that should run without an open connection.
    """

    def setUp(self) -> None:
        self.client = Client()

    def test_set_param(self) -> None:
        values = (
            (Parameter.RemotePort, 1102),
            (Parameter.PingTimeout, 800),
            (Parameter.SendTimeout, 15),
            (Parameter.RecvTimeout, 3500),
            (Parameter.SrcRef, 128),
            (Parameter.DstRef, 128),
            (Parameter.SrcTSap, 128),
            (Parameter.PDURequest, 470),
        )
        for param, value in values:
            self.client.set_param(param, value)


@pytest.mark.client
class TestStalePacketDetection:
    """Test stale packet detection and retry in _send_receive."""

    def test_validate_matching_sequence(self) -> None:
        proto = S7Protocol()
        proto.sequence = 5
        proto.validate_pdu_reference(5)

    def test_validate_stale_raises(self) -> None:
        proto = S7Protocol()
        proto.sequence = 10
        with pytest.raises(S7StalePacketError, match="Stale packet"):
            proto.validate_pdu_reference(8)

    def test_validate_lost_raises(self) -> None:
        proto = S7Protocol()
        proto.sequence = 5
        with pytest.raises(S7PacketLostError, match="Packet lost"):
            proto.validate_pdu_reference(7)

    def test_send_receive_retries_on_stale(self) -> None:
        """_send_receive should retry receive when a stale packet is detected."""
        client = Client()
        client.connected = True
        mock_conn = MagicMock()
        client.connection = mock_conn
        client.protocol.sequence = 1

        def make_response(seq: int) -> bytes:
            return struct.pack(
                ">BBHHHHBB",
                0x32,
                0x03,
                0x0000,
                seq,
                0x0000,
                0x0000,
                0x00,
                0x00,
            )

        stale_response = make_response(0)
        good_response = make_response(1)
        mock_conn.receive_data.side_effect = [stale_response, good_response]

        result = client._send_receive(struct.pack(">BBHH", 0x32, 0x01, 0, 1), max_stale_retries=3)
        assert result["sequence"] == 1
        assert mock_conn.receive_data.call_count == 2

    def test_send_receive_exhausts_retries(self) -> None:
        """_send_receive should raise after exhausting stale retries."""
        client = Client()
        client.connected = True
        mock_conn = MagicMock()
        client.connection = mock_conn
        client.protocol.sequence = 5

        stale = struct.pack(
            ">BBHHHHBB",
            0x32,
            0x03,
            0x0000,
            1,
            0x0000,
            0x0000,
            0x00,
            0x00,
        )
        mock_conn.receive_data.return_value = stale

        with pytest.raises(S7ProtocolError, match="Max stale packet retries"):
            client._send_receive(struct.pack(">BBHH", 0x32, 0x01, 0, 5), max_stale_retries=2)

        assert mock_conn.receive_data.call_count == 3


@pytest.mark.client
class TestPDUSplitting:
    """Test automatic PDU splitting for large read/write requests."""

    def test_max_read_size(self) -> None:
        client = Client()
        client.pdu_length = 480
        assert client._max_read_size() == 480 - 18

    def test_max_write_size(self) -> None:
        client = Client()
        client.pdu_length = 480
        assert client._max_write_size() == 480 - 35

    def test_invalid_negotiated_pdu_length_uses_safe_default(self) -> None:
        client = Client()
        response = {"parameters": {"pdu_length": 0}}

        with patch.object(client, "_send_receive", return_value=response):
            client._setup_communication()

        assert client.pdu_length == 240
        assert client._max_read_size() == 222
        assert client._max_write_size() == 205

    def test_read_area_splits_large_request(self) -> None:
        """read_area should make multiple requests when size > max_read_size."""
        client = Client()
        client.connected = True
        client.pdu_length = 50  # Very small - max_read_size = 32

        mock_conn = MagicMock()
        client.connection = mock_conn

        call_count = 0

        def mock_send_receive(request: bytes, max_stale_retries: int = 3, sent: Optional[list[bool]] = None) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            count = struct.unpack(">H", request[16:18])[0]
            fake_data = bytes(range(count))
            return {
                "sequence": client.protocol.sequence,
                "param_length": 2,
                "data_length": count + 4,
                "parameters": {"function_code": 0x04, "item_count": 1},
                "data": {"return_code": 0xFF, "transport_size": 0x04, "data_length": count * 8, "data": fake_data},
                "error_code": 0,
            }

        client._send_receive = mock_send_receive

        result = client.read_area(Area.DB, 1, 0, 64)
        assert len(result) == 64
        assert call_count == 2  # 32 + 32

    def test_write_area_splits_large_request(self) -> None:
        """write_area should make multiple requests when data > max_write_size."""
        client = Client()
        client.connected = True
        client.pdu_length = 50  # Very small - max_write_size = 15

        mock_conn = MagicMock()
        client.connection = mock_conn

        call_count = 0

        def mock_send_receive(request: bytes, max_stale_retries: int = 3, sent: Optional[list[bool]] = None) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            return {
                "sequence": client.protocol.sequence,
                "param_length": 2,
                "data_length": 1,
                "parameters": {"function_code": 0x05, "item_count": 1},
                "data": {"return_code": 0xFF},
                "raw_data": b"\xff",
                "error_code": 0,
            }

        client._send_receive = mock_send_receive

        data = bytearray(30)
        result = client.write_area(Area.DB, 1, 0, data)
        assert result == 0
        assert call_count == 2  # 15 + 15

    def test_small_request_no_split(self) -> None:
        """Requests within PDU size should not be split."""
        client = Client()
        client.connected = True
        client.pdu_length = 480  # max_read_size = 462

        call_count = 0

        def mock_send_receive(request: bytes, max_stale_retries: int = 3, sent: Optional[list[bool]] = None) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            count = 10
            fake_data = bytes(count)
            return {
                "sequence": client.protocol.sequence,
                "param_length": 2,
                "data_length": count + 4,
                "parameters": {"function_code": 0x04, "item_count": 1},
                "data": {"return_code": 0xFF, "transport_size": 0x04, "data_length": count * 8, "data": fake_data},
                "error_code": 0,
            }

        client._send_receive = mock_send_receive

        result = client.read_area(Area.DB, 1, 0, 10)
        assert len(result) == 10
        assert call_count == 1


@pytest.mark.client
class TestMaxVars:
    """Test MAX_VARS limit on multi-read/multi-write requests."""

    def test_max_vars_constant(self) -> None:
        assert Client.MAX_VARS == 20

    def test_read_multi_vars_ctypes_rejects_too_many(self) -> None:
        """The ctypes form keeps the MAX_VARS limit of the native API."""
        client = Client()
        client.connected = True
        client.connection = MagicMock()

        items = (S7DataItem * 21)()
        for item in items:
            item.Area = Area.DB.value
        with pytest.raises(ValueError, match="Too many items.*21.*MAX_VARS.*20"):
            client.read_multi_vars(items)

    def test_read_multi_vars_dicts_above_max(self) -> None:
        """The dict form has no item limit when the optimizer is off either."""
        client = Client()
        client.connected = True
        client.connection = MagicMock()
        client.use_optimizer = False
        client.read_area = MagicMock(return_value=bytearray(1))

        items = [{"area": Area.DB, "db_number": 1, "start": i, "size": 1} for i in range(21)]
        result_code, results = client.read_multi_vars(items)
        assert result_code == 0
        assert len(results) == 21

    def test_write_multi_vars_rejects_too_many(self) -> None:
        client = Client()
        client.connected = True
        mock_conn = MagicMock()
        client.connection = mock_conn

        items = [{"area": Area.DB, "db_number": 1, "start": i, "data": bytearray(1)} for i in range(21)]
        with pytest.raises(ValueError, match="Too many items.*21.*MAX_VARS.*20"):
            client.write_multi_vars(items)

    def test_read_multi_vars_accepts_max(self) -> None:
        """20 items (the limit) should not raise."""
        client = Client()
        client.connected = True
        mock_conn = MagicMock()
        client.connection = mock_conn
        client.read_area = MagicMock(return_value=bytearray(1))

        items = [{"area": Area.DB, "db_number": 1, "start": i, "size": 1} for i in range(20)]
        result_code, results = client.read_multi_vars(items)
        assert result_code == 0
        assert len(results) == 20

    def test_write_multi_vars_accepts_max(self) -> None:
        """20 items (the limit) should not raise."""
        client = Client()
        client.connected = True
        mock_conn = MagicMock()
        client.connection = mock_conn
        client.write_area = MagicMock(return_value=0)

        items = [{"area": Area.DB, "db_number": 1, "start": i, "data": bytearray(1)} for i in range(20)]
        result = client.write_multi_vars(items)
        assert result == 0

    def test_empty_items_accepted(self) -> None:
        client = Client()
        result_code, _ = client.read_multi_vars([])
        assert result_code == 0


if __name__ == "__main__":
    unittest.main()
