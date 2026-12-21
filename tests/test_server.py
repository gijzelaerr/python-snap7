import logging
import socket
import struct
import time
import unittest
from ctypes import c_char
from datetime import datetime
from threading import Thread
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from hypothesis import given, settings, strategies as st

from snap7.client import Client
from snap7.datatypes import S7Area, S7DataTypes, S7WordLen
from snap7.error import S7ConnectionError, S7ProtocolError, error_text, server_errors
from snap7.s7protocol import S7Function, S7PDUType
from snap7.server import EVC_DATA_READ, EVC_DATA_WRITE, EVC_SERVER_STARTED, EVC_SERVER_STOPPED, Server, ServerISOConnection
from snap7.szl import parse_cpu_state_szl
from snap7.type import S7SZL, Area, Block, Parameter, SrvArea, SrvEvent, WordLen, mkEvent, mkLog

logging.basicConfig(level=logging.WARNING)


@pytest.mark.server
class TestServer(unittest.TestCase):
    def setUp(self) -> None:
        self.server = Server()
        self.server.start(tcp_port=12102)  # Use unique port for server tests

    def tearDown(self) -> None:
        self.server.stop()
        self.server.destroy()

    def test_register_area(self) -> None:
        db1_type = c_char * 1024
        self.server.register_area(SrvArea.DB, 3, db1_type())

    def test_error(self) -> None:
        for error in server_errors:
            error_text(error, context="client")

    def test_event(self) -> None:
        event = SrvEvent()
        self.server.event_text(event)

    def test_get_status(self) -> None:
        server, cpu, num_clients = self.server.get_status()

    def test_get_mask(self) -> None:
        self.server.get_mask(mkEvent)
        self.server.get_mask(mkLog)
        # invalid kind
        self.assertRaises(Exception, self.server.get_mask, 3)

    def test_lock_area(self) -> None:
        area = SrvArea.DB
        index = 1
        db1_type = c_char * 1024
        # we need to register first
        self.server.register_area(area, index, db1_type())
        self.server.lock_area(area=area, index=index)

        def second_locker() -> None:
            self.server.lock_area(area=area, index=index)
            self.server.unlock_area(area=area, index=index)

        thread = Thread(target=second_locker)
        thread.daemon = True
        thread.start()
        thread.join(timeout=1)
        self.assertTrue(thread.is_alive())
        self.server.unlock_area(area=area, index=index)
        thread.join(timeout=1)
        self.assertFalse(thread.is_alive())

    def test_set_cpu_status(self) -> None:
        self.server.set_cpu_status(0)
        self.server.set_cpu_status(4)
        self.server.set_cpu_status(8)
        self.assertRaises(ValueError, self.server.set_cpu_status, -1)

    def test_set_mask(self) -> None:
        self.server.set_mask(kind=mkEvent, mask=10)

    def test_unlock_area(self) -> None:
        area_code = SrvArea.DB
        index = 1
        db1_type = c_char * 1024

        # we need to register first
        self.assertRaises(Exception, self.server.lock_area, area_code, index)

        self.server.register_area(area_code, index, db1_type())
        self.server.lock_area(area_code, index)
        self.server.unlock_area(area_code, index)

    def test_unregister_area(self) -> None:
        area_code = SrvArea.DB
        index = 1
        db1_type = c_char * 1024
        self.server.register_area(area_code, index, db1_type())
        self.server.unregister_area(area_code, index)

    def test_events_callback(self) -> None:
        events: list[SrvEvent] = []

        def event_call_back(event: SrvEvent) -> None:
            events.append(event)

        self.server.set_events_callback(event_call_back)
        self.server.clear_events()

        self.server.register_area(SrvArea.DB, 1, bytearray(8))
        address = ("127.0.0.1", 102)

        read_pdu = self.server.protocol.build_read_request(S7Area.DB, 1, 2, S7WordLen.BYTE, 3)
        self.server._handle_read_area(self.server._parse_request(read_pdu), address)

        write_pdu = self.server.protocol.build_write_request(S7Area.DB, 1, 4, S7WordLen.BYTE, b"\x01\x02")
        self.server._handle_write_area(self.server._parse_request(write_pdu), address)

        self.assertEqual([event.EvtCode for event in events], [EVC_DATA_READ, EVC_DATA_WRITE])
        self.assertEqual(
            [(event.EvtParam1, event.EvtParam2, event.EvtParam3, event.EvtParam4) for event in events],
            [(SrvArea.DB, 1, 2, 3), (SrvArea.DB, 1, 4, 2)],
        )
        read_event = self.server.pick_event()
        write_event = self.server.pick_event()
        assert isinstance(read_event, SrvEvent)
        assert isinstance(write_event, SrvEvent)
        self.assertEqual((read_event, write_event), tuple(events))
        self.assertEqual(read_event.EvtCode, EVC_DATA_READ)
        self.assertEqual(write_event.EvtCode, EVC_DATA_WRITE)
        self.assertFalse(self.server.pick_event())

    def test_event_queue_is_bounded(self) -> None:
        self.server.clear_events()

        for param in range(1025):
            self.server._emit_event(EVC_DATA_READ, param1=param)

        first_event = self.server.pick_event()
        assert isinstance(first_event, SrvEvent)
        self.assertEqual(first_event.EvtParam1, 1)

        events = [first_event]
        while event := self.server.pick_event():
            assert isinstance(event, SrvEvent)
            events.append(event)
        self.assertEqual(len(events), 1024)

    def test_read_events_callback(self) -> None:
        events: list[SrvEvent] = []

        def read_events_call_back(event: SrvEvent) -> None:
            events.append(event)

        self.server.set_read_events_callback(read_events_call_back)
        self.server.register_area(SrvArea.DB, 1, bytearray(4))

        read_pdu = self.server.protocol.build_read_request(S7Area.DB, 1, 0, S7WordLen.BYTE, 4)
        self.server._handle_read_area(self.server._parse_request(read_pdu), ("127.0.0.1", 102))

        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].EvtCode, EVC_DATA_READ)

    def test_lifecycle_events_reach_callback_and_queue(self) -> None:
        server = Server(log=False)
        events: list[SrvEvent] = []
        server.set_events_callback(events.append)

        try:
            server.start(tcp_port=0)
            server.stop()
        finally:
            server.destroy()

        self.assertEqual([event.EvtCode for event in events], [EVC_SERVER_STARTED, EVC_SERVER_STOPPED])
        started_event = server.pick_event()
        stopped_event = server.pick_event()
        assert isinstance(started_event, SrvEvent)
        assert isinstance(stopped_event, SrvEvent)
        self.assertEqual(started_event.EvtCode, EVC_SERVER_STARTED)
        self.assertEqual(stopped_event.EvtCode, EVC_SERVER_STOPPED)

    def test_pick_event(self) -> None:
        event = self.server.pick_event()
        self.assertEqual(type(event), SrvEvent)
        event = self.server.pick_event()
        self.assertFalse(event)

    def test_clear_events(self) -> None:
        self.server.clear_events()
        self.assertFalse(self.server.clear_events())

    def test_start_to(self) -> None:
        self.server.start_to("0.0.0.0")  # noqa: S104
        self.assertRaises(ValueError, self.server.start_to, "bogus")

    def test_get_param(self) -> None:
        # check the defaults
        self.assertEqual(self.server.get_param(Parameter.LocalPort), 12102)
        self.assertEqual(self.server.get_param(Parameter.WorkInterval), 100)
        self.assertEqual(self.server.get_param(Parameter.MaxClients), 64)

        # invalid param for server
        self.assertRaises(Exception, self.server.get_param, Parameter.RemotePort)


@pytest.mark.server
class TestServerBeforeStart(unittest.TestCase):
    """
    Tests for server before it is started
    """

    def setUp(self) -> None:
        self.server = Server()

    def test_set_param(self) -> None:
        self.server.set_param(Parameter.LocalPort, 1102)

    def test_max_clients_parameter(self) -> None:
        self.server.set_param(Parameter.MaxClients, 3)
        self.assertEqual(self.server.get_param(Parameter.MaxClients), 3)
        self.assertRaises(ValueError, self.server.set_param, Parameter.MaxClients, 0)

    def test_max_clients_constructor_validation(self) -> None:
        self.assertRaises(ValueError, Server, max_clients=0)


