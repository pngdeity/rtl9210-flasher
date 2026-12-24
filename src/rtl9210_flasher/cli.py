"""Command-line interface for rtl9210-flasher."""

from __future__ import annotations

import argparse
import hashlib
import sys
import time
import zlib
from pathlib import Path

import usb.core

from .config import (
    CONFIG_OFF,
    CONFIG_SIZE,
    apply_config_overrides,
    format_tlv_value,
    parse_config_tlv,
    parse_set_spec,
)
from .protocol import (
    MAIN_REGION,
    MODE_GOLDEN,
    MODE_MAIN,
    MODE_ROM,
    PAYLOAD_SHIFT,
    SCRATCH_ADDR,
    SECTOR_SIZE,
    SIG_GOLDEN,
    SIG_MAIN,
    decode_header,
    decode_jedec_id,
    flash_firmware_image,
    fw_restart,
    get_boot_mode,
    get_flash_id,
    get_fw_version,
    inquiry,
    load_firmware_image,
    read_flash,
    read_flash_chunked,
    write_sector_verified,
)
from .transport import (
    DEFAULT_PIDS,
    GOLDEN_PID,
    MAIN_PID,
    UsbBotTransport,
    build_cdb,
    decode_sense,
    list_devices,
)

MODE_LABELS: dict[int, str] = {
    MODE_ROM: "ROM/bootloader",
    MODE_MAIN: "main firmware",
    MODE_GOLDEN: "golden/recovery",
}

# Fresh alternating patterns to verify write and 0->1 internal erase.
SCRATCH_P1 = bytes([0xAA, 0x55, 0x0F, 0xF0, 0x33, 0xCC, 0x00, 0xFF])
SCRATCH_P2 = bytes([0x55, 0xAA, 0xF0, 0x0F, 0xCC, 0x33, 0xFF, 0x00])


def _open_transport(args: argparse.Namespace) -> UsbBotTransport:
    pids = (args.pid,) if args.pid is not None else DEFAULT_PIDS
    return UsbBotTransport(
        pids=pids,
        bus=args.bus,
        address=args.address,
        serial=args.serial,
        manufacturer=args.mfr,
    )


def _print_config(cfg: bytes) -> None:
    entries = parse_config_tlv(cfg)
    if not entries:
        print("  <empty>")
        return
    for ent in entries:
        print(f"  +0x{ent.offset:03x} 0x{ent.tag:02x} {ent.name:<24} {format_tlv_value(ent)}")


def _wait_for_reenum(
    *,
    pids: tuple[int, ...],
    serial: str | None = None,
    manufacturer: str | None = None,
    timeout_sec: float = 15.0,
) -> tuple[bool, int | None, str | None]:
    time.sleep(2.0)
    deadline = time.monotonic() + timeout_sec
    last_err = ""
    while time.monotonic() < deadline:
        try:
            with UsbBotTransport(
                pids=pids,
                serial=serial,
                manufacturer=manufacturer,
            ) as bot:
                mode = get_boot_mode(bot)
                ver, _ = get_fw_version(bot)
                info = bot.info
                assert info is not None
                print(
                    f"Re-enumerated: {info.vid:04x}:{info.pid:04x} "
                    f"bus={info.bus:03d} addr={info.address:03d} mode={mode} fw={ver}"
                )
                return True, mode, ver
        except Exception as exc:
            last_err = str(exc)
            time.sleep(0.5)
    print(f"Timed out waiting for re-enumeration: {last_err}")
    for dev in list_devices():
        print(
            f"  visible: {dev.vid:04x}:{dev.pid:04x} bus={dev.bus:03d} "
            f"addr={dev.address:03d} mfr={dev.manufacturer!r} serial={dev.serial!r}"
        )
    return False, None, None


