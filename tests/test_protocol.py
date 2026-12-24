"""Unit tests for RTL9210/RTL9210B SPI flash protocol helpers."""

from __future__ import annotations

import struct
import zipfile
import zlib
from pathlib import Path

import pytest

from rtl9210_flasher.config import CONFIG_OFF, CONFIG_SIZE
from rtl9210_flasher.protocol import (
    GOLDEN_REGION,
    MAIN_REGION,
    MISC_REG_BASE_V1,
    MODE_GOLDEN,
    MODE_MAIN,
    MODE_ROM,
    RISC_DUMMY14_OFF,
    SECTOR_SIZE,
    SIG_GOLDEN,
    SIG_MAIN,
    UNCACHED_BIT,
    decode_header,
    decode_jedec_id,
    flash_firmware_image,
    fw_restart,
    fw_write_unlock,
    get_boot_mode,
    get_flash_id,
    get_fw_version,
    inquiry,
    load_firmware_image,
    read_flash,
    read_flash_chunked,
    write_sector_verified,
)


class _MockTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[bytes, int, bytes | None]] = []
        self.flash: dict[int, bytes] = {}
        self.mode_byte: int = 1  # 1=main(2), 2=golden(3), else=ROM(1)
        self.ver_bytes: bytes = bytes([1, 0, 0, 0, 35, 0, 0, 0, 6, 0, 0, 0] + [0] * 8)
        self.flash_id: bytes = bytes([0x13, 0x60, 0x5E, 0x00])
        self.reg_val: bytes = bytes([0x03, 0x00, 0x00, 0x00])
        self.latched_addr: int = 0
        self.corrupt_reads_left: int = 0
        self.write_events: list[int] = []

    def scsi(
        self,
        cdb: bytes,
        data_in: int = 0,
        data_out: bytes | None = None,
        timeout_ms: int = 8000,
    ) -> tuple[int, bytes, bytes]:
        _ = timeout_ms
        self.calls.append((cdb, data_in, data_out))
        op = cdb[0]
        sub = cdb[4]
        addr = int.from_bytes(cdb[8:12], "little")
        length = int.from_bytes(cdb[12:16], "little")

        if op == 0x12:
            inq = bytearray(36)
            inq[8:16] = b"TestVnd "
            inq[16:32] = b"TestBridge      "
            inq[32:36] = b"1.00"
            return 0, b"", bytes(inq)
        if op == 0xE2:
            if sub == 0xA6:
                return 0, b"", bytes([self.mode_byte])
            if sub == 0xA5:
                return 0, b"", self.ver_bytes[:length]
            if sub == 0xC2:
                return 0, b"", self.flash_id[:length]
            if sub == 0xA2:
                return 0, b"", self.reg_val
            if sub == 0x92:
                out = bytearray()
                for off in range(length):
                    cur = addr + off
                    sec = cur & ~(SECTOR_SIZE - 1)
                    sec_data = self.flash.get(sec, b"\xff" * SECTOR_SIZE)
                    out.append(sec_data[cur - sec])
                if length == SECTOR_SIZE and self.corrupt_reads_left > 0:
                    self.corrupt_reads_left -= 1
                    out[10] ^= 0xFF
                return 0, b"", bytes(out)
        if op == 0xE3:
            if sub == 0x10:
                assert data_out is not None
                self.latched_addr = int.from_bytes(data_out, "little")
                return 0, b"", b""
            if sub == 0x11:
                assert addr == 0
                assert data_out is not None
                self.flash[self.latched_addr] = data_out
                self.write_events.append(self.latched_addr)
                return 0, b"", b""
            if sub == 0x23:
                assert data_out is not None
                self.reg_val = data_out
                return 0, b"", b""
            if sub == 0x30:
                return 0, b"", b""
        raise AssertionError(f"Unhandled CDB: {cdb.hex(' ')}")


def _make_firmware_bytes(
    *,
    sig: int = SIG_MAIN,
    version: tuple[int, int, int] = (1, 35, 6),
    build_id: int = 0x040126,
    hdr_len: int = 0x2000,
    pay_len: int = 0x3000,
    pay_dst: int = 0x8C020000,
    hdr_dst: int = 0x8C004000,
) -> bytes:
    payload = bytes((i * 37) & 0xFF for i in range(pay_len))
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    hdr = bytearray(hdr_len)
    struct.pack_into("<I", hdr, 0x00, sig)
    struct.pack_into("<I", hdr, 0x10, crc)
    struct.pack_into("<I", hdr, 0x14, hdr_len)
    struct.pack_into("<I", hdr, 0x18, pay_len)
    struct.pack_into("<III", hdr, 0x1C, hdr_len, pay_dst, pay_len)
    struct.pack_into("<III", hdr, 0x28, 0, hdr_dst, hdr_len)
    struct.pack_into("<III", hdr, 0x4C, *version)
    struct.pack_into("<I", hdr, 0x58, build_id)
    return bytes(hdr) + payload