@pytest.mark.server
class TestServerRobustness(unittest.TestCase):
    """Test server robustness and edge cases."""

    def test_upload_rejects_wrong_id_without_advancing_transfer(self) -> None:
        server = Server()
        server.register_area(SrvArea.DB, 2, bytearray(b"1234"))
        address = ("127.0.0.1", 12345)

        start = server._parse_request(server.protocol.build_start_upload_request(0x41, 2))
        response = server._handle_start_upload(start, address)
        self.assertEqual(response[10:12], b"\x00\x00")
        upload_id = server._upload_contexts[address]["upload_id"]
        wrong_id = (upload_id + 1) & 0xFF

        wrong_upload = server._parse_request(server.protocol.build_upload_request(wrong_id))
        response = server._handle_upload(wrong_upload, address)
        self.assertEqual(response[10:12], b"\x81\x04")
        self.assertEqual(server._upload_contexts[address]["offset"], 0)

        upload = server._parse_request(server.protocol.build_upload_request(upload_id))
        response = server._handle_upload(upload, address)
        self.assertEqual(response[10:12], b"\x00\x00")
        # the DB's 4 bytes and the 56-byte block footer
        self.assertEqual(server._upload_contexts[address]["offset"], 60)

        wrong_end = server._parse_request(server.protocol.build_end_upload_request(wrong_id))
        response = server._handle_end_upload(wrong_end, address)
        self.assertEqual(response[10:12], b"\x81\x04")
        self.assertIn(address, server._upload_contexts)

        end = server._parse_request(server.protocol.build_end_upload_request(upload_id))
        response = server._handle_end_upload(end, address)
        self.assertEqual(response[10:12], b"\x00\x00")
        self.assertNotIn(address, server._upload_contexts)

    def test_max_clients_is_enforced(self) -> None:
        server = Server(max_clients=1)
        first = None
        second = None
        try:
            server.start(0)
            assert server.server_socket is not None
            port = server.server_socket.getsockname()[1]

            first = socket.create_connection(("127.0.0.1", port), timeout=1)
            deadline = time.monotonic() + 2
            while server.client_count != 1 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(server.client_count, 1)

            second = socket.create_connection(("127.0.0.1", port), timeout=1)
            second.settimeout(2)
            try:
                self.assertEqual(second.recv(1), b"")
            except ConnectionResetError:
                pass

            self.assertEqual(server.client_count, 1)
        finally:
            if first is not None:
                first.close()
            if second is not None:
                second.close()
            server.stop()

    def test_download_target_and_size_are_bounded(self) -> None:
        server = Server()
        server.register_area(SrvArea.DB, 2, bytearray(4))
        address = ("127.0.0.1", 12345)

        start_pdu = server.protocol.build_download_request(0x41, 2, b"1234")
        start_request = server._parse_request(start_pdu)
        start_response = server._handle_request_download(start_request, address)

        self.assertEqual(start_response[10:12], b"\x00\x00")
        self.assertEqual(server._download_contexts[address]["block_num"], 2)
        self.assertEqual(server._download_contexts[address]["max_size"], 4)

        context = server._download_contexts[address]
        context["phase"] = "awaiting_fragment"
        server._build_download_service_request(context, 0x1B)
        response = server._handle_download_response(
            server.protocol.build_download_fragment_response(context["sequence"], False, b"123"), address
        )
        self.assertIsNotNone(response)
        assert response is not None
        self.assertEqual(response[10], 0x1B)
        response = server._handle_download_response(
            server.protocol.build_download_fragment_response(context["sequence"], True, b"45"), address
        )
        assert response is not None

        self.assertEqual(response[10:12], b"\x81\x04")
        self.assertNotIn(address, server._download_contexts)

    def test_download_requires_final_ack_before_writing(self) -> None:
        server = Server()
        server.register_area(SrvArea.DB, 2, bytearray(4))
        address = ("127.0.0.1", 12345)
        request = server._parse_request(server.protocol.build_download_request(0x41, 2, b"1234"))
        server._handle_request_download(request, address)
        context = server._download_contexts[address]
        context["phase"] = "awaiting_fragment"
        server._build_download_service_request(context, 0x1B)
        response = server._handle_download_response(
            server.protocol.build_download_fragment_response(context["sequence"], True, b"1234"), address
        )
        assert response is not None
        self.assertEqual(response[10], 0x1C)
        self.assertEqual(server.memory_areas[(S7Area.DB, 2)], bytearray(4))
        self.assertIsNone(
            server._handle_download_response(server.protocol.build_download_ended_response(context["sequence"]), address)
        )
        self.assertEqual(server.memory_areas[(S7Area.DB, 2)], bytearray(b"1234"))

    def test_download_rejects_invalid_fragment_state(self) -> None:
        for mutation in ("sequence", "marker", "length", "early_end", "wrong_continuation"):
            with self.subTest(mutation=mutation):
                server = Server()
                server.register_area(SrvArea.DB, 2, bytearray(4))
                address = ("127.0.0.1", 12345)
                request = server._parse_request(server.protocol.build_download_request(0x41, 2, b"1234"))
                server._handle_request_download(request, address)
                context = server._download_contexts[address]
                context["phase"] = "awaiting_fragment"
                server._build_download_service_request(context, 0x1B)
                payload = b"12" if mutation == "early_end" else b"1234"
                is_last = mutation != "wrong_continuation"
                fragment = bytearray(server.protocol.build_download_fragment_response(context["sequence"], is_last, payload))
                if mutation == "sequence":
                    fragment[5] ^= 1
                elif mutation == "marker":
                    fragment[17] = 0xFA
                elif mutation == "length":
                    fragment[15] += 1
                response = server._handle_download_response(bytes(fragment), address)
                assert response is not None
                self.assertEqual(response[10:12], b"\x81\x04")
                self.assertNotIn(address, server._download_contexts)
                self.assertEqual(server.memory_areas[(S7Area.DB, 2)], bytearray(4))

    def test_download_rejects_fragment_above_pdu_limit(self) -> None:
        server = Server()
        server.register_area(SrvArea.DB, 2, bytearray(463))
        address = ("127.0.0.1", 12345)
        request = server._parse_request(server.protocol.build_download_request(0x41, 2, bytes(463)))
        server._handle_request_download(request, address)
        context = server._download_contexts[address]
        context["phase"] = "awaiting_fragment"
        server._build_download_service_request(context, 0x1B)
        fragment = server.protocol.build_download_fragment_response(context["sequence"], True, bytes(463))
        response = server._handle_download_response(fragment, address)
        assert response is not None
        self.assertEqual(response[10:12], b"\x81\x04")
        self.assertEqual(server.memory_areas[(S7Area.DB, 2)], bytearray(463))

    def test_download_rejects_wrong_final_reference(self) -> None:
        server = Server()
        server.register_area(SrvArea.DB, 2, bytearray(4))
        address = ("127.0.0.1", 12345)
        request = server._parse_request(server.protocol.build_download_request(0x41, 2, b"1234"))
        server._handle_request_download(request, address)
        context = server._download_contexts[address]
        context["phase"] = "awaiting_fragment"
        server._build_download_service_request(context, 0x1B)
        server._handle_download_response(
            server.protocol.build_download_fragment_response(context["sequence"], True, b"1234"), address
        )
        wrong_sequence = (context["sequence"] + 1) & 0xFFFF
        response = server._handle_download_response(server.protocol.build_download_ended_response(wrong_sequence), address)
        assert response is not None
        self.assertEqual(response[10:12], b"\x81\x04")
        self.assertEqual(server.memory_areas[(S7Area.DB, 2)], bytearray(4))

    def test_oversized_download_is_rejected_before_context_allocation(self) -> None:
        server = Server()
        server.register_area(SrvArea.DB, 2, bytearray(4))
        address = ("127.0.0.1", 12345)

        pdu = server.protocol.build_download_request(0x41, 2, b"12345")
        request = server._parse_request(pdu)
        response = server._handle_request_download(request, address)

        self.assertEqual(response[10:12], b"\x81\x04")
        self.assertEqual(server._download_contexts, {})

    def test_multiple_server_instances(self) -> None:
        """Test multiple server instances on different ports."""
        from snap7.client import Client

        servers = []
        clients = []

        try:
            # Start multiple servers
            for i in range(3):
                server = Server()
                port = 12110 + i

                # Register test area
                data = (c_char * 100)()
                data[0] = bytes([i + 1])  # Unique identifier
                server.register_area(SrvArea.DB, 1, data)

                server.start(port)
                servers.append((server, port))
                time.sleep(0.1)

            # Connect clients to each server
            for i, (server, port) in enumerate(servers):
                client = Client()
                client.connect("127.0.0.1", 0, 1, port)
                clients.append(client)

                # Verify unique data
                read_data = client.db_read(1, 0, 1)
                self.assertEqual(read_data[0], i + 1)

        finally:
            # Clean up
            for client in clients:
                try:
                    client.disconnect()
                except Exception:
                    pass

            for server, port in servers:
                try:
                    server.stop()
                    server.destroy()
                except Exception:
                    pass

    def test_server_area_management(self) -> None:
        """Test server area registration/unregistration."""
        from snap7.client import Client

        server = Server()
        port = 12120

        try:
            # Test area registration
            area1 = (c_char * 50)()
            area2 = (c_char * 100)()

            result1 = server.register_area(SrvArea.DB, 1, area1)
            result2 = server.register_area(SrvArea.DB, 2, area2)
            self.assertEqual(result1, 0)
            self.assertEqual(result2, 0)

            # Start server
            server.start(port)
            time.sleep(0.1)

            # Test client access to both areas
            client = Client()
            client.connect("127.0.0.1", 0, 1, port)

            data1 = client.db_read(1, 0, 4)
            data2 = client.db_read(2, 0, 4)
            self.assertEqual(len(data1), 4)
            self.assertEqual(len(data2), 4)

            # Test area unregistration
            result3 = server.unregister_area(SrvArea.DB, 1)
            self.assertEqual(result3, 0)

            client.disconnect()

        finally:
            try:
                server.stop()
                server.destroy()
            except Exception:
                pass


