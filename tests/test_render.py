"""Offline drawing and rendering tests. No exported drawings are inputs."""

import math
import shutil
import struct
import subprocess
import zlib
from dataclasses import asdict
from pathlib import Path

import py7zr
import pytest
from conftest import prop, slot

from eplan_direct.graphics import (
    Arc,
    Label,
    Stroke,
    Symbol,
    display,
    drawing_settings,
    frame_labels,
    outlines,
    pin_names,
    placed,
    shape,
    strike_line,
    symbol_key,
    symbols,
    title_fields,
)
from eplan_direct.model import Connection, Endpoint, Function, Page, Property
from eplan_direct.reader import read_project
from eplan_direct.render import (
    _captions,
    _Placement,
    _routes,
    _sheet_commands,
    _sheets,
    _write_pdf,
    render_pdf,
)
from eplan_direct.source import ProjectError, read_images, read_tables


def xy(marker, x, y):
    return struct.pack("<Hdd", marker, x, y)


def test_graphic_shapes_and_placement():
    assert shape(31, xy(0xEC74, 6, 4)) == Stroke(((0, 0), (6, 4)))
    polyline = shape(34, xy(0xECCD, 0, 2) + xy(0xECCD, 5, 6) + b"\xcf\xec\x01")
    assert placed(polyline, (1, 2)) == Stroke(((1, 4), (6, 8)), fill=True)
    arc = shape(32, xy(0xEC8B, 3, 4) + xy(0xEC8C, -2, 0))
    assert arc == Arc((3, 4), 2, 0, math.tau)
    assert strike_line((10, 10), [arc]) == Stroke(((9.5, 10.5), (16.5, 17.5)))
    text = xy(0xEC55, 2, 3) + struct.pack("<HdHB", 0xEE21, 3, 0xEE26, 5) + b"\x5f\xecD1\0"
    assert shape(30, text) == Label((2, 3), "D1", 3, align=5)
    assert display("en_US@;fr_FR@Lampe;de_DE@Licht;") == "Lampe"
    assert display("fr_FR@Lampe;de_DE@Licht;", "de_DE") == "Licht"
    assert display("name@example.com;") == "name@example.com;"
    assert shape(777, text) is None
    with pytest.raises(ProjectError, match="Truncated"):
        shape(31, b"\x73\xec\0")
    with pytest.raises(ProjectError, match="Non-finite"):
        shape(32, xy(0xEC8C, math.nan, 0))


def test_packed_vertices_dashed_strokes_and_rotated_ellipses():
    marker = b"\x82\x03\x6d"
    array = struct.pack("<II4d", 36, 2, 1, 3, 9, 7)
    style = struct.pack("<HHHd", 0xEBFC, 1, 0xEBFE, 0.35)
    polyline = shape(34, style + marker + array)
    assert placed(polyline, (2, 0)) == Stroke(((3, 3), (11, 7)), dashed=True, width=0.35)
    with pytest.raises(ProjectError, match="Invalid polyline"):
        shape(34, marker + array[:-1])
    ellipse = shape(32, xy(0xEC8C, 0, -5) + struct.pack("<Hd", 0xEC8D, 0.5))
    assert ellipse == Arc((0, 0), 5, 0, math.tau, 0.5, -math.pi / 2)


@pytest.mark.parametrize("end", [(10, 4), (4, 10)])
def test_shield_uses_placed_box_instead_of_library_extents(end):
    box = xy(0xEB1E, 0, 0) + xy(0xEB1F, *end)
    shield = xy(0xF0DD, 0, 0) + xy(0xF0DE, *end)
    line = shape(90, shield)
    assert line.dashed and line.points[0] == line.points[-1]
    assert (0, 0) not in line.points
    assert tuple(max(v) for v in zip(*line.points, strict=True)) == end
    assert outlines(box + b"\x65\xea\x5a\0" + shield, None) == [line]
    assert not outlines(box + shield, None)[0].dashed


