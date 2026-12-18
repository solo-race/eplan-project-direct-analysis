"""Revision-bound edits to selected raw annotations in an existing project."""

import json
import re
import struct
from collections import defaultdict
from pathlib import Path

from .graphics import EXTRA, LIBRARY
from .model import Project
from .reader import _field, _properties, read_project
from .records import Record, be, page_owners, records, replace_bodies
from .source import ProjectError, read_tables
from .staging import source_revision, stage_project
from .strike import add_strikes, verify_strikes

# Only textual properties in the normal property list, never designations,
# structure fields, keys mirrored into a fixed prefix, or connection data.
_TEXT_KEYS = {"Function": {20011, 20024, 20025, 20027}, "Page": {11011}}
_LANG = re.compile(r"(?:^|;)([a-z?]{2}_[A-Z?]{2}@)")
_TEXT = b"\x5f\xec"
_PROPS = b"\x6b\xea"
# Parse forward from the two owners. A text-like marker inside a coordinate
# or style value is data, not a boundary at which a string can be replaced.
_TEXT_HEAD = re.compile(
    rb"(?:\xfb\xeb..)?(?:\xfd\xeb..)?\x55\xec.{16}"
    rb"(?:\x56\xec.{10}\x59\xec..(?:\x21\xee.{8})?(?:\x22\xee.{8})?(?:\x24\xee..)?)?"
    rb"(?P<separator>\xff\xff(?:\x5a\xec\x16\0)?)?",
    re.DOTALL,
)


def _unique_keys(items: list[tuple[str, object]]) -> dict:
    result = dict(items)
    if len(result) != len(items):
        raise ProjectError("Duplicate field in edit plan")
    return result


def load_plan(path: str | Path) -> dict:
    """Read a UTF-8 JSON plan, refusing duplicate keys rather than using the last value."""
    try:
        return json.loads(Path(path).read_text("utf-8"), object_pairs_hook=_unique_keys)
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ProjectError("Invalid UTF-8 JSON edit plan") from exc


def _validate(plan: dict) -> None:
    if (
        not isinstance(plan, dict)
        or plan.keys() != {"revision", "changes"}
        or not isinstance(plan["revision"], str)
        or not re.fullmatch("[0-9a-f]{64}", plan["revision"])
        or not isinstance(plan["changes"], list)
    ):
        raise ProjectError("Expected a source revision and a list of changes")
    seen = set()
    for item in plan["changes"]:
        if not isinstance(item, dict):
            raise ProjectError("Expected a change object")
        table, key = item.get("table"), item.get("id")
        fields = {"table", "id", "old", "new"}
        if type(key) is not int or not 0 < key <= 0xFFFFFFFF:
            raise ProjectError("Expected a positive record ID")
        strike = table == "Function" and item.get("field") == "strike"
        if strike:
            if (
                item.keys() != fields | {"field"}
                or item["old"] is not False
                or item["new"] is not True
            ):
                raise ProjectError("Expected a strike from false to true")
        elif table == "Instance":
            if item.keys() != fields | {"field"} or item["field"] != "text":
                raise ProjectError("Expected an Instance text change")
        elif table in ("Function", "Page"):
            if (
                item.keys() != fields | {"key", "index"}
                or type(item["key"]) is not int
                or item["key"] not in _TEXT_KEYS[table]
                or type(item["index"]) is not int
                or not 0 <= item["index"] <= 0xFFFF
            ):
                raise ProjectError(f"Unsupported {table} text property or index")
        else:
            raise ProjectError("Unsupported edit table")
        target = (table, key, item.get("key"), item.get("index"))
        if target in seen:
            raise ProjectError("Duplicate edit target")
        seen.add(target)
        if strike:
            continue
        old, new = item["old"], item["new"]
        if old is None and new is None:
            raise ProjectError("Both old and new are absent")
        for value in (old, new):
            if value is not None and (
                not isinstance(value, str) or "\0" in value or re.search("[\ud800-\udfff]", value)
            ):
                raise ProjectError("Expected raw UTF-8 text without NUL or null")
        if old is not None and new is not None and _LANG.match(old):
            if _LANG.findall(old) != _LANG.findall(new) or not _LANG.match(new):
                raise ProjectError("Preserve language markers in the replacement")
            if old.endswith(";") and not new.endswith(";"):
                raise ProjectError("Preserve the language terminator")