ip = "127.0.0.1"
SERVER_PORT = 12200


@pytest.mark.server
class TestServerISOConnectionLimits:
    def test_connection_confirm_has_valid_length_and_tpdu_size(self) -> None:
        client_socket = MagicMock()
        connection = ServerISOConnection(client_socket)
        connection.dst_ref = 0x000F
        connection.tpdu_size = 0x09

        connection_confirm = connection._build_cotp_cc()

        assert connection_confirm == bytes.fromhex("09d0000f000100c00109")
        assert connection_confirm[0] == len(connection_confirm) - 1

    def test_connection_confirm_echoes_request_tsaps(self) -> None:
        client_socket = MagicMock()
        connection = ServerISOConnection(client_socket)
        connection_request = bytes.fromhex("11e00000000f00c1020100c2020102c0010a")

        assert connection._parse_cotp_cr(connection_request)

        connection_confirm = connection._build_cotp_cc()
        assert connection_confirm == bytes.fromhex("11d0000f000100c0010ac1020100c2020102")
        assert connection_confirm[0] == len(connection_confirm) - 1

    def test_disconnect_confirm_has_valid_length(self) -> None:
        client_socket = MagicMock()
        connection = ServerISOConnection(client_socket)
        connection.dst_ref = 0x000F
        connection.src_ref = 0x0001

        disconnect_confirm = connection._build_cotp_dc()

        assert disconnect_confirm == bytes.fromhex("05c0000f0001")
        assert disconnect_confirm[0] == len(disconnect_confirm) - 1

    def test_a_disconnect_request_ends_the_connection_normally(self) -> None:
        client_socket = MagicMock()
        connection = ServerISOConnection(client_socket)
        connection._recv_exact = MagicMock(
            side_effect=[
                b"\x03\x00\x00\x0b",
                b"\x06\x80\x00\x00\x01\x00\x00",
            ]
        )

        with pytest.raises(ConnectionAbortedError):
            connection.receive_data()

        sent = b"".join(call.args[0] for call in client_socket.sendall.call_args_list)
        assert sent[5:6] == bytes([connection.COTP_DC]), "the disconnect is confirmed"

    def test_a_disconnect_request_is_confirmed_even_if_the_peer_is_gone(self) -> None:
        client_socket = MagicMock()
        client_socket.sendall.side_effect = OSError("broken pipe")
        connection = ServerISOConnection(client_socket)
        connection._recv_exact = MagicMock(
            side_effect=[
                b"\x03\x00\x00\x0b",
                b"\x06\x80\x00\x00\x01\x00\x00",
            ]
        )

        with pytest.raises(ConnectionAbortedError):
            connection.receive_data()

    def test_partial_frame_timeout_closes_connection(self) -> None:
        client_socket = MagicMock()
        client_socket.recv.side_effect = [b"\x03", TimeoutError()]
        connection = ServerISOConnection(client_socket)

        with pytest.raises(S7ConnectionError, match="partial frame"):
            connection._recv_exact(4, time.monotonic() + 1)

    def test_payload_gets_fresh_deadline_after_header(self) -> None:
        client_socket = MagicMock()
        connection = ServerISOConnection(client_socket)
        connection._recv_exact = MagicMock(side_effect=[b"\x03\x00\x00\x08", b"\x02\xf0\x80x"])

        with patch("snap7.server.time.monotonic", side_effect=[100.0, 104.0]):
            assert connection.receive_data() == b"x"

        assert connection._recv_exact.call_args_list[0].args == (4, 105.0)
        assert connection._recv_exact.call_args_list[1].args == (4, 109.0)

    def test_timeout_after_header_closes_connection(self) -> None:
        client_socket = MagicMock()
        connection = ServerISOConnection(client_socket)
        connection._recv_exact = MagicMock(side_effect=[b"\x03\x00\x00\x08", TimeoutError("timed out")])

        with pytest.raises(S7ConnectionError, match="after TPKT header"):
            connection.receive_data()

    def test_timeout_between_fragments_closes_connection(self) -> None:
        client_socket = MagicMock()
        connection = ServerISOConnection(client_socket)
        connection._recv_exact = MagicMock(
            side_effect=[
                b"\x03\x00\x00\x08",
                b"\x02\xf0\x00x",
                TimeoutError("timed out"),
            ]
        )

        with pytest.raises(S7ConnectionError, match="between COTP fragments"):
            connection.receive_data()

    def test_reassembled_request_size_is_bounded(self) -> None:
        client_socket = MagicMock()
        connection = ServerISOConnection(client_socket)
        connection.MAX_REASSEMBLED_SIZE = 4
        connection._recv_exact = MagicMock(
            side_effect=[
                b"\x03\x00\x00\x0a",
                b"\x02\xf0\x00abc",
                b"\x03\x00\x00\x09",
                b"\x02\xf0\x80de",
            ]
        )

        with pytest.raises(S7ConnectionError, match="exceeds 4 bytes"):
            connection.receive_data()


@pytest.mark.server
class TestServerBlockOperations(unittest.TestCase):
    """Test block operations through client-server communication."""

    server: Server = None  # type: ignore

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = Server()
        # Register several DBs so list_blocks / list_blocks_of_type have something to report
        cls.server.register_area(SrvArea.DB, 1, bytearray(100))
        cls.server.register_area(SrvArea.DB, 2, bytearray(200))
        cls.server.register_area(SrvArea.DB, 3, bytearray(50))
        cls.server.register_area(SrvArea.DB, 4, bytearray(600))
        cls.server.register_area(SrvArea.DB, 5, bytearray(2))
        # Also register other area types
        cls.server.register_area(SrvArea.MK, 0, bytearray(64))
        cls.server.register_area(SrvArea.PA, 0, bytearray(64))
        cls.server.register_area(SrvArea.PE, 0, bytearray(64))
        cls.server.register_area(SrvArea.TM, 0, bytearray(64))
        cls.server.register_area(SrvArea.CT, 0, bytearray(64))
        cls.server.start(tcp_port=SERVER_PORT)

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.server:
            cls.server.stop()
            cls.server.destroy()

    def setUp(self) -> None:
        self.client = Client()
        self.client.connect(ip, 0, 1, SERVER_PORT)

    def tearDown(self) -> None:
        self.client.disconnect()
        self.client.destroy()

    # ------------------------------------------------------------------
    # list_blocks
    # ------------------------------------------------------------------
    def test_list_blocks(self) -> None:
        """list_blocks() should return counts; DBCount >= 3 since we registered 3 DBs."""
        bl = self.client.list_blocks()
        self.assertGreaterEqual(bl.DBCount, 3)
        # OB/FB/FC should be 0 since the emulator only tracks DBs
        self.assertEqual(bl.OBCount, 0)
        self.assertEqual(bl.FBCount, 0)
        self.assertEqual(bl.FCCount, 0)

    # ------------------------------------------------------------------
    # list_blocks_of_type
    # ------------------------------------------------------------------
    def test_list_blocks_of_type_db(self) -> None:
        """list_blocks_of_type(DB) should include the DB numbers we registered."""
        block_nums = self.client.list_blocks_of_type(Block.DB, 100)
        self.assertIn(1, block_nums)
        self.assertIn(2, block_nums)
        self.assertIn(3, block_nums)

    def test_list_blocks_of_type_ob(self) -> None:
        """list_blocks_of_type(OB) should return an empty list (no OBs registered)."""
        block_nums = self.client.list_blocks_of_type(Block.OB, 100)
        self.assertEqual(block_nums, [])

    # ------------------------------------------------------------------
    # get_block_info
    # ------------------------------------------------------------------
    def test_get_block_info(self) -> None:
        """get_block_info for a registered DB should return valid metadata."""
        info = self.client.get_block_info(Block.DB, 1)
        self.assertEqual(info.MC7Size, 100)  # matches registered size
        self.assertEqual(info.BlkNumber, 1)

    def test_get_block_info_db2(self) -> None:
        """get_block_info for DB2 with size 200."""
        info = self.client.get_block_info(Block.DB, 2)
        self.assertEqual(info.MC7Size, 200)
        self.assertEqual(info.BlkNumber, 2)

    # ------------------------------------------------------------------
    # upload (block transfer: START_UPLOAD -> UPLOAD -> END_UPLOAD)
    # ------------------------------------------------------------------
    def test_upload(self) -> None:
        """Upload a DB from the server and verify the returned data length."""
        # Write known data to DB1 first
        test_data = bytearray(range(10))
        self.client.db_write(1, 0, test_data)

        # Upload the block
        block_data = self.client.upload(1)
        self.assertEqual(len(block_data), 100)
        self.assertEqual(block_data[:10], test_data)

    def test_upload_uses_requested_block_number(self) -> None:
        """Uploading DB2 must not silently return the DB1 contents."""
        db1_data = bytearray([0x11] * 100)
        db2_data = bytearray([0x22] * 200)
        self.client.db_write(1, 0, db1_data)
        self.client.db_write(2, 0, db2_data)
        self.assertEqual(self.client.upload(2), db2_data)

    def test_upload_collects_all_fragments(self) -> None:
        """Blocks larger than one response PDU must be returned in full."""
        expected = bytearray(i % 251 for i in range(600))
        self.client.db_write(4, 0, expected)
        self.assertEqual(self.client.upload(4), expected)

    def test_upload_short_block(self) -> None:
        """The compact upload header must not consume a short DB payload."""
        expected = bytearray((0xDE, 0xAD))
        self.client.db_write(5, 0, expected)
        self.assertEqual(self.client.upload(5), expected)

    def test_full_upload(self) -> None:
        """full_upload should preserve the PLC's compact block header."""
        expected = bytearray(range(10))
        self.client.db_write(1, 0, expected)
        data, size = self.client.full_upload(Block.DB, 1)
        # compact header, the DB's 100 bytes as MC7 code, footer
        self.assertEqual(size, 36 + 100 + 56)
        self.assertEqual(len(data), size)
        self.assertEqual(data[2], 0x01)
        self.assertEqual(data[4:8], bytes((0x05, 0x0A, 0x00, 0x01)))
        self.assertEqual(struct.unpack(">I", data[8:12])[0], size)
        self.assertEqual(struct.unpack(">H", data[34:36])[0], 100)
        self.assertEqual(data[36:46], expected)

    # ------------------------------------------------------------------
    # download (block transfer: REQUEST_DOWNLOAD -> DOWNLOAD_BLOCK -> DOWNLOAD_ENDED)
    # ------------------------------------------------------------------
    def test_download(self) -> None:
        """Download data to a registered DB on the server."""
        download_data = bytearray([0xAA, 0xBB, 0xCC, 0xDD])
        result = self.client.download(download_data, block_num=1)
        self.assertEqual(result, 0)

        # Verify the data was written by reading it back
        read_back = self.client.db_read(1, 0, 4)
        self.assertEqual(read_back, download_data)

    def test_download_uses_requested_block_number(self) -> None:
        """Download data to DB2 rather than silently falling back to DB1."""
        download_data = bytearray([0x12, 0x34, 0x56, 0x78])

        result = self.client.download(download_data, block_num=2)

        self.assertEqual(result, 0)
        self.assertEqual(self.client.db_read(2, 0, 4), download_data)

    def test_download_collects_multiple_fragments(self) -> None:
        expected = bytearray(i % 251 for i in range(600))
        self.client.pdu_length = 240
        self.assertEqual(self.client.download(expected, block_num=4), 0)
        self.assertEqual(self.client.db_read(4, 0, 600), expected)


