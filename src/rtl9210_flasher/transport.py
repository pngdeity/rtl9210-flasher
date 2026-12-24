"""USB Bulk-Only Transport (BOT) SCSI pass-through for Realtek RTL9210/RTL9210B.

Wraps standard and vendor-specific SCSI CDBs in 31-byte USB BOT Command Block
Wrappers (CBWs) directly over libusb via pyusb. With a device-scoped udev rule
matching 0bda:9210 (main) and 0bda:9200 (golden/recovery), no root privileges
or CAP_SYS_RAWIO are required.
"""

from __future__ import annotations

import errno
import struct
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Protocol

import usb.core
import usb.util

RTL9210_VID = 0x0BDA
MAIN_PID = 0x9210
GOLDEN_PID = 0x9200
DEFAULT_PIDS: tuple[int, ...] = (MAIN_PID, GOLDEN_PID)

CBW_SIGNATURE = 0x43425355  # "USBC"
CSW_SIGNATURE = 0x53425355  # "USBS"
CBW_FLAG_DATA_IN = 0x80
CBW_FLAG_DATA_OUT = 0x00

MSC_CLASS = 0x08
MSC_SUBCLASS_SCSI = 0x06
MSC_PROTOCOL_BOT = 0x50

BOT_RESET_REQ_TYPE = 0x21
BOT_RESET_REQ = 0xFF

SCSI_GOOD = 0x00
SCSI_CHECK_CONDITION = 0x02
CSW_STATUS_PASSED = 0
CSW_STATUS_FAILED = 1
CSW_STATUS_PHASE_ERROR = 2


class ScsiTransport(Protocol):
    """Minimal SCSI transport interface used by protocol helpers."""

    def scsi(
        self,
        cdb: bytes,
        data_in: int = 0,
        data_out: bytes | None = None,
        timeout_ms: int = 8000,
    ) -> tuple[int, bytes, bytes]:
        """Issue a SCSI command and return (status, sense_bytes, data_in_bytes)."""
        ...


@dataclass(frozen=True)
class UsbDeviceInfo:
    """Metadata describing a discovered RTL9210/RTL9200 USB bridge."""

    vid: int
    pid: int
    bus: int
    address: int
    bcd_device: int
    manufacturer: str
    product: str
    serial: str


def build_cdb(op: int, sub: int, addr: int = 0, length: int = 0) -> bytes:
    """Encode a 16-byte Realtek vendor SCSI CDB (little-endian fields)."""
    cdb = bytearray(16)
    cdb[0] = op & 0xFF
    cdb[4] = sub & 0xFF
    cdb[8:12] = (addr & 0xFFFFFFFF).to_bytes(4, "little")
    cdb[12:16] = (length & 0xFFFFFFFF).to_bytes(4, "little")
    return bytes(cdb)


def decode_sense(sense: bytes) -> str:
    """Format fixed-format SCSI sense data for error messages."""
    if not sense:
        return "<no sense>"
    resp = sense[0] & 0x7F
    if resp in (0x70, 0x71) and len(sense) >= 14:
        sk = sense[2] & 0x0F
        asc = sense[12]
        ascq = sense[13]
        return f"resp=0x{sense[0]:02x} key=0x{sk:02x} ASC=0x{asc:02x} ASCQ=0x{ascq:02x}"
    return sense.hex(" ")


def pack_cbw(tag: int, cdb: bytes, data_in: int = 0, data_out_len: int = 0) -> bytes:
    """Build a 31-byte USB BOT Command Block Wrapper (CBW)."""
    if data_in and data_out_len:
        raise ValueError("Choose either data_in or data_out, not both")
    if not (1 <= len(cdb) <= 16):
        raise ValueError(f"CDB length must be 1..16 bytes, got {len(cdb)}")
    xfer_len = data_in if data_in else data_out_len
    flags = CBW_FLAG_DATA_IN if data_in else CBW_FLAG_DATA_OUT
    return struct.pack(
        "<IIIBBB",
        CBW_SIGNATURE,
        tag & 0xFFFFFFFF,
        xfer_len & 0xFFFFFFFF,
        flags,
        0,  # LUN 0
        len(cdb),
    ) + cdb.ljust(16, b"\x00")