def _expect(item: dict, value: str | None) -> None:
    if item["old"] != value:
        raise ProjectError(f"{item['table']} {item['id']}: old value mismatch")


def _text_body(row: Record, item: dict, pages: set[int]) -> bytes:
    body = row.body
    # Forms also contain kind-30 objects and can share a numeric ID with a page.
    page = be(row.prefix, 26, 4)
    if (
        row.kind != 30
        or page not in pages
        or row.prefix[24:36] != struct.pack(">HI", 4, page) * 2
        or not body.startswith(page_owners(page))
        or body.count(_TEXT) > 1
    ):
        raise ProjectError("Unsupported or ambiguous page text layout")
    head = _TEXT_HEAD.match(body, 16)
    if not head or body.find(_TEXT) not in (-1, head.end()):
        raise ProjectError("Unsupported page text boundary")
    start = end = head.end()
    old = _field(body, _TEXT)
    _expect(item, old)
    if old is None:
        if not head["separator"] or len(body) - start < 2 or any(body[start:]):
            raise ProjectError("No supported insertion point for page text")
    else:
        end = start + 3 + len(old.encode())
        if any(body[end:]):
            raise ProjectError("Unsupported page text boundary")
        if item["new"] is None and (not head["separator"] or len(body) - end < 2):
            raise ProjectError("Cannot leave a complete text-free record")
    replacement = b"" if item["new"] is None else _TEXT + item["new"].encode() + b"\0"
    if _TEXT in replacement[2:] or b"\x55\xec" in replacement[2:]:
        raise ProjectError("Replacement would create an ambiguous text marker")
    return body[:start] + replacement + body[end:]


def _property_body(row: Record, items: list[dict]) -> bytes:
    body = row.body
    if (
        row.kind != {"Function": 17, "Page": 4}[row.table]
        or body.count(_PROPS) != 1
        or not body.rstrip(b"\0").endswith(b"\xff\xff")
    ):
        raise ProjectError("Unsupported or ambiguous property layout")
    head, _, _ = body.partition(_PROPS)
    # The root list follows the page number, a fixed function field or a
    # terminated designation list. A marker in arbitrary opaque data is not enough.
    if row.table == "Page":
        number = row.prefix[44:].partition(b"\0")[0]
        if head and not head.endswith(b"\xad\xee" + number + b"\0"):
            raise ProjectError("Unsupported page property start")
    elif head[-4:-2] != b"\xc7\xef" and not (b"\xf6\xea" in head and head.endswith(b"\xff\xff")):
        raise ProjectError("Unsupported function property start")
    start = end = len(head) + 2
    values = {}
    for prop in _properties(body, _PROPS):
        pair = (prop.key, prop.index)
        if pair in values:
            raise ProjectError("Duplicate property")
        values[pair] = prop.value
        end += 5 + len(prop.value.encode())
    if list(values) != sorted(values) or body[end : end + 2] != b"\xff\xff":
        raise ProjectError("Unsupported property order or terminator")
    # Distinguish the root property list from lists in embedded objects.
    tail = body[end + 2 :].rstrip(b"\0")
    if row.table == "Page":
        if not tail.startswith(b"\x91\xea"):
            raise ProjectError("Unsupported page property boundary")
    elif tail and not tail.startswith((b"\xf0\xea", b"\xf6\xea")):
        raise ProjectError("Unsupported function property boundary")
    for item in items:
        pair = (item["key"], item["index"])
        _expect(item, values.get(pair))
        if item["new"] is None:
            del values[pair]
        else:
            values[pair] = item["new"]
    # Only this complete, terminated list is decoded. Everything else, including
    # the original terminator, stays opaque and in its original sequence.
    block = b"".join(
        struct.pack("<HH", *pair) + value.encode() + b"\0" for pair, value in sorted(values.items())
    )
    # A key/index or even valid UTF-8 can imitate a binary field marker.
    markers = (
        (_PROPS, b"\x91\xea")
        if row.table == "Page"
        else (_PROPS, b"\xf6\xea", b"\xf0\xea", b"\x5a\xed", b"\x4d\xef", b"\x1e\xeb", b"\x1f\xeb")
    )
    if any(marker in block for marker in markers):
        raise ProjectError("Replacement would create an ambiguous property marker")
    return body[:start] + block + body[end:]


