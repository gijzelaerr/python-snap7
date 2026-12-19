"""Tests for PROFINET DCP network discovery."""

import dataclasses
import struct
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from snap7.discovery import Device, discover, identify


@pytest.mark.util
class TestDevice:
    def test_device_creation(self) -> None:
        device = Device(name="plc-1", ip="192.168.1.10", mac="00:1b:1b:12:34:56")
        assert device.name == "plc-1"
        assert device.ip == "192.168.1.10"
        assert device.mac == "00:1b:1b:12:34:56"
        assert device.netmask == ""
        assert device.gateway == ""

    def test_device_with_all_fields(self) -> None:
        device = Device(
            name="plc-2",
            ip="10.0.0.1",
            mac="AA:BB:CC:DD:EE:FF",
            netmask="255.255.255.0",
            gateway="10.0.0.254",
            family="S7-1500",
        )
        assert device.netmask == "255.255.255.0"
        assert device.gateway == "10.0.0.254"
        assert device.family == "S7-1500"

    def test_device_is_frozen(self) -> None:
        device = Device(name="plc-1", ip="192.168.1.10", mac="00:00:00:00:00:00")
        with pytest.raises(dataclasses.FrozenInstanceError):
            device.name = "changed"  # type: ignore[misc]

    def test_device_str(self) -> None:
        device = Device(name="plc-1", ip="192.168.1.10", mac="00:1b:1b:12:34:56")
        result = str(device)
        assert "plc-1" in result
        assert "192.168.1.10" in result
        assert "00:1b:1b:12:34:56" in result


@pytest.mark.util
class TestDiscover:
    def test_import_error_when_pnio_dcp_not_installed(self) -> None:
        with patch.dict("sys.modules", {"pnio_dcp": None}):
            with pytest.raises(ImportError, match="pnio-dcp is required"):
                discover("192.168.1.1")

    def test_discover_returns_devices(self) -> None:
        mock_raw_device = MagicMock()
        mock_raw_device.name_of_station = "plc-1"
        mock_raw_device.IP = "192.168.1.10"
        mock_raw_device.MAC = "00:1b:1b:12:34:56"
        mock_raw_device.netmask = "255.255.255.0"
        mock_raw_device.gateway = "192.168.1.1"
        mock_raw_device.family = "S7-1200"

        mock_dcp_class = MagicMock()
        mock_dcp_instance = MagicMock()
        mock_dcp_class.return_value = mock_dcp_instance
        mock_dcp_instance.identify_all.return_value = [mock_raw_device]

        mock_module = MagicMock()
        mock_module.DCP = mock_dcp_class

        with patch.dict("sys.modules", {"pnio_dcp": mock_module}):
            devices = discover("192.168.1.1", timeout=3.0)

        assert len(devices) == 1
        assert devices[0].name == "plc-1"
        assert devices[0].ip == "192.168.1.10"
        assert devices[0].mac == "00:1b:1b:12:34:56"
        assert devices[0].netmask == "255.255.255.0"

    def test_discover_empty_network(self) -> None:
        mock_dcp_class = MagicMock()
        mock_dcp_instance = MagicMock()
        mock_dcp_class.return_value = mock_dcp_instance
        mock_dcp_instance.identify_all.return_value = []

        mock_module = MagicMock()
        mock_module.DCP = mock_dcp_class

        with patch.dict("sys.modules", {"pnio_dcp": mock_module}):
            devices = discover("192.168.1.1")

        assert devices == []

    def test_discover_multiple_devices(self) -> None:
        raw_devices = []
        for i in range(3):
            mock = MagicMock()
            mock.name_of_station = f"plc-{i}"
            mock.IP = f"192.168.1.{10 + i}"
            mock.MAC = f"00:1b:1b:12:34:{56 + i:02X}"
            mock.netmask = "255.255.255.0"
            mock.gateway = "192.168.1.1"
            mock.family = "S7-1500"
            raw_devices.append(mock)

        mock_dcp_class = MagicMock()
        mock_dcp_instance = MagicMock()
        mock_dcp_class.return_value = mock_dcp_instance
        mock_dcp_instance.identify_all.return_value = raw_devices

        mock_module = MagicMock()
        mock_module.DCP = mock_dcp_class

        with patch.dict("sys.modules", {"pnio_dcp": mock_module}):
            devices = discover("192.168.1.1")

        assert len(devices) == 3
        assert devices[0].name == "plc-0"
        assert devices[2].ip == "192.168.1.12"

    def test_discover_ignores_a_frame_pnio_dcp_cannot_parse(self) -> None:
        """One malformed response must not end discovery of the other devices."""
        good = SimpleNamespace(name_of_station="plc-1", IP="192.168.1.10", MAC="00:1b:1b:12:34:56")

        class FakeDCP:
            def __init__(self, ip: str) -> None:
                self.identify_all_timeout = 7

            def _DCP__parse_raw_packet(self, raw_packet: bytes, set_request: bool) -> Any:
                if raw_packet == b"bad":
                    raise struct.error("unpack requires a buffer of 4 bytes")
                return good

            def identify_all(self, timeout: int | None = None) -> list[Any]:
                # As pnio-dcp's identify_all: every frame received goes through __parse_raw_packet.
                return [d for d in (self._DCP__parse_raw_packet(f, False) for f in (b"bad", b"good")) if d]

        with patch.dict("sys.modules", {"pnio_dcp": SimpleNamespace(DCP=FakeDCP)}):
            devices = discover("192.168.1.1", timeout=1.0)

        assert [d.name for d in devices] == ["plc-1"]

    def test_discover_with_pnio_dcp_skips_malformed_frames(self) -> None:
        """Against pnio-dcp itself: responses it raises on are dropped, a good one is still read."""
        pnio_dcp = pytest.importorskip("pnio_dcp")
        from pnio_dcp.pnio_dcp import DCP

        host = bytes.fromhex("020000000001")
        plc = bytes.fromhex("001b1b123456")
        frames: list[bytes] = []

        class FakeSocket:
            def send(self, data: bytes) -> None:
                # The Identify request: answer it with the xid it carries.
                xid = bytes(data)[18:22]
                name = b"plc-1"
                block = struct.pack(">BBHH", 2, 2, 2 + len(name), 0) + name + b"\x00" * (len(name) % 2)
                body = struct.pack(">HBB", 0xFEFF, 5, 1) + xid + struct.pack(">HH", 0, len(block))
                good = host + plc + b"\x88\x92" + body + block
                bad_name = good[: -len(block) + 6] + b"\xff\xfe\xfd\xfc\xfb\x00"  # UnicodeDecodeError
                cut_block = good[: -len(block)] + b"\x02\x02\x00"  # struct.error on the block header
                frames[:] = [bad_name, cut_block, good]

            def recv(self) -> bytes | None:
                return frames.pop(0) if frames else None

        def make_dcp(ip: str) -> DCP:
            dcp = DCP.__new__(DCP)
            dcp.src_mac = ":".join(f"{b:02x}" for b in host)
            dcp.default_timeout = 1
            dcp.identify_all_timeout = 1
            dcp._DCP__xid = 0x1234
            dcp._DCP__socket = FakeSocket()
            return dcp

        with patch.object(pnio_dcp, "DCP", make_dcp):
            devices = discover("192.168.1.1", timeout=1.0)

        assert [(d.name, d.mac) for d in devices] == [("plc-1", "00:1b:1b:12:34:56")]


