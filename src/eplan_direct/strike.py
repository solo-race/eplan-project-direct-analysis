"""Add an independent diagonal graphic. Never detach or delete a circuit."""

import re
import struct

from ._instance_index import insert_lines
from .graphics import (
    Stroke,
    bounds,
    drawing_settings,
    frame_size,
    outlines,
    position,
    shape,
    strike_line,
    symbol_key,
    symbols,
)
from .records import Record, be, function_head, page_owners, records
from .source import ProjectError

# Plain lines only: layer, optional style/palette/width, endpoints, zero fill.
_PLAIN = re.compile(
    rb"\xfb\xeb\x64\0(?:\xfc\xeb..)?(?:\xfd\xeb..)?(?:\xfe\xeb.{8})?"
    rb"\x73\xec.{16}\x74\xec.{16}\0{2,}",
    re.DOTALL,
)


def _template(row: Record, page: int) -> bool:
    return (
        not row.compressed
        and row.prefix[24:36] == struct.pack(">HI", 4, page) * 2
        and not any(row.prefix[36:57])
        and row.prefix[57] in (0, 1)
        and row.body.startswith(page_owners(page))
        and _PLAIN.fullmatch(row.body[16:]) is not None
    )


def _placement(row: Record, pages: set[int], library: dict) -> tuple[int, Stroke]:
    page = be(row.prefix, 274, 4)
    head = function_head(row.body)
    first, last = head.find(b"\x1e\xeb"), head.find(b"\x1f\xeb")
    if (
        row.kind != 17
        or page not in pages
        or row.prefix[272:284] != struct.pack(">HI", 4, page) * 2
        or page_owners(page) not in head
        or row.body.count(page_owners(page)) != 1
        or b"\x5a\xed" not in head
        or row.body.count(b"\x5a\xed") != 1
        or any(row.body.count(m) > 1 for m in (b"\x4d\xef", b"\x1e\xeb", b"\x1f\xeb"))
        or (first != last and (first < 0 or last != first + 18 or last + 18 > len(head)))
    ):
        raise ProjectError(f"Unsupported Function placement: {row.id}")
    point = position(head, b"\x5a\xed")
    symbol = library.get(symbol_key(head))
    geometry = outlines(head, symbol)
    if not geometry or (symbol and geometry is symbol.shapes and symbol.skipped):
        raise ProjectError(f"Cannot resolve symbol geometry for Function {row.id}")
    a, b = bounds(geometry)
    if a == b:
        raise ProjectError(f"No symbol extent for Function {row.id}")
    return page, strike_line(point, geometry)


def add_strikes(
    tables: dict[str, bytes], targets: list[int]
) -> tuple[dict[str, bytes], list[dict]]:
    """Check page, symbol, previous geometry and reusable space for every mark."""
    pages = {r.id for r in records(tables, "Page") if r.kind == 4}
    chosen = set(targets)
    functions = {r.id: r for r in records(tables, "Function") if r.id in chosen}
    if missing := chosen - functions.keys():
        raise ProjectError(f"Missing Function: {min(missing)}")
    keys = {k for r in functions.values() if (k := symbol_key(function_head(r.body))) is not None}
    library = symbols(tables, keys)
    placements = [_placement(functions[key], pages, library) for key in targets]
    selected = {page for page, _ in placements}

    _, frame_id = drawing_settings(tables)
    frames = set()
    templates = {}
    existing = set()
    for row in records(tables, "Instance"):
        owner, page = struct.unpack_from(">HI", row.prefix, 24)
        if owner == 21 and row.kind == 89 and (frame_id is None or page == frame_id):
            if size := frame_size(row.body):
                frames.add(size)
        if row.kind != 31 or owner != 4 or page not in selected:
            continue
        if _template(row, page):
            templates.setdefault(page, row)
        line = shape(31, row.body)
        if line:
            existing.add((page, frozenset(line.points)))
    if len(frames) > 1 or (frame_id is not None and not frames):
        raise ProjectError("Cannot determine the plot frame for marking")
    frame = frames.pop() if frames else None

    lines = []
    for function, (page, mark) in zip(targets, placements, strict=True):
        if page not in templates:
            raise ProjectError(f"Page {page} has no supported plain line template")
        if any(
            not (0 <= x <= 5000 and 0 <= y <= 5000) or (frame and (x > frame[0] or y > frame[1]))
            for x, y in mark.points
        ):
            raise ProjectError(f"Cannot mark off-frame Function {function}")
        geometry = (page, frozenset(mark.points))
        if geometry in existing:
            raise ProjectError(f"Strike already present for Function {function}")
        existing.add(geometry)
        # Explicit solid stroke; no attachment to an electrical object.
        body = page_owners(page) + struct.pack("<HHHHHd", 0xEBFB, 100, 0xEBFC, 0, 0xEBFE, 1.0)
        body += struct.pack("<HddHdd", 0xEC73, *mark.points[0], 0xEC74, *mark.points[1])
        if shape(31, body) != Stroke(mark.points, width=1.0):
            raise ProjectError("Ambiguous strike coordinates")
        lines.append((templates[page], body))
    updates, ids = insert_lines(tables, lines)
    marks = [
        {"function_id": key, "page_id": page, "instance_id": ident, "points_mm": mark.points}
        for key, (page, mark), ident in zip(targets, placements, ids, strict=True)
    ]
    return updates, marks


def verify_strikes(tables: dict[str, bytes], marks: list[dict]) -> None:
    """Rebuild the logical indexes from staged rows, then check the new lines."""
    insert_lines(tables, [])
    pending = {m["instance_id"]: m for m in marks}
    for row in records(tables, "Instance"):
        if row.id not in pending:
            continue
        mark = pending.pop(row.id)
        if (
            row.kind != 31
            or not _template(row, mark["page_id"])
            or shape(31, row.body) != Stroke(mark["points_mm"], width=1.0)
        ):
            raise ProjectError(f"Failed to verify strike Instance {row.id}")
    if pending:
        raise ProjectError("Missing staged strike")