def _updates(tables: dict[str, bytes], changes: list[dict]) -> dict[str, bytes]:
    grouped = defaultdict(lambda: defaultdict(list))
    for item in changes:
        grouped[item["table"]][item["id"]].append(item)
    updates = {}
    for table, requested in grouped.items():
        if table == "Instance":
            pages = {r.id for r in records(tables, "Page") if r.kind == 4}
        bodies = {}
        for row in records(tables, table):
            if row.id not in requested:
                continue
            items = requested[row.id]
            if table == "Instance":
                body = _text_body(row, items[0], pages)
                padding = 2 + (items[0]["new"] is not None)
            else:
                body = _property_body(row, items)
                padding = 2
            # Uncompressed rows contain both the logical terminator and zero fill.
            # Do not consume the terminator when growing into the latter.
            if not row.compressed and any(body[len(row.body) - padding :]):
                raise ProjectError(f"{table} {row.id}: insufficient slot capacity")
            bodies[row.id] = body
        missing = requested.keys() - bodies.keys()
        if missing:
            raise ProjectError(f"Missing {table} record: {min(missing)}")
        updates.update(replace_bodies(tables, table, bodies))
    return updates


def _verify(project: Project, changes: list[dict]) -> None:
    for item in changes:
        table, key = item["table"], item["id"]
        if table == "Instance":
            text = project.texts.get(key)
            value = text.raw if text else None
        else:
            records_by_id = project.functions if table == "Function" else project.pages
            matches = [
                p.value
                for p in records_by_id[key].properties
                if (p.key, p.index) == (item["key"], item["index"])
            ]
            value = matches[0] if matches else None
        if item["new"] != value:
            raise ProjectError(f"{table} {key}: verification failed")


def apply_edits(source: str | Path, destination: str | Path, plan: dict) -> dict:
    """Apply a checked plan to a new backup or database, or publish nothing."""
    _validate(plan)
    revision = source_revision(source)
    if plan["revision"] != revision:
        raise ProjectError("Source revision mismatch")
    changes = plan["changes"]
    targets = [c["id"] for c in changes if c.get("field") == "strike"]
    fields = [c for c in changes if c.get("field") != "strike"]
    tables = (
        read_tables(source, extra=EXTRA, library_files=LIBRARY) if targets else read_tables(source)
    )
    updates = _updates(tables, fields)
    if targets:
        graphics, marks = add_strikes(tables | updates, targets)
        updates.update(graphics)
    with stage_project(source, destination, revision, updates) as staged:
        _verify(read_project(staged), fields)
        if targets:
            verify_strikes(read_tables(staged), marks)
        output_revision = source_revision(staged)
    changed = [c for c in fields if c["new"] != c["old"]]
    return {
        "revision": revision,
        "output_revision": output_revision,
        "changes": len(changed) + len(targets),
        "records": len({(c["table"], c["id"]) for c in changed}) + len(targets),
        **({"strikes": marks} if targets else {}),
        "output": str(destination),
    }
