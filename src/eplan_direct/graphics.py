"""Read 2D primitives and embedded symbol variants. All coordinates are in mm, y up."""

import math
import re
import struct
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

from .geometry import Point
from .model import Page
from .reader import _field, _point, _properties, _string, _tag
from .records import _inflate, be, function_head
from .source import ProjectError

EXTRA = [
    f"{name}.{ext}"
    for name in ("IPoint", "Potential", "Settings.xdb/Setting", "Project", "Form", "Location")
    for ext in ("eod", "eox")
]
LIBRARY = [
    f"{name}.{ext}" for name in ("Symbol", "Variant", "Instance") for ext in ("eod", "eox")
] + ["Blob.eod"]
Key = tuple[int, int, int]  # library index, symbol number, variant
ORIGIN = (0.0, 0.0)


@dataclass(frozen=True, slots=True)
class Stroke:
    points: tuple[Point, ...]
    fill: bool = False
    dashed: bool = False
    width: float | None = None


@dataclass(frozen=True, slots=True)
class Arc:
    center: Point
    radius: float
    start: float
    end: float
    ratio: float = 1.0
    rotation: float = 0.0


@dataclass(frozen=True, slots=True)
class Label:
    point: Point
    text: str
    height: float
    angle: float = 0.0
    align: int = 7
    limit: float | None = None


@dataclass(frozen=True, slots=True)
class Picture:
    image: str
    points: tuple[Point, Point]


def picture(body: bytes) -> Picture | None:
    ref = _field(body, b"\xe7\xf0")
    a = position(body, b"\xd3\xf0") or ORIGIN
    b = position(body, b"\xd4\xf0")
    if ref and b and a[0] < b[0] and a[1] < b[1]:
        return Picture(ref, (a, b))
    return None


Shape = Stroke | Arc | Label


@dataclass(slots=True)
class Symbol:
    pins: dict[int, tuple[Point, int]]  # port: (offset, outward direction mask)
    shapes: list[Shape] = field(default_factory=list)
    skipped: int = 0
    short_paths: int = 0


def display(raw: str, language: str = "") -> str:
    """Prefer the project's display language, then the first nonempty translation."""
    if not re.match(r"[a-z?]{2}_[A-Z?]{2}@", raw):
        return raw
    parts = re.split(r"(?:^|;)([a-z?]{2}_[A-Z?]{2})@", raw.removesuffix(";"))[1:]
    for code, text in zip(parts[::2], parts[1::2], strict=True):
        if code == language and text:
            return text
    return next((value for value in parts[1::2] if value), "")


def number(body: bytes, marker: bytes, fmt: str = "<d", default=0):
    pos = body.find(marker)
    if pos == -1:
        return default
    try:
        value = struct.unpack_from(fmt, body, pos + 2)[0]
    except struct.error as exc:
        raise ProjectError("Truncated drawing field") from exc
    if not math.isfinite(value):
        raise ProjectError("Non-finite drawing field")
    return value


def position(body: bytes, marker: bytes) -> Point | None:
    x, y = _point(body, marker)
    return None if x is None else (x, y)


def rect(a: Point, b: Point, fill: bool = False) -> Stroke:
    return Stroke((a, (b[0], a[1]), b, (a[0], b[1]), a), fill)


def _shield(a: Point, b: Point) -> Stroke:
    """Round-ended screen around conductors. Not a solid device outline."""
    x, y = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
    w, h = abs(a[0] - b[0]), abs(a[1] - b[1])
    r = min(w, h) / 2
    dx, dy = w / 2 - r, h / 2 - r
    start = -math.pi / 2 if w >= h else 0
    points = []
    for side in (1, -1):
        for i in range(17):
            angle = start + math.pi * i / 16
            points.append(
                (x + side * (dx + r * math.cos(angle)), y + side * (dy + r * math.sin(angle)))
            )
    return Stroke((*points, points[0]), dashed=True)


def _styled(stroke: Stroke, body: bytes) -> Stroke:
    # In particular, cable annotation lines crossing several conductors are
    # dashed graphics and should not resemble another electrical connection.
    width = number(body, b"\xfe\xeb", default=None)
    if width is not None and width < 0:
        raise ProjectError("Negative line width")
    return replace(stroke, dashed=bool(number(body, b"\xfc\xeb", "<H")), width=width)