def test_designations_preserve_port_order():
    names = b"A\0\0Z9\0"
    packed = b"\x80\x03\xb9" + struct.pack("<II", len(names) + 4, 3) + names
    assert pin_names(packed) == ["A", "", "Z9"]
    assert pin_names(b"\x19\xebA\0\x19\xeb\0\x19\xebZ9\0") == ["A", "", "Z9"]
    with pytest.raises(ProjectError, match="Truncated drawing string"):
        pin_names(packed[:-1])


def test_pin_text_is_relative_to_pin_and_default_tag_clears_symbol():
    fn = Function(82, 91, 17, 1, "L7", 20, 10, (), ())
    symbol = Symbol(
        {0: ((3, 4), 1), 1: ((3, -6), 4)},
        [Stroke(((-5, 4), (8, -6)))],
    )
    body = b"\x19\xebA\0\x19\xebB\0"
    for mode in (2, 1):
        body += b"\x65\xea\x35\0" + xy(0xEC55, mode, 1)
        body += struct.pack("<HHHHHBHB", 0xED63, 20028, 0xED64, 1, 0xEE19, mode, 0xEE26, 9)
    item = _Placement(17, 82, (20, 10), None, body, fn.tag, fn)
    tag, first, second = _captions(item, symbol)
    assert tag.point == (-7, -1) and tag.align == 6
    assert first == Label((5, 5), "A", 1.55, align=9)
    assert second == Label((3.6, -6), "B", 1.55, align=4)


def table(tables, name, data, trailer=1):
    index = bytearray(64)
    index[:4] = b"\xfeS\x02\x02"
    struct.pack_into(">H", index, 13, len(data))
    struct.pack_into(">I", index, 33, 1)
    tables[name + ".eox"] = bytes(index)
    tables[name + ".eod"] = bytes(data) + b"\x0a" + bytes(trailer - 1)


def drawing_row(size, key, kind, data):
    fixed = bytearray(size)
    struct.pack_into(">IH", fixed, 0, key, kind)
    return fixed + b"\xff\xff\x61\xea" + struct.pack("<HI", kind, key) + data


def test_library_order_from_project_settings():
    tables = {}
    names = b"NOT_USED\0ABC\0"
    listing = b"\x95\x03\x92" + struct.pack("<II", len(names) + 4, 2) + names
    setting = drawing_row(143, 61, 14, listing)
    name = b"TrDMProject.EmbeddedMasterDataLibraries.SymbolLibs"
    setting[26 : 26 + len(name)] = name
    table(tables, "Settings.xdb/Setting", setting, 5)
    symbol = bytearray(26)
    struct.pack_into(">I", symbol, 0, 12)
    struct.pack_into(">H", symbol, 24, 73)
    table(tables, "ABC.sdb/Symbol", symbol)
    data = b"\x97\xed\x30\0\xbd\xed\x09\0" + xy(0xEDBE, -2, 4) + b"\xbf\xed\x08\xff\xff"
    variant = drawing_row(32, 81, 15, data)
    struct.pack_into(">IB", variant, 26, 12, 2)
    table(tables, "ABC.sdb/Variant", variant)
    line = drawing_row(31, 77, 31, xy(0xEC74, -2, 4))
    struct.pack_into(">I", line, 26, 81)
    table(tables, "ABC.sdb/Instance", line)

    key = symbol_key(struct.pack("<HHHHHB", 0xEF4D, 1, 0xEF4E, 73, 0xEF4F, 2))
    assert key == (1, 73, 2)
    assert not symbols(tables, {(0, 73, 2)})
    result = symbols(tables, {key})[key]
    assert result.pins == {9: ((-2, 4), 8)}
    assert result.shapes == [Stroke(((0, 0), (-2, 4)))]
    short = drawing_row(31, 78, 34, xy(0xECCD, 4, 1))
    struct.pack_into(">I", short, 26, 81)
    table(tables, "ABC.sdb/Instance", short)
    result = symbols(tables, {key})[key]
    assert result.skipped == result.short_paths == 1
    assert not result.shapes
    line[35] ^= 1
    table(tables, "ABC.sdb/Instance", line)
    with pytest.raises(ProjectError, match="header mismatch"):
        symbols(tables, {key})


