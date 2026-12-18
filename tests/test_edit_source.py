import py7zr
import pytest

from eplan_direct import ProjectError
from eplan_direct.source import read_tables


def test_additional_tables_are_opt_in_and_scoped(database, tmp_path):
    library = database / "lab.sdb"
    library.mkdir()
    (library / "Instance.eod").write_bytes(b"symbol")
    (library / "Other.eod").write_bytes(b"ignore")
    settings = database / "Settings.xdb"
    settings.mkdir()
    (settings / "Setting.eod").write_bytes(b"setting")
    (database / "IPoint.eod").write_bytes(b"geometry")
    backup = tmp_path / "lab.zw1"
    with py7zr.SevenZipFile(backup, "w", filters=[{"id": py7zr.FILTER_LZMA2, "preset": 1}]) as out:
        for file in database.rglob("*"):
            if file.is_file():
                out.writestr(file.read_bytes(), file.relative_to(database).as_posix())
    for source in (database, backup):
        tables = read_tables(
            source, extra={"IPoint.eod", "Settings.xdb/Setting.eod"}, library_files={"Instance.eod"}
        )
        assert tables == {
            **read_tables(database),
            "lab.sdb/Instance.eod": b"symbol",
            "Settings.xdb/Setting.eod": b"setting",
            "IPoint.eod": b"geometry",
        }
        with pytest.raises(ProjectError, match="basename"):
            read_tables(source, extra={"../secret.eod"})
    (database / "another.sdb").symlink_to(library)
    with pytest.raises(ProjectError, match="linked"):
        read_tables(database, library_files=["Instance.eod"])
    settings.rename(tmp_path / "other")
    settings.symlink_to(tmp_path / "other")
    with pytest.raises(ProjectError, match="linked"):
        read_tables(database, extra={"Settings.xdb/Setting.eod"})