def _vertices(body: bytes) -> tuple[Point, ...]:
    # Longer polylines can use one length-prefixed array instead of repeated points.
    _, packed, data = body.partition(b"\x82\x03\x6d")
    if packed:
        if len(data) < 8:
            raise ProjectError("Truncated polyline array")
        size, count = struct.unpack_from("<II", data)
        if size != 4 + 16 * count or len(data) < size + 4:
            raise ProjectError("Invalid polyline length")
        points = tuple(struct.iter_unpack("<dd", data[8 : size + 4]))
        if not all(math.isfinite(v) for p in points for v in p):
            raise ProjectError("Non-finite polyline vertex")
        return points
    points = []
    while (start := body.find(b"\xcd\xec")) >= 0:
        points.append(position(body[start:], b"\xcd\xec"))
        body = body[start + 18 :]
    return tuple(points)


def shape(kind: int, body: bytes, *, local: bool = False, language: str = "") -> Shape | None:
    # The serializer omits zero-valued coordinates inside symbol variants.
    if kind == 31:
        a, b = position(body, b"\x73\xec"), position(body, b"\x74\xec")
        if a is not None or b is not None:
            return _styled(Stroke((a or ORIGIN, b or ORIGIN)), body)
    elif kind == 89:
        a, b = position(body, b"\xd3\xf0"), position(body, b"\xd4\xf0")
        if a is not None or b is not None:
            box = rect(a or ORIGIN, b or ORIGIN, number(body, b"\xd8\xf0", "B") == 1)
            return _styled(box, body)
    elif kind == 90:
        a, b = position(body, b"\xdd\xf0") or ORIGIN, position(body, b"\xde\xf0")
        if b is not None and a[0] != b[0] and a[1] != b[1]:
            return _shield(a, b)
    elif kind == 32:
        dx, dy = position(body, b"\x8c\xec") or ORIGIN
        radius = math.hypot(dx, dy)
        if radius:
            ratio = number(body, b"\x8d\xec", default=1.0)
            if not 0 < ratio or not math.isfinite(radius * ratio):
                raise ProjectError("Invalid ellipse dimensions")
            start = number(body, b"\x89\xec")
            end = number(body, b"\x8a\xec", default=math.tau)
            rotation = math.atan2(dy, dx) if ratio != 1 or end - start != math.tau else 0.0
            return Arc(
                position(body, b"\x8b\xec") or ORIGIN,
                radius,
                start,
                end,
                ratio,
                rotation,
            )
    elif kind == 34:
        points = _vertices(body)
        if len(points) > 1:
            return _styled(Stroke(points, number(body, b"\xcf\xec", "B") == 1), body)
    elif kind == 30:
        text = _field(body, b"\x5f\xec")
        style = body.partition(b"\x5f\xec")[0]
        point = position(style, b"\x55\xec")
        if text is not None and (point is not None or local):
            return Label(
                point or ORIGIN,
                display(text, language),
                number(style, b"\x21\xee", default=2.5),
                number(style, b"\x22\xee"),
                number(style, b"\x26\xee", "B", 7),
            )
    return None


def _slots(tables: dict[str, bytes], name: str, minimum: int, trailer: int = 5) -> Iterator[bytes]:
    """The auxiliary .sdb tables have one state byte, unlike root .edb tables."""
    index, data = tables.get(name + ".eox"), tables.get(name + ".eod")
    if index is None and data is None:
        return
    if index is None or data is None or len(index) < 37 or index[:4] != b"\xfeS\x02\x02":
        raise ProjectError(f"Incomplete or unsupported {name} table")
    size, count = be(index, 13) + trailer, be(index, 33, 4)
    if not count and data in (b"", b"\0"):
        return
    if size < minimum + trailer or len(data) != count * size:
        raise ProjectError(f"Invalid {name} layout")
    for start in range(0, len(data), size):
        row = data[start : start + size]
        if row[-trailer] == 0:
            continue
        if row[-trailer] != 10:
            raise ProjectError(f"Invalid {name} slot state")
        yield row[:-trailer]