def test_plot_frame_uses_settings_and_selected_title_fields():
    tables = {}
    setting = drawing_row(143, 90, 14, b"\xf2\xffSYNTH\0")
    name = b"TrDMProject.Frame"
    setting[26 : 26 + len(name)] = name
    table(tables, "Settings.xdb/Setting", setting, 5)
    form = bytearray(89)
    struct.pack_into(">IH", form, 0, 73, 21)
    form[25:30] = b"synth"
    table(tables, "Form", form, 5)
    assert drawing_settings(tables) == ("", 73)
    project = b"\x6b\xea" + struct.pack("<HH", 10011, 0) + b"System\0"
    project += struct.pack("<HH", 10019, 0) + b"Non-drawing field\0\xff\xff"
    table(tables, "Project", drawing_row(40, 3, 14, project), 5)
    fields = title_fields(tables)
    assert fields == {10011: "System"}
    page = Page(8, "6", "TEST", (Property(11011, 0, "en_US@Page;fr_FR@Feuille;"),))
    slots = [
        xy(0xEC55, 8, 2) + b"\x26\xee\x0a" + struct.pack("<HH", 0xED63, k)
        for k in (10011, 11011, 10019)
    ]
    frames = [Stroke(((22, 0), (22, 4)))]
    labels = list(frame_labels(page, fields, slots, frames, "fr_FR"))
    assert [label.text for label in labels] == ["System", "Feuille"]
    assert labels[1].limit == 13


def test_wires_require_matching_endpoints_and_drawing_junctions():
    wires = [Connection(4, 9, Endpoint(17, 5, 0, None), Endpoint(70, 6, 0, None))]
    pins = {(17, 5, 0): ((0, 0), 2), (70, 6, 0): ((3, 2), 4)}
    assert _routes(pins, wires) == ([], [4])
    pins[(17, 11, 1)] = ((3, 0), 8)
    pins[(17, 11, 2)] = ((3, 0), 1)
    assert _routes(pins, wires) == ([], [4])  # Don't route through a component.
    pins[(42, 11, 1)] = pins.pop((17, 11, 1))
    pins[(42, 11, 2)] = pins.pop((17, 11, 2))
    assert _routes(pins, []) == ([], [])
    segments, missing = _routes(pins, wires * 2)
    assert not missing
    assert set(segments) == {Stroke(((0, 0), (3, 0))), Stroke(((3, 0), (3, 2)))}
    pins[(42, 12, 1)] = ((3, 0), 8)  # Multiple candidates: don't guess.
    assert _routes(pins, wires) == ([], [4])
    pins[(70, 6, 0)] = ((0, 0), 8)
    assert _routes(pins, wires) == ([], [])


@pytest.mark.parametrize("direction", [2, 8])
def test_potential_on_a_through_junction(direction):
    left, right = Endpoint(17, 1, 0, None), Endpoint(17, 2, 0, None)
    potential = Endpoint(93, 4, 0, None)
    wires = [Connection(101, 9, left, right), Connection(102, 9, potential, right)]
    pins = {
        (17, 1, 0): ((0, 0), 2),
        (42, 3, 0): ((5, 0), 8),
        (42, 3, 1): ((5, 0), 2),
        (93, 4, 0): ((5, 0), direction),
        (17, 2, 0): ((10, 0), 8),
    }
    segments, missing = _routes(pins, wires)
    assert not missing
    assert set(segments) == {Stroke(((0, 0), (5, 0))), Stroke(((5, 0), (10, 0)))}
    pins[(93, 4, 0)] = ((5, 0.00001), direction)
    assert _routes(pins, wires) == ([], [101, 102])
    pins[(93, 4, 0)] = ((5, 0), direction)
    pins[(42, 7, 0)] = pins.pop((42, 3, 0))
    assert _routes(pins, wires) == ([], [101, 102])


