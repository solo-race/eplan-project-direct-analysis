import json

import pytest
from conftest import CAPTION, TITLE

from eplan_direct import ProjectError, audit, read_project
from eplan_direct.cli import main
from eplan_direct.geometry import missing_pins, vertical_ends
from eplan_direct.records import records
from eplan_direct.source import read_tables


def test_raw_text_identity_and_properties(database):
    project = read_project(database)
    assert project.pages[91].number == "07"
    assert project.pages[91].properties[0].value == TITLE
    assert project.texts[123].raw == CAPTION
    assert project.nearby(42, dx=1, dy=3) == [project.texts[123]]
    assert not project.nearby(55, dx=1, dy=3)
    assert project.functions[42].value(20024, 1) == "Reserve"
    assert project.functions[42].value(20025) is None
    assert [f.id for f in project.find("ZX801", group="LAB")] == [42, 55]
    assert [(r.slot, r.id) for r in records(read_tables(database), "Function")] == [
        (0, 42),
        (2, 55),
        (3, 74),
    ]


def test_ports_and_scoped_findings(database):
    project = read_project(database)
    assert project.ports(42) == {0, 2}
    assert project.links(42) == list(project.connections.values())
    assert project.connections[12].a.label == "ZX801:31"
    assert project.connections[12].b.label == ""
    with pytest.raises(KeyError):
        project.ports(999)
    findings = list(audit(project, group="LAB", expected_ports={502: 2}))
    assert [(item.rule, item.function_ids) for item in findings] == [
        ("port-count", (55,)),
        ("repeated-tag", (42, 55)),
    ]
    assert not list(audit(project, group="LAB", frame=(50, 50)))
    assert [(f.rule, f.function_ids) for f in audit(project, group="AUX")] == [("no-ports", (74,))]


def test_vector_endpoints_are_not_crossings(database):
    symbol = read_project(database).functions[42]
    scale = 72 / 25.4
    # First segment ends at a pin. The second passes straight through one.
    paths = [
        {
            "items": [
                ("l", (12 * scale, 0), (12 * scale, 25.5 * scale)),
                ("l", (17 * scale, 0), (17 * scale, 50 * scale)),
            ]
        }
    ]
    ends = vertical_ends(paths, 50 * scale)
    assert missing_pins(symbol, [(0, 0), (5, 0)], ends, tolerance=0.01) == [(17, 24.5)]


def test_entry_file_resolves_sibling_only(database):
    entry = database.with_suffix(".elk")
    entry.write_text("lab.edb\n", encoding="utf-16")
    assert read_project(entry).texts == read_project(database).texts
    for ref in ["../lab.edb", r"..\lab.edb", "absent.edb"]:
        entry.write_text(ref, encoding="utf-16")
        with pytest.raises(ProjectError):
            read_project(entry)


@pytest.mark.parametrize(
    ("name", "offset"),
    [
        ("Page.eox", 0),
        ("Function.eod", 330),
        ("Instance.eod", 69),
        ("Connection.eod", -5),
        ("Blob.eod", -7),
    ],
)
def test_inconsistent_record_rejected(database, name, offset):
    file = database / name
    content = bytearray(file.read_bytes())
    content[offset] ^= 1
    file.write_bytes(content)
    with pytest.raises(ProjectError):
        read_project(database)


@pytest.mark.parametrize(
    ("cmd", "options", "count"),
    [
        ("pages", ["--group", "AUX"], 1),
        ("functions", ["--tag", "ZX801", "--frame", "50", "50"], 1),
        ("connections", ["--tag", "ZX801", "--group", "LAB", "--page", "07"], 3),
        ("texts", ["--contains", "蓝灯"], 1),
        ("audit", ["--expect-ports", "502", "2", "--group", "LAB"], 2),
    ],
)
def test_cli_json(database, capsys, cmd, options, count):
    assert main([cmd, str(database), *options]) == 0
    assert len(json.loads(capsys.readouterr().out)) == count


def test_cli_failure_is_not_an_empty_result(database, capsys):
    (database / "Blob.eod").unlink()
    assert main(["summary", str(database)]) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert "overflow" in captured.err


@pytest.mark.parametrize(
    ("table", "marker"), [("Connection", b"\x03\xfa"), ("Instance", b"\x5f\xec")]
)
def test_field_marker_inside_record_id_is_not_a_field(database, table, marker):
    import struct
    import zlib

    file = database / f"{table}.eod"
    data = bytearray(file.read_bytes())
    key = int.from_bytes(marker + marker[::-1], "big")
    struct.pack_into(">I", data, 0, key)
    if table == "Connection":
        struct.pack_into("<I", data, 373 + 2 + 4, key)
    else:
        body = b"\x61\xea" + struct.pack("<HI", 30, key) + marker + b"demo\0"
        packed = zlib.compress(body)
        data[58:68] = b"\x00\x02" + struct.pack("<II", len(body), len(packed))
        data[68 : 68 + len(packed)] = packed
    file.write_bytes(data)
    project = read_project(database)
    if table == "Connection":
        assert project.connections[key].a.label == "ZX801:31"
    else:
        assert project.texts[key].raw == "demo"
