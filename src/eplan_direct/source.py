"""Read selected tables in memory. Archive members never become output paths."""

import re
from collections.abc import Collection, Iterator
from lzma import LZMAError
from pathlib import Path
from struct import error as StructError
from zlib import crc32

import py7zr
from py7zr.exceptions import ArchiveError

TABLES = ("Page", "Function", "Instance", "Connection")
REQUIRED = {f"{table}.{ext}" for table in TABLES for ext in ("eod", "eox")}
WANTED = REQUIRED | {"Blob.eod"}
# Keep memory bounded for the supported single-project, in-memory reader.
MAX_STREAM = 512 * 1024 * 1024


class ProjectError(ValueError):
    """The supplied project is incomplete, corrupt or outside the supported layout."""


def _folders(
    archive: py7zr.SevenZipFile, wanted: Collection[str] = WANTED
) -> Iterator[tuple[str, bytes]]:
    """Walk physical folders, not py7zr's inferred file-to-folder offsets.

    Some backups reserve packed folders for empty streams. Those folders consume
    packed bytes, but no filename or substream CRC. Ordinary solid archives may
    instead have several files per folder. Only one packed input per folder is supported.
    """
    streams = archive.header.main_streams
    if not streams or not archive.header.files_info:
        raise ProjectError("Missing 7z file or stream table")
    pack = streams.packinfo
    folders = streams.unpackinfo.folders
    subs = streams.substreamsinfo
    names = [f["filename"] for f in archive.header.files_info.files if not f["emptystream"]]
    counts = subs.num_unpackstreams_folders if subs else [1] * len(folders)
    if len(folders) != len(pack.packsizes) or len(counts) != len(folders):
        raise ProjectError("Unsupported 7z stream layout")
    if sum(counts) != len(names):
        raise ProjectError("7z file and stream counts disagree")

    offset = archive.afterheader + pack.packpos
    pos = 0
    for folder, packed, count in zip(folders, pack.packsizes, counts, strict=True):
        start = offset
        offset += packed
        first = pos
        pos += count
        if not any(name in wanted for name in names[first:pos]):
            continue

        size = folder.unpacksizes[-1]
        if size > MAX_STREAM or packed > MAX_STREAM:
            raise ProjectError("7z folder exceeds the supported size")
        if subs and subs.unpacksizes is not None:
            lengths = subs.unpacksizes[first:pos]
        else:
            lengths = [size]
        if len(lengths) != count or any(n < 0 for n in lengths) or sum(lengths) != size:
            raise ProjectError("Invalid 7z substream sizes")

        archive.fp.seek(start)
        decoder = folder.get_decompressor(packed, reset=True)
        data = bytearray()
        while len(data) < size:
            chunk = decoder.decompress(archive.fp, max_length=min(1 << 20, size - len(data)))
            if not chunk:
                raise ProjectError("Truncated 7z folder")
            data.extend(chunk)
        if len(data) != size or (folder.crc is not None and crc32(data) != folder.crc):
            raise ProjectError("7z folder size or CRC mismatch")

        cursor = 0
        for index, length in enumerate(lengths, start=first):
            end = cursor + length
            name = names[index]
            if name in wanted:
                content = bytes(data[cursor:end])
                if subs and subs.digestsdefined and subs.digestsdefined[index]:
                    if crc32(content) != subs.digests[index]:
                        raise ProjectError(f"CRC mismatch for {name}")
                elif folder.crc is None:
                    raise ProjectError(f"No CRC for {name}")
                yield name, content
            cursor = end


def _backup(path: Path, wanted: set[str], library_files: Collection[str]) -> dict[str, bytes]:
    tables = {}
    try:
        with py7zr.SevenZipFile(path, "r") as archive:
            if archive.needs_password():
                raise ProjectError("Encrypted backups are unsupported")
            if library_files and archive.header.files_info:
                for member in archive.header.files_info.files:
                    folder, _, leaf = member["filename"].partition("/")
                    if folder.lower().endswith(".sdb") and leaf in library_files:
                        wanted.add(member["filename"])
            for name, data in _folders(archive, wanted):
                if name in tables:
                    raise ProjectError(f"Duplicate table {name}")
                tables[name] = data
    except (ArchiveError, EOFError, IndexError, KeyError, LZMAError, StructError) as exc:
        raise ProjectError("Cannot read 7z backup") from exc
    return tables


def _sidecar(path: Path) -> Path:
    try:
        name = path.read_text(encoding="utf-16").splitlines()[0]
    except (UnicodeError, IndexError) as exc:
        raise ProjectError("Expected a UTF-16 .elk project reference") from exc
    if not name.lower().endswith(".edb") or any(c in name for c in "/\\:\0"):
        raise ProjectError("Expected a sibling .edb directory name in the .elk")
    folder = path.with_name(name)
    if not folder.is_dir() or folder.is_symlink():
        raise ProjectError("The referenced .edb directory is missing or linked")
    return folder


def _read(source: str | Path, wanted: set[str], library_files: Collection[str]) -> dict[str, bytes]:
    path = Path(source)
    if path.is_file() and path.suffix.lower() == ".elk":
        path = _sidecar(path)
    if path.is_dir():
        tables = {}
        if library_files:
            for library in path.iterdir():
                if library.suffix.lower() != ".sdb":
                    continue
                if library.is_symlink():
                    raise ProjectError("Refusing a linked symbol library")
                if library.is_dir():
                    wanted.update(f"{library.name}/{name}" for name in library_files)
        for name in wanted:
            file = path / name
            if (file.parent != path and file.parent.is_symlink()) or file.is_symlink():
                raise ProjectError(f"Refusing a linked table or resource: {name}")
            if file.is_file():
                if file.stat().st_size > MAX_STREAM:
                    raise ProjectError(f"Oversize table: {name}")
                tables[name] = file.read_bytes()
    elif path.suffix.lower() == ".zw1":
        tables = _backup(path, wanted, library_files)
    else:
        raise ProjectError("Expected a .zw1, .elk with sibling database or table directory")
    return tables


def read_images(source: str | Path, references: set[str]) -> dict[str, bytes]:
    """Resolve only project-internal PNG references, never external paths."""
    members = {}
    for ref in references:
        match = re.fullmatch(r"\$\(IMG\)\\([^/\\:\0]+[.](?i:png))", ref)
        if match:
            members["Images/" + match[1]] = ref
    if not members:
        return {}
    return {members[name]: data for name, data in _read(source, set(members), ()).items()}


def read_tables(
    source: str | Path, *, extra: Collection[str] = (), library_files: Collection[str] = ()
) -> dict[str, bytes]:
    """Also select root or Settings.xdb tables and basenames in top-level .sdb libraries."""
    selected = [n.removeprefix("Settings.xdb/") for n in extra]
    for name in (*selected, *library_files):
        if not name.endswith((".eod", ".eox")) or any(c in name for c in "/\\:\0"):
            raise ProjectError("Expected an .eod or .eox table basename")
    tables = _read(source, WANTED.union(extra), library_files)
    missing = REQUIRED - tables.keys()
    if missing:
        raise ProjectError("Missing root tables: " + ", ".join(sorted(missing)))
    return tables