def test_page_owners_report_skipped_records_and_filter(database):
    tables = read_tables(database)
    for ident, owner, kind in [(124, 21, 89), (125, 51, 31), (126, 4, 807)]:
        prefix = bytearray(58)
        struct.pack_into(">HI", prefix, 24, owner, 91)
        body = xy(0xF0D4 if kind == 89 else 0xEC74, 190, 125)
        tables["Instance.eod"] += slot("Instance", ident, kind, prefix, body)
    index = bytearray(tables["Instance.eox"])
    struct.pack_into(">I", index, 33, 4)
    tables["Instance.eox"] = bytes(index)
    sheets, frame, unassigned = _sheets(tables, "LAB", "07", [91])
    assert len(sheets) == 1 and frame == (190, 125) and not unassigned
    report, commands = _sheet_commands(sheets[0], {}, frame, {42})
    assert report["skipped_records_by_kind"] == {807: 1}
    assert report["without_symbol_geometry"] == 2
    assert report["unrouted_connection_ids"] == [12, 13, 14]
    assert report["strike"] == [42]
    assert [item["text"] for layer, item in commands if layer == "drawing"] == ["蓝灯"]
    assert [item["points"] for layer, item in commands if layer == "strike"] == [
        ((9, 21.5), (15, 27.5))
    ]


def test_independent_description_position(database):
    sheets, _, _ = _sheets(read_tables(database), "LAB", None, None)
    item = sheets[0].items[0]
    item.body += (
        b"\x65\xea\x35\0"
        + xy(0xEC55, 7, 3)
        + b"\x56\xec\xff\xff\xff\xff\xff\x7f"
        + struct.pack("<HH", 0xED63, 20027)
    )
    _, commands = _sheet_commands(sheets[0], {}, None, set())
    labels = [obj for layer, obj in commands if layer == "label" and obj["text"] == "Lampe"]
    assert labels[0]["point"] == (19, 27.5)


@pytest.mark.parametrize(
    ("tag", "angle", "align", "expected"),
    [
        ("K1", 0, 3, (7, 6.65)),
        ("K1\nA", math.pi / 2, 5, (12.13, 11)),
        ("K1\nA", 0, 12, (7, 5.09)),
    ],
)
def test_inferred_description_follows_visible_tag(tag, angle, align, expected):
    fn = Function(82, 91, 17, 1, tag, 20, 10, (), (Property(20027, 0, "Relay"),))
    body = b"\x65\xea\x35\0" + xy(0xEC55, 7, 11)
    body += struct.pack("<HHHdHdHB", 0xED63, 20010, 0xEE21, 3, 0xEE22, angle, 0xEE26, align)
    item = _Placement(17, 82, (20, 10), None, body, tag, fn)
    designation, detail = _captions(item, None)
    assert designation == Label((7, 11), tag, 3, angle, align)
    assert detail.point == pytest.approx(expected)
    assert (detail.text, detail.angle, detail.align) == ("Relay", angle, 1 + (align - 1) % 3)


