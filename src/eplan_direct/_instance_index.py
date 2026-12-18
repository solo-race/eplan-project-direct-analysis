"""Insert plain graphics in *existing* free Instance slots and index leaves.

This supports one directory and at most one level above the leaves. No block
allocation, splits, key promotion, changes of ownership or deletions.
"""

import struct
from bisect import bisect_left
from collections import defaultdict

from .records import BODY, Record, be, records
from .source import ProjectError

_BLOCK = 4096
_LAST = 1 << 31
# Each component is (offset in the fixed prefix, length). The first three
# indexes include plain page graphics; the other three must still validate.
_FIELDS = (
    ((0, 4),),
    ((24, 2), (26, 4), (0, 4), (4, 2)),
    ((30, 2), (32, 4), (0, 4)),
    ((40, 2), (42, 4), (0, 4), (4, 2)),
    ((46, 2), (48, 4), (0, 4), (4, 2)),
    ((52, 2), (54, 2), (56, 1), (0, 4), (4, 2)),
)
_LINE_MASK = 0b111000
Entry = tuple[bytes, int]


def _encode(entries: list[Entry]) -> bytes:
    data = bytearray()
    previous = b""
    for key, ref in entries:
        shared = 0
        while shared < len(previous) and previous[shared] == key[shared]:
            shared += 1
        data.append(shared)
        data.extend(key[shared:])
        data.extend(struct.pack(">I", ref))
        previous = key
    return bytes(data)


def _decode(block: bytes, width: int, *, branch: bool = False) -> list[Entry]:
    if block[-3:] != (b"\0\1\0" if branch else bytes(3)):
        raise ProjectError("Unsupported Instance index depth or block type")
    end = be(block, 0) - (4 if branch else 0)
    pos, previous = 2, b""
    entries = []
    while pos < end:
        common = block[pos]
        pos += 1
        if common > len(previous) or pos + width - common + 4 > end:
            raise ProjectError("Invalid compressed Instance key")
        previous = previous[:common] + block[pos : pos + width - common]
        pos += width - common
        ref = be(block, pos, 4)
        pos += 4
        if bool(ref & _LAST) != (branch and pos == end):
            raise ProjectError("Unsupported Instance index reference")
        entries.append((previous, ref))
    if pos != end or _encode(entries) != block[2:end] or (branch and not entries):
        raise ProjectError("Invalid Instance index block")
    return entries