@pytest.mark.server
class TestServerUserdataOperations(unittest.TestCase):
    """Test USERDATA handlers (SZL, clock, CPU state) through client-server communication."""

    server: Server = None  # type: ignore

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = Server()
        cls.server.register_area(SrvArea.DB, 1, bytearray(100))
        cls.server.register_area(SrvArea.DB, 7, bytearray(123))
        cls.server.start(tcp_port=SERVER_PORT + 1)

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.server:
            cls.server.stop()
            cls.server.destroy()

    def setUp(self) -> None:
        self.client = Client()
        self.client.connect(ip, 0, 1, SERVER_PORT + 1)

    def tearDown(self) -> None:
        self.client.disconnect()
        self.client.destroy()

    # ------------------------------------------------------------------
    # read_szl
    # ------------------------------------------------------------------
    def test_read_szl_0x001c(self) -> None:
        """read_szl(0x001C) should return component identification data."""
        szl = self.client.read_szl(0x001C, 0)
        self.assertGreater(szl.Header.LengthDR, 0)

    def test_read_szl_0x0011(self) -> None:
        """read_szl(0x0011) should return module identification data."""
        szl = self.client.read_szl(0x0011, 0)
        self.assertGreater(szl.Header.LengthDR, 0)

    def test_read_szl_0x0011_has_the_module_hardware_and_firmware_records(self) -> None:
        szl = self.client.read_szl(0x0011, 0)
        data = bytes(b & 0xFF for b in szl.Data[: szl.Header.LengthDR])
        record_len, count = struct.unpack(">HH", data[:4])
        records = [data[4 + i * record_len : 4 + (i + 1) * record_len] for i in range(count)]
        self.assertEqual((28, 3), (record_len, count))
        self.assertEqual([0x0001, 0x0006, 0x0007], [struct.unpack(">H", r[:2])[0] for r in records])
        self.assertEqual(b"6ES7 315-2EH14-0AB0 ", records[0][2:22])
        self.assertEqual(records[0][2:22], records[1][2:22])
        self.assertEqual(b"V\x03\x03\x00", records[2][24:28])

    def test_parse_order_code_s71516f(self) -> None:
        """Parse a real S7-1516F dump — should use 0x0007 firmware, not 0x0081 boot loader.

        Verified by @fls-witturcom: TIA Portal shows V2.9.2 (record 0x0007),
        not V3.3.0 (record 0x0081 boot loader).
        """
        from snap7.szl import parse_order_code_szl
        from snap7.type import S7SZL

        # Real trimmed hex dump from CPU 1516F-3 PN/DP, courtesy of @fls-witturcom
        payload = (
            b"\x00\x1c\x00\x05"
            b"\x00\x01\x36\x45\x53\x37\x20\x35\x31\x36\x2d\x33\x46\x4e\x30\x32\x2d\x30\x41\x42\x30\x20\x00\x00\x00\x02\x00\x00"
            b"\x00\x06\x36\x45\x53\x37\x20\x35\x31\x36\x2d\x33\x46\x4e\x30\x32\x2d\x30\x41\x42\x30\x20\x00\x00\x00\x02\x00\x00"
            b"\x00\x07\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x00\x00\x56\x02\x09\x02"
            b"\x00\x80\x36\x45\x53\x37\x39\x35\x34\x2d\x38\x4c\x45\x30\x33\x2d\x30\x41\x41\x30\x20\x20\x00\x00\x01\x00\x00\x00"
            b"\x00\x81\x42\x6f\x6f\x74\x20\x4c\x6f\x61\x64\x65\x72\x20\x20\x20\x20\x20\x20\x20\x20\x20\x00\x00\x56\x03\x03\x00"
        )
        szl = S7SZL()
        szl.Header.LengthDR = len(payload)
        for i, b in enumerate(payload):
            szl.Data[i] = b

        result = parse_order_code_szl(szl)
        self.assertIn(b"6ES7 516-3FN02-0AB0", result.OrderCode)
        # Firmware V2.9.2 from record 0x0007 (NOT boot loader V3.3.0 from 0x0081)
        self.assertEqual(result.V1, 2)
        self.assertEqual(result.V2, 9)
        self.assertEqual(result.V3, 2)

    def test_parse_cp_info_real_s71500_record(self) -> None:
        """SZL 0x0131 index 0x0001 as a CPU 1511-1 PN FW V2.9 sends it: LENTHDR 40, one record, all values zero."""
        from snap7.szl import parse_cp_info_szl
        from snap7.type import S7SZL

        payload = bytes.fromhex("002800010001") + bytes(38)
        szl = S7SZL()
        szl.Header.LengthDR = len(payload)
        for i, b in enumerate(payload):
            szl.Data[i] = b

        result = parse_cp_info_szl(szl)
        self.assertEqual((0, 0, 0, 0), (result.MaxPduLength, result.MaxConnections, result.MaxMpiRate, result.MaxBusRate))

    def test_parse_cp_info_offsets_and_rate_width(self) -> None:
        """The record is index (2), PDU (2), connections (2), MPI rate (4), bus rate (4), as Snap7 decodes it."""
        from snap7.szl import parse_cp_info_szl
        from snap7.type import S7SZL

        payload = bytes.fromhex("00280001000101e0002000000bb80016e360") + bytes(26)
        szl = S7SZL()
        szl.Header.LengthDR = len(payload)
        for i, b in enumerate(payload):
            szl.Data[i] = b

        result = parse_cp_info_szl(szl)
        self.assertEqual(
            (480, 32, 3000, 1500000), (result.MaxPduLength, result.MaxConnections, result.MaxMpiRate, result.MaxBusRate)
        )

    def test_parse_order_code_strips_trailing_space(self) -> None:
        """The structured MLFB field is space padded on real PLCs; the padding is not part of the order code."""
        from snap7.szl import parse_order_code_szl
        from snap7.type import S7SZL

        payload = b"\x00\x1c\x00\x01\x00\x01" + b"6ES7 212-1BE40-0XB0 " + b"\x00\x00\x00\x02\x00\x00"
        szl = S7SZL()
        szl.Header.LengthDR = len(payload)
        for i, b in enumerate(payload):
            szl.Data[i] = b

        result = parse_order_code_szl(szl)
        self.assertEqual(result.OrderCode, b"6ES7 212-1BE40-0XB0")

    def test_parse_order_code_s71510sp(self) -> None:
        """Parse a real S7-1510SP dump — should use 0x0007 firmware, not 0x0081 boot loader.

        Verified by @fls-witturcom: TIA Portal identifies the firmware from
        record 0x0007, not the boot loader in 0x0081.
        """
        from snap7.szl import parse_order_code_szl
        from snap7.type import S7SZL

        # Real trimmed hex dump from CPU 1510SP F-1 PN, courtesy of @fls-witturcom
        payload = (
            b"\x00\x1c\x00\x05"
            b"\x00\x01\x36\x45\x53\x37\x20\x35\x31\x30\x2d\x31\x53\x4b\x30\x33\x2d\x30\x41\x42\x30\x20\x00\x00\x00\x03\x00\x00"
            b"\x00\x06\x36\x45\x53\x37\x20\x35\x31\x30\x2d\x31\x53\x4b\x30\x33\x2d\x30\x41\x42\x30\x20\x00\x00\x00\x03\x00\x00"
            b"\x00\x07\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x00\x00\x56\x03\x00\x03"
            b"\x00\x80\x36\x45\x53\x37\x39\x35\x34\x2d\x38\x4c\x45\x30\x33\x2d\x30\x41\x41\x30\x20\x20\x00\x00\x01\x00\x00\x00"
            b"\x00\x81\x42\x6f\x6f\x74\x20\x4c\x6f\x61\x64\x65\x72\x20\x20\x20\x20\x20\x20\x20\x20\x20\x00\x00\x56\x04\x02\x03"
        )
        szl = S7SZL()
        szl.Header.LengthDR = len(payload)
        for i, b in enumerate(payload):
            szl.Data[i] = b

        result = parse_order_code_szl(szl)
        self.assertIn(b"6ES7 510-1SK03-0AB0", result.OrderCode)
        # Firmware V3.0.3 from record 0x0007 (NOT boot loader V4.2.3 from 0x0081)
        self.assertEqual(result.V1, 3)
        self.assertEqual(result.V2, 0)
        self.assertEqual(result.V3, 3)

    def test_parse_order_code_s71214c(self) -> None:
        """Parse a real S7-1214C dump whose installed firmware is in 0x0007."""
        from snap7.szl import parse_order_code_szl
        from snap7.type import S7SZL

        # Real trimmed hex dump from CPU 1214C, courtesy of @fls-witturcom
        payload = (
            b"\x00\x1c\x00\x03"
            b"\x00\x01\x36\x45\x53\x37\x20\x32\x31\x34\x2d\x31\x41\x47\x34\x30\x2d\x30\x58\x42\x30\x20\x00\x00\x00\x10\x20\x20"
            b"\x00\x06\x36\x45\x53\x37\x20\x32\x31\x34\x2d\x31\x41\x47\x34\x30\x2d\x30\x58\x42\x30\x20\x00\x00\x00\x10\x20\x20"
            b"\x00\x07\x36\x45\x53\x37\x20\x32\x31\x34\x2d\x31\x41\x47\x34\x30\x2d\x30\x58\x42\x30\x20\x00\x00\x56\x04\x06\x00"
        )
        szl = S7SZL()
        szl.Header.LengthDR = len(payload)
        for i, b in enumerate(payload):
            szl.Data[i] = b

        result = parse_order_code_szl(szl)
        self.assertIn(b"6ES7 214-1AG40-0XB0", result.OrderCode)
        self.assertEqual(result.V1, 4)
        self.assertEqual(result.V2, 6)
        self.assertEqual(result.V3, 0)

    def test_parse_order_code_s7300_flat_text(self) -> None:
        """parse_order_code_szl handles S7-300 flat ASCII text layout."""
        from snap7.szl import parse_order_code_szl
        from snap7.type import S7SZL

        # Real hex dump from CPU 315-2 PN/DP, courtesy of @fls-witturcom
        payload = (
            b"\x00\x1c\x00\x03"
            b"\x43\x50\x55\x20\x33\x31\x35\x2d\x32\x20\x50\x4e\x2f\x44\x50\x20\x20\x20\x20\x20"
            b"\x36\x45\x53\x37\x20\x33\x31\x35\x2d\x32\x4e\x44\x30\x37\x2d\x30\x41\x42\x30\x20"
            b"\x00\x01\x00\x04\x00\x04"
            b"\x4d\x50\x49\x2f\x44\x50\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20\x20"
            b"\x20\x20\x20\x20\x20\x20\x00\x02\x00\x00\x00\x04\x50\x4e\x2d\x4a\x4f\x20"
        )
        szl = S7SZL()
        szl.Header.LengthDR = len(payload)
        for i, b in enumerate(payload):
            szl.Data[i] = b

        result = parse_order_code_szl(szl)
        self.assertIn(b"6ES7 315-2ND07-0AB0", result.OrderCode)

    def test_parse_order_code_s7300_structured(self) -> None:
        """parse_order_code_szl with real S7-300 CPU 318-3 structured records."""
        from snap7.szl import parse_order_code_szl
        from snap7.type import S7SZL

        # Real hex dump from CPU 318-3EL01-0AB0, courtesy of @b1163646804
        payload = (
            b"\x00\x1c\x00\x04"
            b"\x00\x016ES7 318-3EL01-0AB0 \x00\xc0\x00\x03\x00\x01"
            b"\x00\x066ES7 318-3EL01-0AB0 \x00\xc0\x00\x03\x00\x01"
            b"\x00\x07                    \x00\xc0V\x03\x02\x04"
            b'\x00\x81Boot Loader         \x00\x00A"\x09\x09'
        )
        szl = S7SZL()
        szl.Header.LengthDR = len(payload)
        for i, b in enumerate(payload):
            szl.Data[i] = b

        result = parse_order_code_szl(szl)
        self.assertIn(b"6ES7 318-3EL01-0AB0", result.OrderCode)
        # Should use 0x0007 firmware (V3.2.4), NOT 0x0081 boot loader (V34.9.9)
        self.assertEqual(result.V1, 3)
        self.assertEqual(result.V2, 2)
        self.assertEqual(result.V3, 4)

    def test_read_szl_0x0131(self) -> None:
        """read_szl(0x0131) should return communication parameters."""
        szl = self.client.read_szl(0x0131, 0)
        self.assertGreater(szl.Header.LengthDR, 0)

    def test_read_szl_0x0232(self) -> None:
        """read_szl(0x0232) should return protection level data."""
        szl = self.client.read_szl(0x0232, 0)
        self.assertGreater(szl.Header.LengthDR, 0)

    def test_read_szl_0x0000(self) -> None:
        """read_szl(0x0000) should return the list of available SZL IDs."""
        szl = self.client.read_szl(0x0000, 0)
        self.assertGreater(szl.Header.LengthDR, 0)

    def test_read_szl_list(self) -> None:
        """read_szl_list should return raw bytes of available SZL IDs."""
        data = self.client.read_szl_list()
        self.assertIsInstance(data, bytes)
        self.assertGreater(len(data), 0)

    # ------------------------------------------------------------------
    # get_cpu_info (uses read_szl 0x001C internally)
    # ------------------------------------------------------------------
    def test_get_cpu_info(self) -> None:
        """get_cpu_info should populate the S7CpuInfo structure."""
        info = self.client.get_cpu_info()
        # The emulated server returns "CPU 315-2 PN/DP"
        self.assertIn(b"CPU", info.ModuleTypeName)

    # ------------------------------------------------------------------
    # get_order_code (uses read_szl 0x0011 internally)
    # ------------------------------------------------------------------
    def test_get_order_code(self) -> None:
        """get_order_code should return order code data."""
        oc = self.client.get_order_code()
        self.assertIn(b"6ES7", oc.OrderCode)

    # ------------------------------------------------------------------
    # get_cp_info (uses read_szl 0x0131 internally)
    # ------------------------------------------------------------------
    def test_get_cp_info(self) -> None:
        """get_cp_info should return communication parameters."""
        cp = self.client.get_cp_info()
        self.assertGreater(cp.MaxPduLength, 0)
        self.assertGreater(cp.MaxConnections, 0)

    # ------------------------------------------------------------------
    # get_protection (uses read_szl 0x0232 internally)
    # ------------------------------------------------------------------
    def test_get_protection(self) -> None:
        """get_protection should return protection settings."""
        prot = self.client.get_protection()
        # Emulator returns no protection (sch_schal=1)
        self.assertEqual(prot.sch_schal, 1)

    # ------------------------------------------------------------------
    # get/set PLC datetime (clock USERDATA handlers)
    # ------------------------------------------------------------------
    def test_get_plc_datetime(self) -> None:
        """get_plc_datetime should return a valid datetime object."""
        dt = self.client.get_plc_datetime()
        self.assertIsInstance(dt, datetime)
        # Should be recent (within last minute)
        now = datetime.now()
        delta = abs((now - dt).total_seconds())
        self.assertLess(delta, 60)

    def test_set_plc_datetime(self) -> None:
        """set_plc_datetime should succeed (returns 0)."""
        test_dt = datetime(2025, 6, 15, 12, 30, 45)
        result = self.client.set_plc_datetime(test_dt)
        self.assertEqual(result, 0)

    def test_set_plc_datetime_rejects_malformed_payload(self) -> None:
        request = self.server._parse_request(self.client.protocol.build_set_clock_request(datetime(2025, 6, 15, 12, 30, 45)))
        request["data"]["data"] = b"\x00\x19\x25\x99\x15\x12\x30\x45\x00\x07"
        response = self.server._handle_set_clock(request, request["parameters"], ("127.0.0.1", 12345))
        with self.assertRaises(S7ProtocolError):
            self.client.protocol.parse_response(response)

    def test_set_plc_datetime_rejects_invalid_millisecond_digit(self) -> None:
        request = self.server._parse_request(self.client.protocol.build_set_clock_request(datetime(2025, 6, 15, 12, 30, 45)))
        request["data"]["data"] = b"\x00\x19\x25\x06\x15\x12\x30\x45\x12\xa1"
        response = self.server._handle_set_clock(request, request["parameters"], ("127.0.0.1", 12345))
        with self.assertRaises(S7ProtocolError):
            self.client.protocol.parse_response(response)

    def test_get_block_info_selects_requested_block_number(self) -> None:
        """The server must read the block number from the request, not fall back to DB1."""
        info = self.client.get_block_info(Block.DB, 7)
        self.assertEqual(info.BlkNumber, 7)
        self.assertEqual(info.MC7Size, 123)

    def test_set_plc_system_datetime(self) -> None:
        """set_plc_system_datetime should succeed."""
        result = self.client.set_plc_system_datetime()
        self.assertEqual(result, 0)

    # ------------------------------------------------------------------
    # get_cpu_state (SZL-based CPU state request)
    # ------------------------------------------------------------------
    def test_get_cpu_state_follows_server(self) -> None:
        """get_cpu_state reports the state the server is in, read from SZL 0x0424."""
        try:
            for status, expected in ((4, "S7CpuStatusStop"), (0, "S7CpuStatusUnknown"), (8, "S7CpuStatusRun")):
                self.server.set_cpu_status(status)
                self.assertEqual(self.client.get_cpu_state(), expected)
        finally:
            self.server.set_cpu_status(8)

    def test_szl_0424_record_layout(self) -> None:
        """SZL 0x0424 is a partial-list header plus one 20-byte record with the mode at offset 3."""
        szl = self.client.read_szl(0x0424, 0)
        data = bytes(b & 0xFF for b in szl.Data[: szl.Header.LengthDR])
        self.assertEqual(len(data), 24)
        self.assertEqual(struct.unpack(">HH", data[:4]), (20, 1))
        self.assertEqual(data[4:8], bytes([0x43, 0x02, 0xFF, 0x08]))

    def test_read_without_address_is_refused(self) -> None:
        """A read request with no address specification gets an error, not DB1 defaults."""
        request = self.client.protocol.build_cpu_state_request()
        with self.assertRaises(S7ProtocolError):
            self.client._send_receive(request)
        # The connection survives the refusal
        self.assertEqual(len(self.client.db_read(1, 0, 4)), 4)

    def test_heartbeat_probe(self) -> None:
        """A refused probe still proves the link; a transport failure does not."""
        self.client._heartbeat_probe()
        with patch.object(self.client, "get_cpu_state", side_effect=S7ProtocolError("refused")):
            self.client._heartbeat_probe()
        with patch.object(self.client, "get_cpu_state", side_effect=S7ConnectionError("gone")):
            with self.assertRaises(S7ConnectionError):
                self.client._heartbeat_probe()


