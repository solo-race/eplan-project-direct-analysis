import struct

import pytest
from conftest import SIZES, slot

from eplan_direct import ProjectError, read_project
from eplan_direct._instance_index import _Index, insert_lines
from eplan_direct.edit import apply_edits, source_revision
from eplan_direct.graphics import Stroke, shape
from eplan_direct.records import be, records
from eplan_direct.source import read_tables


def _line(key, page):
    fixed = bytearray(58)
    fixed[24:36] = struct.pack(">HI", 4, page) * 2
    owners = struct.pack("<HHIHHI", 0xEBF1, 4, page, 0xEBF2, 4, page)
    data = owners + struct.pack("<HHHddHdd", 0xEBFB, 100, 0xEC73, 2, 3, 0xEC74, 10, 3)
    return slot("Instance", key, 31, fixed, data)[:-1] + b"\x38"


def _block(body, trailer=0):
    return (struct.pack(">H", len(body) + 2) + body).ljust(4093, b"\0") + trailer.to_bytes(3)


@pytest.fixture
def indexed(database):
    # Two live slots on separate pages, three reusable slots in nonphysical
    # order. A branch for the page index, single leaves for all other indexes.
    size = SIZES["Instance"]
    raw = _line(11, 91) + bytes(size) + _line(12, 92) + bytes(2 * size)
    header = bytearray(4096)
    header[:8] = b"\xfeS\x02\x02\x04\x04\x0f\xff"
    struct.pack_into(">H", header, 8, 6)
    struct.pack_into(">HI", header, 13, size - 5, 2)
    struct.pack_into(">IIIIII", header, 25, 9, 0, 5, 11, 0, 15)
    directory = bytes(4)
    for number, parts in enumerate(
        [
            [(4, 0)],
            [(2, 24), (4, 26), (4, 0), (2, 4)],
            [(2, 30), (4, 32), (4, 0)],
            [(2, 40), (4, 42), (4, 0), (2, 4)],
            [(2, 46), (4, 48), (4, 0), (2, 4)],
            [(2, 52), (2, 54), (1, 56), (4, 0), (2, 4)],
        ],
        start=3,
    ):
        directory += struct.pack(">HIB", 7 + 5 * len(parts), number, 3)
        for n, pos in parts:
            directory += struct.pack(">HHB", n, pos, n // 2)
    primary = struct.pack(">BIIBBI", 0, 11, 1, 3, 12, 3)
    left = struct.pack(">BHIIH", 0, 4, 91, 11, 31)
    right = struct.pack(">BHIIH", 0, 4, 92, 12, 31)
    secondary = left + struct.pack(">II", 0x8000000A, 11)
    other = struct.pack(">BHIIIBBII", 0, 4, 91, 11, 1, 5, 92, 12, 3)
    blocks = [
        header,
        _block(directory, 0xFF7E00),
        _block(primary),
        _block(secondary, 0x100),
        _block(other),
        *[_block(b"")] * 3,
        _block(struct.pack(">IIII", 0, 5, 2, 4), 0xFF7F00),
        _block(left + struct.pack(">I", 1)),
        _block(right + struct.pack(">I", 3)),
    ]
    (database / "Instance.eod").write_bytes(raw)
    (database / "Instance.eox").write_bytes(b"".join(blocks))
    (database / "Blob.eod").write_bytes(b"")
    return database


def test_insert_and_recheck_all_indexes(indexed):
    tables = read_tables(indexed)
    a, b = records(tables, "Instance")
    updates, ids = insert_lines(tables, [(a, a.body[:56]), (b, b.body[:56])])
    assert ids == [15, 16]
    new = tables | updates
    assert insert_lines(new, []) == (updates, [])
    rows = list(records(new, "Instance"))
    assert [r.id for r in rows] == [11, 16, 12, 15]
    assert rows[0] == a and rows[2] == b
    index = new["Instance.eox"]
    assert be(index, 45, 4) == 17 and be(index, 4096 * 8) == 10
    assert index[4096:8192] == tables["Instance.eox"][4096:8192]
    assert index[4096 * 3 : 4096 * 4] == tables["Instance.eox"][4096 * 3 : 4096 * 4]
    assert index[4096 * 2 + 2 : 4096 * 2 + 29] == struct.pack(
        ">BIIBBIBBIBBI", 0, 11, 1, 3, 12, 3, 3, 15, 4, 3, 16, 2
    )
    with pytest.raises(ProjectError, match="reusable"):
        insert_lines(new, [(a, a.body[:56])])


@pytest.mark.parametrize(
    ("offset", "value", "error"),
    [
        (45, 12, "next Instance ID"),
        (8 * 4096 + 6, 1, "free list"),
        (8 * 4096 + 6, 2, "free list"),
        (8 * 4096 + 2, 2, "free list"),
        (3 * 4096 + 9, 15, "coincides"),  # page 91, new ID 15 == separator
        (3 * 4096 + 9, 10, "separator"),
        (3 * 4096 + 15, 0x8000000B, "shared"),
        (2 * 4096 + 7, 3, "differs"),
        (4096 + 13, 0, "layout"),
        (5 * 4096, 0, "block size"),
        (4096 + 8, 0, "block"),
    ],
)
def test_reject_inconsistent_indexes(indexed, offset, value, error):
    tables = read_tables(indexed)
    a = next(records(tables, "Instance"))
    bad = bytearray(tables["Instance.eox"])
    struct.pack_into(">I", bad, offset, value)
    with pytest.raises(ProjectError, match=error):
        insert_lines(tables | {"Instance.eox": bytes(bad)}, [(a, a.body[:56])])


def test_refuse_split_and_orphan_blob(indexed):
    tables = read_tables(indexed)
    a = next(records(tables, "Instance"))
    full = bytearray(tables["Instance.eox"])
    # 4091 bytes of primary keys. Refuse before changing any other block.
    expected = [(i.to_bytes(4), i + 1) for i in range(681)]
    keys = struct.pack(">BII", 0, 0, 1)
    for key, ref in expected[1:]:
        shared = 3 if key[-1] else 2
        keys += bytes([shared]) + key[shared:] + ref.to_bytes(4)
    assert len(keys) == 4091
    full[8192:12288] = _block(keys)
    with pytest.raises(ProjectError, match="split"):
        _Index(full).tree(3, 4, expected, [((681).to_bytes(4), 682)])
    orphan = struct.pack(">HI249xB", 7, 15, 10)
    with pytest.raises(ProjectError, match="continuation"):
        insert_lines(tables | {"Blob.eod": orphan}, [(a, a.body[:56])])


def _box(key, page, x):
    fixed = bytearray(326)
    fixed[272:284] = struct.pack(">HI", 4, page) * 2
    owners = struct.pack("<HHIHHI", 0xEBF1, 4, page, 0xEBF2, 4, page)
    position = struct.pack("<Hdd", 0xED5A, x, 25)
    box = struct.pack("<HddHdd", 0xEB1E, -3, -4, 0xEB1F, 3, 4)
    return slot(
        "Function", key, 17, fixed, owners + position + box + b"\xf6\xea\xff\xff\x6b\xea\xff\xff"
    )


@pytest.fixture
def placed(indexed):
    (indexed / "Function.eod").write_bytes(
        _box(42, 91, 21) + _box(55, 92, 43) + _box(74, 91, 2) + bytes(SIZES["Function"])
    )
    return indexed


def _strike(key=42):
    return {"table": "Function", "id": key, "field": "strike", "old": False, "new": True}


def _apply(source, output, *changes):
    return apply_edits(
        source, output, {"revision": source_revision(source), "changes": list(changes)}
    )


def test_mark_and_edit_in_one_plan(placed, tmp_path):
    original = source_revision(placed)
    target = tmp_path / "marked.edb"
    field = {"table": "Function", "id": 42, "key": 20024, "index": 0, "old": None, "new": "Check"}
    report = _apply(placed, target, field, _strike(), _strike(55))
    assert report["changes"] == report["records"] == 3
    assert report["strikes"][0] == {
        "function_id": 42,
        "page_id": 91,
        "instance_id": 15,
        "points_mm": ((16.5, 19.5), (25.5, 30.5)),
    }
    assert report["strikes"][1]["function_id"] == 55
    after = read_project(target)
    before = read_project(placed)
    assert after.functions[42].value(20024) == "Check"
    assert after.functions[55] == before.functions[55]
    assert after.connections == before.connections
    assert after.texts == before.texts
    assert source_revision(placed) == original
    lines = {r.id: r for r in records(read_tables(target), "Instance")}
    assert shape(31, lines[15].body) == Stroke(((16.5, 19.5), (25.5, 30.5)), width=1)
    assert shape(31, lines[16].body) == Stroke(((38.5, 19.5), (47.5, 30.5)), width=1)
    with pytest.raises(ProjectError, match="already present"):
        _apply(target, tmp_path / "dup", _strike())
    assert not (tmp_path / "dup").exists()


@pytest.mark.parametrize(
    "change",
    [
        _strike() | {"new": 1},
        _strike() | {"old": "false"},
        _strike() | {"new": False},
        _strike() | {"index": 0},
        _strike() | {"table": "Page"},
        _strike() | {"field": "remove"},
        _strike(74),
        _strike(77),
    ],
)
def test_mark_requires_explicit_valid_target(placed, tmp_path, change):
    target = tmp_path / "no"
    with pytest.raises(ProjectError):
        _apply(placed, target, change)
    assert not target.exists()


def test_no_mark_from_ambiguous_or_unresolved_geometry(placed, tmp_path):
    file = placed / "Function.eod"
    original = file.read_bytes()
    first = original.index(b"\x1e\xeb")
    body = original[:first] + bytes(36) + original[first + 36 :]
    file.write_bytes(body)
    with pytest.raises(ProjectError, match="resolve symbol"):
        _apply(placed, tmp_path / "no", _strike())
    file.write_bytes(original[:first] + b"\x5a\xed" + original[first + 2 :])
    with pytest.raises(ProjectError, match="placement"):
        _apply(placed, tmp_path / "no", _strike())
    assert not (tmp_path / "no").exists()


@pytest.mark.parametrize("marker", [b"\x6b\xea", b"\xf0\xea", b"\xf6\xea", b"\x65\xea"])
def test_no_strike_from_box_inside_property_or_nested_object(placed, tmp_path, marker):
    path = placed / "Function.eod"
    data = bytearray(path.read_bytes())
    # Only nested data has an extent; there is no symbol or box on the root.
    start = data.index(b"\x1e\xeb")
    data[start : start + 38] = marker + data[start : start + 36]
    path.write_bytes(data)
    target = tmp_path / "no"
    with pytest.raises(ProjectError, match="resolve symbol"):
        _apply(placed, target, _strike())
    assert not target.exists()


def test_no_strike_with_an_incomplete_box(placed, tmp_path):
    path = placed / "Function.eod"
    data = path.read_bytes().replace(b"\x1f\xeb", b"\xff\xff", 1)
    path.write_bytes(data)
    with pytest.raises(ProjectError, match="placement"):
        _apply(placed, tmp_path / "no", _strike())


def test_plain_same_page_template_and_duplicate_checks(placed, tmp_path):
    file = placed / "Instance.eod"
    original = file.read_bytes()
    # An independent line on a different page cannot supply the template.
    file.write_bytes(original[:36] + b"\x01" + original[37:])
    with pytest.raises(ProjectError, match="template"):
        _apply(placed, tmp_path / "no", _strike())
    start = original.index(b"\x73\xec")
    reverse = struct.pack("<HddHdd", 0xEC73, 25.5, 30.5, 0xEC74, 16.5, 19.5)
    file.write_bytes(original[:start] + reverse + original[start + 36 :])
    with pytest.raises(ProjectError, match="already present"):
        _apply(placed, tmp_path / "no", _strike())
    assert not (tmp_path / "no").exists()