def unpack_csw(raw: bytes, expected_tag: int) -> tuple[int, int]:
    """Parse and validate a 13-byte USB BOT CSW. Returns (residue, status)."""
    if len(raw) != 13:
        raise RuntimeError(f"Short CSW read: {len(raw)} bytes ({raw.hex()})")
    sig, tag, residue, status = struct.unpack("<IIIB", raw)
    if sig != CSW_SIGNATURE:
        raise RuntimeError(f"Invalid CSW signature: 0x{sig:08x} (expected 0x{CSW_SIGNATURE:08x})")
    if tag != (expected_tag & 0xFFFFFFFF):
        raise RuntimeError(
            f"CSW tag mismatch: got 0x{tag:08x}, expected 0x{expected_tag & 0xFFFFFFFF:08x}"
        )
    return int(residue), int(status)


def _safe_str_attr(dev: Any, attr: str) -> str:
    try:
        val = getattr(dev, attr)
        return str(val) if val is not None else ""
    except Exception:
        return ""


def _read_device_info(dev: Any) -> UsbDeviceInfo:
    return UsbDeviceInfo(
        vid=int(dev.idVendor),
        pid=int(dev.idProduct),
        bus=int(dev.bus),
        address=int(dev.address),
        bcd_device=int(dev.bcdDevice),
        manufacturer=_safe_str_attr(dev, "manufacturer"),
        product=_safe_str_attr(dev, "product"),
        serial=_safe_str_attr(dev, "serial_number"),
    )


def list_devices(
    vid: int = RTL9210_VID,
    pids: Sequence[int] = DEFAULT_PIDS,
) -> list[UsbDeviceInfo]:
    """Enumerate all connected Realtek bridge devices matching VID and PIDs."""
    found: list[UsbDeviceInfo] = []
    for pid in pids:
        for dev in usb.core.find(find_all=True, idVendor=vid, idProduct=pid):
            found.append(_read_device_info(dev))
    found.sort(key=lambda d: (d.bus, d.address, d.pid))
    return found


def select_device(
    candidates: Sequence[Any],
    *,
    vid: int = RTL9210_VID,
    pids: Sequence[int] = DEFAULT_PIDS,
    bus: int | None = None,
    address: int | None = None,
    serial: str | None = None,
    manufacturer: str | None = None,
) -> Any:
    """Filter candidate USB devices and require a single unambiguous match."""
    matches: list[Any] = []
    for dev in candidates:
        if bus is not None and int(dev.bus) != bus:
            continue
        if address is not None and int(dev.address) != address:
            continue
        if serial is not None and _safe_str_attr(dev, "serial_number") != serial:
            continue
        if manufacturer is not None and _safe_str_attr(dev, "manufacturer") != manufacturer:
            continue
        matches.append(dev)

    if not matches:
        pid_list = ", ".join(f"0x{p:04x}" for p in pids)
        raise RuntimeError(
            f"No USB device {vid:04x}:[{pid_list}] matched filter "
            f"(bus={bus}, address={address}, serial={serial!r}, manufacturer={manufacturer!r}); "
            f"found {len(candidates)} candidate(s)"
        )
    if len(matches) > 1:
        summary = "\n  ".join(
            f"{d.idVendor:04x}:{d.idProduct:04x} bus={d.bus:03d} addr={d.address:03d} "
            f"mfr={_safe_str_attr(d, 'manufacturer')!r} "
            f"serial={_safe_str_attr(d, 'serial_number')!r}"
            for d in matches
        )
        raise RuntimeError(
            f"Ambiguous USB match ({len(matches)} devices). "
            f"Pass --serial, --mfr, --pid, or --bus/--address:\n  {summary}"
        )
    return matches[0]


