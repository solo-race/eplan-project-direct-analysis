import json
import struct

import py7zr
import pytest
from conftest import CAPTION, SIZES, TITLE, slot

from eplan_direct import ProjectError, read_project
from eplan_direct.edit import apply_edits, load_plan, source_revision
from eplan_direct.records import records
from eplan_direct.source import read_tables


def _plan(source, *changes):
    return {"revision": source_revision(source), "changes": list(changes)}


def _text(old, new):
    return {"table": "Instance", "id": 123, "field": "text", "old": old, "new": new}


def _prop(old, new, *, key=20024, index=0):
    return {"table": "Function", "id": 42, "key": key, "index": index, "old": old, "new": new}


def test_no_op_and_guarded_field_edits(database, tmp_path):
    before = read_project(database)
    original = read_tables(database)
    noop = tmp_path / "copy.edb"
    plan = _plan(database, _prop(TITLE, TITLE))
    assert apply_edits(database, noop, plan) == {
        "revision": plan["revision"],
        "output_revision": plan["revision"],
        "changes": 0,
        "records": 0,
        "output": str(noop),
    }
    assert read_tables(noop) == original
    title = "de_DE@Signal;en_US@Indicator;"
    caption = CAPTION.replace("Blue", "Grey")
    page = _prop(TITLE, title, key=11011) | {"table": "Page", "id": 91}
    plan = _plan(
        database,
        _text(CAPTION, caption),
        _prop("Reserve", None, index=1),
        _prop(None, "", key=20027),
        _prop(TITLE, title),
        page,
    )
    file = tmp_path / "changes.json"
    file.write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")
    destination = tmp_path / "edited.edb"
    result = apply_edits(database, destination, load_plan(file))
    assert result["changes"] == 5
    assert result["records"] == 3
    assert result["output_revision"] == source_revision(destination) != plan["revision"]
    assert source_revision(database) == plan["revision"]
    after = read_project(destination)
    assert after.functions[42].value(20024) == title
    assert after.functions[42].value(20024, 1) is None
    assert after.functions[42].value(20027) == ""
    assert after.functions[42].tag == before.functions[42].tag
    assert after.functions[55] == before.functions[55]
    assert after.connections == before.connections
    assert after.texts[123].raw == caption
    assert after.pages[91].properties[0].value == title
    assert after.pages[91].group == before.pages[91].group
    assert after.pages[92] == before.pages[92]
    edited = read_tables(destination)
    assert all(edited[name] == data for name, data in original.items() if name.endswith(".eox"))
    assert (
        edited["Function.eod"][SIZES["Function"] :] == original["Function.eod"][SIZES["Function"] :]
    )
    assert read_tables(database) == original


@pytest.mark.parametrize("style", [b"", b"\x5a\xec\x16\0"])
def test_add_and_remove_page_text_in_place_in_slot(database, tmp_path, style):
    fixed = bytearray(58)
    fixed[24:36] = struct.pack(">HI", 4, 91) * 2
    data = struct.pack("<HHIHHI", 0xEBF1, 4, 91, 0xEBF2, 4, 91)
    data += b"\x55\xec" + bytes(16) + b"\xff\xff" + style
    file = database / "Instance.eod"
    file.write_bytes(slot("Instance", 123, 30, fixed, data))
    (database / "Blob.eod").write_bytes(b"")
    inserted = tmp_path / "inserted.edb"
    restored = tmp_path / "restored.edb"
    value = "??_??@功能说明;"
    apply_edits(database, inserted, _plan(database, _text(None, value)))
    assert read_project(inserted).texts[123].raw == value
    apply_edits(inserted, restored, _plan(inserted, _text(value, None)))
    assert read_tables(restored) == read_tables(database)
    assert 123 not in read_project(restored).texts
    with pytest.raises(ProjectError, match="capacity"):
        apply_edits(database, tmp_path / "long", _plan(database, _text(None, "X" * 53)))


