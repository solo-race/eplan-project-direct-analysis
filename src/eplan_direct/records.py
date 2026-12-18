"""Fixed slots and compressed payloads for the observed EPLAN 2.9 table family."""

import re
import struct
import zlib
from collections.abc import Iterator
from dataclasses import dataclass

from .source import ProjectError

# Offsets are within a physical .eod slot, not within an uncompressed payload.
BODY = {"Page": 127, "Function": 326, "Instance": 58, "Connection": 373}
MAX_PAYLOAD = 16 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Record:
    table: str
    id: int
    kind: int
    slot: int  # zero based, including deleted slots
    prefix: bytes
    body: bytes  # logical fields after the repeated object header
    compressed: bool


def be(data: bytes, offset: int, width: int = 2) -> int:
    return int.from_bytes(data[offset : offset + width], "big")


def page_owners(page: int) -> bytes:
    """The two page references as repeated in an owned object's logical body."""
    return struct.pack("<HHIHHI", 0xEBF1, 4, page, 0xEBF2, 4, page)


def function_head(body: bytes) -> bytes:
    """Root placement precedes property lists, designations and nested objects."""
    return re.split(rb"\x6b\xea|\xf0\xea|\xf6\xea|\x65\xea", body, maxsplit=1)[0]


def _overflow(data: bytes) -> dict[int, dict[int, bytes]]:
    """Continuation fragments for Instance records (Blob namespace 7)."""
    if len(data) % 256:
        raise ProjectError("Truncated Blob table")
    fragments: dict[int, dict[int, bytes]] = {}
    for row in struct.iter_unpack(">HIH3x244sB", data):
        namespace, key, seq, chunk, state = row
        if namespace != 7 or not key or not state:
            continue
        parts = fragments.setdefault(key, {})
        if state != 10 or seq in parts:
            raise ProjectError(f"Invalid continuation for Instance {key}")
        parts[seq] = chunk
    return fragments


def _inflate(payload: bytes, parts: dict[int, bytes]) -> bytes:
    capacity, packed = struct.unpack_from("<II", payload, 2)
    # Capacity is rounded up in storage blocks, not an exact output size.
    if not 0 < capacity <= MAX_PAYLOAD or not 0 < packed <= MAX_PAYLOAD:
        raise ProjectError("Unsupported compressed record size")
    stream = payload[10:]
    if len(stream) < packed:
        if not parts or sorted(parts) != list(range(len(parts))):
            raise ProjectError("Missing overflow fragments")
        stream += b"".join(parts[i] for i in range(len(parts)))
    if len(stream) < packed:
        raise ProjectError("Truncated compressed payload")
    decoder = zlib.decompressobj()
    try:
        body = decoder.decompress(stream[:packed], max_length=capacity + 1)
    except zlib.error as exc:
        raise ProjectError("Invalid compressed payload") from exc
    if len(body) > capacity or not decoder.eof or decoder.unused_data:
        raise ProjectError("Compressed record length mismatch")
    return body


def records(tables: dict[str, bytes], table: str) -> Iterator[Record]:
    """Yield live rows, checking header geometry and each repeated object identity."""
    index = tables[table + ".eox"]
    data = tables[table + ".eod"]
    offset = BODY[table]
    if len(index) < 37 or index[:4] != b"\xfeS\x02\x02":
        raise ProjectError(f"Unrecognized {table} index")
    size = be(index, 13) + 5
    count = be(index, 33, 4)
    if count == 0 and data in (b"", b"\0"):
        return
    if size < offset + 15 or len(data) != size * count:
        raise ProjectError(f"Unexpected {table} slot size or file length")

    overflow = _overflow(tables.get("Blob.eod", b"")) if table == "Instance" else {}
    seen = set()
    for slot in range(count):
        row = data[slot * size : (slot + 1) * size]
        if row[-5] == 0:
            continue
        key, kind = struct.unpack_from(">IH", row)
        if row[-5] != 10 or key in seen or not key:
            raise ProjectError(f"Unexpected state or identifier in {table} slot {slot}")
        seen.add(key)
        payload = row[offset:-5]
        compressed = payload[:2] != b"\xff\xff"
        if not compressed:
            body = payload[2:]
        elif payload[:2] in (b"\0\x01", b"\0\x02"):
            try:
                body = _inflate(payload, overflow.get(key, {}))
            except ProjectError as exc:
                raise ProjectError(f"{table} {key}: {exc}") from exc
        else:
            raise ProjectError(f"Unknown encoding in {table} {key}")
        if not body.startswith(b"\x61\xea" + struct.pack("<HI", kind, key)):
            raise ProjectError(f"Record header mismatch in {table} {key}")
        # The ID itself can contain a field marker in either byte order.
        yield Record(table, key, kind, slot, row[:offset], body[8:], compressed)


