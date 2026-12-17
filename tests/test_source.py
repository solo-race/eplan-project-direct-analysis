from io import BytesIO
from types import SimpleNamespace
from zlib import crc32

import py7zr
import pytest

from eplan_direct import ProjectError, read_project
from eplan_direct.source import _folders, read_tables


def test_solid_backup_is_read_in_memory(database, tmp_path):
    archive = tmp_path / "demo.zw1"
    with py7zr.SevenZipFile(archive, "w", filters=[{"id": py7zr.FILTER_LZMA2, "preset": 1}]) as out:
        out.writestr(b"ignore", "extra/Function.eod")
        for path in sorted(database.iterdir()):
            out.writestr(path.read_bytes(), path.name)
    before = set(tmp_path.rglob("*"))
    assert read_tables(archive) == read_tables(database)
    assert len(read_project(archive).pages) == 2
    assert set(tmp_path.rglob("*")) == before


class CopyFolder:
    crc = None

    def __init__(self, size):
        self.unpacksizes = [size]

    def get_decompressor(self, size, reset):
        return self

    def decompress(self, fp, max_length):
        return fp.read(max_length)


def empty_folder_layout():
    # The middle folder occupies two packed bytes but has no file stream or CRC.
    entries = [
        dict(filename="Page.eod", emptystream=False),
        dict(filename="unused", emptystream=True),
        dict(filename="Page.eox", emptystream=False),
    ]
    streams = SimpleNamespace(
        packinfo=SimpleNamespace(packpos=1, packsizes=[1, 2, 3]),
        unpackinfo=SimpleNamespace(folders=[CopyFolder(1), CopyFolder(0), CopyFolder(3)]),
        substreamsinfo=SimpleNamespace(
            num_unpackstreams_folders=[1, 0, 1],
            unpacksizes=None,
            digestsdefined=[True, True],
            digests=[crc32(b"A"), crc32(b"BCD")],
        ),
    )
    header = SimpleNamespace(files_info=SimpleNamespace(files=entries), main_streams=streams)
    return SimpleNamespace(header=header, fp=BytesIO(b"xxA__BCD"), afterheader=1)


def test_empty_folder_does_not_shift_crc_or_data():
    assert dict(_folders(empty_folder_layout())) == {"Page.eod": b"A", "Page.eox": b"BCD"}


def test_corrupt_substream_fails():
    archive = empty_folder_layout()
    archive.fp = BytesIO(b"xxA__BAD")
    with pytest.raises(ProjectError, match="CRC"):
        list(_folders(archive))


def test_unknown_archive(tmp_path):
    source = tmp_path / "wrong.zw1"
    source.write_bytes(b"not an archive")
    with pytest.raises(ProjectError):
        read_project(source)
