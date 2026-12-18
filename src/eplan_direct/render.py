"""Offline sheet previews from project records; never uses an exported drawing."""

import base64
import json
import math
import os
import re
import subprocess
from collections import Counter, defaultdict, deque
from collections.abc import Collection, Iterable, Iterator
from dataclasses import asdict, dataclass, field, replace
from itertools import pairwise, product
from pathlib import Path
from tempfile import TemporaryDirectory

from .geometry import Point
from .graphics import (
    EXTRA,
    LIBRARY,
    ORIGIN,
    Arc,
    Key,
    Label,
    Picture,
    Shape,
    Stroke,
    Symbol,
    add,
    auxiliary,
    bounds,
    display,
    drawing_settings,
    frame_labels,
    frame_size,
    location_order,
    number,
    outlines,
    picture,
    pin_names,
    placed,
    position,
    shape,
    strike_line,
    symbol_key,
    symbols,
    title_fields,
)
from .model import Connection, Function, Page
from .reader import _connection, _function, _page, _properties, _tag
from .records import be, function_head, records
from .source import ProjectError, _sidecar, read_images, read_tables

Pin = tuple[int, int, int]  # table kind, local object ID, internal port
Pins = dict[Pin, tuple[Point, int]]


def _routes(pins: Pins, links: Iterable[Connection]) -> tuple[list[Stroke], list[int]]:
    """Trace opposing pins on the same grid line, not arbitrary endpoint pairs.

    Only kind-42 drawing junctions may pass through to another port. A nearby
    line is a candidate, NOT a wire until a Connection confirms both ends.
    """
    lanes = defaultdict(lambda: defaultdict(lambda: defaultdict(list)))
    for pin, (point, direction) in pins.items():
        vertical = direction in (1, 4)
        lane = lanes[vertical, round(point[not vertical], 4)]
        lane[round(point[vertical], 4)][direction in (1, 2)].append(pin)

    graph = defaultdict(list)

    def adjacent(starts: list[Pin], ends: list[Pin]) -> None:
        # A PLC input and an interruption point can coincide; the Connection
        # identifies the actual endpoint. Never guess among several junctions.
        if len(starts) > 1 and len(ends) > 1:
            return
        if any(len(side) > 1 and any(p[0] == 42 for p in side) for side in (starts, ends)):
            return
        for start, end in product(starts, ends):
            a, b = pins[start][0], pins[end][0]
            segment = Stroke((a, b)) if a != b else None
            # Collapse ports only on explicit junctions, never on components.
            u = start[:2] if start[0] == 42 else start
            v = end[:2] if end[0] == 42 else end
            if u != v:
                graph[u].append((v, segment))
                graph[v].append((u, segment))

    for lane in lanes.values():
        for here in lane.values():
            # A potential definition can sit exactly on a through junction.
            # Attach it to that junction, not to the next item along the lane.
            for side in (True, False):
                same, opposite = here[side], here[not side]
                if len(same) != 2 or len(opposite) != 1:
                    continue
                junction, potential = sorted(same)
                other = opposite[0]
                if (
                    junction[0] == 42
                    and potential[0] == 93
                    and junction[:2] == other[:2]
                    and pins[junction][0] == pins[potential][0] == pins[other][0]
                ):
                    same.remove(potential)
                    adjacent([potential], opposite)
            adjacent(here[True], here[False])
        for a, b in pairwise(sorted(lane)):
            adjacent(lane[a][True], lane[b][False])

    routes = {}
    unrouted = []
    for link in links:
        source, target = ((e.kind, e.object_id, e.port) for e in (link.a, link.b))
        pending = deque([source])
        seen = {source: None}
        while pending and target not in seen:
            node = pending.popleft()
            for other, segment in graph[node]:
                if other not in seen and (other == target or other[0] == 42):
                    seen[other] = (node, segment)
                    pending.append(other)
        if target not in seen or target == source:
            unrouted.append(link.id)
            continue
        while target != source:
            target, segment = seen[target]
            if segment is not None:
                routes[segment] = None
    return list(routes), unrouted


@dataclass(slots=True)
class _Placement:
    kind: int
    id: int
    point: Point
    key: Key | None
    body: bytes
    tag: str = ""
    function: Function | None = None