@pytest.mark.server
class TestParseCpuStateSzl(unittest.TestCase):
    """parse_cpu_state_szl maps the bzu-id byte of SZL 0x0424 to an S7CpuStatus string."""

    @staticmethod
    def _szl(mode: int) -> S7SZL:
        payload = struct.pack(">HH", 20, 1) + bytes([0x43, 0x02, 0xFF, mode]) + bytes(16)
        szl = S7SZL()
        szl.Header.LengthDR = len(payload)
        szl.Header.NDR = 1
        for i, b in enumerate(payload):
            szl.Data[i] = b
        return szl

    def test_modes(self) -> None:
        cases = {
            0x00: "S7CpuStatusUnknown",
            0x08: "S7CpuStatusRun",
            0x58: "S7CpuStatusRun",  # previous mode startup, requested mode RUN
            0x03: "S7CpuStatusStop",  # STOP (self initialization), seen on older CPUs
            0x04: "S7CpuStatusStop",
            0x84: "S7CpuStatusStop",  # previous mode RUN, requested mode STOP
            0x05: "S7CpuStatusStop",  # startup
            0x0A: "S7CpuStatusStop",  # HOLD
            0x0D: "S7CpuStatusStop",  # DEFECT
        }
        for mode, expected in cases.items():
            with self.subTest(mode=hex(mode)):
                self.assertEqual(parse_cpu_state_szl(self._szl(mode)), expected)

    def test_short_reply_is_an_error(self) -> None:
        szl = self._szl(0x08)
        szl.Header.LengthDR = 7
        with self.assertRaises(S7ProtocolError):
            parse_cpu_state_szl(szl)