def _body(row: bytes, offset: int, fragments: dict[int, bytes] | None = None) -> bytes:
    payload = row[offset:]
    if payload.startswith(b"\xff\xff"):
        raw = payload[2:]
    elif payload.startswith((b"\0\x01", b"\0\x02")):
        raw = _inflate(payload, fragments or {})
    else:
        raise ProjectError("Unsupported graphics record encoding")
    if not raw.startswith(b"\x61\xea" + struct.pack("<HI", be(row, 4), be(row, 0, 4))):
        raise ProjectError("Graphics record header mismatch")
    return raw[8:]


def _setting(tables: dict[str, bytes], name: bytes) -> bytes | None:
    for row in _slots(tables, "Settings.xdb/Setting", 153):
        if row[26:119].partition(b"\0")[0] == name:
            return _body(row, 143)
    return None


def _string_array(data: bytes) -> list[str]:
    if len(data) < 8:
        raise ProjectError("Invalid drawing string array")
    size, count = struct.unpack_from("<II", data)
    names = data[8 : size + 4].split(b"\0")
    if size < 4 or size + 4 > len(data) or len(names) != count + 1 or names[-1]:
        raise ProjectError("Truncated drawing string array")
    return [_string(name + b"\0") for name in names[:-1]]


def library_names(tables: dict[str, bytes]) -> list[str]:
    """Names are ordered by the project, NOT by archive or directory order."""
    row = _setting(tables, b"TrDMProject.EmbeddedMasterDataLibraries.SymbolLibs")
    return [] if row is None else _string_array(row.partition(b"\x95\x03\x92")[2])


def pin_names(body: bytes) -> list[str]:
    """Port order is significant, including unnamed ports."""
    fields = body.partition(b"\x1e\xeb")[0]
    _, packed, data = fields.partition(b"\x80\x03\xb9")
    if packed:
        return _string_array(data)
    return [_string(raw) for raw in fields.split(b"\x19\xeb")[1:]]


def drawing_settings(tables: dict[str, bytes]) -> tuple[str, int | None]:
    """Look up the selected plot frame by name instead of using unrelated forms."""
    langs = _setting(tables, b"TRANSLATEGUI.DISPLAYED_LANGUAGES")
    language = (_field(langs or b"", b"\xf2\xff") or "").partition(";")[0]
    name = _field(_setting(tables, b"TrDMProject.Frame") or b"", b"\xf2\xff")
    if not name:
        return language, None
    matches = [
        be(row, 0, 4)
        for row in _slots(tables, "Form", 89)
        if be(row, 4) == 21 and _string(row[25:89]).casefold() == name.casefold()
    ]
    if len(matches) > 1:
        raise ProjectError("Ambiguous project plot frame")
    return language, matches[0] if matches else None


def frame_size(body: bytes) -> Point | None:
    """A plot frame's outer rectangle starts at the origin."""
    a = position(body, b"\xd3\xf0") or ORIGIN
    b = position(body, b"\xd4\xf0")
    return b if a == ORIGIN and b is not None and min(b) > 0 else None


def title_fields(tables: dict[str, bytes]) -> dict[int, str]:
    """Read only the description, template name and title-block captions for display."""
    for row in _slots(tables, "Project", 50):
        if be(row, 4) == 14:
            return {
                p.key: p.value
                for p in _properties(_body(row, 40), b"\x6b\xea")
                if p.key in (10011, 10013, 10014, 10015) and not p.index
            }
    return {}


def location_order(tables: dict[str, bytes]) -> dict[int, tuple[str, float]]:
    """Group sort keys are stored in Location; they need not be alphabetical."""
    locations = {}
    for row in _slots(tables, "Location", 100):
        if be(row, 4) != 6 or be(row, 26) != 1200:
            continue
        ident = be(row, 0, 4)
        order = struct.unpack_from("<d", row, 92)[0]
        if not math.isfinite(order) or ident in locations:
            raise ProjectError("Invalid drawing location order")
        locations[ident] = (_string(row[28:92]), order)
    return locations