def test_decode_header_version_offsets_and_kinds() -> None:
    main_hdr = decode_header(_make_firmware_bytes(sig=SIG_MAIN, version=(1, 35, 6), build_id=99))
    assert main_hdr.kind == "main"
    assert main_hdr.version == "1.35.6"
    assert main_hdr.build_id == 99
    assert main_hdr.descriptors[0].dst_addr == 0x8C020000
    assert main_hdr.descriptors[0].uncached_addr == 0xAC020000

    gd_hdr = decode_header(_make_firmware_bytes(sig=SIG_GOLDEN, version=(4, 30, 23)))
    assert gd_hdr.kind == "golden"
    assert gd_hdr.version == "4.30.23"

    unk_hdr = decode_header(_make_firmware_bytes(sig=0x11223344))
    assert unk_hdr.kind == "unknown(0x11223344)"

    with pytest.raises(ValueError, match="Header buffer too short"):
        decode_header(b"\x00" * 16)


def test_load_firmware_image_bin_zip_and_errors(tmp_path: Path) -> None:
    main_raw = _make_firmware_bytes(sig=SIG_MAIN)
    gd_raw = _make_firmware_bytes(sig=SIG_GOLDEN, version=(4, 30, 23))

    bin_path = tmp_path / "main.bin"
    bin_path.write_bytes(main_raw)
    img = load_firmware_image(bin_path, expected_sig=SIG_MAIN)
    assert img.header.version == "1.35.6"

    with pytest.raises(ValueError, match="--member"):
        load_firmware_image(bin_path, member="foo.bin")
    with pytest.raises(ValueError, match="signature"):
        load_firmware_image(bin_path, expected_sig=SIG_GOLDEN)

    bad_crc = bytearray(main_raw)
    bad_crc[-1] ^= 0xFF
    bad_crc_path = tmp_path / "bad_crc.bin"
    bad_crc_path.write_bytes(bytes(bad_crc))
    with pytest.raises(ValueError, match="CRC32 mismatch"):
        load_firmware_image(bad_crc_path)

    bad_sz_path = tmp_path / "bad_sz.bin"
    bad_sz_path.write_bytes(main_raw + b"\x00")
    with pytest.raises(ValueError, match="size"):
        load_firmware_image(bad_sz_path)

    zip_path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("main.bin", main_raw)
        zf.writestr("golden.bin", gd_raw)
        zf.writestr("notes.txt", b"ignored")

    z_main = load_firmware_image(zip_path, expected_sig=SIG_MAIN)
    assert z_main.source.endswith(":main.bin")
    z_gd = load_firmware_image(zip_path, member="golden.bin", expected_sig=SIG_GOLDEN)
    assert z_gd.header.version == "4.30.23"

    with pytest.raises(ValueError, match="Expected exactly 1"):
        load_firmware_image(zip_path)
    with pytest.raises(ValueError, match="not found"):
        load_firmware_image(zip_path, member="missing.bin")


def test_decode_jedec_id() -> None:
    zbit = decode_jedec_id(bytes([0x13, 0x60, 0x5E, 0x00]))
    assert "JEDEC 5e 60 13" in zbit
    assert "Zbit" in zbit
    assert "512 KB" in zbit

    winbond = decode_jedec_id(bytes([0x14, 0x40, 0xEF, 0x00]))
    assert "Winbond" in winbond
    assert "1024 KB" in winbond

    unk = decode_jedec_id(bytes([0x05, 0x11, 0xAA, 0x00]))
    assert "Unknown" in unk
    assert "cap=0x05" in unk

    assert decode_jedec_id(b"\x13\x60") == "13 60"


