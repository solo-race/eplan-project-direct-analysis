import struct

import pytest
from conftest import CAPTION, SIZES, slot

from eplan_direct import ProjectError
from eplan_direct.records import records, replace_bodies
from eplan_direct.source import read_tables


def test_no_op_and_in_slot_replacement(database):
    tables = read_tables(database)
    first, *others = list(records(tables, "Function"))
    assert not replace_bodies(tables, "Function", {first.id: first.body})
    new = first.body.replace(b"Reserve", b"Replacement")
    updates = replace_bodies(tables, "Function", {first.id: new})
    assert updates.keys() == {"Function.eod"}
    edited, *rest = list(records(tables | updates, "Function"))
    assert edited.body == new[: len(first.body)]
    assert rest == others
    size = SIZES["Function"]
    assert updates["Function.eod"][size - 5 :] == tables["Function.eod"][size - 5 :]
    with pytest.raises(ProjectError, match="fit"):
        replace_bodies(tables, "Function", {first.id: b"X" * size})
    with pytest.raises(ProjectError, match="Missing"):
        replace_bodies(tables, "Function", {999: new})


def test_rewrite_existing_overflow_does_not_renumber_fragments(database):
    tables = read_tables(database)
    (first,) = records(tables, "Instance")
    new = first.body.replace(CAPTION.encode(), CAPTION.replace("Blue", "Grey").encode())
    updates = replace_bodies(tables, "Instance", {first.id: new})
    assert updates.keys() == {"Instance.eod", "Blob.eod"}
    (edited,) = records(tables | updates, "Instance")
    assert edited.body == new
    assert edited.prefix == first.prefix
    for start in range(0, len(tables["Blob.eod"]), 256):
        assert updates["Blob.eod"][start : start + 11] == tables["Blob.eod"][start : start + 11]
        assert updates["Blob.eod"][start + 255] == tables["Blob.eod"][start + 255]
    with pytest.raises(ProjectError, match="overflow allocation"):
        replace_bodies(tables, "Instance", {first.id: b"short"})
    with pytest.raises(ProjectError, match="capacity"):
        replace_bodies(tables, "Instance", {first.id: new * 2})
    blob = bytearray(tables["Blob.eod"])
    struct.pack_into(">H", blob, 8, 9)
    with pytest.raises(ProjectError, match="overflow count"):
        replace_bodies(tables | {"Blob.eod": bytes(blob)}, "Instance", {first.id: new})


def test_inline_compressed_and_opaque_padding(database):
    tables = read_tables(database)
    row = bytearray(slot("Instance", 789, 30, bytearray(58), b"\x5f\xecBefore\0", []))
    row[58:60] = b"\x00\x02"
    tables["Instance.eod"] = bytes(row)
    after = b"\x5f\xecAfter\0"
    updates = replace_bodies(tables, "Instance", {789: after})
    (edited,) = records(tables | updates, "Instance")
    assert edited.compressed and edited.body == after
    assert updates["Instance.eod"][58:64] == row[58:64]
    assert struct.unpack_from("<I", row, 64)[0] < len(row) - 73
    row[-6] = 1
    tables["Instance.eod"] = bytes(row)
    with pytest.raises(ProjectError, match="padding"):
        replace_bodies(tables, "Instance", {789: after})
