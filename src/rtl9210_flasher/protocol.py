"""Realtek RTL9210/RTL9210B SPI flash protocol and firmware image helpers."""

from __future__ import annotations

import struct
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .config import CONFIG_OFF, CONFIG_SIZE
from .transport import ScsiTransport, build_cdb, decode_sense

SECTOR_SIZE = 0x1000
HEADER_SIZE = 0x4000
MAIN_REGION = 0xAC004000
GOLDEN_REGION = 0x8C013000
SCRATCH_ADDR = 0xAC008000
PAYLOAD_SHIFT = 0x18000
UNCACHED_BIT = 0x20000000

MISC_REG_BASE_V1 = 0xB3500000
RISC_DUMMY14_OFF = 0xF8

SIG_MAIN = 0x97463136
SIG_GOLDEN = 0x79817981

MODE_ROM = 1
MODE_MAIN = 2
MODE_GOLDEN = 3

JEDEC_MANUFACTURERS: dict[int, str] = {
    0x0B: "XTX",
    0x1C: "Eon",
    0x20: "Micron/XMC",
    0x5E: "Zbit",
    0x68: "Boya",
    0x85: "Puya",
    0xC2: "Macronix",
    0xC8: "GigaDevice",
    0xEF: "Winbond",
}


@dataclass(frozen=True)
class WriteDescriptor:
    """Single region descriptor extracted from firmware header offsets 0x1C..0x33."""

    src_offset: int
    dst_addr: int
    length: int

    @property
    def uncached_addr(self) -> int:
        return self.dst_addr | UNCACHED_BIT


@dataclass(frozen=True)
class FirmwareHeader:
    """Parsed header fields from offset 0x00..0x5F of an RTL9210B image."""

    signature: int
    crc32: int
    header_size: int
    payload_size: int
    descriptors: tuple[WriteDescriptor, WriteDescriptor]
    version: str
    build_id: int

    @property
    def kind(self) -> str:
        if self.signature == SIG_MAIN:
            return "main"
        if self.signature == SIG_GOLDEN:
            return "golden"
        return f"unknown(0x{self.signature:08x})"


@dataclass(frozen=True)
class FirmwareImage:
    """Loaded and CRC-verified RTL9210B main or golden firmware image."""

    source: str
    data: bytes
    header: FirmwareHeader


def decode_header(hdr: bytes) -> FirmwareHeader:
    """Decode the 0x60-byte header at the start of an RTL9210B image or flash."""
    if len(hdr) < 0x60:
        raise ValueError(f"Header buffer too short: {len(hdr)} bytes (need >= 96)")
    sig = int.from_bytes(hdr[0x00:0x04], "little")
    crc = int.from_bytes(hdr[0x10:0x14], "little")
    hdr_sz = int.from_bytes(hdr[0x14:0x18], "little")
    pay_sz = int.from_bytes(hdr[0x18:0x1C], "little")
    src0, dst0, len0 = struct.unpack_from("<III", hdr, 0x1C)
    src1, dst1, len1 = struct.unpack_from("<III", hdr, 0x28)
    # Verified on live hardware (v1.29.11, v4.30.23, v1.35.6):
    # major/minor/build sit at 0x4C/0x50/0x54; 0x58 is the build ID.
    ver_maj = int.from_bytes(hdr[0x4C:0x50], "little")
    ver_min = int.from_bytes(hdr[0x50:0x54], "little")
    ver_bld = int.from_bytes(hdr[0x54:0x58], "little")
    build_id = int.from_bytes(hdr[0x58:0x5C], "little")
    return FirmwareHeader(
        signature=sig,
        crc32=crc,
        header_size=hdr_sz,
        payload_size=pay_sz,
        descriptors=(
            WriteDescriptor(src0, dst0, len0),
            WriteDescriptor(src1, dst1, len1),
        ),
        version=f"{ver_maj}.{ver_min}.{ver_bld}",
        build_id=build_id,
    )


def _select_zip_member(zf: zipfile.ZipFile, member: str | None, expected_sig: int | None) -> str:
    if member is not None:
        if member not in zf.namelist():
            raise ValueError(f"Archive member {member!r} not found")
        return member
    matches: list[str] = []
    for name in zf.namelist():
        if not name.lower().endswith(".bin"):
            continue
        raw = zf.read(name)
        if len(raw) < 0x60:
            continue
        sig = int.from_bytes(raw[0:4], "little")
        if expected_sig is None or sig == expected_sig:
            matches.append(name)
    if len(matches) != 1:
        raise ValueError(
            f"Expected exactly 1 matching .bin in archive, found {len(matches)}: {matches}. "
            "Pass --member explicitly."
        )
    return matches[0]


