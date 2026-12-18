"""Build tiny, artificial table layouts in pytest's temporary directory."""

import struct
import zlib

import pytest

TITLE = "de_DE@Lampe;en_US@Lamp;"
CAPTION = "zh_CN@蓝灯;en_US@Blue lamp;\n" + "".join(f"v{i:03x}" for i in range(250))
SIZES = {"Page": 512, "Instance": 150, "Function": 640, "Connection": 576}


def prop(key, value, index=0):
    return struct.pack("<HH", key, index) + value.encode() + b"\0"


def slot(name, key, kind, fixed, data, overflow=None):
    length = SIZES[name]
    struct.pack_into(">IH", fixed, 0, key, kind)
    body = b"\x61\xea" + struct.pack("<HI", kind, key) + data
    if overflow is None:
        payload = b"\xff\xff" + body
    else:
        stream = zlib.compress(body)
        payload = b"\x00\x01" + struct.pack("<II", len(body) + 5, len(stream)) + stream
        limit = length - 5 - len(fixed)
        for seq, pos in enumerate(range(limit, len(payload), 244)):
            overflow.append(struct.pack(">HIH3x244sB", 7, key, seq, payload[pos : pos + 244], 10))
        payload = payload[:limit]
    assert len(fixed) + len(payload) <= length - 5
    return bytes(fixed + payload).ljust(length - 5, b"\0") + b"\x0a" + bytes(4)


def page(key, group):
    fixed = bytearray(127)
    fixed[44:47] = b"07\0"
    data = b"\x6b\xea" + prop(11011, TITLE) + b"\xff\xff\x91\xea" + prop(1200, group)
    return slot("Page", key, 4, fixed, data + b"\xff\xff")


def symbol(key, sheet, x, definition=502):
    fixed = bytearray(326)
    struct.pack_into(">H", fixed, 266, definition)
    struct.pack_into(">I", fixed, 274, sheet)
    data = b"\x5a\xed" + struct.pack("<dd", x, 24.5)
    data += b"\xf6\xea" + prop(20013, "ZX") + prop(20014, "801") + b"\xff\xff"
    data += b"\x6b\xea" + prop(20024, TITLE) + prop(20024, "Reserve", 1) + b"\xff\xff"
    return slot("Function", key, 17, fixed, data)


def link(key, port):
    fixed = bytearray(373)
    struct.pack_into(">IHIHHIH", fixed, 29, 91, 17, 42, port, 17, 55, 3)
    return slot("Connection", key, 18, fixed, b"\x03\xfaZX801:31\0\x04\xfa\0")


@pytest.fixture
def database(tmp_path):
    root = tmp_path / "lab.edb"
    root.mkdir()
    text = bytearray(58)
    text[24:36] = struct.pack(">HI", 4, 91) * 2
    data = struct.pack("<HHIHHI", 0xEBF1, 4, 91, 0xEBF2, 4, 91)
    data += b"\x55\xec" + struct.pack("<dd", 12.5, 22) + b"\x5f\xec" + CAPTION.encode() + b"\0"
    overflow = []
    removed = bytearray(symbol(999, 91, 11))
    removed[-5] = 0
    tables = {
        "Page": [page(91, "LAB"), page(92, "AUX")],
        "Function": [symbol(42, 91, 12), removed, symbol(55, 91, 90), symbol(74, 92, 123)],
        "Instance": [slot("Instance", 123, 30, text, data, overflow)],
        "Connection": [link(12, 0), link(13, 0), link(14, 2)],
    }
    # Store continuations in reverse order to test the sequence field.
    assert len(overflow) >= 2
    (root / "Blob.eod").write_bytes(b"".join(reversed(overflow)))
    for name, rows in tables.items():
        index = bytearray(64)
        index[:4] = b"\xfeS\x02\x02"
        struct.pack_into(">H", index, 13, SIZES[name] - 5)
        struct.pack_into(">I", index, 33, len(rows))
        (root / (name + ".eox")).write_bytes(index)
        (root / (name + ".eod")).write_bytes(b"".join(rows))
    return root