def test_basic_queries_and_reads() -> None:
    t = _MockTransport()
    assert inquiry(t) == ("TestVnd", "TestBridge", "1.00")
    assert get_fw_version(t)[0] == "1.35.6"
    assert get_flash_id(t) == bytes([0x13, 0x60, 0x5E, 0x00])

    t.mode_byte = 1
    assert get_boot_mode(t) == MODE_MAIN
    t.mode_byte = 2
    assert get_boot_mode(t) == MODE_GOLDEN
    t.mode_byte = 0
    assert get_boot_mode(t) == MODE_ROM

    t.flash[0xAC004000] = bytes(range(256)) * (SECTOR_SIZE // 256)
    assert read_flash(t, 0xAC004000, 16) == bytes(range(16))
    chunked = read_flash_chunked(t, 0xAC004000, 300, chunk_size=128)
    assert len(chunked) == 300


def test_fw_write_unlock_exact_lengths() -> None:
    t = _MockTransport()
    t.mode_byte = 1
    assert fw_write_unlock(t) == MODE_MAIN
    last_cdb = t.calls[-1][0]
    assert (last_cdb[0], last_cdb[4]) == (0xE2, 0x92)
    assert int.from_bytes(last_cdb[8:12], "little") == MAIN_REGION
    assert int.from_bytes(last_cdb[12:16], "little") == 0x60

    t.mode_byte = 2
    assert fw_write_unlock(t) == MODE_GOLDEN
    last_cdb = t.calls[-1][0]
    assert int.from_bytes(last_cdb[8:12], "little") == GOLDEN_REGION
    assert int.from_bytes(last_cdb[12:16], "little") == 0x18


def test_write_sector_verified_addressing_and_retry() -> None:
    t = _MockTransport()
    data = b"\x5a" * SECTOR_SIZE
    t.corrupt_reads_left = 1

    write_sector_verified(t, 0x8C020000, data)
    e3_10 = [c for c in t.calls if c[0][0] == 0xE3 and c[0][4] == 0x10]
    e3_11 = [c for c in t.calls if c[0][0] == 0xE3 and c[0][4] == 0x11]
    assert len(e3_10) == 2
    assert int.from_bytes(e3_10[0][0][8:12], "little") == (0x8C020000 | UNCACHED_BIT)
    assert e3_10[0][2] == (0x8C020000 | UNCACHED_BIT).to_bytes(4, "little")
    assert int.from_bytes(e3_11[0][0][8:12], "little") == 0
    assert t.flash[0xAC020000] == data

    # Exhaust retries
    t.corrupt_reads_left = 5
    with pytest.raises(RuntimeError, match="after 2 attempts"):
        write_sector_verified(t, 0xAC021000, data, retries=2)

    with pytest.raises(ValueError, match="4096 bytes"):
        write_sector_verified(t, 0xAC020000, b"\x00" * 16)
    with pytest.raises(ValueError, match="4 KB aligned"):
        write_sector_verified(t, 0xAC020100, data)


def test_fw_restart_uses_data_out_zero_byte() -> None:
    t = _MockTransport()
    fw_restart(t)

    e3_23 = [c for c in t.calls if c[0][0] == 0xE3 and c[0][4] == 0x23]
    assert len(e3_23) == 1
    assert int.from_bytes(e3_23[0][0][8:12], "little") == MISC_REG_BASE_V1 + RISC_DUMMY14_OFF
    assert e3_23[0][2] == bytes([0x02, 0x00, 0x00, 0x00])  # bit 0 cleared

    e3_30 = t.calls[-1]
    assert (e3_30[0][0], e3_30[0][4]) == (0xE3, 0x30)
    assert e3_30[1] == 0  # data_in MUST be 0
    assert e3_30[2] == b"\x00"  # data_out MUST be 1 byte 0x00


def test_flash_firmware_image_backwards_order_and_config_merge(tmp_path: Path) -> None:
    raw = _make_firmware_bytes(hdr_len=0x2000, pay_len=0x3000)
    path = tmp_path / "fw.bin"
    path.write_bytes(raw)
    img = load_firmware_image(path, expected_sig=SIG_MAIN)
    cfg_block = bytes([0x13, 0x01]) + b"\x00" * (CONFIG_SIZE - 2)

    t = _MockTransport()
    messages: list[str] = []
    flash_firmware_image(t, img, cfg_block, progress=messages.append)

    # Payload written backwards, then header written backwards (0xAC004000 very last)
    assert t.write_events == [
        0xAC022000,
        0xAC021000,
        0xAC020000,
        0xAC005000,
        0xAC004000,
    ]
    # Config merged at offset +0x800 in header sector
    assert t.flash[0xAC004000][CONFIG_OFF : CONFIG_OFF + CONFIG_SIZE] == cfg_block
    assert any("CRC32" in m for m in messages)

    with pytest.raises(ValueError, match="2048-byte"):
        flash_firmware_image(t, img, b"\x00" * 16)