def test_edit_backup_and_empty_plan(database, tmp_path):
    source = tmp_path / "lab.zw1"
    with py7zr.SevenZipFile(source, "w") as archive:
        for file in database.iterdir():
            archive.writestr(file.read_bytes(), file.name)
        archive.writestr(b"extra", "extra/table.eod")
    noop = tmp_path / "noop.zw1"
    apply_edits(source, noop, _plan(source))
    assert noop.read_bytes() == source.read_bytes()
    out = tmp_path / "out.zw1"
    apply_edits(source, out, _plan(source, _prop(None, "4A", key=20027)))
    assert read_project(out).functions[42].value(20027) == "4A"
    assert read_project(source).functions[42].value(20027) is None


@pytest.mark.parametrize(
    "change",
    [
        _prop("wrong", "new"),
        _prop(None, "added"),
        _prop(None, None),
        _prop(TITLE, "new"),
        _prop(TITLE, "de_DE@L;en_US@L"),
        _prop(TITLE, "de_DE@Len_US@L;"),
        _prop("Reserve", "k가", index=1),
        _prop("Reserve", "\x1e나", index=1),
        _prop(None, "abc", index=0xEB1F),
        _prop(None, "text", index=0xEAF6),
        _prop("Reserve", "x\0y", index=1),
        _prop("Reserve", "\udfff", index=1),
        _prop(TITLE, None, index=False),
        _prop(TITLE, None, key=20013),
        _prop(TITLE, None) | {"id": 999},
        _prop(TITLE, None) | {"id": True},
        _prop(TITLE, None) | {"table": "Other"},
        _prop(TITLE, None) | {"other": 1},
        _text(CAPTION, "unmarked"),
        _text(CAPTION, "zh_CN@_이;en_US@Text;"),
        _text(CAPTION, None) | {"field": "other"},
        _text(CAPTION, None) | {"table": "Function"},
    ],
)
def test_rejected_changes_leave_no_partial_output(database, tmp_path, change):
    revision = source_revision(database)
    destination = tmp_path / "out.edb"
    with pytest.raises(ProjectError):
        apply_edits(database, destination, _plan(database, _prop(None, "4A", key=20027), change))
    assert not destination.exists()
    assert source_revision(database) == revision


def test_reject_stale_revision_and_duplicate_targets(database, tmp_path):
    target = tmp_path / "out.edb"
    edit = _prop(None, "4A", key=20027)
    with pytest.raises(ProjectError, match="Duplicate"):
        apply_edits(database, target, _plan(database, edit, edit))
    plan = _plan(database, edit)
    (database / "unrelated").write_text("new")
    with pytest.raises(ProjectError, match="revision"):
        apply_edits(database, target, plan)
    assert not target.exists()
    file = tmp_path / "plan.json"
    file.write_text('{"revision":"A","revision":"B","changes":[]}')
    with pytest.raises(ProjectError, match="Duplicate"):
        load_plan(file)
    file.write_text("bad-json")
    with pytest.raises(ProjectError, match="JSON"):
        load_plan(file)


def test_ambiguous_properties_rejected(database, tmp_path):
    file = database / "Function.eod"
    raw = bytearray(file.read_bytes())
    first = next(records(read_tables(database), "Function"))
    start = len(first.prefix) + 10
    raw[start : start + 2] = b"\x6b\xea"
    file.write_bytes(raw)
    with pytest.raises(ProjectError, match="ambiguous"):
        apply_edits(database, tmp_path / "out.edb", _plan(database, _prop(TITLE, None)))


def test_no_template_text_edits(database, tmp_path):
    file = database / "Instance.eod"
    raw = bytearray(file.read_bytes())
    raw[24:26] = b"\0\x15"
    file.write_bytes(raw)
    destination = tmp_path / "out.edb"
    with pytest.raises(ProjectError, match="page text layout"):
        apply_edits(database, destination, _plan(database, _text(CAPTION, None)))
    assert not destination.exists()