@dataclass(slots=True)
class _Sheet:
    page: Page
    language: str = ""
    project_page: int = 0
    template: list[Shape] = field(default_factory=list)
    pictures: list[Picture] = field(default_factory=list)
    graphics: list[Shape] = field(default_factory=list)
    items: list[_Placement] = field(default_factory=list)
    links: list[Connection] = field(default_factory=list)
    skipped: Counter = field(default_factory=Counter)

    def place(self, kind: int, ident: int, body: bytes, tag="") -> None:
        point = position(body, b"\x5a\xed")
        if point is None:
            self.skipped[kind] += 1
        else:
            self.items.append(_Placement(kind, ident, point, symbol_key(body), body, tag))

    def place_function(self, fn: Function, body: bytes) -> None:
        if fn.x is None or fn.y is None:
            self.skipped[fn.kind] += 1
            return
        key = symbol_key(function_head(body))
        # Only the local designation is drawn on subordinate contacts or pins.
        tag = _tag(_properties(body, b"\xf0\xea"), bytes(90)) if key is not None else fn.tag
        self.items.append(_Placement(fn.kind, fn.id, (fn.x, fn.y), key, body, tag, fn))


def _natural(text: str) -> list[tuple[bool, int | str]]:
    return [(v.isdecimal(), int(v) if v.isdecimal() else v) for v in re.split(r"(\d+)", text)]


def _ordered_pages(tables) -> list[Page]:
    locations = location_order(tables)
    pages = []
    ranks = {}
    for row in records(tables, "Page"):
        page = _page(row)
        pages.append(page)
        location = locations.get(be(row.prefix, 40, 4)) if be(row.prefix, 38) == 6 else None
        if location and location[0] == page.group:
            ranks[page.id] = location[1]
    if len(ranks) != len(pages):
        ranks.clear()  # No consistent Location mapping; use a natural group sort throughout.
    return sorted(
        pages,
        key=lambda p: (ranks.get(p.id), _natural(p.group), _natural(p.number), p.id),
    )


def _sheets(
    tables, group, page, page_ids, *, use_template=True
) -> tuple[list[_Sheet], Point | None, int]:
    language, frame_id = drawing_settings(tables)
    sheets = {}
    ordered = _ordered_pages(tables)
    all_pages = {p.id for p in ordered}
    for sequence, p in enumerate(ordered, 1):
        if (
            (group is None or group == p.group)
            and (page is None or page == p.number)
            and (page_ids is None or p.id in page_ids)
        ):
            sheets[p.id] = _Sheet(p, language, sequence)
    if page_ids is not None and (missing := set(page_ids) - sheets.keys()):
        raise ProjectError(f"Missing or unselected page ID: {min(missing)}")
    if not sheets:
        raise ProjectError("No pages match the selection")

    frames = set()
    background = []
    placeholders = []
    for row in records(tables, "Instance"):
        owner, ident = be(row.prefix, 24), be(row.prefix, 26, 4)
        if owner == 21 and use_template and (frame_id is None or frame_id == ident):
            if row.kind == 89 and (size := frame_size(row.body)) is not None:
                frames.add(size)
            if ident == frame_id:
                if row.kind == 53:
                    placeholders.append(row.body)
                elif (item := shape(row.kind, row.body, language=language)) is not None:
                    background.append(item)
        if owner not in (0, 4) or ident not in sheets:
            continue  # a form or plot frame can have the same ID as a page
        sheet = sheets[ident]
        if row.kind == 42:
            sheet.place(row.kind, row.id, row.body)
        elif row.kind == 91 and (image := picture(row.body)) is not None:
            sheet.pictures.append(image)
        elif (item := shape(row.kind, row.body, language=language)) is not None:
            sheet.graphics.append(item)
        else:
            sheet.skipped[row.kind] += 1
    if background and len(frames) == 1:
        fields = title_fields(tables) | {10300: str(len(all_pages))}
        for sheet in sheets.values():
            labels = frame_labels(
                sheet.page,
                fields | {25020: str(sheet.project_page)},
                placeholders,
                background,
                language,
            )
            sheet.template = [*background, *labels]
    for row in records(tables, "Function"):
        fn = _function(row)
        if fn.page_id in sheets:
            sheets[fn.page_id].place_function(fn, row.body)
    for ident, kind, key, body, tag in auxiliary(tables):
        if ident in sheets:
            sheets[ident].place(kind, key, body, tag)
    unassigned = 0
    for row in records(tables, "Connection"):
        link = _connection(row)
        if link.page_id in sheets:
            sheets[link.page_id].links.append(link)
        elif link.page_id not in all_pages:
            unassigned += 1
    return list(sheets.values()), frames.pop() if len(frames) == 1 else None, unassigned


