"""Decode selected fields while preserving original multilingual strings."""

import math
import struct
from pathlib import Path

from .model import Connection, Endpoint, Function, Page, Project, Property, Text
from .records import Record, be, function_head, records
from .source import ProjectError, read_tables


def _string(data: bytes) -> str:
    raw, end, _ = data.partition(b"\0")
    if not end:
        raise ProjectError("Unterminated string")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProjectError("Unsupported string encoding") from exc


def _field(body: bytes, marker: bytes) -> str | None:
    _, sep, rest = body.partition(marker)
    return _string(rest) if sep else None


def _properties(body: bytes, marker: bytes) -> tuple[Property, ...]:
    data = body.partition(marker)[2]
    result = []
    while data and not data.startswith((b"\xff\xff", b"\0" * 4)):
        if len(data) < 4:
            raise ProjectError("Truncated property header")
        key, index = struct.unpack_from("<HH", data)
        end = data.find(b"\0", 4)
        if end == -1:
            raise ProjectError("Truncated property value")
        result.append(Property(key, index, _string(data[4 : end + 1])))
        data = data[end + 1 :]
    return tuple(result)


def _point(body: bytes, marker: bytes) -> tuple[float | None, float | None]:
    index = body.find(marker)
    if index == -1:
        return None, None
    if index + 18 > len(body):
        raise ProjectError("Truncated coordinate")
    x, y = struct.unpack_from("<dd", body, index + 2)
    if not (math.isfinite(x) and math.isfinite(y)):
        raise ProjectError("Non-finite coordinate")
    return x, y


def _tag(parts: tuple[Property, ...], prefix: bytes) -> str:
    fields = {p.key: p.value for p in parts if p.index == 0}
    name = "".join(fields.get(k, "") for k in (20012, 20013, 20014))
    if fields.get(20015):
        name += "." + fields[20015]
    suffix = fields.get(20017, "") + fields.get(20018, "")
    if suffix:
        name += "-" + suffix
    return name or _string(prefix[58:74]) + _string(prefix[74:90])


def _page(row: Record) -> Page:
    structure = _properties(row.body, b"\x91\xea")
    group = next((p.value for p in structure if p.key == 1200 and not p.index), "")
    return Page(row.id, _string(row.prefix[44:]), group, _properties(row.body, b"\x6b\xea"))


def _function(row: Record) -> Function:
    parts = _properties(row.body, b"\xf6\xea")
    return Function(
        row.id,
        be(row.prefix, 274, 4),
        row.kind,
        be(row.prefix, 266),
        _tag(parts, row.prefix),
        *_point(function_head(row.body), b"\x5a\xed"),
        parts,
        _properties(row.body, b"\x6b\xea"),
    )


def _end(row: Record, offset: int, marker: bytes) -> Endpoint:
    return Endpoint(*struct.unpack_from(">HIH", row.prefix, offset), _field(row.body, marker))


def _connection(row: Record) -> Connection:
    return Connection(
        row.id, be(row.prefix, 29, 4), _end(row, 33, b"\x03\xfa"), _end(row, 41, b"\x04\xfa")
    )


def read_project(source: str | Path) -> Project:
    """Read a backup, a database directory or the entry file beside that directory."""
    tables = read_tables(source)
    pages = {r.id: _page(r) for r in records(tables, "Page")}
    functions = {r.id: _function(r) for r in records(tables, "Function")}
    connections = {r.id: _connection(r) for r in records(tables, "Connection")}
    texts = {}
    for row in records(tables, "Instance"):
        if row.kind == 30:
            raw = _field(row.body, b"\x5f\xec")
            if raw is not None:
                texts[row.id] = Text(
                    row.id, be(row.prefix, 26, 4), *_point(row.body, b"\x55\xec"), raw
                )
    return Project(pages, functions, texts, connections)
