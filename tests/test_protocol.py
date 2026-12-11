"""Unit tests for VESA DDC/CI packet framing, checksums, and EDID parsing."""

from __future__ import annotations

import pytest

from monitor_tray.ddc.protocol import (
    DDCCI_DEST_WRITE,
    DDCCI_VIRTUAL_HOST_READ,
    DDCNullMessageError,
    DDCProtocolError,
    EDID_MAGIC,
    OP_VCP_REPLY,
    UnsupportedVcpError,
    VCP_BRIGHTNESS,
    VCP_CONTRAST,
    ddcci_checksum,
    decode_pnp_id,
    decode_vcp_reply,
    encode_get_vcp,
    encode_set_vcp,
    parse_edid,
)
from monitor_tray.models import EdidInfo, VcpValue


def _make_vcp_reply(
    vcp_code: int,
    current: int,
    maximum: int = 100,
    result_code: int = 0x00,
    src: int = DDCCI_DEST_WRITE,
) -> bytes:
    body = bytes(
        (
            src,
            0x88,
            OP_VCP_REPLY,
            result_code,
            vcp_code & 0xFF,
            0x00,
            (maximum >> 8) & 0xFF,
            maximum & 0xFF,
            (current >> 8) & 0xFF,
            current & 0xFF,
        )
    )
    chk = ddcci_checksum(DDCCI_VIRTUAL_HOST_READ, body)
    return body + bytes((chk,))


def _make_edid(
    pnp: str,
    model: str = "",
    serial: str = "",
    product_code: int = 0x1234,
    numeric_serial: int = 0,
) -> bytes:
    buf = bytearray(128)
    buf[0:8] = EDID_MAGIC

    # Encode 3-letter PNP ID (5 bits each, A=1..Z=26)
    c1, c2, c3 = (ord(ch) - 64 for ch in pnp.upper())
    word = ((c1 & 0x1F) << 10) | ((c2 & 0x1F) << 5) | (c3 & 0x1F)
    buf[8] = (word >> 8) & 0xFF
    buf[9] = word & 0xFF
    buf[10] = product_code & 0xFF
    buf[11] = (product_code >> 8) & 0xFF
    buf[12:16] = numeric_serial.to_bytes(4, "little")

    if model:
        desc = bytearray(18)
        desc[3] = 0xFC
        encoded = model.encode("ascii")[:13]
        desc[5 : 5 + len(encoded)] = encoded
        if len(encoded) < 13:
            desc[5 + len(encoded)] = 0x0A
        buf[54:72] = desc

    if serial:
        desc = bytearray(18)
        desc[3] = 0xFF
        encoded = serial.encode("ascii")[:13]
        desc[5 : 5 + len(encoded)] = encoded
        if len(encoded) < 13:
            desc[5 + len(encoded)] = 0x0A
        buf[72:90] = desc

    buf[127] = (-sum(buf[:127])) & 0xFF
    return bytes(buf)


def test_encode_get_vcp_brightness_exact_bytes() -> None:
    pkt = encode_get_vcp(VCP_BRIGHTNESS)
    # 0x6E ^ 0x51 ^ 0x82 ^ 0x01 ^ 0x10 == 0xAC
    assert pkt == bytes((0x51, 0x82, 0x01, 0x10, 0xAC))


def test_encode_set_vcp_contrast_and_16bit_values() -> None:
    pkt = encode_set_vcp(VCP_CONTRAST, 0x012C)
    expected_body = bytes((0x51, 0x84, 0x03, 0x12, 0x01, 0x2C))
    expected_chk = ddcci_checksum(DDCCI_DEST_WRITE, expected_body)
    assert pkt == expected_body + bytes((expected_chk,))


def test_decode_vcp_reply_valid() -> None:
    raw = _make_vcp_reply(VCP_BRIGHTNESS, current=72, maximum=100)
    val = decode_vcp_reply(raw, expected_vcp=VCP_BRIGHTNESS)
    assert val == VcpValue(current=72, maximum=100)
    assert val.to_percent() == 72


def test_decode_vcp_reply_non_100_range_scaling() -> None:
    raw = _make_vcp_reply(VCP_CONTRAST, current=128, maximum=255)
    val = decode_vcp_reply(raw, expected_vcp=VCP_CONTRAST)
    assert val == VcpValue(current=128, maximum=255)
    assert val.to_percent() == 50
    assert VcpValue.raw_from_percent(50, 255) == 128
    assert VcpValue.raw_from_percent(100, 255) == 255
    assert VcpValue.raw_from_percent(0, 255) == 0
    # Half-up rounding avoids dropping 1% to 0 (backlight off) on max=50 displays
    assert VcpValue.raw_from_percent(1, 50) == 1
    assert VcpValue(current=55, maximum=0).to_percent() == 55