def _anchor(part: bytes, height: float, align: int) -> Label:
    return Label(
        position(part, b"\x55\xec") or ORIGIN,
        "",
        number(part, b"\x21\xee", default=height),
        number(part, b"\x22\xee"),
        number(part, b"\x26\xee", "B", align),
    )


def _captions(item: _Placement, symbol: Symbol | None, language: str = "") -> Iterator[Label]:
    """Display tag placement from property subrecords, plus selected values."""
    if item.kind == 42:
        return
    fn = item.function
    if fn and symbol and not symbol.pins and b"\x65\xea\x35\0" not in item.body:
        # Pictorial layouts use separate text drawings, not schematic labels.
        return
    anchor = None
    detail_anchor = None
    pin_anchors = {}
    for part in item.body.split(b"\x65\xea\x35\0")[1:]:
        key = number(part, b"\x63\xed", "<H")
        if key == 20010 and anchor is None:
            anchor = replace(_anchor(part, 2.5, 6), text=item.tag)
        elif key == 20027 and b"\x56\xec\xff\xff\xff\xff\xff\x7f" in part:
            # An unattached block has its own absolute offset; the other
            # descriptions are chained to a preceding property or to the tag.
            detail_anchor = _anchor(part, 1.9, 2)
        elif key == 20028 and number(part, b"\x19\xee", "B") == 2:
            # The horizontal display set is indexed from one, and offsets
            # are relative to the individual pin rather than the symbol.
            port = number(part, b"\x64\xed", "<H") - 1
            pin_anchors[port] = _anchor(part, 1.55, 7)
    if anchor is None and symbol and len(symbol.pins) == 1:
        _, direction = next(iter(symbol.pins.values()))
        # A connection point's text is on the opposite side from its wire.
        origin, align = {
            1: ((0, -1.35), 2),
            2: ((-1.35, 0), 6),
            4: ((0, 1.35), 8),
            8: ((1.35, 0), 4),
        }[direction]
        anchor = Label(origin, item.tag, 1.9, align=align)
    if anchor is None:
        point = (-2.0, 0.0)
        if fn and symbol and symbol.shapes:
            (left, bottom), (_, top) = bounds(symbol.shapes)
            point = (left - 2, (bottom + top) / 2)
        anchor = Label(point, item.tag, 2.5, align=6)
    address = fn.value(20400) if fn else None
    if address and symbol and len(symbol.pins) == 1:
        anchor = replace(anchor, text=display(address, language), height=1.65)
    if anchor.text:
        yield anchor
    if fn is None:
        return
    if value := fn.value(20030):
        yield Label((1.25, 0), display(value, language), 1.9, align=4)
    if symbol:
        for port, text in enumerate(pin_names(item.body)):
            if port not in symbol.pins or not text:
                continue
            (x, y), direction = symbol.pins[port]
            if port in pin_anchors:
                label = pin_anchors[port]
                yield replace(label, point=add((x, y), label.point), text=text)
            elif direction in (1, 4):
                yield Label((x + 0.6, y), text, 1.55, align=4)
            else:
                yield Label((x, y + 0.6), text, 1.55, align=8)
    details = [display(v, language) for key in (20027, 20025, 20024, 20011) if (v := fn.value(key))]
    if details:
        if detail_anchor is not None:
            yield replace(detail_anchor, text="\n".join(details))
            return
        # Inferred details start below the last baseline in the tag's own
        # reading direction. Match the line spacing and alignment in _pdf.py.
        lines = anchor.text.replace("\x7f", "").splitlines()
        point = anchor.point
        if lines:
            row = (anchor.align - 1) // 3
            tail = (len(lines) - 1) * anchor.height * 1.52
            baseline = tail if row == 3 else (anchor.height + tail) * (1 - row / 2)
            drop = baseline + 0.45 * anchor.height  # Descenders and a small gap.
            point = add(point, (drop * math.sin(anchor.angle), -drop * math.cos(anchor.angle)))
        yield Label(
            point,
            "\n".join(details),
            1.9,
            angle=anchor.angle,
            align=1 + (anchor.align - 1) % 3,
        )