def test_render_new_vector_pdf(database, tmp_path):
    output = tmp_path / "preview.pdf"
    original = read_tables(database)
    python = Path("/usr/bin/python3")
    if (
        not python.exists()
        or subprocess.run(
            [python, "-I", "-B", "-c", "import cairo"], capture_output=True
        ).returncode
    ):
        with pytest.raises(ProjectError, match="PDF rendering requires"):
            render_pdf(database, output)
        assert not output.exists()
        return
    report = render_pdf(database, output, page="07", strike=[42])
    assert report["approximate"] and report["frame_source"] == "fit"
    assert [p["group"] for p in report["pages"]] == ["AUX", "LAB"]
    assert [p["strike"] for p in report["pages"]] == [[], [42]]
    assert read_tables(database) == original
    pdf = output.read_bytes()
    assert pdf.startswith(b"%PDF-") and pdf.rstrip().endswith(b"%%EOF")
    if reader := shutil.which("pdftotext"):
        text = subprocess.check_output([reader, "-layout", output, "-"])
        assert text.count(b"ZX801") == 3 and b"Marked 42" in text
    with pytest.raises(ProjectError, match="already exists"):
        render_pdf(database, output)
    assert output.read_bytes() == pdf

    # Without a plot frame, text ink can extend well beyond the insertion
    # point. A long vertical caption must not be clipped to the point bounds.
    fixed = bytearray(58)
    struct.pack_into(">HI", fixed, 24, 4, 92)
    label = xy(0xEC55, 124, 45) + struct.pack("<Hd", 0xEE22, math.pi / 2)
    label += b"\x5f\xec" + b"X" * 40 + b"\0"
    (database / "Instance.eod").write_bytes(slot("Instance", 83, 30, fixed, label))
    report = render_pdf(database, tmp_path / "long.pdf", group="AUX")
    assert report["pages"][0]["bounds_mm"][1][1] > 90


def test_pdf_checks_visible_text_ink(database, tmp_path):
    python = Path("/usr/bin/python3")
    if (
        not python.exists()
        or subprocess.run(
            [python, "-I", "-B", "-c", "import cairo"], capture_output=True
        ).returncode
    ):
        pytest.skip("System Cairo is not available")
    angle = math.pi / 2
    labels = [
        Label((20, 30), "TAG", 3, align=3),
        Label((20, 28.2), "DETAIL", 3, align=3),
        Label((40, 10), "ROT\nVERT", 2.5, angle, 10),
        Label((43.8, 10), "VERT", 2.5, angle, 10),
        Label((40, 10), "  \n\t", 2.5, angle, 10),
        Label((20, 37), "CLEAR", 3, align=3),
        Label((0, 50), "OUT", 3, math.pi, 10),
        Label((0, 50), "OUT", 3, math.pi, 10),
    ]
    sheets, _, _ = _sheets(read_tables(database), "LAB", None, None)
    report, _ = _sheet_commands(sheets[0], {}, (80, 60), set())
    commands = [("label", asdict(label)) for label in labels]
    _write_pdf(tmp_path / "ink.pdf", [(report, commands)], {}, fit=False, check_text=True)
    collisions = {
        frozenset((label["command"], label["line"], label["text"]) for label in pair["labels"])
        for pair in report["text_overlaps"]
    }
    assert collisions == {
        frozenset({(1, 1, "TAG"), (2, 1, "DETAIL")}),
        frozenset({(3, 2, "VERT"), (4, 1, "VERT")}),
    }
    for pair in report["text_overlaps"]:
        (x0, y0), (x1, y1) = pair["overlap_mm"]
        assert 0 < x0 < x1 < 80 and 0 < y0 < y1 < 60


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"group": "LAB", "page_ids": [91, 92]}, "unselected page"),
        ({"group": "LAB", "strike": [74]}, "unplaced Function"),
        ({"page": "88"}, "No pages"),
        ({"frame": (1, 1), "strike": [42]}, "off-frame"),
        ({"frame": (14, 30), "strike": [42]}, "off-frame"),  # Only the endpoint is outside.
        ({"frame": (math.nan, 5)}, "Frame dimensions"),
    ],
)
def test_bad_selection_does_not_create_pdf(database, tmp_path, options, message):
    output = tmp_path / "out.pdf"
    with pytest.raises(ProjectError, match=message):
        render_pdf(database, output, **options)
    assert not output.exists()