def load_firmware_image(
    path: Path,
    *,
    member: str | None = None,
    expected_sig: int | None = None,
) -> FirmwareImage:
    """Load a raw .bin or vendor .zip firmware image and verify its CRC32."""
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as zf:
            chosen = _select_zip_member(zf, member, expected_sig)
            data = zf.read(chosen)
            source = f"{path.name}:{chosen}"
    else:
        if member is not None:
            raise ValueError("--member can only be used with .zip archives")
        data = path.read_bytes()
        source = str(path)

    hdr = decode_header(data)
    if expected_sig is not None and hdr.signature != expected_sig:
        raise ValueError(
            f"{source}: signature 0x{hdr.signature:08x} != expected 0x{expected_sig:08x}"
        )
    if hdr.header_size <= 0 or hdr.payload_size <= 0:
        raise ValueError(
            f"{source}: invalid sizes hdr=0x{hdr.header_size:x} payload=0x{hdr.payload_size:x}"
        )
    expected_total = hdr.header_size + hdr.payload_size
    if len(data) != expected_total:
        raise ValueError(f"{source}: size 0x{len(data):x} != header+payload 0x{expected_total:x}")
    calc_crc = zlib.crc32(data[hdr.header_size : expected_total]) & 0xFFFFFFFF
    if calc_crc != hdr.crc32:
        raise ValueError(
            f"{source}: CRC32 mismatch (computed=0x{calc_crc:08x}, stored=0x{hdr.crc32:08x})"
        )
    return FirmwareImage(source=source, data=data, header=hdr)


def decode_jedec_id(raw: bytes) -> str:
    """Decode E2/0xC2 flash ID (returned LE32: [capacity, type, mfr, 0x00])."""
    if len(raw) < 3:
        return raw.hex(" ")
    cap_id, mem_type, mfr_id = raw[0], raw[1], raw[2]
    mfr = JEDEC_MANUFACTURERS.get(mfr_id, "Unknown")
    size_str = f"{(1 << cap_id) // 1024} KB" if 16 <= cap_id <= 26 else f"cap=0x{cap_id:02x}"
    return (
        f"raw={raw.hex(' ')} -> JEDEC {mfr_id:02x} {mem_type:02x} {cap_id:02x} "
        f"({mfr}, type=0x{mem_type:02x}, {size_str})"
    )


def inquiry(transport: ScsiTransport) -> tuple[str, str, str]:
    """Send standard SCSI INQUIRY (0x12) and return (vendor, product, rev)."""
    st, sense, data = transport.scsi(bytes([0x12, 0, 0, 0, 36, 0]), data_in=36)
    if st != 0 or len(data) < 36:
        raise RuntimeError(f"INQUIRY failed: status=0x{st:02x} {decode_sense(sense)}")
    vnd = data[8:16].decode("ascii", errors="replace").strip()
    prd = data[16:32].decode("ascii", errors="replace").strip()
    rev = data[32:36].decode("ascii", errors="replace").strip()
    return vnd, prd, rev


def get_boot_mode(transport: ScsiTransport) -> int:
    """Query active boot mode via E2/0xA6 (len MUST be exactly 1)."""
    st, sense, data = transport.scsi(build_cdb(0xE2, 0xA6, 0, 1), data_in=1, timeout_ms=5000)
    if st != 0 or not data:
        raise RuntimeError(f"E2/0xA6 get_boot_mode failed: status=0x{st:02x} {decode_sense(sense)}")
    if data[0] == 1:
        return MODE_MAIN
    if data[0] == 2:
        return MODE_GOLDEN
    return MODE_ROM


def get_fw_version(transport: ScsiTransport) -> tuple[str, bytes]:
    """Query active firmware version via E2/0xA5 (20 bytes)."""
    st, sense, data = transport.scsi(build_cdb(0xE2, 0xA5, 0, 20), data_in=20, timeout_ms=5000)
    if st != 0 or len(data) < 12:
        raise RuntimeError(
            f"E2/0xA5 get_fw_version failed: status=0x{st:02x} {decode_sense(sense)}"
        )
    return f"{data[0]}.{data[4]}.{data[8]}", data


