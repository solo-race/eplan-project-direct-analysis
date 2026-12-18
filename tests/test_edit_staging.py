import pytest

from eplan_direct import ProjectError
from eplan_direct.staging import source_revision, stage_project


def test_copy_all_database_entries_and_entry_file(database, tmp_path):
    entry = tmp_path / "entry.elk"
    entry.write_text("lab.edb\n", encoding="utf-16")
    empty = database / "lib.sdb" / "empty"
    empty.mkdir(parents=True)
    original = source_revision(entry)
    (empty.parent / "Asset").write_bytes(b"unknown")
    revision = source_revision(database)
    assert revision == source_revision(entry) != original
    destination = tmp_path / "copy.edb"
    with stage_project(entry, destination, revision, {}) as staged:
        assert not destination.exists()
        assert source_revision(staged) == revision
    assert source_revision(destination) == source_revision(database) == revision
    assert (destination / "lib.sdb" / "empty").is_dir()
    assert (destination / "lib.sdb" / "Asset").read_bytes() == b"unknown"


def test_reject_linked_or_nested_database(database, tmp_path):
    revision = source_revision(database)
    for target in (database, database / "out.edb", tmp_path / "out.zw1"):
        with pytest.raises(ProjectError), stage_project(database, target, revision, {}):
            pytest.fail("Should not reach a write")
    (database / "link").symlink_to(tmp_path)
    with pytest.raises(ProjectError, match="linked"):
        source_revision(database)


def test_staging_is_private_and_no_replace(database, tmp_path):
    revision = source_revision(database)
    destination = tmp_path / "out.edb"
    with pytest.raises(ValueError, match="verification"):
        with stage_project(database, destination, revision, {}):
            raise ValueError("verification")
    assert not destination.exists()
    with pytest.raises(ProjectError, match="revision"):
        with stage_project(database, destination, revision, {}):
            (database / "changed").touch()
    assert not destination.exists()
    with pytest.raises(FileExistsError):
        with stage_project(database, destination, source_revision(database), {}):
            destination.mkdir()
    assert not list(destination.iterdir())
    assert not list(tmp_path.glob(".eplan-*"))