def _sheet_commands(sheet: _Sheet, library: dict[Key, Symbol], frame, strike: set[int]):
    pins: Pins = {}
    layers = {
        "image": sheet.pictures,
        "frame": sheet.template,
        "wire": [],
        "drawing": sheet.graphics.copy(),
        "symbol": [],
        "label": [],
        "unresolved": [],
        "strike": [],
    }
    unavailable = 0
    symbol_skipped = 0
    short_paths = 0
    strikes = []
    for item in sheet.items:
        symbol = library.get(item.key)
        geometry = outlines(item.body, symbol) if item.function else symbol.shapes if symbol else []
        if symbol is not None:
            symbol_skipped += symbol.skipped
            short_paths += symbol.short_paths
            for port, (delta, direction) in symbol.pins.items():
                pins[item.kind, item.id, port] = (add(item.point, delta), direction)
        if not geometry:
            unavailable += 1
            if symbol is None:
                layers["unresolved"].append(Arc(item.point, 1.45, 0, math.tau))
                layers["unresolved"].append(Label(item.point, "?", 2.0, align=5))
        layer = "wire" if item.kind in (42, 70) else "symbol"
        layers[layer].extend(placed(g, item.point) for g in geometry)
        layers["label"].extend(
            placed(g, item.point) for g in _captions(item, symbol, sheet.language)
        )
        if item.function and item.id in strike:
            mark = strike_line(item.point, geometry)
            if frame and any(
                not (0 <= x <= frame[0] and 0 <= y <= frame[1])
                for x, y in (item.point, *mark.points)
            ):
                raise ProjectError(f"Cannot strike off-frame Function {item.id}")
            strikes.append(item.id)
            layers["strike"].append(mark)

    routes, unrouted = _routes(pins, sheet.links)
    layers["wire"].extend(routes)
    shapes = [shape for layer in layers.values() for shape in layer]
    if frame is not None:
        box = ORIGIN, frame
    elif shapes:
        a, b = bounds(shapes)
        box = add(a, (-15, -15)), add(b, (15, 15))
    else:
        raise ProjectError(
            f"Page {sheet.page.id} has no drawable content or frame; specify a frame"
        )
    (left, bottom), (right, top) = box
    if not all(0 < n <= 5000 for n in (right - left, top - bottom)):
        raise ProjectError(
            "Unsupported drawing extent; specify a frame of at most 5000 mm per side"
        )
    commands = []
    clipped = 0
    for layer, items in layers.items():
        for item in items:
            (x0, y0), (x1, y1) = bounds([item])
            if x1 < left or x0 > right or y1 < bottom or y0 > top:
                clipped += 1
                continue
            commands.append((layer, asdict(item)))

    page = sheet.page
    title = next(
        (
            display(p.value, sheet.language)
            for p in page.properties
            if p.key == 11011 and not p.index
        ),
        "",
    )
    report = {
        "page_id": page.id,
        "project_page": sheet.project_page,
        "group": page.group,
        "page": page.number,
        "title": title,
        "bounds_mm": box,
        "drawn_primitives": len(commands),
        "images": sum(layer == "image" for layer, _ in commands),
        "frame_primitives": sum(layer == "frame" for layer, _ in commands),
        "outside_primitives": clipped,
        "placements": len(sheet.items),
        "without_symbol_geometry": unavailable,
        "skipped_records_by_kind": dict(sheet.skipped),
        "skipped_symbol_primitives": symbol_skipped,
        "short_symbol_paths": short_paths,
        "connections": len(sheet.links),
        "routed_connections": len(sheet.links) - len(unrouted),
        "unrouted_connection_ids": sorted(unrouted),
        "strike": sorted(strikes),
    }
    return report, commands


