"""Unit tests for RTL9210 TLV config parsing, formatting, and editing."""

from __future__ import annotations

import pytest

from rtl9210_flasher.config import (
    CONFIG_SIZE,
    TlvEntry,
    apply_config_overrides,
    format_tlv_value,
    parse_config_tlv,
    parse_set_spec,
)


def _utf16_tlv(tag: int, text: str, str_type: int = 0x03) -> bytes:
    payload = bytes([str_type]) + text.encode("utf-16-le")
    return bytes([tag, len(payload) + 2]) + payload


def _build_sample_cfg() -> bytes:
    raw = bytearray(CONFIG_SIZE)
    blob = (
        bytes([0x03, 0xDA, 0x0B])  # VID = 0x0bda
        + bytes([0x04, 0x10, 0x92])  # PID = 0x9210
        + _utf16_tlv(0x05, "TestBridge")  # PRODUCT
        + _utf16_tlv(0x06, "TestMfr")  # MANUFACTURE
        + _utf16_tlv(0x07, "000123")  # SERIAL
        + bytes([0x0C])
        + b"TestMfr "  # SCSI_VENDOR_PAD (8)
        + bytes([0x0D])
        + b"TestDisk        "  # SCSI_PRODUCT (16)
        + bytes([0x13, 0x00])  # ASPMDIS = 0
        + bytes([0x1E, 0x80, 0x00, 0x00, 0x00])  # FORCE_USB_QUIRK (4 bytes)
        + bytes([0x1D, 0x01])  # EN_U1U2 = 1
    )
    raw[: len(blob)] = blob
    return bytes(raw)


def test_parse_config_tlv_with_4byte_quirk_and_strings() -> None:
    cfg = _build_sample_cfg()
    entries = parse_config_tlv(cfg)
    by_tag = {e.tag: e for e in entries}

    assert all(e.known for e in entries)
    assert by_tag[0x03].value == b"\xda\x0b"
    assert by_tag[0x04].value == b"\x10\x92"
    assert by_tag[0x05].name == "PRODUCT"
    assert by_tag[0x1E].name == "FORCE_USB_QUIRK"
    assert by_tag[0x1E].value == b"\x80\x00\x00\x00"
    assert by_tag[0x1D].value == b"\x01"
    assert by_tag[0x13].value == b"\x00"


def test_parse_config_tlv_handles_ff_and_unknown_and_truncated() -> None:
    assert parse_config_tlv(b"\xff" * 16) == []

    # Non-terminal 0xFF followed by unknown tag 0xFE
    entries = parse_config_tlv(bytes([0x00, 0xFF, 0xFE, 0x01]))
    assert entries[0].known is False
    assert entries[0].tag == 0xFF
    assert entries[1].known is False
    assert entries[1].tag == 0xFE

    # Truncated string tag and fixed tag
    assert parse_config_tlv(bytes([0x05]))[0].known is False
    assert parse_config_tlv(bytes([0x05, 0x08, 0x03]))[0].known is False
    assert parse_config_tlv(bytes([0x1E, 0x01, 0x02]))[0].known is False


def test_format_tlv_value() -> None:
    entries = {e.tag: e for e in parse_config_tlv(_build_sample_cfg())}
    assert format_tlv_value(entries[0x03]) == "0x0bda"
    assert format_tlv_value(entries[0x05]) == "(type=0x03) 'TestBridge'"
    assert "TestMfr " in format_tlv_value(entries[0x0C])
    assert format_tlv_value(entries[0x1E]) == "0x00000080"
    assert format_tlv_value(TlvEntry(0xFE, 0, b"\x01\x02", False)) == "<RAW/UNKNOWN> 01 02"
    wide = TlvEntry(0x01, 0, bytes([0x01, 0x02, 0x03, 0x04, 0x05]), True)
    assert format_tlv_value(wide) == "01 02 03 04 05"


def test_parse_set_spec_valid_and_invalid() -> None:
    assert parse_set_spec("aspmdis=0x01") == (0x13, b"\x01")
    assert parse_set_spec("0x1d=0") == (0x1D, b"\x00")
    assert parse_set_spec("FORCE_USB_QUIRK=0x80") == (0x1E, b"\x80\x00\x00\x00")
    assert parse_set_spec("U2PHY=01 02 03 04 05") == (0x01, bytes([1, 2, 3, 4, 5]))

    for bad in [
        "NOEQUALS",
        "=1",
        "ASPMDIS=",
        "NOT_A_KEY=1",
        "PRODUCT=foo",
        "0xfe=1",
        "ASPMDIS=xyz",
        "ASPMDIS=0x1ff",
        "U2PHY=01 zz 03 04 05",
        "U2PHY=01 02",
    ]:
        with pytest.raises(ValueError):
            parse_set_spec(bad)


def test_apply_config_overrides_inplace_and_append() -> None:
    orig = _build_sample_cfg()
    updated = apply_config_overrides(
        orig,
        {
            0x13: b"\x01",  # update ASPMDIS in place
            0x1D: b"\x00",  # update EN_U1U2 in place
            0x15: b"\x00",  # append DISK_IPS_THRES
        },
    )
    assert len(updated) == CONFIG_SIZE
    parsed = {e.tag: e.value for e in parse_config_tlv(updated)}
    assert parsed[0x13] == b"\x01"
    assert parsed[0x1D] == b"\x00"
    assert parsed[0x15] == b"\x00"
    assert parsed[0x1E] == b"\x80\x00\x00\x00"
    assert parsed[0x03] == b"\xda\x0b"

    # Empty overrides returns input verbatim
    assert apply_config_overrides(orig, {}) == orig


def test_apply_config_overrides_errors() -> None:
    with pytest.raises(ValueError, match="2048-byte"):
        apply_config_overrides(b"\x00" * 10, {0x13: b"\x01"})

    orig = _build_sample_cfg()
    with pytest.raises(ValueError, match="String tag"):
        apply_config_overrides(orig, {0x05: b"\x01"})
    with pytest.raises(ValueError, match="Invalid value length"):
        apply_config_overrides(orig, {0x13: b"\x01\x02"})

    with_unknown = bytearray(orig)
    with_unknown[0] = 0xFE
    with pytest.raises(RuntimeError, match="unknown tag"):
        apply_config_overrides(bytes(with_unknown), {0x13: b"\x01"})

    nonzero_pad = bytearray(orig)
    # Fill trailing padding with 0xFF so TLV parsing stops cleanly, then append hits non-zero check
    entries = parse_config_tlv(orig)
    last = entries[-1]
    pad_start = last.offset + 1 + len(last.value)
    nonzero_pad[pad_start:] = b"\xff" * (CONFIG_SIZE - pad_start)
    with pytest.raises(RuntimeError, match="not zeroed"):
        apply_config_overrides(bytes(nonzero_pad), {0x15: b"\x00"})