@pytest.mark.server
class TestServerPLCControl(unittest.TestCase):
    """Test PLC control operations (stop/start) through client-server communication."""

    server: Server = None  # type: ignore

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = Server()
        cls.server.register_area(SrvArea.DB, 1, bytearray(100))
        cls.server.start(tcp_port=SERVER_PORT + 2)

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.server:
            cls.server.stop()
            cls.server.destroy()

    def setUp(self) -> None:
        self.client = Client()
        self.client.connect(ip, 0, 1, SERVER_PORT + 2)

    def tearDown(self) -> None:
        self.client.disconnect()
        self.client.destroy()

    def test_plc_stop(self) -> None:
        """plc_stop should succeed and set the server CPU state to STOP."""
        result = self.client.plc_stop()
        self.assertEqual(result, 0)

    def test_plc_hot_start(self) -> None:
        """plc_hot_start should succeed."""
        result = self.client.plc_hot_start()
        self.assertEqual(result, 0)

    def test_plc_cold_start(self) -> None:
        """plc_cold_start should succeed."""
        result = self.client.plc_cold_start()
        self.assertEqual(result, 0)

    def test_plc_stop_then_start(self) -> None:
        """Stopping then starting the PLC should work in sequence."""
        self.assertEqual(self.client.plc_stop(), 0)
        self.assertEqual(self.client.plc_hot_start(), 0)

    def test_compress(self) -> None:
        """compress should succeed."""
        result = self.client.compress(timeout=1000)
        self.assertEqual(result, 0)

    def test_copy_ram_to_rom(self) -> None:
        """copy_ram_to_rom should succeed."""
        result = self.client.copy_ram_to_rom(timeout=1000)
        self.assertEqual(result, 0)


@pytest.mark.server
class TestHandshakeLogging(unittest.TestCase):
    """A peer that leaves before the ISO handshake completes must not raise the log level."""

    server: Server = None  # type: ignore
    port: int = 0

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = Server()
        cls.server.start(0)
        assert cls.server.server_socket is not None
        cls.port = cls.server.server_socket.getsockname()[1]

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.server:
            cls.server.stop()
            cls.server.destroy()

    def _wait_for_record(self, logs: Any, fragment: str, timeout: float = 10.0) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if any(fragment in record.getMessage() for record in logs.records):
                return
            time.sleep(0.02)
        self.fail(f"log containing {fragment!r} did not appear, got: {[r.getMessage() for r in logs.records]}")

    def _assert_no_warnings(self, logs: Any) -> None:
        warnings = [r.getMessage() for r in logs.records if r.levelno >= logging.WARNING]
        self.assertEqual(warnings, [])

    def test_connect_and_close_logs_no_warning(self) -> None:
        with self.assertLogs("snap7.server", level="DEBUG") as logs:
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=2)
            sock.close()
            self._wait_for_record(logs, "Peer left before the ISO connection")
        self._assert_no_warnings(logs)

    def test_partial_tpkt_then_close_logs_no_warning(self) -> None:
        with self.assertLogs("snap7.server", level="DEBUG") as logs:
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=2)
            sock.sendall(b"\x03\x00")
            sock.close()
            self._wait_for_record(logs, "Peer left before the ISO connection")
        self._assert_no_warnings(logs)

    def test_malformed_tpkt_still_logs_an_error(self) -> None:
        with self.assertLogs("snap7.server", level="DEBUG") as logs:
            sock = socket.create_connection(("127.0.0.1", self.port), timeout=2)
            sock.sendall(b"\x05\x00\x00\x08garbage!")
            self._wait_for_record(logs, "Invalid TPKT version")
            sock.close()
        self.assertTrue(any(r.levelno == logging.ERROR for r in logs.records))
        self.assertFalse(any(r.levelno == logging.WARNING for r in logs.records))

    def test_client_connect_and_disconnect_logs_no_warning(self) -> None:
        with self.assertLogs("snap7.server", level="DEBUG") as logs:
            client = Client()
            client.connect(ip, 0, 1, self.port)
            client.disconnect()
            self._wait_for_record(logs, "disconnected")
        self._assert_no_warnings(logs)


