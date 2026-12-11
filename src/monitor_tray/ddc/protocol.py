"""Pure-Python VESA DDC/CI packet framing and EDID binary parser."""

from __future__ import annotations

from monitor_tray.models import EdidInfo, VcpValue

# Linux I2C ioctl constants (from <linux/i2c-dev.h> and <linux/i2c.h>)
I2C_SLAVE = 0x0703
I2C_SLAVE_FORCE = 0x0706
I2C_RDWR = 0x0707
I2C_M_RD = 0x0001

# Standard 7-bit I2C addresses for displays
EDID_I2C_ADDR = 0x50
DDCCI_I2C_ADDR = 0x37

# VESA DDC/CI framing constants
DDCCI_DEST_WRITE = DDCCI_I2C_ADDR << 1  # 0x6E
DDCCI_SRC_HOST = 0x51
DDCCI_VIRTUAL_HOST_READ = 0x50
DDCCI_LENGTH_FLAG = 0x80
DDCCI_VCP_REPLY_LENGTH = 11

# VESA MCCS opcodes
OP_GET_VCP = 0x01
OP_VCP_REPLY = 0x02
OP_SET_VCP = 0x03

# Standard VCP feature codes
VCP_BRIGHTNESS = 0x10
VCP_CONTRAST = 0x12

EDID_MAGIC = b"\x00\xff\xff\xff\xff\xff\xff\x00"

# Common 3-letter PNP IDs to human-friendly manufacturer names
PNP_MANUFACTURERS: dict[str, str] = {
    "ACI": "ASUS",
    "ACR": "Acer",
    "AOC": "AOC",
    "APP": "Apple",
    "AUS": "ASUS",
    "BNQ": "BenQ",
    "DEL": "Dell",
    "ENC": "EIZO",
    "GBT": "Gigabyte",
    "GSM": "LG",
    "HPN": "HP",
    "HWP": "HP",
    "IVM": "iiyama",
    "LEN": "Lenovo",
    "LGD": "LG",
    "MEI": "Panasonic",
    "MSI": "MSI",
    "NEC": "NEC",
    "PHL": "Philips",
    "SAM": "Samsung",
    "SEC": "Samsung",
    "SNY": "Sony",
    "VSC": "ViewSonic",
}


class DDCError(Exception):
    """Base error for DDC/CI operations."""


class DDCProtocolError(DDCError):
    """Raised when a DDC/CI packet or reply fails framing or checksum validation."""


class DDCNullMessageError(DDCProtocolError):
    """Raised when a monitor returns a VESA DDC/CI Null Message (busy/not ready)."""


class UnsupportedVcpError(DDCError):
    """Raised when the monitor reports a VCP feature code as unsupported."""


class DDCPermissionError(DDCError):
    """Raised when access to /dev/i2c-* is denied."""


def ddcci_checksum(seed: int, data: bytes | bytearray) -> int:
    """Compute the VESA DDC/CI XOR checksum starting from `seed`."""
    chk = seed & 0xFF
    for byte in data:
        chk ^= byte
    return chk


def encode_get_vcp(vcp_code: int) -> bytes:
    """Build a VESA DDC/CI 'Get VCP Feature' request packet."""
    code = vcp_code & 0xFF
    body = bytes((DDCCI_SRC_HOST, DDCCI_LENGTH_FLAG | 2, OP_GET_VCP, code))
    checksum = ddcci_checksum(DDCCI_DEST_WRITE, body)
    return body + bytes((checksum,))


def encode_set_vcp(vcp_code: int, value: int) -> bytes:
    """Build a VESA DDC/CI 'Set VCP Feature' command packet."""
    code = vcp_code & 0xFF
    clamped = max(0, min(0xFFFF, int(value)))
    high_byte = (clamped >> 8) & 0xFF
    low_byte = clamped & 0xFF
    body = bytes(
        (DDCCI_SRC_HOST, DDCCI_LENGTH_FLAG | 4, OP_SET_VCP, code, high_byte, low_byte)
    )
    checksum = ddcci_checksum(DDCCI_DEST_WRITE, body)
    return body + bytes((checksum,))


