"""Unit tests for the rtl9210-flasher CLI."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path
from typing import Any

import pytest

from rtl9210_flasher import cli
from rtl9210_flasher.config import CONFIG_OFF, CONFIG_SIZE
from rtl9210_flasher.protocol import (
    MODE_GOLDEN,
    MODE_MAIN,
    SCRATCH_ADDR,
    SECTOR_SIZE,
    SIG_GOLDEN,
    SIG_MAIN,
)
from rtl9210_flasher.transport import GOLDEN_PID, MAIN_PID, RTL9210_VID, UsbDeviceInfo


class _FakeBot:
    def __init__(self, *, mode: int = MODE_MAIN, pid: int = MAIN_PID) -> None:
        self.mode = mode
        self.info = UsbDeviceInfo(
            vid=RTL9210_VID,
            pid=pid,
            bus=2,
            address=4,
            bcd_device=0x2306,
            manufacturer="TestMfr",
            product="TestProd",
            serial="SER123",
        )
        self.flash: dict[int, bytes] = {}
        self.cfg_written: bytes | None = None
        self.restarted = False
        self.flashed_image: Any = None
        self.flashed_cfg: bytes | None = None

    def __enter__(self) -> _FakeBot:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        _ = (exc_type, exc_val, exc_tb)

    def scsi(
        self,
        cdb: bytes,
        data_in: int = 0,
        data_out: bytes | None = None,
        timeout_ms: int = 8000,
    ) -> tuple[int, bytes, bytes]:
        _ = (cdb, data_in, data_out, timeout_ms)
        return 0, b"", b"\x01"


def _make_fw_file(
    tmp_path: Path,
    name: str,
    *,
    sig: int = SIG_MAIN,
    version: tuple[int, int, int] = (1, 35, 6),
    hdr_len: int = 0x2000,
    pay_len: int = 0x2000,
) -> Path:
    payload = b"\xab" * pay_len
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    hdr = bytearray(hdr_len)
    struct.pack_into("<I", hdr, 0x00, sig)
    struct.pack_into("<I", hdr, 0x10, crc)
    struct.pack_into("<I", hdr, 0x14, hdr_len)
    struct.pack_into("<I", hdr, 0x18, pay_len)
    struct.pack_into("<III", hdr, 0x1C, hdr_len, 0x8C020000, pay_len)
    struct.pack_into("<III", hdr, 0x28, 0, 0x8C004000, hdr_len)
    struct.pack_into("<III", hdr, 0x4C, *version)
    p = tmp_path / name
    p.write_bytes(bytes(hdr) + payload)
    return p


def _install_fake_cli_env(
    monkeypatch: pytest.MonkeyPatch,
    bot: _FakeBot,
    *,
    hdr_blob: bytes | None = None,
    payload: bytes | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {"reenum_calls": [], "writes": []}
    default_hdr = bytearray(0x4000)
    struct.pack_into("<I", default_hdr, 0x00, SIG_MAIN)
    pay = payload if payload is not None else (b"\xab" * 0x2000)
    struct.pack_into("<I", default_hdr, 0x10, zlib.crc32(pay) & 0xFFFFFFFF)
    struct.pack_into("<I", default_hdr, 0x14, 0x4000)
    struct.pack_into("<I", default_hdr, 0x18, len(pay))
    struct.pack_into("<III", default_hdr, 0x4C, 1, 35, 6)
    default_hdr[CONFIG_OFF : CONFIG_OFF + 2] = bytes([0x13, 0x00])
    hdr_bytes = hdr_blob if hdr_blob is not None else bytes(default_hdr)

    def fake_open(args: Any) -> _FakeBot:
        _ = args
        return bot

    def fake_read(t: _FakeBot, addr: int, length: int, timeout_ms: int = 8000) -> bytes:
        _ = timeout_ms
        if addr in t.flash and len(t.flash[addr]) >= length:
            return t.flash[addr][:length]
        if 0xAC004000 <= addr < 0xAC004000 + len(hdr_bytes):
            off = addr - 0xAC004000
            return hdr_bytes[off : off + length]
        if addr == 0xAC020000:
            return pay[:length]
        return b"\xff" * length

    def fake_read_chunked(
        t: _FakeBot, addr: int, size: int, chunk_size: int = SECTOR_SIZE, timeout_ms: int = 8000
    ) -> bytes:
        _ = (chunk_size, timeout_ms)
        return fake_read(t, addr, size)

    def fake_write_sector(t: _FakeBot, addr: int, data: bytes, retries: int = 3) -> None:
        _ = retries
        t.flash[addr] = data
        state["writes"].append((addr, data))

    def fake_flash_image(t: _FakeBot, img: Any, cfg: bytes, *, progress: Any = None) -> None:
        t.flashed_image = img
        t.flashed_cfg = cfg
        if progress is not None:
            progress("mock flashed")

    def fake_restart(t: _FakeBot) -> tuple[int, bytes, bytes]:
        t.restarted = True
        return 0, b"", b""

    def fake_wait(
        *,
        pids: tuple[int, ...],
        serial: str | None = None,
        manufacturer: str | None = None,
        timeout_sec: float = 15.0,
    ) -> tuple[bool, int | None, str | None]:
        _ = timeout_sec
        state["reenum_calls"].append((pids, serial, manufacturer))
        next_mode = MODE_GOLDEN if pids == (GOLDEN_PID,) else MODE_MAIN
        return True, next_mode, "1.35.6"

    monkeypatch.setattr(cli, "_open_transport", fake_open)
    monkeypatch.setattr(cli, "inquiry", lambda _t: ("TestVnd", "TestProd", "1.00"))
    monkeypatch.setattr(cli, "get_fw_version", lambda _t: ("1.35.6", b"\x01\x00\x00\x00"))
    monkeypatch.setattr(cli, "get_boot_mode", lambda t: t.mode)
    monkeypatch.setattr(cli, "get_flash_id", lambda _t: bytes([0x13, 0x60, 0x5E, 0x00]))
    monkeypatch.setattr(cli, "read_flash", fake_read)
    monkeypatch.setattr(cli, "read_flash_chunked", fake_read_chunked)
    monkeypatch.setattr(cli, "write_sector_verified", fake_write_sector)
    monkeypatch.setattr(cli, "flash_firmware_image", fake_flash_image)
    monkeypatch.setattr(cli, "fw_restart", fake_restart)
    monkeypatch.setattr(cli, "_wait_for_reenum", fake_wait)
    return state


def test_cli_list_empty_and_populated(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "list_devices", list)
    assert cli.main(["list"]) == 0
    assert "No RTL9210" in capsys.readouterr().out

    dev = UsbDeviceInfo(RTL9210_VID, GOLDEN_PID, 1, 5, 0xF001, "Realtek", "RTL9200", "0123")
    monkeypatch.setattr(cli, "list_devices", lambda: [dev])
    assert cli.main(["list"]) == 0
    out = capsys.readouterr().out
    assert "0bda:9200 (golden)" in out


def test_cli_info_and_dump(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bot = _FakeBot(mode=MODE_MAIN)
    _install_fake_cli_env(monkeypatch, bot)

    assert cli.main(["info"]) == 0
    out = capsys.readouterr().out
    assert "FW version (A5) : 1.35.6" in out
    assert "Zbit" in out

    out_dir = tmp_path / "bk"
    assert cli.main(["dump", "--out-dir", str(out_dir)]) == 0
    assert (out_dir / "header_cfg_0xAC004000.bin").exists()
    assert (out_dir / "payload_0xac020000.bin").exists()
    assert (out_dir / "golden_0x8C013000.bin").exists()
    assert "MATCH" in capsys.readouterr().out


def test_cli_write_test(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = _FakeBot(mode=MODE_MAIN)
    state = _install_fake_cli_env(monkeypatch, bot)

    assert cli.main(["write-test"]) == 0
    assert state["writes"] == []

    assert cli.main(["write-test", "--apply", "--restore"]) == 0
    assert len(state["writes"]) == 3
    assert bot.flash[SCRATCH_ADDR] == b"\xff" * SECTOR_SIZE

    bot.flash[SCRATCH_ADDR] = b"\x00" * SECTOR_SIZE
    assert cli.main(["write-test"]) == 1


def test_cli_set_and_restore_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bot = _FakeBot(mode=MODE_MAIN)
    state = _install_fake_cli_env(monkeypatch, bot)

    assert cli.main(["set-config", "--set", "ASPMDIS=0x01"]) == 0
    assert state["writes"] == []

    assert cli.main(["set-config", "--set", "ASPMDIS=0x01", "--apply"]) == 1
    assert state["writes"] == []

    assert cli.main(["set-config", "--set", "ASPMDIS=0x01", "--apply", "--yes"]) == 0
    assert len(state["writes"]) == 1

    cfg_src = tmp_path / "cfg.bin"
    cfg_src.write_bytes(bytes([0x13, 0x01]) + b"\x00" * (CONFIG_SIZE - 2))
    assert cli.main(["restore-config", "--src", str(cfg_src)]) == 0
    assert cli.main(["restore-config", "--src", str(cfg_src), "--apply", "--yes"]) == 0
    assert len(state["writes"]) == 2


def test_cli_flash_golden_and_main(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    gd_path = _make_fw_file(tmp_path, "gd.bin", sig=SIG_GOLDEN, version=(4, 30, 23))
    main_path = _make_fw_file(tmp_path, "main.bin", sig=SIG_MAIN, version=(1, 35, 6))

    # flash-golden refuses mode 3
    bot_gd = _FakeBot(mode=MODE_GOLDEN, pid=GOLDEN_PID)
    _install_fake_cli_env(monkeypatch, bot_gd)
    assert cli.main(["flash-golden", "--image", str(gd_path)]) == 1

    # flash-golden dry-run and apply in mode 2
    bot_main = _FakeBot(mode=MODE_MAIN, pid=MAIN_PID)
    _install_fake_cli_env(monkeypatch, bot_main)
    assert cli.main(["flash-golden", "--image", str(gd_path)]) == 0
    assert bot_main.flashed_image is None
    assert cli.main(["flash-golden", "--image", str(gd_path), "--apply", "--yes"]) == 0
    assert bot_main.flashed_image is not None
    assert bot_main.restarted is True

    # flash-main refuses mode 2
    assert cli.main(["flash-main", "--image", str(main_path)]) == 1

    # flash-main dry-run and apply in mode 3 with serial/mfr passed to _wait_for_reenum
    bot_gd2 = _FakeBot(mode=MODE_GOLDEN, pid=GOLDEN_PID)
    state = _install_fake_cli_env(monkeypatch, bot_gd2)
    assert cli.main(["flash-main", "--image", str(main_path), "--set", "ASPMDIS=0x01"]) == 0
    assert (
        cli.main(
            [
                "--serial",
                "SER123",
                "--mfr",
                "TestMfr",
                "flash-main",
                "--image",
                str(main_path),
                "--set",
                "ASPMDIS=0x01",
                "--apply",
                "--yes",
            ]
        )
        == 0
    )
    assert state["reenum_calls"] == [((MAIN_PID,), "SER123", "TestMfr")]
    assert bot_gd2.flashed_cfg is not None
    assert bot_gd2.flashed_cfg[:2] == bytes([0x13, 0x01])


def test_cli_restart_and_verify(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    bot = _FakeBot(mode=MODE_MAIN)
    _install_fake_cli_env(monkeypatch, bot, payload=b"\xab" * 0x2000)

    assert cli.main(["restart"]) == 0
    assert bot.restarted is True

    main_path = _make_fw_file(tmp_path, "main.bin", sig=SIG_MAIN, pay_len=0x2000)
    assert cli.main(["verify", "--image", str(main_path)]) == 0

    _install_fake_cli_env(monkeypatch, bot, payload=b"\xcd" * 0x2000)
    assert cli.main(["verify", "--image", str(main_path)]) == 1