def _cmd_list(_args: argparse.Namespace) -> int:
    devices = list_devices()
    if not devices:
        print("No RTL9210 (0bda:9210) or RTL9200 (0bda:9200) devices found.")
        return 0
    for d in devices:
        role = "golden" if d.pid == GOLDEN_PID else "main"
        print(
            f"{d.vid:04x}:{d.pid:04x} ({role:<6}) bus={d.bus:03d} addr={d.address:03d} "
            f"bcd={d.bcd_device:04x} mfr={d.manufacturer!r} prod={d.product!r} serial={d.serial!r}"
        )
    return 0


def _cmd_info(args: argparse.Namespace) -> int:
    with _open_transport(args) as bot:
        info = bot.info
        assert info is not None
        print(
            f"USB Device      : {info.vid:04x}:{info.pid:04x} bus={info.bus:03d} "
            f"addr={info.address:03d} bcdDevice={info.bcd_device:04x}"
        )
        print(
            f"USB Strings     : mfr={info.manufacturer!r} prod={info.product!r} "
            f"serial={info.serial!r}"
        )
        vnd, prd, rev = inquiry(bot)
        print(f"INQUIRY (0x12)  : vendor={vnd!r} product={prd!r} rev={rev!r}")
        ver, ver_raw = get_fw_version(bot)
        print(f"FW version (A5) : {ver} (raw: {ver_raw.hex(' ')})")
        mode = get_boot_mode(bot)
        print(f"Boot mode (A6)  : {mode} ({MODE_LABELS[mode]})")
        print(f"Flash ID (C2)   : {decode_jedec_id(get_flash_id(bot))}")
        st, sb, dma = bot.scsi(build_cdb(0xE2, 0xCB, 0, 1), data_in=1)
        print(f"DMA flag (CB)   : {dma.hex(' ') if st == 0 else decode_sense(sb)}")
        hdr = decode_header(read_flash(bot, MAIN_REGION, 0x100))
        print(
            f"\nHeader @ 0x{MAIN_REGION:08x}: kind={hdr.kind} ver={hdr.version} "
            f"crc=0x{hdr.crc32:08x} hdr_sz=0x{hdr.header_size:x} pay_sz=0x{hdr.payload_size:x}"
        )
        print(f"\nConfig TLV @ 0x{MAIN_REGION + CONFIG_OFF:08x}:")
        _print_config(read_flash(bot, MAIN_REGION + CONFIG_OFF, 0x200))
    return 0