def decode_vcp_reply(raw: bytes, expected_vcp: int) -> VcpValue:
    """Parse and validate a VESA DDC/CI 'VCP Feature Reply' packet.

    Standard reply frame (11 bytes):
      [0] 0x6E  Source address (display)
      [1] 0x88  Length flag (0x80 | 8)
      [2] 0x02  VCP Feature Reply opcode
      [3] RC    Result code (0x00 = no error, 0x01 = unsupported VCP)
      [4] VCP   VCP feature code echoed
      [5] TYPE  VCP type code (0x00 = set parameter, 0x01 = momentary)
      [6] MH    Maximum value high byte
      [7] ML    Maximum value low byte
      [8] SH    Current value high byte
      [9] SL    Current value low byte
      [10] CHK  XOR checksum (seed 0x50 over bytes 0..9)
    """
    valid_sources = (DDCCI_DEST_WRITE, DDCCI_DEST_WRITE | 1)

    # Some display/bridge firmware duplicates the leading source byte (0x6E 0x6E 0x88 ...).
    # A valid length byte always has bit 7 (0x80) set, so 0x6E/0x6F at index 1 cannot be a length byte.
    if (
        len(raw) >= DDCCI_VCP_REPLY_LENGTH + 1
        and raw[0] in valid_sources
        and raw[1] == raw[0]
        and (raw[2] & DDCCI_LENGTH_FLAG)
    ):
        raw = raw[1:]

    # VESA DDC/CI §4.4 Null Message (0x6E 0x80 0xBE): display is busy or has no reply ready yet.
    if len(raw) >= 3 and raw[0] in valid_sources and raw[1] == DDCCI_LENGTH_FLAG:
        null_chk = ddcci_checksum(DDCCI_VIRTUAL_HOST_READ, raw[:2])
        alt_null_chk = ddcci_checksum(DDCCI_VIRTUAL_HOST_READ, bytes((DDCCI_DEST_WRITE, raw[1])))
        if raw[2] in (null_chk, alt_null_chk):
            raise DDCNullMessageError("Monitor returned DDC/CI Null Message (busy/not ready)")

    if len(raw) < DDCCI_VCP_REPLY_LENGTH:
        raise DDCProtocolError(
            f"DDC/CI reply too short ({len(raw)} bytes, expected >= {DDCCI_VCP_REPLY_LENGTH})"
        )

    src = raw[0]
    if src not in valid_sources:
        raise DDCProtocolError(f"Unexpected DDC/CI reply source byte: 0x{src:02x}")

    length_byte = raw[1]
    if not (length_byte & DDCCI_LENGTH_FLAG):
        raise DDCProtocolError(f"Invalid DDC/CI length byte: 0x{length_byte:02x}")

    payload_len = length_byte & 0x7F
    if payload_len != 8:
        raise DDCProtocolError(f"Unexpected VCP reply payload length: {payload_len}")

    frame_len = 2 + payload_len + 1
    if len(raw) < frame_len:
        raise DDCProtocolError(
            f"Truncated DDC/CI reply ({len(raw)} bytes, need {frame_len})"
        )

    expected_chk = ddcci_checksum(DDCCI_VIRTUAL_HOST_READ, raw[: 2 + payload_len])
    actual_chk = raw[2 + payload_len]
    if actual_chk != expected_chk:
        # Handle monitors that echo 0x6F on the wire while computing checksum with spec source 0x6E.
        spec_chk = (
            ddcci_checksum(
                DDCCI_VIRTUAL_HOST_READ, bytes((DDCCI_DEST_WRITE,)) + raw[1 : 2 + payload_len]
            )
            if src == (DDCCI_DEST_WRITE | 1)
            else None
        )
        if spec_chk is None or actual_chk != spec_chk:
            raise DDCProtocolError(
                f"DDC/CI checksum mismatch (got 0x{actual_chk:02x}, expected 0x{expected_chk:02x})"
            )

    opcode = raw[2]
    if opcode != OP_VCP_REPLY:
        raise DDCProtocolError(f"Unexpected DDC/CI reply opcode: 0x{opcode:02x}")

    result_code = raw[3]
    vcp_code = raw[4]
    if vcp_code != (expected_vcp & 0xFF):
        raise DDCProtocolError(
            f"VCP code mismatch (got 0x{vcp_code:02x}, expected 0x{expected_vcp:02x})"
        )

    if result_code == 0x01:
        raise UnsupportedVcpError(f"Monitor does not support VCP 0x{expected_vcp:02x}")
    if result_code != 0x00:
        raise DDCProtocolError(f"Monitor returned error result code: 0x{result_code:02x}")

    maximum = (raw[6] << 8) | raw[7]
    current = (raw[8] << 8) | raw[9]
    return VcpValue(current=current, maximum=maximum)


def decode_pnp_id(high_byte: int, low_byte: int) -> str:
    """Decode a 2-byte big-endian EDID PNP manufacturer identifier into 3 ASCII letters."""
    word = ((high_byte & 0xFF) << 8) | (low_byte & 0xFF)
    c1 = ((word >> 10) & 0x1F) + 64
    c2 = ((word >> 5) & 0x1F) + 64
    c3 = (word & 0x1F) + 64
    chars = []
    for code in (c1, c2, c3):
        if 65 <= code <= 90:
            chars.append(chr(code))
        else:
            return ""
    return "".join(chars)


def parse_edid(edid: bytes) -> EdidInfo | None:
    """Parse a 128-byte base EDID block into structured monitor info.

    Returns None if `edid` does not have a valid EDID magic header or byte-127 checksum.
    """
    if len(edid) < 128 or edid[:8] != EDID_MAGIC:
        return None
    if (sum(edid[:128]) & 0xFF) != 0:
        return None

    mfg_code = decode_pnp_id(edid[8], edid[9])
    mfg_name = PNP_MANUFACTURERS.get(mfg_code, mfg_code)
    product_code = edid[10] | (edid[11] << 8)

    model = ""
    serial = ""

    # Four 18-byte descriptor blocks at offsets 54, 72, 90, 108
    for offset in (54, 72, 90, 108):
        block = edid[offset : offset + 18]
        if block[:3] != b"\x00\x00\x00":
            continue
        tag = block[3]
        if tag not in (0xFC, 0xFF) or block[4] != 0x00:
            continue
        raw_text = block[5:18].decode("ascii", errors="ignore").split("\n", 1)[0]
        raw_text = raw_text.split("\x00", 1)[0]
        text = "".join(ch for ch in raw_text if 32 <= ord(ch) <= 126).strip()
        if tag == 0xFC and text and not model:
            model = text
        elif tag == 0xFF and text and not serial:
            serial = text

    if not serial:
        numeric_serial = int.from_bytes(edid[12:16], "little")
        if numeric_serial not in (0, 0x01010101):
            serial = str(numeric_serial)

    return EdidInfo(
        manufacturer_code=mfg_code,
        manufacturer_name=mfg_name,
        model=model,
        serial=serial,
        product_code=product_code,
    )