@pytest.mark.parametrize("table", ["Page", "Function"])
def test_only_edit_root_property_lists(database, tmp_path, table):
    # Mimic a list immediately after the inline page number / function field.
    path = database / (table + ".eod")
    data = bytearray(path.read_bytes())
    first = next(records(read_tables(database), table))
    pos = data.index(b"\x6b\xea")
    lead = b"\xad\xee07\0" if table == "Page" else b"\xc7\xef\x01\0"
    size = SIZES[table]
    data[pos : size - 5] = lead + data[pos : size - 5 - len(lead)]
    path.write_bytes(data)
    change = _prop(TITLE, None, key=11011 if table == "Page" else 20024)
    change.update(table=table, id=first.id)
    destination = tmp_path / "edited.edb"
    apply_edits(database, destination, _plan(database, change))
    edited = read_project(destination)
    row = edited.pages[91] if table == "Page" else edited.functions[42]
    assert not any((p.key, p.index) == (change["key"], 0) for p in row.properties)
    # The same byte pattern without a recognized predecessor is ambiguous.
    data[pos] ^= 1
    path.write_bytes(data)
    with pytest.raises(ProjectError, match="property start"):
        apply_edits(database, tmp_path / "other.edb", _plan(database, change))


def test_remove_text_requires_complete_remaining_record(database, tmp_path):
    fixed = bytearray(58)
    fixed[24:36] = struct.pack(">HI", 4, 91) * 2
    owners = struct.pack("<HHIHHI", 0xEBF1, 4, 91, 0xEBF2, 4, 91)
    head = owners + b"\x55\xec" + bytes(16)
    (database / "Instance.eod").write_bytes(
        slot("Instance", 123, 30, fixed, head + b"\xff\xff\x5f\xecBefore\0", [])
    )
    (database / "Blob.eod").write_bytes(b"")
    with pytest.raises(ProjectError, match="text-free"):
        apply_edits(database, tmp_path / "edited.edb", _plan(database, _text("Before", None)))


@pytest.mark.parametrize(
    "fields",
    [
        b"\x55\xec" + struct.pack("<d", 10),
        b"\x55\xec" + bytes(16) + b"\x56\xec" + bytes(10) + b"\x59\xec.." + b"\x21\xee",
    ],
)
def test_reject_text_marker_inside_fixed_width_field(database, tmp_path, fields):
    fixed = bytearray(58)
    fixed[24:36] = struct.pack(">HI", 4, 91) * 2
    owners = struct.pack("<HHIHHI", 0xEBF1, 4, 91, 0xEBF2, 4, 91)
    data = owners + fields + b"\xff\xff\x5f\xecABY@"
    (database / "Instance.eod").write_bytes(slot("Instance", 123, 30, fixed, data))
    (database / "Blob.eod").write_bytes(b"")
    target = tmp_path / "invalid.edb"
    revision = source_revision(database)
    with pytest.raises(ProjectError, match="page text boundary"):
        apply_edits(database, target, _plan(database, _text("ABY@", "ABZ@")))
    assert not target.exists()
    assert source_revision(database) == revision


@pytest.mark.parametrize("first,second,body", [(91, 92, 91), (91, 91, 92), (93, 93, 93)])
def test_no_orphaned_or_contradictory_page_text(database, tmp_path, first, second, body):
    fixed = bytearray(58)
    fixed[24:36] = struct.pack(">HIHI", 4, first, 4, second)
    data = struct.pack("<HHIHHI", 0xEBF1, 4, body, 0xEBF2, 4, body)
    (database / "Instance.eod").write_bytes(
        slot("Instance", 123, 30, fixed, data + b"\xff\xff\x5f\xecBefore\0")
    )
    (database / "Blob.eod").write_bytes(b"")
    output = tmp_path / "edited.edb"
    with pytest.raises(ProjectError, match="page text layout"):
        apply_edits(database, output, _plan(database, _text("Before", "After")))
    assert not output.exists()