def _write_pdf(
    destination: Path, pages: list, images: dict[str, bytes], *, fit: bool, check_text: bool = False
) -> None:
    """Run distro pycairo outside the venv, then publish without replacing a file."""
    backend = Path(__file__).with_name("_pdf.py")
    refs = {item["image"] for _, commands in pages for layer, item in commands if layer == "image"}
    assets = {ref: base64.b64encode(images[ref]).decode("ascii") for ref in refs}
    with TemporaryDirectory(dir=destination.parent) as work:
        staged = Path(work) / "preview.pdf"
        try:
            result = subprocess.run(
                ["/usr/bin/python3", "-I", "-B", str(backend), str(staged)],
                input=json.dumps([fit, check_text, pages, assets], allow_nan=False).encode(),
                capture_output=True,
                check=True,
            )
        except FileNotFoundError as exc:
            raise ProjectError("PDF rendering requires /usr/bin/python3") from exc
        except subprocess.CalledProcessError as exc:
            if b"No module named 'cairo'" in exc.stderr:
                raise ProjectError(
                    "PDF rendering requires Ubuntu packages python3-cairo and fonts-noto-cjk"
                ) from exc
            error = exc.stderr.decode(errors="replace").strip().splitlines()
            raise ProjectError(
                f"PDF renderer failed: {error[-1] if error else exc.returncode}"
            ) from exc
        for (report, _), (box, missing, overlaps) in zip(
            pages, json.loads(result.stdout), strict=True
        ):
            report["bounds_mm"] = box
            report["missing_glyphs"] = missing
            if check_text:
                report["text_overlaps"] = overlaps
        staged.chmod(0o600)
        os.link(staged, destination)


def render_pdf(
    source: str | Path,
    destination: str | Path,
    *,
    group: str | None = None,
    page: str | None = None,
    page_ids: Collection[int] | None = None,
    strike: Collection[int] = (),
    frame: Point | None = None,
    check_text: bool = False,
) -> dict:
    """Render a new, approximate vector PDF from an existing project.

    Filters intersect. Frame dimensions (mm) override the unique plot frame,
    otherwise the renderer fits the known graphic extents. Strike IDs refer to
    Function records on the selected pages; the overlays do not edit the project.
    With check_text, each page report includes pairs of overlapping text lines.
    """
    destination = Path(destination)
    if destination.suffix.lower() != ".pdf":
        raise ProjectError("Expected a .pdf destination")
    if destination.exists() or destination.is_symlink():
        raise ProjectError("PDF destination already exists")
    path = Path(source)
    if path.is_file() and path.suffix.lower() == ".elk":
        path = _sidecar(path)
    if path.is_dir() and path.resolve() in destination.resolve().parents:
        raise ProjectError("PDF destination cannot be inside the source database")
    if frame is not None and (len(frame) != 2 or not all(0 < n <= 5000 for n in frame)):
        raise ProjectError("Frame dimensions must be positive and at most 5000 mm")
    tables = read_tables(path, extra=EXTRA, library_files=LIBRARY)
    sheets, template, unassigned = _sheets(
        tables, group, page, page_ids, use_template=frame is None
    )
    images = read_images(path, {p.image for sheet in sheets for p in sheet.pictures})
    for sheet in sheets:
        available = [p for p in sheet.pictures if p.image in images]
        if len(available) != len(sheet.pictures):
            sheet.skipped[91] += len(sheet.pictures) - len(available)
            sheet.pictures = available
    requested = {item.key for sheet in sheets for item in sheet.items if item.key is not None}
    library = symbols(tables, requested)
    ids = set(strike)
    pages = [_sheet_commands(s, library, frame or template, ids) for s in sheets]
    if missing := ids - {key for report, _ in pages for key in report["strike"]}:
        raise ProjectError(f"Missing or unplaced Function on selected pages: {min(missing)}")
    _write_pdf(
        destination, pages, images, fit=frame is None and template is None, check_text=check_text
    )
    return {
        "output": str(destination),
        "approximate": True,
        "display_language": sheets[0].language or None,
        "project_connections_without_page": unassigned,
        "frame_source": "explicit" if frame else "plot_frame" if template else "fit",
        "symbol_variants": len(library),
        "requested_variants": len(requested),
        "pages": [report for report, _ in pages],
    }