@pytest.mark.server
def test_data_pdu_with_wrong_tpkt_version_is_not_executed() -> None:
    """A TPKT version other than 3 is refused on data PDUs too, not only on the Connection Request (#977).

    The frames are the reproduction from #977: the bundled Snap7 C library in 1.x
    validated the version on the Connection Request only, and executed this Write Var.
    """
    cotp_cr = bytes.fromhex("03 00 00 16 11 e0 00 00 00 01 00 c1 02 01 00 c2 02 01 02 c0 01 0a")
    s7_setup = bytes.fromhex("03 00 00 19 02 f0 80 32 01 00 00 00 01 00 08 00 00 f0 00 00 01 00 01 01 e0")
    # Write Var of 0x5A to DB1.DBB0, in a TPKT whose version byte is 4 instead of 3.
    write_var = bytes.fromhex(
        "04 00 00 24 02 f0 80 32 01 00 00 00 02 00 0e 00 05 05 01 12 0a 10 02 00 01 00 01 84 00 00 00 00 04 00 08 5a"
    )
    db1 = bytearray(4)
    server = Server()
    server.register_area(SrvArea.DB, 1, db1)
    server.start(0)
    try:
        assert server.server_socket is not None
        port = server.server_socket.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(cotp_cr)
            assert sock.recv(1024)[5] == 0xD0  # COTP Connection Confirm
            sock.sendall(s7_setup)
            assert sock.recv(1024)[:2] == b"\x03\x00"  # setup reply
            sock.sendall(write_var)
            try:
                reply = sock.recv(1024)
            except ConnectionResetError:  # Windows reports the close as a reset
                reply = b""
            assert reply == b""  # the server closes the connection without a reply
        assert db1[0] == 0
    finally:
        server.stop()
        server.destroy()


@pytest.mark.server
class TestServerErrorScenarios(unittest.TestCase):
    """Test error handling paths in the server."""

    server: Server = None  # type: ignore

    @classmethod
    def setUpClass(cls) -> None:
        cls.server = Server()
        # Only register DB1 with a small area
        cls.server.register_area(SrvArea.DB, 1, bytearray(10))
        cls.server.start(tcp_port=SERVER_PORT + 3)

    @classmethod
    def tearDownClass(cls) -> None:
        if cls.server:
            cls.server.stop()
            cls.server.destroy()

    def setUp(self) -> None:
        self.client = Client()
        self.client.connect(ip, 0, 1, SERVER_PORT + 3)

    def tearDown(self) -> None:
        self.client.disconnect()
        self.client.destroy()

    def test_read_unregistered_db(self) -> None:
        """Reading from an unregistered DB returns item-not-available."""
        with self.assertRaisesRegex(S7ProtocolError, "0x0a"):
            self.client.db_read(99, 0, 4)

    def test_read_start_beyond_area_bounds(self) -> None:
        """Reading beyond a registered DB returns address-out-of-range."""
        with self.assertRaisesRegex(S7ProtocolError, "0x05"):
            self.client.db_read(1, 100, 4)

    def test_read_crossing_area_bounds(self) -> None:
        """A read crossing the end of a DB returns address-out-of-range."""
        with self.assertRaisesRegex(S7ProtocolError, "0x05"):
            self.client.db_read(1, 8, 4)

    def test_multi_read_preserves_item_error(self) -> None:
        """A multi-read reports the failing item's return code."""
        items = [
            {"area": S7Area.DB, "db_number": 1, "start": 0, "size": 1},
            {"area": S7Area.DB, "db_number": 99, "start": 0, "size": 1},
        ]

        with self.assertRaisesRegex(S7ProtocolError, r"item 1 failed.*0x0a"):
            self.client.read_multi_vars(items)

    def test_write_beyond_area_bounds(self) -> None:
        """Writing beyond area bounds should raise an error."""
        # DB1 is only 10 bytes, writing 20 bytes at offset 0 should fail
        with self.assertRaises(Exception):
            self.client.db_write(1, 0, bytearray(20))

    def test_get_block_info_nonexistent(self) -> None:
        """get_block_info for a non-existent block should raise an error."""
        with self.assertRaises(Exception):
            self.client.get_block_info(Block.DB, 999)

    def test_upload_nonexistent_block(self) -> None:
        """Uploading a non-existent block must return a PLC error."""
        with self.assertRaises(S7ProtocolError):
            self.client.upload(999)


@pytest.mark.server
@settings(max_examples=40, deadline=None)
@given(st.integers(min_value=0, max_value=1200))
def test_download_fragment_coverage_and_commit_boundary(size: int) -> None:
    """Every legal chunk plan preserves bytes and commits only after END_DOWNLOAD."""
    server = Server()
    original = bytearray([0xA5] * size)
    server.register_area(SrvArea.DB, 7, original)
    unchanged = bytes(original)
    address = ("127.0.0.1", 12345)
    expected = bytes(i % 251 for i in range(size))
    request = server._parse_request(server.protocol.build_download_request(0x41, 7, expected))
    response = server._handle_request_download(request, address)
    assert response[10:12] == b"\x00\x00"
    context = server._download_contexts[address]
    context["phase"] = "awaiting_fragment"
    server._build_download_service_request(context, 0x1B)

    offset = 0
    while True:
        chunk = expected[offset : offset + 462]
        offset += len(chunk)
        is_last = offset == size
        fragment = server.protocol.build_download_fragment_response(context["sequence"], is_last, chunk)
        assert len(fragment) <= 480
        next_request = server._handle_download_response(fragment, address)
        assert bytes(server.memory_areas[(S7Area.DB, 7)]) == unchanged
        assert next_request is not None
        if is_last:
            assert next_request[10] == 0x1C
            break
        assert next_request[10] == 0x1B
    assert server._handle_download_response(server.protocol.build_download_ended_response(context["sequence"]), address) is None
    assert server.memory_areas[(S7Area.DB, 7)] == expected


def _build_multi_write_request(items: list[tuple[int, int, bytes]]) -> bytes:
    """Build a WRITE_VAR request with one BYTE item per (db_number, start, data)."""
    param_data = struct.pack(">BB", S7Function.WRITE_AREA, len(items))
    param_data += b"".join(
        S7DataTypes.encode_address(S7Area.DB, db, start, S7WordLen.BYTE, len(data)) for db, start, data in items
    )
    data_section = bytearray()
    for i, (_, _, data) in enumerate(items):
        data_section += struct.pack(">BBH", 0x00, 0x04, len(data) * 8) + data
        if i < len(items) - 1 and len(data) % 2:
            data_section.append(0x00)  # fill byte
    header = struct.pack(">BBHHHH", 0x32, S7PDUType.REQUEST, 0, 1, len(param_data), len(data_section))
    return header + param_data + bytes(data_section)


@pytest.mark.server
def test_multi_item_write_writes_every_item() -> None:
    """A multi-item WRITE_VAR (e.g. a PUT with several areas) writes all items."""
    server = Server()
    buffers = {n: bytearray(100) for n in (6, 7, 8, 9)}
    for n, buf in buffers.items():
        server.register_area(SrvArea.DB, n, buf)

    items = [
        (6, 0, bytes([11, 12, 13, 14])),
        (7, 10, bytes([21, 22])),
        (8, 20, bytes([31])),
        (9, 30, bytes([41, 42, 43])),
    ]
    response = server._process_request(_build_multi_write_request(items), ("127.0.0.1", 12345))

    assert response is not None
    assert response[12:14] == bytes([S7Function.WRITE_AREA, 4])
    assert response[14:] == b"\xff\xff\xff\xff"
    assert buffers[6][0:4] == bytes([11, 12, 13, 14])
    assert buffers[7][10:12] == bytes([21, 22])
    assert buffers[8][20:21] == bytes([31])
    assert buffers[9][30:33] == bytes([41, 42, 43])


@pytest.mark.server
def test_multi_item_write_reports_per_item_errors() -> None:
    """Failing items get their own return code and do not block the others."""
    server = Server()
    buffer = bytearray(10)
    server.register_area(SrvArea.DB, 1, buffer)

    items = [
        (99, 0, bytes([1])),  # unregistered DB
        (1, 8, bytes([2, 3, 4])),  # crosses the end of DB1
        (1, 0, bytes([5, 6])),
    ]
    response = server._process_request(_build_multi_write_request(items), ("127.0.0.1", 12345))

    assert response is not None
    assert response[12:14] == bytes([S7Function.WRITE_AREA, 3])
    assert response[14:] == b"\x0a\x05\xff"
    assert buffer == bytearray([5, 6, 0, 0, 0, 0, 0, 0, 0, 0])


@pytest.mark.server
@pytest.mark.parametrize(
    ("db_number", "start", "return_code"),
    [
        (1, 2, 0x05),  # crosses the end of the area
        (1, 4, 0x05),  # starts at the end of the area
        (9, 0, 0x0A),  # area not registered
    ],
)
def test_single_item_write_refused_at_item_level_without_writing(db_number: int, start: int, return_code: int) -> None:
    """A refused single-item write changes nothing and reports the item code, as a multi-item write does.

    Before, a write that crossed the end of the area stored the bytes that fit and then answered with header
    error 0x8404, so the client saw a failed write that had changed the DB.
    """
    server = Server()
    buffer = bytearray(4)
    server.register_area(SrvArea.DB, 1, buffer)
    server.clear_events()

    request = server.protocol.build_write_request(S7Area.DB, db_number, start, S7WordLen.BYTE, b"\x11\x22\x33\x44")
    response = server._process_request(request, ("127.0.0.1", 12345))

    assert buffer == bytearray(4)
    assert response is not None
    assert response[10:12] == b"\x00\x00"  # no header error
    assert response[12:] == bytes([S7Function.WRITE_AREA, 1, return_code])
    assert not server.pick_event()


