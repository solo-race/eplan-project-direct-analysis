"""Private project staging, revision checks and atomic no-replace publication."""

import ctypes
import hashlib
import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from .backup import write_backup
from .source import REQUIRED, ProjectError, _sidecar


def _source(source: str | Path) -> Path:
    path = Path(source)
    if path.is_symlink():
        raise ProjectError("Refusing a linked project")
    if path.is_file() and path.suffix.lower() == ".elk":
        path = _sidecar(path)
    if not path.is_dir() and not (path.is_file() and path.suffix.lower() == ".zw1"):
        raise ProjectError("Expected a .zw1, .elk or database directory")
    if path.is_dir() and not all((path / name).is_file() for name in REQUIRED):
        raise ProjectError("Missing root tables in the source database")
    return path.resolve(strict=True)


def _digest(file: Path) -> bytes:
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def _manifest(root: Path) -> dict[Path, bytes | None]:
    """Hash *all* file contents; include empty directories, not filesystem timestamps."""
    entries = {}
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise ProjectError("Cannot copy linked or special database entries")
            if path.is_dir():
                pending.append(path)
                entries[path.relative_to(root)] = None
            else:
                entries[path.relative_to(root)] = _digest(path)
    return entries


def source_revision(source: str | Path) -> str:
    """SHA-256 of the backup file or a deterministic digest of the full database tree."""
    path = _source(source)
    if path.is_file():
        return _digest(path).hex()
    result = hashlib.sha256(b"EPLAN database\0")
    for relative, digest in sorted(_manifest(path).items()):
        result.update(os.fsencode(relative) + b"\0")
        result.update(b"D" if digest is None else b"F" + digest)
    return result.hexdigest()


def _copy_database(source: Path, staged: Path, changes: dict[str, bytes]) -> None:
    expected = _manifest(source)
    if not changes.keys() <= {
        p.name for p, digest in expected.items() if len(p.parts) == 1 and digest
    }:
        raise ProjectError("Cannot add database files")
    staged.mkdir(mode=0o700)
    for relative, digest in expected.items():
        target = staged / relative
        if digest is None:
            target.mkdir()
        elif str(relative) in changes:
            data = changes[str(relative)]
            if len(data) != (source / relative).stat().st_size:
                raise ProjectError("Database table size would change")
            target.write_bytes(data)
            expected[relative] = hashlib.sha256(data).digest()
        else:
            shutil.copy2(source / relative, target)
    if _manifest(staged) != expected:
        raise ProjectError("Database verification failed")


def _publish(staged: Path, destination: Path) -> None:
    # Unlike Path.rename, Linux RENAME_NOREPLACE refuses even an empty directory
    # created by another process between the initial check and publication.
    rename = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename is None:
        raise ProjectError("Atomic project publication requires renameat2")
    at_fdcwd, no_replace = -100, 1
    if rename(at_fdcwd, os.fsencode(staged), at_fdcwd, os.fsencode(destination), no_replace):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(destination))


@contextmanager
def stage_project(
    source: str | Path, destination: str | Path, revision: str, changes: dict[str, bytes]
) -> Iterator[Path]:
    """Only publish once the caller's checks on the reopened staged project pass."""
    path = _source(source)
    target = Path(destination)
    target = target.parent.resolve(strict=True) / target.name
    if target.exists() or target.is_symlink():
        raise ProjectError("Destination already exists")
    if path in target.parents:
        raise ProjectError("Destination cannot be inside the source database")
    backup = path.is_file()
    if (target.suffix.lower() == ".zw1") != backup or target.suffix.lower() == ".elk":
        raise ProjectError("Use .zw1 for backups and a new database directory for databases")
    with TemporaryDirectory(dir=target.parent, prefix=".eplan-") as temp:
        staged = Path(temp) / ("project.zw1" if backup else "project.edb")
        if backup:
            write_backup(path, staged, changes)
            staged.chmod(0o600)
        else:
            _copy_database(path, staged, changes)
        yield staged
        if source_revision(source) != revision:
            raise ProjectError("Source revision changed during editing")
        _publish(staged, target)
