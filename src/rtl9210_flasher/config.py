"""TLV configuration block decoder, editor, and validator for RTL9210/RTL9210B."""

from __future__ import annotations

from dataclasses import dataclass

CONFIG_SIZE = 0x800
CONFIG_OFF = 0x800

STRING_TAGS: frozenset[int] = frozenset({0x05, 0x06, 0x07})
ASCII_TAGS: frozenset[int] = frozenset({0x0C, 0x0D})

TAG_NAMES: dict[int, str] = {
    0x01: "U2PHY",
    0x02: "U3PHY",
    0x03: "VID",
    0x04: "PID",
    0x05: "PRODUCT",
    0x06: "MANUFACTURE",
    0x07: "SERIAL",
    0x08: "CFEXPRESS",
    0x09: "LED",
    0x0A: "PINMUX1",
    0x0B: "PINMUX2",
    0x0C: "SCSI_VENDOR_PAD",
    0x0D: "SCSI_PRODUCT",
    0x0F: "U2_MAXPWR",
    0x12: "U3_MAXPWR",
    0x13: "ASPMDIS",
    0x14: "PCIE_REFCLK",
    0x15: "DISK_IPS_THRES",
    0x16: "SWR_1_2V",
    0x17: "EN_UPS",
    0x19: "CUSTOMIZED_LED",
    0x1A: "SUSPEND_LED_OFF",
    0x1B: "FORCE_USB_SPEED",
    0x1C: "FORCE_PCIE_SPEED",
    0x1D: "EN_U1U2",
    0x1E: "FORCE_USB_QUIRK",
    0x1F: "FORCE_PCIE_QUIRK",
    0x20: "FAN",
    0x21: "DIS_SHOW_EMPTY_DISK",
    0x22: "FORCE_SATA_NORMAL_DMA",
    0x23: "UART_DBG_PIN",
    0x24: "FINGER_PRINT_EN",
    0x25: "RM_INTERNAL_RD",
    0x26: "HS_AUTO_SWITCH",
    0x27: "UART_BAUD_RATE",
    0x28: "CUSTOMIZED_DISK_IDENTIFY",
    0x29: "HW_LED_CFG",
    0x2A: "CDROM_CFG",
    0x2B: "SUPPORT_HID",
    0x2C: "LATE_INIT_DISK",
    0x2D: "SCSI_WP_PIN",
}

TAG_BY_NAME: dict[str, int] = {name.upper(): tag for tag, name in TAG_NAMES.items()}

# Hardware-verified fixed widths. Note: 0x1E (FORCE_USB_QUIRK) is 4 bytes.
TAG_WIDTHS: dict[int, int] = {
    0x01: 5,
    0x02: 7,
    0x03: 2,
    0x04: 2,
    0x08: 1,
    0x09: 1,
    0x0A: 4,
    0x0B: 4,
    0x0C: 8,
    0x0D: 16,
    0x0F: 1,
    0x12: 1,
    0x13: 1,
    0x14: 1,
    0x15: 1,
    0x16: 1,
    0x17: 1,
    0x19: 15,
    0x1A: 1,
    0x1B: 1,
    0x1C: 1,
    0x1D: 1,
    0x1E: 4,
    0x1F: 1,
    0x20: 4,
    0x21: 1,
    0x22: 1,
    0x23: 1,
    0x24: 1,
    0x25: 1,
    0x26: 1,
    0x27: 1,
    0x28: 1,
    0x29: 2,
    0x2A: 1,
    0x2B: 1,
    0x2C: 1,
    0x2D: 1,
}


@dataclass(frozen=True)
class TlvEntry:
    """Single parsed TLV record from the 0x800-byte config block."""

    tag: int
    offset: int
    value: bytes
    known: bool

    @property
    def name(self) -> str:
        return TAG_NAMES.get(self.tag, f"TAG_0x{self.tag:02x}")


def parse_config_tlv(cfg: bytes) -> list[TlvEntry]:
    """Parse an RTL9210 TLV config block into structured entries."""
    entries: list[TlvEntry] = []
    i = 0
    while i < len(cfg):
        tag = cfg[i]
        if tag == 0x00:
            i += 1
            continue
        if tag == 0xFF:
            if all(b == 0xFF for b in cfg[i:]):
                break
            entries.append(TlvEntry(tag, i, cfg[i : i + 1], False))
            i += 1
            continue
        if tag in STRING_TAGS:
            if i + 2 > len(cfg):
                entries.append(TlvEntry(tag, i, cfg[i:], False))
                break
            total_len = cfg[i + 1]
            if total_len < 2 or i + total_len > len(cfg):
                entries.append(TlvEntry(tag, i, cfg[i:], False))
                break
            entries.append(TlvEntry(tag, i, cfg[i + 2 : i + total_len], True))
            i += total_len
            continue
        width = TAG_WIDTHS.get(tag)
        if width is not None:
            if i + 1 + width > len(cfg):
                entries.append(TlvEntry(tag, i, cfg[i:], False))
                break
            entries.append(TlvEntry(tag, i, cfg[i + 1 : i + 1 + width], True))
            i += 1 + width
            continue
        entries.append(TlvEntry(tag, i, cfg[i:], False))
        break
    return entries


