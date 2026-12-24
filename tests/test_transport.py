"""Unit tests for USB BOT transport helpers and UsbBotTransport."""

from __future__ import annotations

import errno
import struct
from collections.abc import Callable
from typing import Any

import pytest
import usb.core
import usb.util

from rtl9210_flasher.transport import (
    BOT_RESET_REQ,
    BOT_RESET_REQ_TYPE,
    CBW_FLAG_DATA_IN,
    CBW_FLAG_DATA_OUT,
    CBW_SIGNATURE,
    CSW_SIGNATURE,
    CSW_STATUS_FAILED,
    CSW_STATUS_PASSED,
    CSW_STATUS_PHASE_ERROR,
    GOLDEN_PID,
    MAIN_PID,
    MSC_CLASS,
    MSC_PROTOCOL_BOT,
    MSC_SUBCLASS_SCSI,
    RTL9210_VID,
    SCSI_CHECK_CONDITION,
    SCSI_GOOD,
    UsbBotTransport,
    build_cdb,
    decode_sense,
    list_devices,
    pack_cbw,
    select_device,
    unpack_csw,
)


class _FakeEndpoint:
    def __init__(
        self,
        addr: int,
        *,
        max_pkt: int = 512,
        read_queue: list[bytes | Exception] | None = None,
        write_exc: Exception | None = None,
    ) -> None:
        self.bEndpointAddress = addr
        self.bmAttributes = usb.util.ENDPOINT_TYPE_BULK
        self.wMaxPacketSize = max_pkt
        self.written: list[bytes] = []
        self.read_queue: list[bytes | Exception] = list(read_queue or [])
        self.write_exc = write_exc

    def write(self, data: bytes, timeout: int = 0) -> int:
        _ = timeout
        if self.write_exc is not None:
            exc = self.write_exc
            self.write_exc = None
            raise exc
        self.written.append(bytes(data))
        return len(data)

    def read(self, size: int, timeout: int = 0) -> bytes:
        _ = (size, timeout)
        if not self.read_queue:
            raise AssertionError("Unexpected endpoint read with empty queue")
        item = self.read_queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _FakeInterface:
    def __init__(
        self,
        intf_num: int = 0,
        alt: int = 0,
        cls: int = MSC_CLASS,
        sub: int = MSC_SUBCLASS_SCSI,
        proto: int = MSC_PROTOCOL_BOT,
        ep_in: _FakeEndpoint | None = None,
        ep_out: _FakeEndpoint | None = None,
    ) -> None:
        self.bInterfaceNumber = intf_num
        self.bAlternateSetting = alt
        self.bInterfaceClass = cls
        self.bInterfaceSubClass = sub
        self.bInterfaceProtocol = proto
        self.ep_in = ep_in or _FakeEndpoint(0x81)
        self.ep_out = ep_out or _FakeEndpoint(0x02)

    def __iter__(self) -> Any:
        return iter([self.ep_in, self.ep_out])


class _FakeDevice:
    def __init__(
        self,
        *,
        vid: int = RTL9210_VID,
        pid: int = MAIN_PID,
        bus: int = 1,
        address: int = 2,
        bcd: int = 0x2306,
        manufacturer: str = "Vendor",
        product: str = "Bridge",
        serial: str = "SER001",
        interfaces: list[_FakeInterface] | None = None,
        kernel_active: bool = False,
        alt_error: Exception | None = None,
    ) -> None:
        self.idVendor = vid
        self.idProduct = pid
        self.bus = bus
        self.address = address
        self.bcdDevice = bcd
        self.manufacturer = manufacturer
        self.product = product
        self.serial_number = serial
        self._interfaces = interfaces if interfaces is not None else [_FakeInterface()]
        self._kernel_active = kernel_active
        self._alt_error = alt_error
        self.detached: list[int] = []
        self.attached: list[int] = []
        self.alt_calls: list[tuple[int, int]] = []
        self.cleared_halts: list[int] = []
        self.ctrl_calls: list[tuple[int, int, int, int]] = []

    def get_active_configuration(self) -> list[_FakeInterface]:
        return self._interfaces

    def is_kernel_driver_active(self, intf: int) -> bool:
        _ = intf
        return self._kernel_active

    def detach_kernel_driver(self, intf: int) -> None:
        self.detached.append(intf)

    def attach_kernel_driver(self, intf: int) -> None:
        self.attached.append(intf)

    def set_interface_altsetting(self, interface: int, alternate_setting: int) -> None:
        self.alt_calls.append((interface, alternate_setting))
        if self._alt_error is not None:
            raise self._alt_error

    def clear_halt(self, ep_addr: int) -> None:
        self.cleared_halts.append(ep_addr)

    def ctrl_transfer(
        self, req_type: int, req: int, value: int, index: int, timeout: int = 0
    ) -> int:
        _ = timeout
        self.ctrl_calls.append((req_type, req, value, index))
        return 0