def get_flash_id(transport: ScsiTransport) -> bytes:
    """Query SPI flash JEDEC ID via E2/0xC2 (4 bytes, LE order)."""
    st, sense, data = transport.scsi(build_cdb(0xE2, 0xC2, 0, 4), data_in=4, timeout_ms=5000)
    if st != 0:
        raise RuntimeError(f"E2/0xC2 get_flash_id failed: status=0x{st:02x} {decode_sense(sense)}")
    return data


def read_flash(
    transport: ScsiTransport,
    addr: int,
    length: int,
    timeout_ms: int = 8000,
) -> bytes:
    """Read SPI flash via E2/0x92."""
    st, sense, data = transport.scsi(
        build_cdb(0xE2, 0x92, addr, length),
        data_in=length,
        timeout_ms=timeout_ms,
    )
    if st != 0:
        raise RuntimeError(
            f"read 0x{addr:08x}+0x{length:x} failed: status=0x{st:02x} {decode_sense(sense)}"
        )
    if len(data) != length:
        raise RuntimeError(f"short read 0x{addr:08x}: got {len(data)} of {length} bytes")
    return data


def read_flash_chunked(
    transport: ScsiTransport,
    addr: int,
    size: int,
    chunk_size: int = SECTOR_SIZE,
    timeout_ms: int = 8000,
) -> bytes:
    """Read a flash range in chunk_size increments."""
    buf = bytearray()
    for off in range(0, size, chunk_size):
        ln = min(chunk_size, size - off)
        buf.extend(read_flash(transport, addr + off, ln, timeout_ms=timeout_ms))
    return bytes(buf)


def fw_write_unlock(transport: ScsiTransport) -> int:
    """Perform the exact-length header read that unlocks opcode 0xE3 writes.

    - Mode 2 (main): read 0x60 bytes from 0xAC004000
    - Mode 1/3 (ROM/golden): read 0x18 bytes from 0x8C013000
    """
    mode = get_boot_mode(transport)
    addr, ln = (MAIN_REGION, 0x60) if mode == MODE_MAIN else (GOLDEN_REGION, 0x18)
    read_flash(transport, addr, ln, timeout_ms=8000)
    return mode


def write_sector_verified(
    transport: ScsiTransport,
    addr: int,
    data: bytes,
    retries: int = 3,
) -> None:
    """Write a single 4 KB sector using unlock -> E3/0x10 -> E3/0x11(addr=0) + readback."""
    if len(data) != SECTOR_SIZE:
        raise ValueError(f"Expected {SECTOR_SIZE} bytes, got {len(data)}")
    if addr & (SECTOR_SIZE - 1):
        raise ValueError(f"Address 0x{addr:08x} is not 4 KB aligned")

    uaddr = addr | UNCACHED_BIT
    last_err = ""
    for attempt in range(1, retries + 1):
        fw_write_unlock(transport)
        st, sense, _ = transport.scsi(
            build_cdb(0xE3, 0x10, uaddr, 4),
            data_out=uaddr.to_bytes(4, "little"),
            timeout_ms=15000,
        )
        if st != 0:
            last_err = f"E3/0x10 addr=0x{uaddr:08x} status=0x{st:02x} {decode_sense(sense)}"
            continue

        # CDB[8:12] must be 0 on E3/0x11; E3/0x10 already latched the address.
        st, sense, _ = transport.scsi(
            build_cdb(0xE3, 0x11, 0, SECTOR_SIZE),
            data_out=data,
            timeout_ms=60000,
        )
        if st != 0:
            last_err = f"E3/0x11 addr=0x{uaddr:08x} status=0x{st:02x} {decode_sense(sense)}"
            continue

        readback = read_flash(transport, uaddr, SECTOR_SIZE, timeout_ms=10000)
        if readback == data:
            return
        ndiff = sum(1 for a, b in zip(readback, data, strict=True) if a != b)
        first = next(i for i, (a, b) in enumerate(zip(readback, data, strict=True)) if a != b)
        last_err = (
            f"readback mismatch @ 0x{uaddr:08x} (attempt {attempt}/{retries}): "
            f"{ndiff} byte(s) differ (first +0x{first:03x}: got 0x{readback[first]:02x}, "
            f"want 0x{data[first]:02x})"
        )
    raise RuntimeError(f"Failed writing sector 0x{uaddr:08x} after {retries} attempts: {last_err}")