def format_tlv_value(entry: TlvEntry) -> str:
    """Format a parsed TLV value for human-readable output."""
    if not entry.known:
        return f"<RAW/UNKNOWN> {entry.value.hex(' ')}"
    if entry.tag in STRING_TAGS:
        str_type = entry.value[0] if entry.value else 0
        try:
            text = entry.value[1:].decode("utf-16-le").rstrip("\x00")
            return f"(type=0x{str_type:02x}) {text!r}"
        except UnicodeDecodeError:
            return entry.value.hex(" ")
    if entry.tag in ASCII_TAGS:
        return f"{entry.value.decode('ascii', errors='replace')!r} ({entry.value.hex(' ')})"
    if len(entry.value) <= 4:
        val = int.from_bytes(entry.value, "little")
        return f"0x{val:0{len(entry.value) * 2}x}"
    return entry.value.hex(" ")


def parse_set_spec(spec: str) -> tuple[int, bytes]:
    """Parse a KEY=VALUE config override into (tag, encoded_value_bytes).

    KEY may be a tag name (case-insensitive, e.g. ASPMDIS) or hex tag (e.g. 0x13).
    VALUE is parsed as an integer (decimal or 0x hex) for fixed-width tags <= 4 bytes,
    or as whitespace-separated hex bytes for wider fixed-width tags.
    """
    if "=" not in spec:
        raise ValueError(f"Expected KEY=VALUE, got {spec!r}")
    raw_key, raw_val = spec.split("=", 1)
    key = raw_key.strip()
    val_str = raw_val.strip()
    if not key or not val_str:
        raise ValueError(f"Invalid KEY=VALUE override: {spec!r}")

    if key.upper() in TAG_BY_NAME:
        tag = TAG_BY_NAME[key.upper()]
    else:
        try:
            tag = int(key, 0)
        except ValueError as exc:
            raise ValueError(f"Unknown config key {key!r}") from exc

    if tag in STRING_TAGS:
        raise ValueError(
            f"String tag {TAG_NAMES[tag]} (0x{tag:02x}) editing is not supported via --set"
        )
    width = TAG_WIDTHS.get(tag)
    if width is None:
        raise ValueError(f"Unsupported or unknown config tag 0x{tag:02x}")

    if width <= 4 and " " not in val_str:
        try:
            num = int(val_str, 0)
        except ValueError as exc:
            raise ValueError(f"Invalid integer value {val_str!r} for {key}") from exc
        if num < 0 or num >= (1 << (8 * width)):
            raise ValueError(f"Value {val_str!r} out of range for {width}-byte tag 0x{tag:02x}")
        return tag, num.to_bytes(width, "little")

    cleaned = val_str.replace(",", " ").replace(":", " ").split()
    try:
        raw_bytes = bytes(int(tok, 16) for tok in cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid hex byte sequence {val_str!r} for {key}") from exc
    if len(raw_bytes) != width:
        raise ValueError(f"Tag 0x{tag:02x} expects {width} byte(s), got {len(raw_bytes)}")
    return tag, raw_bytes


def apply_config_overrides(orig_cfg: bytes, overrides: dict[int, bytes]) -> bytes:
    """Apply fixed-width TLV overrides while preserving all other bytes verbatim.

    Updates existing tags in place; appends missing tags into trailing zero
    padding. Validates the resulting block by round-trip parsing.
    """
    if len(orig_cfg) != CONFIG_SIZE:
        raise ValueError(f"Expected {CONFIG_SIZE}-byte config block, got {len(orig_cfg)}")
    if not overrides:
        return orig_cfg

    buf = bytearray(orig_cfg)
    entries = parse_config_tlv(orig_cfg)
    unknown = [e for e in entries if not e.known]
    if unknown:
        raise RuntimeError(
            f"Refusing to modify config containing unknown tag 0x{unknown[0].tag:02x} "
            f"at offset +0x{unknown[0].offset:03x}"
        )

    existing_by_tag: dict[int, TlvEntry] = {e.tag: e for e in entries}
    append_pos = 0
    if entries:
        last = entries[-1]
        if last.tag in STRING_TAGS:
            append_pos = last.offset + 2 + len(last.value)
        else:
            append_pos = last.offset + 1 + len(last.value)

    for tag, value in overrides.items():
        if tag in STRING_TAGS:
            raise ValueError(f"String tag 0x{tag:02x} cannot be overridden via fixed-width edit")
        width = TAG_WIDTHS.get(tag)
        if width is None or len(value) != width:
            raise ValueError(f"Invalid value length for tag 0x{tag:02x}")
        if tag in existing_by_tag:
            ent = existing_by_tag[tag]
            buf[ent.offset + 1 : ent.offset + 1 + width] = value
        else:
            needed = 1 + width
            if append_pos + needed > CONFIG_SIZE:
                raise RuntimeError("No space left in 0x800-byte config block")
            if not all(b == 0x00 for b in buf[append_pos : append_pos + needed]):
                raise RuntimeError(
                    f"Trailing padding at +0x{append_pos:03x} is not zeroed; refusing to append"
                )
            buf[append_pos] = tag
            buf[append_pos + 1 : append_pos + needed] = value
            append_pos += needed

    result = bytes(buf)
    reparsed = parse_config_tlv(result)
    if any(not e.known for e in reparsed):
        raise RuntimeError("Round-trip validation failed: unknown tag after edit")
    reparsed_map = {e.tag: e.value for e in reparsed}
    for tag, expected in overrides.items():
        if reparsed_map.get(tag) != expected:
            raise RuntimeError(f"Round-trip validation failed for tag 0x{tag:02x}")
    for ent in entries:
        if ent.tag not in overrides and reparsed_map.get(ent.tag) != ent.value:
            raise RuntimeError(f"Unrelated tag 0x{ent.tag:02x} changed unexpectedly")
    return result