class _Index:
    def __init__(self, index: bytes):
        if (
            index[:8] != b"\xfeS\x02\x02\x04\x04\x0f\xff"
            or be(index, 8) != len(_FIELDS)
            or be(index, 37, 4) * _BLOCK != len(index)
            or be(index, 29, 4)
        ):
            raise ProjectError("Unsupported Instance index header or block allocation")
        self.data = bytearray(index)
        self.claimed = {1}

    def block(self, number: int) -> bytes:
        if not 1 < number <= len(self.data) // _BLOCK or number in self.claimed:
            raise ProjectError("Invalid or shared Instance index block")
        self.claimed.add(number)
        block = bytes(self.data[(number - 1) * _BLOCK : number * _BLOCK])
        if not 2 <= be(block, 0) <= _BLOCK - 3:
            raise ProjectError("Invalid Instance index block size")
        return block

    def free_slots(self, deleted: set[int], count: int) -> list[int]:
        number = be(self.data, 25, 4)
        block = self.block(number)
        end = be(block, 0)
        if block[-3:] != b"\xff\x7f\0" or be(block, 2, 4) or end < 6 or (end - 6) % 4:
            raise ProjectError("Unsupported Instance free list")
        slots = [be(block, pos, 4) for pos in range(6, end, 4)]
        if len(deleted) != len(slots) or set(slots) != deleted:
            raise ProjectError("Instance free list does not match deleted slots")
        # Retiring the last entry could release a block. Do not attempt it.
        if count >= len(slots):
            raise ProjectError("Not enough reusable Instance slots")
        start = (number - 1) * _BLOCK
        struct.pack_into(">H", self.data, start, end - 4 * count)
        return [slots.pop() for _ in range(count)]

    def tree(self, root: int, width: int, expected: list[Entry], additions: list[Entry]) -> None:
        block = self.block(root)
        separators = []
        children = [root]
        if block[-2]:
            entries = _decode(block, width, branch=True)
            separators = [key for key, _ in entries]
            children = [ref & ~_LAST for _, ref in entries]
            children.append(be(block, be(block, 0) - 4, 4))
        pending = defaultdict(list)
        for key, ref in additions:
            if key in separators:
                raise ProjectError("New Instance key coincides with a separator")
            pending[bisect_left(separators, key)].append((key, ref))
        actual = []
        for i, child in enumerate(children):
            leaf = self.block(child) if separators else block
            values = _decode(leaf, width)
            if separators and not values:
                raise ProjectError("Empty Instance child")
            if i and not actual[-1][0] <= separators[i - 1] <= values[0][0]:
                raise ProjectError("Inconsistent Instance index separator")
            actual.extend(values)
            if i in pending:
                encoded = _encode(sorted(values + pending[i]))
                if len(encoded) + 2 > _BLOCK - 3:
                    raise ProjectError("Inserting a graphic would split an Instance leaf")
                start = (child - 1) * _BLOCK
                struct.pack_into(">H", self.data, start, len(encoded) + 2)
                self.data[start + 2 : start + 2 + len(encoded)] = encoded
        if actual != sorted(expected):
            raise ProjectError("Instance index differs from live records")

    def check_trees(self, live: list[tuple[bytes, int, int]], additions: list[Entry]) -> None:
        directory = self.block(be(self.data, 15, 4))
        if directory[-3:] != b"\xff\x7e\0" or be(directory, 2, 4):
            raise ProjectError("Unsupported Instance index directory")
        pos = 6
        for i, fields in enumerate(_FIELDS):
            descriptor = b"".join(
                struct.pack(">HHB", n, offset, {1: 0, 2: 1, 4: 2}[n]) for offset, n in fields
            )
            length = be(directory, pos)
            if (
                length != 7 + len(descriptor)
                or directory[pos + 6 : pos + length] != b"\3" + descriptor
            ):
                raise ProjectError("Unsupported Instance key layout")

            def project(prefix: bytes, fields=fields) -> bytes:
                return b"".join(prefix[off : off + n] for off, n in fields)

            expected = [(project(p), slot) for p, slot, mask in live if not mask & (1 << i)]
            new = [] if _LINE_MASK & (1 << i) else [(project(p), s) for p, s in additions]
            self.tree(be(directory, pos + 2, 4), sum(n for _, n in fields), expected, new)
            pos += length
        if pos != be(directory, 0) or len(self.claimed) * _BLOCK != len(self.data):
            raise ProjectError("Unaccounted Instance indexes or blocks")


def insert_lines(
    tables: dict[str, bytes], lines: list[tuple[Record, bytes]]
) -> tuple[dict[str, bytes], list[int]]:
    """Allocate IDs for already-checked plain page lines. Also verify with no additions."""
    idx = _Index(tables["Instance.eox"])
    data = bytearray(tables["Instance.eod"])
    size = be(idx.data, 13) + 5
    live = []
    for row in records(tables, "Instance"):
        slot = row.slot + 1
        mask = be(data, slot * size - 4, 4)
        if mask >= 1 << len(_FIELDS) or mask & 1:
            raise ProjectError("Unsupported Instance index mask")
        live.append((row.prefix, slot, mask))
    deleted = {s for s in range(1, len(data) // size + 1) if not data[s * size - 5]}
    slots = idx.free_slots(deleted, len(lines))
    first = be(idx.data, 45, 4)
    if first <= max((be(p, 0, 4) for p, _, _ in live), default=0) or first + len(lines) >= 1 << 32:
        raise ProjectError("Invalid next Instance ID")
    ids = list(range(first, first + len(lines)))
    blob = tables.get("Blob.eod", b"")
    for ns, key, state in struct.iter_unpack(">HI249xB", blob):
        if ns == 7 and state and key in ids:
            raise ProjectError("New graphic has existing continuation fragments")
    additions = []
    for key, slot, (template, body) in zip(ids, slots, lines, strict=True):
        if template.kind != 31 or be(data, (template.slot + 1) * size - 4, 4) != _LINE_MASK:
            raise ProjectError("Unsupported line index mask")
        prefix = struct.pack(">I", key) + template.prefix[4:]
        payload = b"\xff\xff\x61\xea" + struct.pack("<HI", 31, key) + body
        if len(prefix) != BODY["Instance"] or len(prefix) + len(payload) + 2 > size - 5:
            raise ProjectError("Insufficient Instance slot capacity for graphic")
        record = (prefix + payload).ljust(size - 5, b"\0") + struct.pack(">BI", 10, _LINE_MASK)
        data[(slot - 1) * size : slot * size] = record
        additions.append((prefix, slot))
    idx.check_trees(live, additions)
    struct.pack_into(">I", idx.data, 45, first + len(lines))
    return {"Instance.eod": bytes(data), "Instance.eox": bytes(idx.data)}, ids