def _cmd_dump(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    with _open_transport(args) as bot:
        hdr_blob = read_flash_chunked(bot, MAIN_REGION, 0x4000)
        hdr = decode_header(hdr_blob)
        hdr_path = out_dir / "header_cfg_0xAC004000.bin"
        hdr_path.write_bytes(hdr_blob)
        print(
            f"wrote {len(hdr_blob)} bytes -> {hdr_path} "
            f"sha256={hashlib.sha256(hdr_blob).hexdigest()}"
        )

        pay_addr = MAIN_REGION + hdr.header_size + PAYLOAD_SHIFT
        payload = read_flash_chunked(bot, pay_addr, hdr.payload_size)
        pay_path = out_dir / f"payload_0x{pay_addr:08x}.bin"
        pay_path.write_bytes(payload)
        calc_crc = zlib.crc32(payload) & 0xFFFFFFFF
        status = "MATCH" if calc_crc == hdr.crc32 else "MISMATCH"
        print(
            f"wrote {len(payload)} bytes -> {pay_path} "
            f"sha256={hashlib.sha256(payload).hexdigest()} "
            f"(CRC32 0x{calc_crc:08x} vs 0x{hdr.crc32:08x}: {status})"
        )

        golden = read_flash_chunked(bot, 0x8C013000, 0x11000)
        gd_path = out_dir / "golden_0x8C013000.bin"
        gd_path.write_bytes(golden)
        print(f"wrote {len(golden)} bytes -> {gd_path} sha256={hashlib.sha256(golden).hexdigest()}")
    return 0


def _cmd_write_test(args: argparse.Namespace) -> int:
    s1 = SCRATCH_P1 + b"\xff" * (SECTOR_SIZE - len(SCRATCH_P1))
    s2 = SCRATCH_P2 + b"\xff" * (SECTOR_SIZE - len(SCRATCH_P2))
    erased = b"\xff" * SECTOR_SIZE

    with _open_transport(args) as bot:
        before = read_flash(bot, SCRATCH_ADDR, SECTOR_SIZE)
        if before != erased:
            print(
                f"ERROR: scratch sector 0x{SCRATCH_ADDR:08x} is not erased (0xFF); refusing test."
            )
            return 1
        print(f"scratch @ 0x{SCRATCH_ADDR:08x}: erased (all 0xFF)")
        if not args.apply:
            print("DRY RUN — pass --apply to execute two-phase scratch write test.")
            return 0

        write_sector_verified(bot, SCRATCH_ADDR, s1)
        ok1 = read_flash(bot, SCRATCH_ADDR, len(SCRATCH_P1)) == SCRATCH_P1
        print(f"phase1 (write): {'PASS' if ok1 else 'FAIL'}")
        if not ok1:
            return 1

        write_sector_verified(bot, SCRATCH_ADDR, s2)
        ok2 = read_flash(bot, SCRATCH_ADDR, len(SCRATCH_P2)) == SCRATCH_P2
        print(f"phase2 (0->1 erase): {'PASS' if ok2 else 'FAIL'}")
        if not ok2:
            return 1

        if args.restore:
            write_sector_verified(bot, SCRATCH_ADDR, erased)
            ok3 = read_flash(bot, SCRATCH_ADDR, SECTOR_SIZE) == erased
            print(f"restore (0xFF): {'PASS' if ok3 else 'FAIL'}")
            return 0 if ok3 else 1
    return 0


def _check_apply_yes(args: argparse.Namespace) -> bool:
    if not args.apply:
        print("\nDRY RUN — pass --apply --yes to write to flash.")
        return False
    if not args.yes:
        print("\nREFUSED: --apply also requires --yes.")
        return False
    return True


def _cmd_set_config(args: argparse.Namespace) -> int:
    overrides = dict(parse_set_spec(spec) for spec in args.set)
    with _open_transport(args) as bot:
        sector = read_flash(bot, MAIN_REGION, SECTOR_SIZE)
        orig_cfg = sector[CONFIG_OFF : CONFIG_OFF + CONFIG_SIZE]
        new_cfg = apply_config_overrides(orig_cfg, overrides)
        print("Config after overrides:")
        _print_config(new_cfg)
        if not _check_apply_yes(args):
            return 0 if not args.apply else 1
        updated_sector = bytearray(sector)
        updated_sector[CONFIG_OFF : CONFIG_OFF + CONFIG_SIZE] = new_cfg
        write_sector_verified(bot, MAIN_REGION, bytes(updated_sector))
        print("Config updated and verified. Power-cycle or run 'restart' to apply.")
    return 0


def _cmd_restore_config(args: argparse.Namespace) -> int:
    raw = Path(args.src).read_bytes()
    if len(raw) == CONFIG_SIZE:
        want_cfg = raw
    elif len(raw) >= CONFIG_OFF + CONFIG_SIZE:
        want_cfg = raw[CONFIG_OFF : CONFIG_OFF + CONFIG_SIZE]
    else:
        raise ValueError(f"{args.src}: expected >= {CONFIG_SIZE} bytes, got {len(raw)}")
    with _open_transport(args) as bot:
        sector = read_flash(bot, MAIN_REGION, SECTOR_SIZE)
        print("Config to restore:")
        _print_config(want_cfg)
        if not _check_apply_yes(args):
            return 0 if not args.apply else 1
        updated_sector = bytearray(sector)
        updated_sector[CONFIG_OFF : CONFIG_OFF + CONFIG_SIZE] = want_cfg
        write_sector_verified(bot, MAIN_REGION, bytes(updated_sector))
        print("Config restored and verified. Power-cycle or run 'restart' to apply.")
    return 0


def _cmd_flash_golden(args: argparse.Namespace) -> int:
    image = load_firmware_image(Path(args.image), member=args.member, expected_sig=SIG_GOLDEN)
    print(f"Loaded golden image: {image.source} ver={image.header.version}")
    with _open_transport(args) as bot:
        mode = get_boot_mode(bot)
        ver, _ = get_fw_version(bot)
        print(f"Target: mode={mode} ({MODE_LABELS[mode]}) fw={ver}")
        if mode != MODE_MAIN:
            print(f"REFUSED: flash-golden requires boot_mode == {MODE_MAIN} (main), got {mode}.")
            return 1
        cfg_block = read_flash(bot, MAIN_REGION + CONFIG_OFF, CONFIG_SIZE)
        if not _check_apply_yes(args):
            return 0 if not args.apply else 1
        flash_firmware_image(bot, image, cfg_block, progress=print)
        try:
            fw_restart(bot)
        except (usb.core.USBError, RuntimeError) as exc:
            print(f"Restart disconnect (expected): {exc}")
    ok, new_mode, new_ver = _wait_for_reenum(pids=(GOLDEN_PID,))
    if not ok or new_mode != MODE_GOLDEN:
        print(f"WARNING: expected golden mode ({MODE_GOLDEN}), got mode={new_mode} fw={new_ver}")
        return 2
    print(f"SUCCESS: running golden firmware v{new_ver} (mode {new_mode}).")
    return 0


def _cmd_flash_main(args: argparse.Namespace) -> int:
    image = load_firmware_image(Path(args.image), member=args.member, expected_sig=SIG_MAIN)
    overrides = dict(parse_set_spec(spec) for spec in (args.set or []))
    print(f"Loaded main image: {image.source} ver={image.header.version}")
    with _open_transport(args) as bot:
        mode = get_boot_mode(bot)
        ver, _ = get_fw_version(bot)
        print(f"Target: mode={mode} ({MODE_LABELS[mode]}) fw={ver}")
        if mode != MODE_GOLDEN:
            print(
                f"REFUSED: flash-main requires boot_mode == {MODE_GOLDEN} (golden), got {mode}. "
                "Flash and boot golden firmware first."
            )
            return 1
        orig_cfg = read_flash(bot, MAIN_REGION + CONFIG_OFF, CONFIG_SIZE)
        final_cfg = apply_config_overrides(orig_cfg, overrides)
        if overrides:
            print("Merged config TLV:")
            _print_config(final_cfg)
        if not _check_apply_yes(args):
            return 0 if not args.apply else 1
        flash_firmware_image(bot, image, final_cfg, progress=print)
        try:
            fw_restart(bot)
        except (usb.core.USBError, RuntimeError) as exc:
            print(f"Restart disconnect (expected): {exc}")
    ok, new_mode, new_ver = _wait_for_reenum(
        pids=(MAIN_PID,),
        serial=args.serial,
        manufacturer=args.mfr,
    )
    if not ok or new_mode != MODE_MAIN:
        print(f"WARNING: expected main mode ({MODE_MAIN}), got mode={new_mode} fw={new_ver}")
        return 2
    print(f"SUCCESS: running main firmware v{new_ver} (mode {new_mode}).")
    return 0


def _cmd_restart(args: argparse.Namespace) -> int:
    with _open_transport(args) as bot:
        try:
            fw_restart(bot)
        except (usb.core.USBError, RuntimeError) as exc:
            print(f"Restart disconnect (expected): {exc}")
    ok, _, _ = _wait_for_reenum(pids=DEFAULT_PIDS)
    return 0 if ok else 1


def _cmd_verify(args: argparse.Namespace) -> int:
    image = load_firmware_image(Path(args.image), member=args.member, expected_sig=SIG_MAIN)
    pay_desc = image.header.descriptors[0]
    pay_base = pay_desc.uncached_addr
    expected_pay = image.data[pay_desc.src_offset : pay_desc.src_offset + pay_desc.length]
    with _open_transport(args) as bot:
        mode = get_boot_mode(bot)
        ver, _ = get_fw_version(bot)
        pay_back = read_flash_chunked(bot, pay_base, pay_desc.length)
        crc = zlib.crc32(pay_back) & 0xFFFFFFFF
        exact = pay_back == expected_pay
        print(f"Boot mode : {mode} ({MODE_LABELS[mode]})")
        print(f"FW version: {ver} (expected {image.header.version})")
        print(
            f"Payload   : CRC32=0x{crc:08x} (expected 0x{image.header.crc32:08x}) "
            f"byte_exact={exact}"
        )
        ok = mode == MODE_MAIN and ver == image.header.version and exact
        print(f"VERIFY: {'PASS' if ok else 'FAIL'}")
        return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="rtl9210-flasher",
        description=(
            "Zero-root Linux USB BOT flasher, dumper, and config tool for RTL9210/RTL9210B."
        ),
    )
    ap.add_argument(
        "--pid",
        type=lambda x: int(x, 0),
        default=None,
        help="Filter by USB product ID (e.g. 0x9210 or 0x9200)",
    )
    ap.add_argument("--bus", type=int, default=None, help="Filter by USB bus number")
    ap.add_argument("--address", type=int, default=None, help="Filter by USB device address")
    ap.add_argument("--serial", default=None, help="Filter by USB serial number")
    ap.add_argument("--mfr", default=None, help="Filter by USB manufacturer string")

    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list", help="List connected RTL9210/RTL9200 USB devices").set_defaults(
        func=_cmd_list
    )
    sub.add_parser("info", help="Read-only bridge info, header, and TLV config").set_defaults(
        func=_cmd_info
    )

    p_dump = sub.add_parser("dump", help="Back up header, payload, and golden region")
    p_dump.add_argument("--out-dir", default="backups")
    p_dump.set_defaults(func=_cmd_dump)

    p_wt = sub.add_parser("write-test", help="Two-phase scratch write/erase test at 0xAC008000")
    p_wt.add_argument("--apply", action="store_true")
    p_wt.add_argument("--restore", action="store_true")
    p_wt.set_defaults(func=_cmd_write_test)

    p_sc = sub.add_parser("set-config", help="Edit TLV config fields preserving board settings")
    p_sc.add_argument("--set", action="append", required=True, metavar="KEY=VALUE")
    p_sc.add_argument("--apply", action="store_true")
    p_sc.add_argument("--yes", action="store_true")
    p_sc.set_defaults(func=_cmd_set_config)

    p_rc = sub.add_parser("restore-config", help="Restore 0x800-byte TLV config from backup")
    p_rc.add_argument("--src", required=True)
    p_rc.add_argument("--apply", action="store_true")
    p_rc.add_argument("--yes", action="store_true")
    p_rc.set_defaults(func=_cmd_restore_config)

    p_fg = sub.add_parser("flash-golden", help="Stage 1: flash golden firmware and enter mode 3")
    p_fg.add_argument("--image", required=True, help="Golden .bin or vendor .zip path")
    p_fg.add_argument("--member", default=None, help="Archive member name inside .zip")
    p_fg.add_argument("--apply", action="store_true")
    p_fg.add_argument("--yes", action="store_true")
    p_fg.set_defaults(func=_cmd_flash_golden)

    p_fm = sub.add_parser("flash-main", help="Stage 2: flash main firmware from golden mode 3")
    p_fm.add_argument("--image", required=True, help="Main .bin or vendor .zip path")
    p_fm.add_argument("--member", default=None, help="Archive member name inside .zip")
    p_fm.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    p_fm.add_argument("--apply", action="store_true")
    p_fm.add_argument("--yes", action="store_true")
    p_fm.set_defaults(func=_cmd_flash_main)

    sub.add_parser("restart", help="Restart bridge via E3/0x30 and wait for re-enum").set_defaults(
        func=_cmd_restart
    )

    p_ver = sub.add_parser("verify", help="Read-only verification against a main firmware image")
    p_ver.add_argument("--image", required=True, help="Main .bin or vendor .zip path")
    p_ver.add_argument("--member", default=None, help="Archive member name inside .zip")
    p_ver.set_defaults(func=_cmd_verify)

    return ap


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