def frame_labels(
    page: Page,
    fields: dict[int, str],
    placeholders: list[bytes],
    lines: list[Shape],
    language: str,
) -> Iterator[Label]:
    """Populate supported placeholders; don't invent dates, signatures or revision numbers."""
    values = fields | {11000: page.number, 1220: page.group}
    values.update(
        {p.key: p.value for p in page.properties if p.key in (11011, 11022) and not p.index}
    )
    columns = {}
    for data in placeholders:
        if number(data, b"\x63\xed", "<H") == 19005 and not number(data, b"\x64\xed", "<H"):
            if point := position(data, b"\x55\xec"):
                columns.setdefault(point[1], set()).add(point[0])
    for data in placeholders:
        key = number(data, b"\x63\xed", "<H")
        point = position(data, b"\x55\xec")
        if point is None or number(data, b"\x64\xed", "<H"):
            continue
        x, y = point
        if key == 19005:
            # Preview grid, numbered left-to-right within each row of placeholders.
            text = str(sorted(columns[y]).index(x))
        elif key in values and values[key]:
            text = display(values[key], language)
        else:
            continue
        align = number(data, b"\x26\xee", "B", 7)
        widths = []
        if align == 10:  # Left-aligned title: fit long names to the next cell boundary.
            for line in lines:
                if isinstance(line, Stroke) and len(line.points) == 2:
                    (a, b), (u, v) = line.points
                    if a == u and a > x + 1 and min(b, v) <= y <= max(b, v):
                        widths.append(a - x - 1)
        yield Label(
            point,
            text,
            number(data, b"\x21\xee", default=2.5),
            number(data, b"\x22\xee"),
            align,
            min(widths, default=None),
        )


def _fragments(blob: bytes) -> dict[tuple[int, int], dict[int, bytes]]:
    if len(blob) % 256:
        raise ProjectError("Truncated symbol library Blob")
    result = {}
    for ns, key, seq, data, state in struct.iter_unpack(">HIH3x244sB", blob):
        if ns not in (7, 16) or not state or not key:
            continue
        parts = result.setdefault((ns, key), {})
        if state != 10 or seq in parts:
            raise ProjectError("Invalid symbol library continuation")
        parts[seq] = data
    return result


def _pins(body: bytes) -> dict[int, tuple[Point, int]]:
    pins = {}
    for data in body.partition(b"\x65\xea")[0].split(b"\x97\xed\x30\0")[1:]:
        port = number(data, b"\xbd\xed", "<H")
        point = position(data, b"\xbe\xed") or ORIGIN
        direction = number(data, b"\xbf\xed", "B")
        if direction in (1, 2, 4, 8):
            pins[port] = (point, direction)
    return pins


def symbols(tables: dict[str, bytes], requested: set[Key]) -> dict[Key, Symbol]:
    """Restrict decompression to variants referenced by the selected sheets."""
    result = {}
    for library, name in enumerate(library_names(tables)):
        if not any(key[0] == library for key in requested):
            continue
        folder = name + ".sdb/"
        numbers = {be(r, 0, 4): be(r, 24) for r in _slots(tables, folder + "Symbol", 26, 1)}
        fragments = _fragments(tables.get(folder + "Blob.eod", b""))
        variants = {}
        for row in _slots(tables, folder + "Variant", 42, 1):
            key = (library, numbers.get(be(row, 26, 4)), row[30])
            if key not in requested:
                continue
            ident = be(row, 0, 4)
            if key in result or ident in variants:
                raise ProjectError("Ambiguous embedded symbol variant")
            body = _body(row, 32, fragments.get((16, ident)))
            result[key] = variants[ident] = Symbol(_pins(body))
        for row in _slots(tables, folder + "Instance", 41, 1):
            symbol = variants.get(be(row, 26, 4))
            if symbol is None:
                continue
            body = _body(row, 31, fragments.get((7, be(row, 0, 4))))
            kind = be(row, 4)
            item = shape(kind, body, local=True)
            if item is None:
                symbol.skipped += 1
                # A zero- or one-vertex polyline does not specify a stroke.
                if kind == 34:
                    symbol.short_paths += 1
            else:
                symbol.shapes.append(item)
    return result