@pytest.mark.util
class TestIdentify:
    def test_import_error_when_pnio_dcp_not_installed(self) -> None:
        with patch.dict("sys.modules", {"pnio_dcp": None}):
            with pytest.raises(ImportError, match="pnio-dcp is required"):
                identify("192.168.1.1", "00:1b:1b:12:34:56")

    def test_identify_returns_device(self) -> None:
        mock_raw = MagicMock()
        mock_raw.name_of_station = "plc-1"
        mock_raw.IP = "192.168.1.10"
        mock_raw.MAC = "00:1b:1b:12:34:56"
        mock_raw.netmask = "255.255.255.0"
        mock_raw.gateway = "192.168.1.1"
        mock_raw.family = "S7-1200"

        mock_dcp_class = MagicMock()
        mock_dcp_instance = MagicMock()
        mock_dcp_class.return_value = mock_dcp_instance
        mock_dcp_instance.identify.return_value = mock_raw

        mock_module = MagicMock()
        mock_module.DCP = mock_dcp_class
        mock_module.DcpTimeoutError = type("DcpTimeoutError", (Exception,), {})

        with patch.dict("sys.modules", {"pnio_dcp": mock_module}):
            device = identify("192.168.1.1", "00:1b:1b:12:34:56")

        assert device.name == "plc-1"
        assert device.ip == "192.168.1.10"

    def test_identify_timeout(self) -> None:
        mock_timeout_error = type("DcpTimeoutError", (Exception,), {})

        mock_dcp_class = MagicMock()
        mock_dcp_instance = MagicMock()
        mock_dcp_class.return_value = mock_dcp_instance
        mock_dcp_instance.identify.side_effect = mock_timeout_error()

        mock_module = MagicMock()
        mock_module.DCP = mock_dcp_class
        mock_module.DcpTimeoutError = mock_timeout_error

        with patch.dict("sys.modules", {"pnio_dcp": mock_module}):
            with pytest.raises(TimeoutError, match="No response"):
                identify("192.168.1.1", "00:1b:1b:12:34:56")