def _make_csw(tag: int, residue: int = 0, status: int = CSW_STATUS_PASSED) -> bytes:
    return struct.pack("<IIIB", CSW_SIGNATURE, tag, residue, status)


def _patch_usb(
    monkeypatch: pytest.MonkeyPatch,
    devices_by_pid: dict[int, list[_FakeDevice]],
) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {"claimed": [], "released": [], "disposed": []}

    def fake_find(*, find_all: bool = False, idVendor: int = 0, idProduct: int = 0) -> Any:  # noqa: N803
        _ = (find_all, idVendor)
        return list(devices_by_pid.get(idProduct, []))

    def fake_find_descriptor(
        intf: _FakeInterface, *, custom_match: Callable[[_FakeEndpoint], bool]
    ) -> _FakeEndpoint | None:
        for ep in intf:
            if custom_match(ep):
                return ep
        return None

    monkeypatch.setattr(usb.core, "find", fake_find)
    monkeypatch.setattr(usb.util, "find_descriptor", fake_find_descriptor)
    monkeypatch.setattr(
        usb.util, "claim_interface", lambda dev, intf: calls["claimed"].append((dev, intf))
    )
    monkeypatch.setattr(
        usb.util, "release_interface", lambda dev, intf: calls["released"].append((dev, intf))
    )
    monkeypatch.setattr(usb.util, "dispose_resources", lambda dev: calls["disposed"].append(dev))
    return calls


def test_build_cdb() -> None:
    cdb = build_cdb(0xE2, 0x92, 0xAC004000, 0x100)
    assert len(cdb) == 16
    assert cdb[0] == 0xE2
    assert cdb[4] == 0x92
    assert cdb[8:12] == (0xAC004000).to_bytes(4, "little")
    assert cdb[12:16] == (0x100).to_bytes(4, "little")
    assert cdb[1:4] == b"\x00\x00\x00"
    assert cdb[5:8] == b"\x00\x00\x00"


def test_decode_sense() -> None:
    assert decode_sense(b"") == "<no sense>"
    fixed = bytearray(18)
    fixed[0] = 0x70
    fixed[2] = 0x05
    fixed[12] = 0x20
    fixed[13] = 0x00
    assert decode_sense(bytes(fixed)) == "resp=0x70 key=0x05 ASC=0x20 ASCQ=0x00"
    assert decode_sense(b"\xaa\xbb") == "aa bb"


def test_pack_cbw_and_errors() -> None:
    cdb = bytes([0x12, 0, 0, 0, 36, 0])
    cbw_in = pack_cbw(7, cdb, data_in=36)
    assert len(cbw_in) == 31
    sig, tag, xfer, flags, lun, cdb_len = struct.unpack("<IIIBBB", cbw_in[:15])
    assert (sig, tag, xfer, flags, lun, cdb_len) == (
        CBW_SIGNATURE,
        7,
        36,
        CBW_FLAG_DATA_IN,
        0,
        6,
    )
    assert cbw_in[15:] == cdb.ljust(16, b"\x00")

    cbw_out = pack_cbw(9, cdb, data_out_len=4)
    assert cbw_out[12] == CBW_FLAG_DATA_OUT

    with pytest.raises(ValueError, match="either data_in or data_out"):
        pack_cbw(1, cdb, data_in=4, data_out_len=4)
    with pytest.raises(ValueError, match="CDB length"):
        pack_cbw(1, b"")
    with pytest.raises(ValueError, match="CDB length"):
        pack_cbw(1, b"\x00" * 17)