def test_decode_vcp_reply_quirks() -> None:
    # VESA DDC/CI Null Message (0x6E 0x80 0xBE) raises DDCNullMessageError (subclass of DDCProtocolError)
    with pytest.raises(DDCNullMessageError):
        decode_vcp_reply(bytes((0x6E, 0x80, 0xBE)) + b"\x00" * 8, expected_vcp=VCP_BRIGHTNESS)

    # Duplicate leading 0x6E byte quirk
    valid = _make_vcp_reply(VCP_BRIGHTNESS, current=64, maximum=100)
    val = decode_vcp_reply(bytes((0x6E,)) + valid, expected_vcp=VCP_BRIGHTNESS)
    assert val == VcpValue(current=64, maximum=100)

    # Source 0x6F on wire with checksum computed using spec 0x6E
    spec_reply = bytearray(_make_vcp_reply(VCP_BRIGHTNESS, current=42, maximum=100))
    spec_reply[0] = 0x6F
    assert decode_vcp_reply(bytes(spec_reply), expected_vcp=VCP_BRIGHTNESS) == VcpValue(42, 100)

    # Source 0x6F on wire with checksum computed over 0x6F
    alt_reply = _make_vcp_reply(VCP_BRIGHTNESS, current=43, maximum=100, src=0x6F)
    assert decode_vcp_reply(alt_reply, expected_vcp=VCP_BRIGHTNESS) == VcpValue(43, 100)


def test_decode_vcp_reply_errors() -> None:
    # Unsupported VCP code
    unsupported = _make_vcp_reply(VCP_CONTRAST, 0, 100, result_code=0x01)
    with pytest.raises(UnsupportedVcpError):
        decode_vcp_reply(unsupported, expected_vcp=VCP_CONTRAST)

    # Checksum mismatch
    valid = bytearray(_make_vcp_reply(VCP_BRIGHTNESS, 50, 100))
    valid[-1] ^= 0xFF
    with pytest.raises(DDCProtocolError, match="checksum"):
        decode_vcp_reply(bytes(valid), expected_vcp=VCP_BRIGHTNESS)

    # Wrong VCP echoed
    wrong_vcp = _make_vcp_reply(VCP_CONTRAST, 50, 100)
    with pytest.raises(DDCProtocolError, match="VCP code mismatch"):
        decode_vcp_reply(wrong_vcp, expected_vcp=VCP_BRIGHTNESS)

    # Unexpected payload length (e.g., 9 instead of standard 8)
    bad_len = bytearray(_make_vcp_reply(VCP_BRIGHTNESS, 50, 100))
    bad_len[1] = 0x89
    with pytest.raises(DDCProtocolError, match="payload length"):
        decode_vcp_reply(bytes(bad_len) + b"\x00", expected_vcp=VCP_BRIGHTNESS)

    # Too short
    with pytest.raises(DDCProtocolError, match="short"):
        decode_vcp_reply(b"\x6e\x88\x02", expected_vcp=VCP_BRIGHTNESS)


def test_parse_edid_extracts_manufacturer_model_and_serial() -> None:
    edid_lg = _make_edid("GSM", model="27GN950", serial="204NTBK")
    info_lg = parse_edid(edid_lg)
    assert info_lg is not None
    assert info_lg.manufacturer_code == "GSM"
    assert info_lg.manufacturer_name == "LG"
    assert info_lg.model == "27GN950"
    assert info_lg.serial == "204NTBK"
    assert info_lg.display_name == "LG 27GN950"

    # Avoid duplicating manufacturer prefix if model already starts with it
    edid_dell = _make_edid("DEL", model="DELL U2723QE", serial="9F4K2M3")
    info_dell = parse_edid(edid_dell)
    assert info_dell is not None
    assert info_dell.display_name == "DELL U2723QE"

    # Numeric serial fallback at bytes 12..15 when no 0xFF ASCII descriptor exists
    edid_num = _make_edid("DEL", model="U2723QE", numeric_serial=987654321)
    info_num = parse_edid(edid_num)
    assert info_num is not None
    assert info_num.serial == "987654321"

    # Dummy numeric serial sentinel 0x01010101 is ignored
    edid_dummy = _make_edid("DEL", model="U2723QE", numeric_serial=0x01010101)
    info_dummy = parse_edid(edid_dummy)
    assert info_dummy is not None
    assert info_dummy.serial == ""

    # Empty manufacturer_code must not suppress manufacturer_name prefixing
    info_empty_code = EdidInfo("", "Dell", "U2723QE", "", 0x1234)
    assert info_empty_code.display_name == "Dell U2723QE"


def test_parse_edid_invalid_and_pnp_decode() -> None:
    assert parse_edid(b"\x00" * 128) is None
    assert parse_edid(EDID_MAGIC) is None
    assert decode_pnp_id(0x10, 0xAC) == "DEL"

    # Corrupted EDID byte-127 checksum must be rejected
    corrupted = bytearray(_make_edid("DEL", model="U2723QE"))
    corrupted[127] ^= 0x01
    assert parse_edid(bytes(corrupted)) is None

    # Descriptor block with non-zero byte 4 is ignored for 0xFC/0xFF
    bad_desc = bytearray(_make_edid("DEL", model="U2723QE"))
    bad_desc[54 + 4] = 0x01
    bad_desc[127] = (-sum(bad_desc[:127])) & 0xFF
    parsed_bad = parse_edid(bytes(bad_desc))
    assert parsed_bad is not None
    assert parsed_bad.model == ""