def _repack(
    row: Record, body: bytes, payload: bytes, blob: bytearray, positions: dict[int, int]
) -> bytes:
    """Replace only existing payloads; changing allocation would require updating indexes."""
    location = f"{row.table} {row.id}"
    if not row.compressed:
        # The reader exposes the entire slot, including its trailing zero fill.
        if positions or any(body[len(row.body) :]):
            raise ProjectError(f"{location}: cannot fit body in original slot")
        return payload[:10] + body[: len(row.body)].ljust(len(row.body), b"\0")

    capacity, packed = struct.unpack_from("<II", payload, 2)
    if len(body) + 8 > capacity:
        raise ProjectError(f"{location}: exceeds uncompressed capacity")
    inline = len(payload) - 10
    if any(payload[10 + packed :]):
        raise ProjectError(f"{location}: unsupported nonzero compressed padding")
    stream = zlib.compress(b"\x61\xea" + struct.pack("<HI", row.kind, row.id) + body, level=9)
    # Never acquire or orphan a Blob row. The packed byte count, not the
    # continuation's zero fill, tells the decoder where the stream ends.
    original = (max(0, packed - inline) + 243) // 244
    required = (max(0, len(stream) - inline) + 243) // 244
    if original != required or sorted(positions) != list(range(original)):
        raise ProjectError(f"{location}: would change overflow allocation")
    for seq, pos in positions.items():
        start = inline + 244 * seq
        old_length = min(244, packed - start)
        if be(blob, pos - 3) not in (0, original):
            raise ProjectError(f"{location}: inconsistent overflow count")
        if any(blob[pos + old_length : pos + 244]):
            raise ProjectError(f"{location}: unsupported nonzero overflow padding")
        blob[pos : pos + 244] = stream[start : start + 244].ljust(244, b"\0")
    return payload[:6] + struct.pack("<I", len(stream)) + stream[:inline].ljust(inline, b"\0")


def replace_bodies(
    tables: dict[str, bytes], table: str, bodies: dict[int, bytes]
) -> dict[str, bytes]:
    """Return changed .eod files for validated field edits, keyed by the original filenames.

    Bodies follow Record.body (no object header). Identity, slot, prefix, trailer,
    original compression scheme and all index files are preserved.
    """
    filename = table + ".eod"
    rows = {r.id: r for r in records(tables, table) if r.id in bodies}
    if rows.keys() != bodies.keys():
        raise ProjectError(f"Missing {table} record: {min(bodies.keys() - rows.keys())}")
    size = be(tables[table + ".eox"], 13) + 5
    data = bytearray(tables[filename])
    positions: dict[int, dict[int, int]] = {}
    blob = bytearray()
    if table == "Instance" and "Blob.eod" in tables:
        blob = bytearray(tables["Blob.eod"])
        for pos in range(0, len(blob), 256):
            namespace, key, seq = struct.unpack_from(">HIH", blob, pos)
            if namespace == 7 and key in rows and blob[pos + 255] == 10:
                positions.setdefault(key, {})[seq] = pos + 11
    for key, row in rows.items():
        if bodies[key] == row.body:
            continue
        start = row.slot * size + BODY[table]
        end = (row.slot + 1) * size - 5
        data[start:end] = _repack(
            row, bodies[key], bytes(data[start:end]), blob, positions.get(key, {})
        )
    changes = {}
    if data != tables[filename]:
        changes[filename] = bytes(data)
    if blob and blob != tables["Blob.eod"]:
        changes["Blob.eod"] = bytes(blob)
    return changes