def test_off_frame_geometry_cannot_report_a_successful_strike(database):
    sheets, _, _ = _sheets(read_tables(database), "LAB", None, None)
    target = next(item for item in sheets[0].items if item.id == 42)
    target.point = (1, 5)
    target.body = xy(0xEB1E, -12, -2) + xy(0xEB1F, -4, 2)
    with pytest.raises(ProjectError, match="off-frame"):
        _sheet_commands(sheets[0], {}, (100, 80), {42})


def test_property_index_and_text_cannot_create_a_placement(database, tmp_path):
    # The index bytes resemble a coordinate marker and the text decodes as
    # two finite, on-sheet doubles, but the Function has no insertion point.
    prefix = bytearray(326)
    struct.pack_into(">I", prefix, 274, 91)
    data = b"\xf6\xea" + prop(20013, "ZX") + b"\xff\xff\x6b\xea"
    data += prop(20024, "DDDDDD$@DDDDDD4@", 0xED5A) + b"\xff\xff"
    table_file = database / "Function.eod"
    row = slot("Function", 42, 17, prefix, data)
    table_file.write_bytes(row + table_file.read_bytes()[len(row) :])
    output = tmp_path / "strike.pdf"
    with pytest.raises(ProjectError, match="unplaced Function"):
        render_pdf(database, output, group="LAB", frame=(100, 80), strike=[42])
    assert not output.exists()
    fn = read_project(database).functions[42]
    assert fn.x is fn.y is None


def test_nested_object_cannot_replace_a_functions_box_or_symbol(database):
    fake_key = struct.pack("<HHHHHB", 0xEF4D, 1, 0xEF4E, 73, 0xEF4F, 2)
    box = xy(0xEB1E, 20, 20) + xy(0xEB1F, 25, 25)
    data = xy(0xED5A, 10, 15) + b"\x65\xea\x35\0" + fake_key + box
    tables = read_tables(database)
    prefix = bytearray(326)
    struct.pack_into(">I", prefix, 274, 91)
    row = slot("Function", 42, 17, prefix, data)
    tables["Function.eod"] = row + tables["Function.eod"][len(row) :]
    sheets, _, _ = _sheets(tables, "LAB", None, None)
    target = next(item for item in sheets[0].items if item.id == 42)
    assert target.key is None
    _, commands = _sheet_commands(sheets[0], {}, (100, 80), {42})
    assert [obj["points"] for layer, obj in commands if layer == "strike"] == [((7, 12), (13, 18))]


def test_render_protects_database(database):
    with pytest.raises(ProjectError, match="source database"):
        render_pdf(database, database / "preview.pdf")


def test_round_symbol_strike_is_centered_on_body_not_an_outlying_lead():
    ring = Arc((6, 0), 5, 0, math.tau)
    lead = Stroke(((11, 0), (17, 0)))
    (x0, y0), (x1, y1) = strike_line((10, 20), [ring, lead]).points
    assert (x0 + x1, y0 + y1) == pytest.approx((32, 40))
    assert math.dist((x0, y0), (x1, y1)) == pytest.approx(13)
    assert x0 > 10 and x1 < 22


def test_image_references_are_project_local(database, tmp_path):
    images = database / "Images"
    images.mkdir()
    (images / "diagram.PNG").write_bytes(b"diagram")
    refs = {
        r"$(IMG)\diagram.PNG",
        r"$(IMG)\../outside.png",
        r"$(IMG)\..\outside.png",
        r"$(IMG)\nested\diagram.PNG",
        r"$(IMG)\drawing.jpg",
        str(tmp_path / "outside.png"),
    }
    (database / "outside.png").write_bytes(b"not an image resource")
    expected = {r"$(IMG)\diagram.PNG": b"diagram"}
    assert read_images(database, refs) == expected
    archive = tmp_path / "art.zw1"
    with py7zr.SevenZipFile(archive, "w") as out:
        out.writestr(b"diagram", "Images/diagram.PNG")
        out.writestr(b"other", "Images/nested/diagram.PNG")
    assert read_images(archive, refs) == expected
    (images / "link.png").symlink_to(database / "outside.png")
    with pytest.raises(ProjectError, match="linked"):
        read_images(database, {r"$(IMG)\link.png"})