@pytest.mark.server
def test_read_only_area_refuses_single_item_write_at_item_level() -> None:
    """A write to a read-only area gets item code 0x03 and no header error.

    This is what an S7-1214C V4.2 answers for a write-protected DB (#976).
    """
    server = Server()
    buffer = bytearray(4)
    server.register_area(SrvArea.DB, 1, buffer, read_only=True)
    server.clear_events()

    request = server.protocol.build_write_request(S7Area.DB, 1, 0, S7WordLen.BYTE, b"\x01\x02")
    response = server._process_request(request, ("127.0.0.1", 12345))

    assert response is not None
    assert response[1] == S7PDUType.ACK_DATA
    assert response[10:12] == b"\x00\x00"  # error class and code: no header error
    assert response[12:] == bytes([S7Function.WRITE_AREA, 1, 0x03])
    assert buffer == bytearray(4)
    assert not server.pick_event()  # a refused write is not a data-write event


@pytest.mark.server
def test_read_only_area_refuses_multi_item_write_per_item() -> None:
    """In a multi-item write only the items for read-only areas are refused."""
    server = Server()
    protected = bytearray(4)
    writable = bytearray(4)
    server.register_area(SrvArea.DB, 1, protected, read_only=True)
    server.register_area(SrvArea.DB, 2, writable)

    items = [
        (2, 0, bytes([1, 2])),
        (1, 0, bytes([3, 4])),
        (1, 3, bytes([5, 6])),  # also out of range: read-only is reported first
    ]
    response = server._process_request(_build_multi_write_request(items), ("127.0.0.1", 12345))

    assert response is not None
    assert response[10:12] == b"\x00\x00"
    assert response[14:] == b"\xff\x03\x03"
    assert protected == bytearray(4)
    assert writable == bytearray([1, 2, 0, 0])


@pytest.mark.server
def test_read_only_flag_is_cleared_by_register_and_unregister() -> None:
    """Registering an area again, or unregistering it, drops the read-only flag."""
    server = Server()
    request = server.protocol.build_write_request(S7Area.DB, 1, 0, S7WordLen.BYTE, b"\x01")

    server.register_area(SrvArea.DB, 1, bytearray(4), read_only=True)
    buffer = bytearray(4)
    server.register_area(SrvArea.DB, 1, buffer)
    response = server._process_request(request, ("127.0.0.1", 12345))
    assert response is not None
    assert response[12:] == bytes([S7Function.WRITE_AREA, 1, 0xFF])
    assert buffer[0] == 1

    server.register_area(SrvArea.DB, 1, bytearray(4), read_only=True)
    server.unregister_area(SrvArea.DB, 1)
    buffer = bytearray(4)
    server.register_area(SrvArea.DB, 1, buffer)
    response = server._process_request(request, ("127.0.0.1", 12345))
    assert response is not None
    assert response[12:] == bytes([S7Function.WRITE_AREA, 1, 0xFF])


@pytest.mark.server
def test_client_write_to_read_only_area() -> None:
    """The client raises for a write to a read-only DB, and can still read it."""
    server = Server()
    buffer = bytearray([7, 8, 9, 10])
    server.register_area(SrvArea.DB, 1, buffer, read_only=True)
    server.start(tcp_port=SERVER_PORT + 4)
    client = Client()
    try:
        client.connect(ip, 0, 1, SERVER_PORT + 4)
        with pytest.raises(S7ProtocolError, match="0x03"):
            client.db_write(1, 0, bytearray([1]))
        assert client.db_read(1, 0, 4) == bytearray([7, 8, 9, 10])
        buffer[0] = 42  # the server side can still change the data
        assert client.db_read(1, 0, 1) == bytearray([42])
    finally:
        client.disconnect()
        server.stop()
        server.destroy()


@pytest.mark.server
def test_bit_read_returns_only_that_bit() -> None:
    server = Server()
    server.register_area(SrvArea.DB, 1, bytearray([0b0000_0101]))

    for bit, expected in enumerate([1, 0, 1, 0, 0, 0, 0, 0]):
        request = server.protocol.build_read_request(S7Area.DB, 1, bit, S7WordLen.BIT, 1)
        response = server._process_request(request, ("127.0.0.1", 12345))
        assert response is not None
        assert response[14:] == bytes([0xFF, 0x03, 0x00, 0x01, expected])


@pytest.mark.server
def test_bit_write_changes_only_that_bit() -> None:
    server = Server()
    buffer = bytearray([0b0000_0011, 0b1111_1111])
    server.register_area(SrvArea.DB, 1, buffer)

    for address, value in [(1, 0), (7, 1), (8 + 4, 0)]:
        request = server.protocol.build_write_request(S7Area.DB, 1, address, S7WordLen.BIT, bytes([value]))
        response = server._process_request(request, ("127.0.0.1", 12345))
        assert response is not None
        assert response[12:] == bytes([S7Function.WRITE_AREA, 1, 0xFF])

    assert buffer == bytearray([0b1000_0001, 0b1110_1111])


@pytest.mark.server
def test_bit_write_to_read_only_area_is_refused() -> None:
    server = Server()
    buffer = bytearray([0b0000_0011])
    server.register_area(SrvArea.DB, 1, buffer, read_only=True)

    request = server.protocol.build_write_request(S7Area.DB, 1, 0, S7WordLen.BIT, b"\x00")
    response = server._process_request(request, ("127.0.0.1", 12345))

    assert response is not None
    assert response[12:] == bytes([S7Function.WRITE_AREA, 1, 0x03])
    assert buffer == bytearray([0b0000_0011])


@pytest.mark.server
@pytest.mark.parametrize("db_number,address,return_code", [(1, 8, 0x05), (2, 0, 0x0A)], ids=["past-end", "unregistered"])
def test_refused_bit_write_reports_item_code_without_writing(db_number: int, address: int, return_code: int) -> None:
    server = Server()
    buffer = bytearray([0b0000_0011])
    server.register_area(SrvArea.DB, 1, buffer)
    server.clear_events()

    request = server.protocol.build_write_request(S7Area.DB, db_number, address, S7WordLen.BIT, b"\x00")
    response = server._process_request(request, ("127.0.0.1", 12345))

    assert buffer == bytearray([0b0000_0011])
    assert response is not None
    assert response[10:12] == b"\x00\x00"
    assert response[12:] == bytes([S7Function.WRITE_AREA, 1, return_code])
    assert not server.pick_event()


@pytest.mark.server
def test_multi_item_bit_read_and_write() -> None:
    server = Server()
    buffer = bytearray([0b0000_0100])
    server.register_area(SrvArea.DB, 1, buffer)
    specs = b"".join(S7DataTypes.encode_address(S7Area.DB, 1, bit, S7WordLen.BIT, 1) for bit in (0, 2))

    params = struct.pack(">BB", S7Function.WRITE_AREA, 2) + specs
    data = struct.pack(">BBHBx", 0x00, 0x03, 1, 1) + struct.pack(">BBHB", 0x00, 0x03, 1, 0)
    header = struct.pack(">BBHHHH", 0x32, S7PDUType.REQUEST, 0, 1, len(params), len(data))
    response = server._process_request(header + params + data, ("127.0.0.1", 12345))
    assert response is not None
    assert response[14:] == b"\xff\xff"
    assert buffer == bytearray([0b0000_0001])

    params = struct.pack(">BB", S7Function.READ_AREA, 2) + specs
    header = struct.pack(">BBHHHH", 0x32, S7PDUType.REQUEST, 0, 2, len(params), 0)
    response = server._process_request(header + params, ("127.0.0.1", 12345))
    assert response is not None
    assert response[14:] == struct.pack(">BBHBx", 0xFF, 0x03, 1, 1) + struct.pack(">BBHB", 0xFF, 0x03, 1, 0)


@pytest.mark.server
def test_client_bit_access() -> None:
    server = Server()
    buffer = bytearray([0b0000_0011])
    server.register_area(SrvArea.DB, 1, buffer)
    server.start(tcp_port=SERVER_PORT + 5)
    client = Client()
    try:
        client.connect(ip, 0, 1, SERVER_PORT + 5)
        assert client.read_area(Area.DB, 1, 1, 1, WordLen.Bit) == bytearray([1])
        assert client.read_area(Area.DB, 1, 2, 1, WordLen.Bit) == bytearray([0])
        client.write_area(Area.DB, 1, 1, bytearray([0]), WordLen.Bit)
        assert buffer == bytearray([0b0000_0001])
    finally:
        client.disconnect()
        server.stop()
        server.destroy()


if __name__ == "__main__":
    unittest.main()
