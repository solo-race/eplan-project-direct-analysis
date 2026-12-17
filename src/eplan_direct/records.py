"""Fixed slots and compressed payloads for the observed EPLAN 2.9 table family."""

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