def test_embedded_png_is_drawn_and_invalid_data_stops_publication(database, tmp_path):
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 1, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(b"\0\xff\0\0\0\xff\0")) + chunk(b"IEND", b"")
    fixed = bytearray(58)
    struct.pack_into(">HI", fixed, 24, 4, 91)
    data = xy(0xF0D3, 4, 5) + xy(0xF0D4, 24, 15) + b"\xe7\xf0$(IMG)\\unit.png\0"
    (database / "Instance.eod").write_bytes(slot("Instance", 80, 91, fixed, data))
    dest = tmp_path / "image.pdf"
    try:
        missing = render_pdf(database, tmp_path / "missing.pdf", group="LAB")
    except ProjectError as exc:
        assert "PDF rendering requires" in str(exc)
        return
    assert missing["pages"][0]["skipped_records_by_kind"] == {91: 1}
    (database / "Images").mkdir()
    file = database / "Images" / "unit.png"
    file.write_bytes(b"not a PNG")
    with pytest.raises(ProjectError, match="Invalid embedded PNG"):
        render_pdf(database, dest, group="LAB")
    assert not dest.exists()
    file.write_bytes(png)
    page = render_pdf(database, dest, group="LAB")["pages"][0]
    assert page["images"] == 1 and page["skipped_records_by_kind"] == {}
    assert b"/Subtype /Image" in dest.read_bytes()


def test_location_order_and_filter_keep_project_page_numbers(database):
    tables = read_tables(database)
    pages = bytearray(tables["Page.eod"])
    locations = []
    for i, name in enumerate((b"LAB", b"AUX")):
        record = bytearray(100)
        struct.pack_into(">IH", record, 0, 34 + i, 6)
        struct.pack_into(">H", record, 26, 1200)
        record[28:31] = name
        struct.pack_into("<d", record, 92, 2.5 + i)
        struct.pack_into(">HI", pages, 512 * i + 38, 6, 34 + i)
        locations.append(record + b"\x0a" + bytes(4))
    tables["Page.eod"] = bytes(pages)
    table(tables, "Location", record, 5)
    index = bytearray(tables["Location.eox"])
    struct.pack_into(">I", index, 33, len(locations))
    tables["Location.eox"] = bytes(index)
    tables["Location.eod"] = b"".join(locations)

    sheets, _, _ = _sheets(tables, None, None, None)
    assert [(s.page.group, s.project_page) for s in sheets] == [("LAB", 1), ("AUX", 2)]
    sheets, _, _ = _sheets(tables, "AUX", None, None)
    assert len(sheets) == 1 and sheets[0].project_page == 2
    # A stale name means the order cannot be tied back to these Page records.
    tables["Location.eod"] = tables["Location.eod"].replace(b"LAB", b"OLD")
    sheets, _, _ = _sheets(tables, None, None, None)
    assert [s.page.group for s in sheets] == ["AUX", "LAB"]


def test_grid_numbers_per_row_and_frame_metadata():
    page = Page(8, "3", "TEST", (Property(11022, 0, "Editor"),))
    slots = [
        xy(0xEC55, x, y) + struct.pack("<HH", 0xED63, key)
        for x, y, key in (
            (30, 50, 19005),
            (10, 50, 19005),
            (10, 40, 19005),
            (2, 5, 11022),
            (4, 5, 25020),
            (6, 5, 10300),
        )
    ]
    labels = list(frame_labels(page, {25020: "5", 10300: "9"}, slots, [], ""))
    assert [s.text for s in labels] == ["1", "0", "0", "Editor", "5", "9"]