def symbol_key(body: bytes) -> Key | None:
    _, found, suffix = body.partition(b"\x4d\xef")
    if not found or len(suffix) < 6 or suffix[2:4] != b"\x4e\xef":
        return None
    variant = number(suffix[6:9], b"\x4f\xef", "B")
    return (int.from_bytes(suffix[:2], "little"), int.from_bytes(suffix[4:6], "little"), variant)


def auxiliary(tables: dict[str, bytes]) -> Iterator[tuple[int, int, int, bytes, str]]:
    """Additional endpoint tables. Do not confuse their local IDs with Function IDs."""
    for name, kind, parent, offset in (("IPoint", 70, 26, 183), ("Potential", 93, 90, 106)):
        for row in _slots(tables, name, offset + 10):
            if be(row, 4) != kind:
                raise ProjectError(f"Unexpected record type in {name}")
            body = _body(row, offset)
            if kind == 70:
                tag = _tag(_properties(body, b"\xf0\xea"), bytes(90))
            else:
                tag = _field(body, b"\xfb\xf0") or ""
            yield be(row, parent, 4), kind, be(row, 0, 4), body, tag


def bounds(shapes: list[Shape | Picture]) -> tuple[Point, Point]:
    """Extents of the strokes, circles and text anchors in one coordinate space."""
    points = []
    for item in shapes:
        if isinstance(item, (Stroke, Picture)):
            points.extend(item.points)
        elif isinstance(item, Arc):
            (x, y), r = item.center, item.radius * max(1, item.ratio)
            points.extend(((x - r, y - r), (x + r, y + r)))
        else:
            points.append(item.point)
    if not points:
        raise ProjectError("No graphics to measure")
    x, y = zip(*points, strict=True)
    return (min(x), min(y)), (max(x), max(y))


def add(a: Point, b: Point) -> Point:
    return a[0] + b[0], a[1] + b[1]


def placed(item: Shape, offset: Point) -> Shape:
    if isinstance(item, Stroke):
        return replace(item, points=tuple(add(p, offset) for p in item.points))
    if isinstance(item, Arc):
        return replace(item, center=add(item.center, offset))
    return replace(item, point=add(item.point, offset))


def outlines(body: bytes, symbol: Symbol | None) -> list[Shape]:
    """Box geometry is placed per object and supersedes the library's sample rectangle."""
    # An uninitialized bounding box is serialized as (+inf,+inf) .. (-inf,-inf).
    empty = struct.pack("<HddHdd", 0xEB1E, math.inf, math.inf, 0xEB1F, -math.inf, -math.inf)
    head = function_head(body)
    if empty in head:
        return symbol.shapes if symbol else []
    a, b = position(head, b"\x1e\xeb"), position(head, b"\x1f\xeb")
    if a is not None and b is not None and a[0] != b[0] and a[1] != b[1]:
        _, nested, data = body.partition(b"\x65\xea\x5a\0")
        if nested and position(data, b"\xdd\xf0") == a and position(data, b"\xde\xf0") == b:
            return [_shield(a, b)]
        return [rect(a, b)]
    return symbol.shapes if symbol else []


def strike_line(point: Point, shapes: list[Shape]) -> Stroke:
    """One diagonal through the actual local symbol extent or a point marker."""
    (x0, y0), (x1, y1) = bounds(shapes) if shapes else (ORIGIN, ORIGIN)
    # On round symbols a long pin lead can pull the bounding-box centre well
    # away from the body. Cross the body, not the lead and nearby captions.
    circles = [
        g
        for g in shapes
        if isinstance(g, Arc)
        and g.ratio == 1
        and math.isclose(abs(g.end - g.start), math.tau)
        and 4 * g.radius >= max(x1 - x0, y1 - y0)
    ]
    if len(shapes) > 1 and len(circles) == 1:
        center = add(point, circles[0].center)
        d = max(3.0, (circles[0].radius + 1.5) / math.sqrt(2))
        return Stroke((add(center, (-d, -d)), add(center, (d, d))))
    dx = max(1.5, (6 - (x1 - x0)) / 2)
    dy = max(1.5, (6 - (y1 - y0)) / 2)
    return Stroke((add(point, (x0 - dx, y0 - dy)), add(point, (x1 + dx, y1 + dy))))