def test_unpack_csw_validation() -> None:
    assert unpack_csw(_make_csw(42, residue=3, status=1), 42) == (3, 1)

    with pytest.raises(RuntimeError, match="Short CSW"):
        unpack_csw(b"\x00" * 12, 42)
    with pytest.raises(RuntimeError, match="Invalid CSW signature"):
        unpack_csw(struct.pack("<IIIB", 0x12345678, 42, 0, 0), 42)
    with pytest.raises(RuntimeError, match="CSW tag mismatch"):
        unpack_csw(_make_csw(41), 42)


def test_select_device_filtering_and_ambiguity() -> None:
    d1 = _FakeDevice(bus=1, address=3, serial="AAA", manufacturer="MfrA")
    d2 = _FakeDevice(bus=2, address=5, serial="BBB", manufacturer="MfrB")

    assert select_device([d1]) is d1
    assert select_device([d1, d2], serial="BBB") is d2
    assert select_device([d1, d2], manufacturer="MfrA") is d1
    assert select_device([d1, d2], bus=2, address=5) is d2

    with pytest.raises(RuntimeError, match="No USB device"):
        select_device([d1, d2], serial="ZZZ")
    with pytest.raises(RuntimeError, match="Ambiguous USB match"):
        select_device([d1, d2])


def test_list_devices_sorted(monkeypatch: pytest.MonkeyPatch) -> None:
    d_golden = _FakeDevice(pid=GOLDEN_PID, bus=1, address=7, serial="G1")
    d_main = _FakeDevice(pid=MAIN_PID, bus=2, address=3, serial="M1")
    _patch_usb(monkeypatch, {MAIN_PID: [d_main], GOLDEN_PID: [d_golden]})

    found = list_devices()
    assert [(d.pid, d.bus, d.address, d.serial) for d in found] == [
        (GOLDEN_PID, 1, 7, "G1"),
        (MAIN_PID, 2, 3, "M1"),
    ]


def test_usb_bot_uasp_alt_switch_and_kernel_reattach(monkeypatch: pytest.MonkeyPatch) -> None:
    ep_in = _FakeEndpoint(0x81)
    ep_out = _FakeEndpoint(0x02)
    uasp_intf = _FakeInterface(intf_num=0, alt=1, proto=0x62)
    bot_intf = _FakeInterface(intf_num=0, alt=0, proto=MSC_PROTOCOL_BOT, ep_in=ep_in, ep_out=ep_out)
    dev = _FakeDevice(interfaces=[uasp_intf, bot_intf], kernel_active=True)
    calls = _patch_usb(monkeypatch, {MAIN_PID: [dev]})

    with UsbBotTransport() as bot:
        assert bot.intf_num == 0
        assert dev.detached == [0]
        assert dev.alt_calls == [(0, 0)]
        assert len(calls["claimed"]) == 1

    assert len(calls["released"]) == 1
    assert dev.attached == [0]
    assert calls["disposed"] == [dev]


def test_usb_bot_alt_switch_nonzero_error_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    bot_intf = _FakeInterface(intf_num=0, alt=2, proto=MSC_PROTOCOL_BOT)
    dev = _FakeDevice(
        interfaces=[bot_intf],
        alt_error=usb.core.USBError("boom"),
    )
    _patch_usb(monkeypatch, {MAIN_PID: [dev]})

    with pytest.raises(usb.core.USBError, match="boom"), UsbBotTransport():
        pass


def test_usb_bot_no_bot_interface(monkeypatch: pytest.MonkeyPatch) -> None:
    uasp_only = _FakeInterface(intf_num=0, alt=1, proto=0x62)
    dev = _FakeDevice(interfaces=[uasp_only])
    _patch_usb(monkeypatch, {MAIN_PID: [dev]})

    with pytest.raises(RuntimeError, match="No BOT Mass Storage interface"), UsbBotTransport():
        pass


