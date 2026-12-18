import py7zr
import pytest
from conftest import SIZES

from eplan_direct.backup import write_backup
from eplan_direct.source import ProjectError, _folders, read_tables


def _archive(database, output, *, encoded=True):
    with py7zr.SevenZipFile(output, "w", filters=[{"id": py7zr.FILTER_LZMA}]) as out:
        out.set_encoded_header_mode(encoded)
        out.writestr(b"keep", "aux/Function.eod")
        for path in sorted(database.iterdir()):
            out.writestr(path.read_bytes(), path.name)
        out.writestr(b"end", "aux/resource")


@pytest.mark.parametrize("encoded", [True, False])
def test_preserve_solid_archive(database, tmp_path, encoded):
    source = tmp_path / "original.zw1"
    output = tmp_path / "test.zw1"
    _archive(database, source, encoded=encoded)
    original = source.read_bytes()
    changes = {"Page.eod": b"X" * (SIZES["Page"] * 2)}
    write_backup(source, output, changes)
    assert source.read_bytes() == original
    assert read_tables(output) == read_tables(database) | changes
    with py7zr.SevenZipFile(output, "r") as archive:
        assert dict(_folders(archive, {"aux/Function.eod", "aux/resource"})) == {
            "aux/Function.eod": b"keep",
            "aux/resource": b"end",
        }


def test_backup_rejects_size_changes(database, tmp_path):
    source = tmp_path / "original.zw1"
    _archive(database, source)
    with pytest.raises(ProjectError, match="size"):
        write_backup(source, tmp_path / "staged.zw1", {"Page.eod": b"x"})


def _empty_folder_archive(source, *, corrupt=False):
    # Unlike py7zr's ordinary empty file, this folder has bytes on disk but
    # consumes neither a substream name nor a CRC. The next table must shift.
    for name, data in [("other", b"A"), ("empty", b""), ("Page.eod", b"BCD")]:
        with py7zr.SevenZipFile(
            source, "a" if source.exists() else "w", filters=[{"id": py7zr.FILTER_LZMA}]
        ) as out:
            out.set_encoded_header_mode(False)
            out.writestr(data, name)
    with py7zr.SevenZipFile(source) as archive:
        header = archive.header
        sig = archive.sig_header
        offset = archive.afterheader
        subs = header.main_streams.substreamsinfo
        header.files_info.files[1]["emptystream"] = True
        subs.num_unpackstreams_folders[1] = 0
        del subs.digestsdefined[1], subs.digests[1]
        if corrupt:
            subs.digests[0] ^= 1
    with source.open("r+b") as stream:
        stream.seek(offset + sig.nextheaderofs)
        _, size, crc = header.write(stream, offset, encoded=False)
        stream.truncate()
        sig.calccrc(size, crc)
        sig.write(stream)


def test_edit_after_empty_packed_folder(tmp_path):
    source, output = tmp_path / "source.zw1", tmp_path / "output.zw1"
    _empty_folder_archive(source)
    write_backup(source, output, {"Page.eod": b"XYZ"})
    with py7zr.SevenZipFile(output) as archive:
        assert archive.header.main_streams.substreamsinfo.num_unpackstreams_folders == [1, 0, 1]
        assert archive.header.files_info.files[1]["emptystream"]
        assert dict(_folders(archive, {"other", "Page.eod"})) == {"other": b"A", "Page.eod": b"XYZ"}
        stop = archive.afterheader + sum(archive.header.main_streams.packinfo.packsizes[:2])
        assert (
            output.read_bytes()[archive.afterheader : stop]
            == source.read_bytes()[archive.afterheader : stop]
        )


def test_unchanged_folders_are_crc_checked(tmp_path):
    source, output = tmp_path / "source.zw1", tmp_path / "output.zw1"
    _empty_folder_archive(source, corrupt=True)
    with pytest.raises(ProjectError, match="CRC"):
        write_backup(source, output, {"Page.eod": b"XYZ"})


def test_staging_file_must_be_new_even_for_no_op(database, tmp_path):
    source = tmp_path / "original.zw1"
    _archive(database, source)
    existing = tmp_path / "existing.zw1"
    existing.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        write_backup(source, existing, {})
    assert existing.read_bytes() == b"keep"