def _find_bot_interface(cfg: Any) -> Any:
    """Locate the Mass Storage BOT interface (class 08, subclass 06, protocol 50)."""
    for intf in cfg:
        if (
            intf.bInterfaceClass == MSC_CLASS
            and intf.bInterfaceSubClass == MSC_SUBCLASS_SCSI
            and intf.bInterfaceProtocol == MSC_PROTOCOL_BOT
        ):
            return intf
    return None


def _find_bulk_endpoints(intf: Any) -> tuple[Any, Any]:
    ep_in = usb.util.find_descriptor(
        intf,
        custom_match=lambda e: (
            usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK
            and usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN
        ),
    )
    ep_out = usb.util.find_descriptor(
        intf,
        custom_match=lambda e: (
            usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK
            and usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT
        ),
    )
    if ep_in is None or ep_out is None:
        raise RuntimeError("Could not locate Bulk IN/OUT endpoints on BOT interface")
    return ep_in, ep_out


class UsbBotTransport:
    """Context manager speaking SCSI over USB Bulk-Only Transport (BOT)."""

    def __init__(
        self,
        *,
        vid: int = RTL9210_VID,
        pids: Sequence[int] = DEFAULT_PIDS,
        bus: int | None = None,
        address: int | None = None,
        serial: str | None = None,
        manufacturer: str | None = None,
    ) -> None:
        self.vid = vid
        self.pids = tuple(pids)
        self.bus = bus
        self.address = address
        self.serial = serial
        self.manufacturer = manufacturer
        self.dev: Any = None
        self.info: UsbDeviceInfo | None = None
        self.intf_num: int = 0
        self.ep_in: Any = None
        self.ep_out: Any = None
        self._kernel_driver_attached: bool = False
        self._tag: int = 1

    def __enter__(self) -> UsbBotTransport:
        candidates: list[Any] = []
        for pid in self.pids:
            candidates.extend(usb.core.find(find_all=True, idVendor=self.vid, idProduct=pid))
        dev = select_device(
            candidates,
            vid=self.vid,
            pids=self.pids,
            bus=self.bus,
            address=self.address,
            serial=self.serial,
            manufacturer=self.manufacturer,
        )
        self.dev = dev
        self.info = _read_device_info(dev)

        cfg = dev.get_active_configuration()
        target_intf = _find_bot_interface(cfg)
        if target_intf is None:
            raise RuntimeError(
                f"No BOT Mass Storage interface (08/06/50) found on "
                f"{self.info.vid:04x}:{self.info.pid:04x}"
            )

        self.intf_num = int(target_intf.bInterfaceNumber)
        alt_setting = int(target_intf.bAlternateSetting)

        if dev.is_kernel_driver_active(self.intf_num):
            dev.detach_kernel_driver(self.intf_num)
            self._kernel_driver_attached = True

        usb.util.claim_interface(dev, self.intf_num)

        # On USB 3.x the bridge typically enumerates under alt-setting 1 (UASP).
        # Explicitly select the BOT alternate setting before using Bulk endpoints.
        try:
            dev.set_interface_altsetting(
                interface=self.intf_num,
                alternate_setting=alt_setting,
            )
        except usb.core.USBError:
            # Some USB 2.0 single-altsetting descriptors reject SET_INTERFACE.
            if alt_setting != 0:
                raise

        ep_in, ep_out = _find_bulk_endpoints(target_intf)
        self.ep_in = ep_in
        self.ep_out = ep_out
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self.dev is None:
            return
        with suppress(usb.core.USBError):
            usb.util.release_interface(self.dev, self.intf_num)
        if self._kernel_driver_attached:
            with suppress(usb.core.USBError):
                self.dev.attach_kernel_driver(self.intf_num)
            self._kernel_driver_attached = False
        with suppress(usb.core.USBError):
            usb.util.dispose_resources(self.dev)
        self.dev = None

    def _next_tag(self) -> int:
        tag = self._tag
        self._tag = (self._tag + 1) & 0xFFFFFFFF
        if self._tag == 0:
            self._tag = 1
        return tag

    def bot_reset(self, timeout_ms: int = 5000) -> None:
        """Issue USB BOT Bulk-Only Mass Storage Reset and clear endpoint halts."""
        self.dev.ctrl_transfer(
            BOT_RESET_REQ_TYPE,
            BOT_RESET_REQ,
            0,
            self.intf_num,
            timeout=timeout_ms,
        )
        for ep in (self.ep_in, self.ep_out):
            with suppress(usb.core.USBError):
                self.dev.clear_halt(ep.bEndpointAddress)

    def _read_csw(self, expected_tag: int, timeout_ms: int) -> tuple[int, int]:
        try:
            raw = bytes(self.ep_in.read(13, timeout=timeout_ms))
        except usb.core.USBError as exc:
            if exc.errno == errno.EPIPE:
                self.dev.clear_halt(self.ep_in.bEndpointAddress)
                raw = bytes(self.ep_in.read(13, timeout=timeout_ms))
            else:
                raise
        return unpack_csw(raw, expected_tag)

    def _raw_scsi(
        self,
        cdb: bytes,
        data_in: int = 0,
        data_out: bytes | None = None,
        timeout_ms: int = 8000,
    ) -> tuple[int, bytes]:
        tag = self._next_tag()
        cbw = pack_cbw(
            tag,
            cdb,
            data_in=data_in,
            data_out_len=len(data_out) if data_out is not None else 0,
        )
        self.ep_out.write(cbw, timeout=timeout_ms)

        received = bytearray()
        if data_in > 0:
            max_pkt = int(self.ep_in.wMaxPacketSize or 512)
            remaining = data_in
            while remaining > 0:
                try:
                    chunk = bytes(self.ep_in.read(remaining, timeout=timeout_ms))
                except usb.core.USBError as exc:
                    if exc.errno == errno.EPIPE:
                        self.dev.clear_halt(self.ep_in.bEndpointAddress)
                        break
                    raise
                if not chunk:
                    break
                received.extend(chunk)
                remaining -= len(chunk)
                if len(chunk) % max_pkt != 0:
                    break
        elif data_out:
            try:
                self.ep_out.write(data_out, timeout=timeout_ms)
            except usb.core.USBError as exc:
                if exc.errno == errno.EPIPE:
                    self.dev.clear_halt(self.ep_out.bEndpointAddress)
                else:
                    raise

        residue, csw_status = self._read_csw(tag, timeout_ms)
        if csw_status == CSW_STATUS_PHASE_ERROR:
            self.bot_reset(timeout_ms)
            raise RuntimeError(f"USB BOT Phase Error (CSW status=2) for CDB {cdb.hex(' ')}")
        if residue and data_in and len(received) > (data_in - residue):
            del received[data_in - residue :]
        return csw_status, bytes(received)

    def scsi(
        self,
        cdb: bytes,
        data_in: int = 0,
        data_out: bytes | None = None,
        timeout_ms: int = 8000,
    ) -> tuple[int, bytes, bytes]:
        """Send a SCSI command over USB BOT.

        Returns (status, sense_bytes, data_in_bytes):
          0x00 = GOOD (CSW status 0)
          0x02 = CHECK CONDITION (CSW status 1; REQUEST SENSE auto-fetched)
        """
        csw_status, data = self._raw_scsi(
            cdb,
            data_in=data_in,
            data_out=data_out,
            timeout_ms=timeout_ms,
        )
        if csw_status == CSW_STATUS_PASSED:
            return SCSI_GOOD, b"", data
        if csw_status == CSW_STATUS_FAILED and cdb[0] != 0x03:
            sense_cdb = bytes([0x03, 0x00, 0x00, 0x00, 18, 0x00])
            sense_status, sense_bytes = self._raw_scsi(
                sense_cdb,
                data_in=18,
                timeout_ms=timeout_ms,
            )
            return (
                SCSI_CHECK_CONDITION,
                sense_bytes if sense_status == CSW_STATUS_PASSED else b"",
                data,
            )
        return csw_status, b"", data