def test_usb_bot_data_in_residue_and_data_out(monkeypatch: pytest.MonkeyPatch) -> None:
    ep_in = _FakeEndpoint(
        0x81,
        read_queue=[
            b"ABCDEFGH",
            _make_csw(1, residue=4, status=CSW_STATUS_PASSED),
            _make_csw(2, residue=0, status=CSW_STATUS_PASSED),
        ],
    )
    ep_out = _FakeEndpoint(0x02)
    dev = _FakeDevice(interfaces=[_FakeInterface(ep_in=ep_in, ep_out=ep_out)])
    _patch_usb(monkeypatch, {MAIN_PID: [dev]})

    with UsbBotTransport() as bot:
        st, sense, data = bot.scsi(build_cdb(0xE2, 0x92, 0, 8), data_in=8)
        assert (st, sense, data) == (SCSI_GOOD, b"", b"ABCD")

        st2, sense2, data2 = bot.scsi(build_cdb(0xE3, 0x30, 0, 1), data_out=b"\x00")
        assert (st2, sense2, data2) == (SCSI_GOOD, b"", b"")
        assert ep_out.written[-1] == b"\x00"


def test_usb_bot_stall_recovery_in_out_and_csw(monkeypatch: pytest.MonkeyPatch) -> None:
    stall = usb.core.USBError("stall", errno=errno.EPIPE)
    ep_in = _FakeEndpoint(
        0x81,
        read_queue=[
            stall,  # data-in stall
            stall,  # CSW stall
            _make_csw(1, status=CSW_STATUS_PASSED),
            _make_csw(2, status=CSW_STATUS_PASSED),
        ],
    )
    ep_out = _FakeEndpoint(0x02)
    dev = _FakeDevice(interfaces=[_FakeInterface(ep_in=ep_in, ep_out=ep_out)])
    _patch_usb(monkeypatch, {MAIN_PID: [dev]})

    with UsbBotTransport() as bot:
        st, _, data = bot.scsi(build_cdb(0xE2, 0x92, 0, 4), data_in=4)
        assert (st, data) == (SCSI_GOOD, b"")
        assert dev.cleared_halts == [0x81, 0x81]

        # Stall on data-out
        ep_out.write_exc = None
        orig_write = ep_out.write
        seen = {"count": 0}

        def stall_on_payload(payload: bytes, timeout: int = 0) -> int:
            seen["count"] += 1
            if seen["count"] == 2:
                raise stall
            return orig_write(payload, timeout=timeout)

        monkeypatch.setattr(ep_out, "write", stall_on_payload)
        st2, _, _ = bot.scsi(build_cdb(0xE3, 0x30, 0, 1), data_out=b"\x00")
        assert st2 == SCSI_GOOD
        assert 0x02 in dev.cleared_halts


def test_usb_bot_auto_request_sense(monkeypatch: pytest.MonkeyPatch) -> None:
    sense_pkt = bytearray(18)
    sense_pkt[0] = 0x70
    sense_pkt[2] = 0x05
    sense_pkt[12] = 0x24
    ep_in = _FakeEndpoint(
        0x81,
        read_queue=[
            b"\x00",  # data-in byte before CSW
            _make_csw(1, status=CSW_STATUS_FAILED),
            bytes(sense_pkt),
            _make_csw(2, status=CSW_STATUS_PASSED),
        ],
    )
    ep_out = _FakeEndpoint(0x02)
    dev = _FakeDevice(interfaces=[_FakeInterface(ep_in=ep_in, ep_out=ep_out)])
    _patch_usb(monkeypatch, {MAIN_PID: [dev]})

    with UsbBotTransport() as bot:
        st, sense, _ = bot.scsi(build_cdb(0xE2, 0xA6, 0, 1), data_in=1)
        assert st == SCSI_CHECK_CONDITION
        assert sense == bytes(sense_pkt)
        # Second CBW sent must be REQUEST SENSE (0x03)
        assert ep_out.written[1][15] == 0x03


def test_usb_bot_phase_error_triggers_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    ep_in = _FakeEndpoint(0x81, read_queue=[b"\x00", _make_csw(1, status=CSW_STATUS_PHASE_ERROR)])
    ep_out = _FakeEndpoint(0x02)
    dev = _FakeDevice(interfaces=[_FakeInterface(ep_in=ep_in, ep_out=ep_out)])
    _patch_usb(monkeypatch, {MAIN_PID: [dev]})

    with UsbBotTransport() as bot, pytest.raises(RuntimeError, match="Phase Error"):
        bot.scsi(build_cdb(0xE2, 0xA6, 0, 1), data_in=1)

    assert dev.ctrl_calls == [(BOT_RESET_REQ_TYPE, BOT_RESET_REQ, 0, 0)]
    assert dev.cleared_halts == [0x81, 0x02]
