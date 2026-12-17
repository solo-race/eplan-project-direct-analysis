"""Read only the named root tables. Archive members never become output paths."""

from collections.abc import Iterator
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


def _folders(archive: py7zr.SevenZipFile) -> Iterator[tuple[str, bytes]]:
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
        if not any(name in WANTED for name in names[first:pos]):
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
            if name in WANTED:
                content = bytes(data[cursor:end])
                if subs and subs.digestsdefined and subs.digestsdefined[index]:
                    if crc32(content) != subs.digests[index]:
                        raise ProjectError(f"CRC mismatch for {name}")
                elif folder.crc is None:
                    raise ProjectError(f"No CRC for {name}")
                yield name, content
            cursor = end


def _backup(path: Path) -> dict[str, bytes]:
    tables = {}
    try:
        with py7zr.SevenZipFile(path, "r") as archive:
            if archive.needs_password():
                raise ProjectError("Encrypted backups are unsupported")
            for name, data in _folders(archive):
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


def read_tables(source: str | Path) -> dict[str, bytes]:
    path = Path(source)
    if path.is_file() and path.suffix.lower() == ".elk":
        path = _sidecar(path)
    if path.is_dir():
        tables = {}
        for name in WANTED:
            file = path / name
            if file.is_symlink():
                raise ProjectError(f"Refusing a linked table: {name}")
            if file.is_file():
                if file.stat().st_size > MAX_STREAM:
                    raise ProjectError(f"Oversize table: {name}")
                tables[name] = file.read_bytes()
    elif path.suffix.lower() == ".zw1":
        tables = _backup(path)
    else:
        raise ProjectError("Expected a .zw1, .elk with sibling database or table directory")
    missing = REQUIRED - tables.keys()
    if missing:
        raise ProjectError("Missing root tables: " + ", ".join(sorted(missing)))
    return tables