def fw_restart(transport: ScsiTransport) -> tuple[int, bytes, bytes]:
    """Clear risc_dummy14 bit 0 (best-effort) and issue E3/0x30 DATA-OUT restart."""
    fw_write_unlock(transport)
    reg_addr = MISC_REG_BASE_V1 + RISC_DUMMY14_OFF
    st, _, reg = transport.scsi(build_cdb(0xE2, 0xA2, reg_addr, 4), data_in=4, timeout_ms=5000)
    if st == 0 and len(reg) == 4:
        new_reg = bytes([reg[0] & 0xFE, reg[1], reg[2], reg[3]])
        transport.scsi(
            build_cdb(0xE3, 0x23, reg_addr, 4),
            data_out=new_reg,
            timeout_ms=5000,
        )
    # Verified by disassembling UTHSB_MPtool_Lite (FUN_00c22500) and live testing:
    # all 0xE3 commands, including E3/0x30, use DATA-OUT (1 byte 0x00).
    return transport.scsi(build_cdb(0xE3, 0x30, 0, 1), data_out=b"\x00", timeout_ms=5000)


def flash_firmware_image(
    transport: ScsiTransport,
    image: FirmwareImage,
    config_block: bytes,
    *,
    progress: Callable[[str], None] | None = None,
) -> None:
    """Write a verified RTL9210B firmware image using backwards descriptor ordering.

    Writes the payload descriptor first (end -> start) and verifies its full CRC32
    before writing the header+config descriptor (end -> start, so the signature at
    0xAC004000 is committed very last).
    """
    if len(config_block) != CONFIG_SIZE:
        raise ValueError(f"Expected {CONFIG_SIZE}-byte config block, got {len(config_block)}")

    payload_desc, header_desc = image.header.descriptors
    if (
        payload_desc.length % SECTOR_SIZE != 0
        or header_desc.length % SECTOR_SIZE != 0
        or payload_desc.dst_addr % SECTOR_SIZE != 0
        or header_desc.dst_addr % SECTOR_SIZE != 0
    ):
        raise ValueError("Firmware write descriptors must be 4 KB aligned")

    def emit(msg: str) -> None:
        if progress is not None:
            progress(msg)

    # 1. Payload backwards
    pay_base = payload_desc.uncached_addr
    pay_src = payload_desc.src_offset
    pay_len = payload_desc.length
    total_pay_sectors = pay_len // SECTOR_SIZE
    emit(f"Writing payload: 0x{pay_base + pay_len - SECTOR_SIZE:08x} -> 0x{pay_base:08x}")
    for idx, off in enumerate(range(pay_len - SECTOR_SIZE, -1, -SECTOR_SIZE), start=1):
        chunk = image.data[pay_src + off : pay_src + off + SECTOR_SIZE]
        write_sector_verified(transport, pay_base + off, chunk)
        if idx == 1 or idx == total_pay_sectors or idx % 16 == 0:
            emit(f"  payload {idx}/{total_pay_sectors} sectors verified")

    # 2. Full payload CRC32 + byte-exact verify before touching the header
    pay_back = read_flash_chunked(transport, pay_base, pay_len)
    pay_crc = zlib.crc32(pay_back) & 0xFFFFFFFF
    expected_payload = image.data[pay_src : pay_src + pay_len]
    if pay_crc != image.header.crc32 or pay_back != expected_payload:
        raise RuntimeError(
            f"Payload verification failed before header write: "
            f"CRC32=0x{pay_crc:08x} (expected 0x{image.header.crc32:08x})"
        )
    emit(f"  full payload CRC32 0x{pay_crc:08x} verified")

    # 3. Header + merged 0x800-byte config backwards (0xAC004000 written LAST)
    hdr_base = header_desc.uncached_addr
    hdr_src = header_desc.src_offset
    hdr_len = header_desc.length
    if hdr_len < CONFIG_OFF + CONFIG_SIZE:
        raise ValueError(f"Header descriptor too small to hold config: 0x{hdr_len:x}")
    merged = bytearray(image.data[hdr_src : hdr_src + hdr_len])
    merged[CONFIG_OFF : CONFIG_OFF + CONFIG_SIZE] = config_block
    merged_bytes = bytes(merged)

    emit(f"Writing header+config: 0x{hdr_base + hdr_len - SECTOR_SIZE:08x} -> 0x{hdr_base:08x}")
    for off in range(hdr_len - SECTOR_SIZE, -1, -SECTOR_SIZE):
        write_sector_verified(transport, hdr_base + off, merged_bytes[off : off + SECTOR_SIZE])
        emit(f"  header sector 0x{hdr_base + off:08x} verified")

    hdr_back = read_flash_chunked(transport, hdr_base, hdr_len)
    if hdr_back != merged_bytes:
        raise RuntimeError("Header+config readback mismatch after write")
    emit("  full header+config verified")
