"""Rewrite fixed-length tables without extracting or rebuilding a 7z file list."""

import hashlib
import io
import lzma
import shutil
from pathlib import Path
from struct import error as StructError
from typing import BinaryIO
from zlib import crc32

import py7zr
from py7zr.archiveinfo import HeaderStreamsInfo
from py7zr.compressor import SupportedMethods
from py7zr.exceptions import ArchiveError

from .source import MAX_STREAM, ProjectError, _folders


def _stream_header(archive: py7zr.SevenZipFile) -> bytes:
    header = io.BytesIO()
    header.write(b"\x01")
    archive.header.main_streams.write(header)
    return header.getvalue()


def _file_info(archive: py7zr.SevenZipFile) -> bytes:
    """Keep original names, empty flags, timestamps, attributes and all trailing metadata."""
    sig = archive.sig_header
    streams = archive.header.main_streams
    end = sum(streams.packinfo.packsizes)
    archive.fp.seek(archive.afterheader + sig.nextheaderofs)
    raw = archive.fp.read(sig.nextheadersize)
    if archive.fp.read(1) or streams.packinfo.packpos:
        raise ProjectError("Unsupported extra data in backup")
    if raw.startswith(b"\x17"):  # Single encoded header, e.g. from py7zr
        desc = HeaderStreamsInfo.retrieve(io.BytesIO(raw[1:]))
        pack = desc.packinfo
        if (
            pack.packpos != end
            or len(pack.packsizes) != 1
            or end + pack.packsizes[0] != sig.nextheaderofs
            or len(desc.unpackinfo.folders) != 1
        ):
            raise ProjectError("Unsupported encoded header layout")
        folder = desc.unpackinfo.folders[0]
        archive.fp.seek(archive.afterheader + end)
        size = folder.unpacksizes[-1]
        raw = folder.get_decompressor(pack.packsizes[0]).decompress(archive.fp, max_length=size)
        if len(raw) != size:
            raise ProjectError("Incomplete decoded header")
    elif end != sig.nextheaderofs:
        raise ProjectError("Unsupported backup header offset")
    prefix = _stream_header(archive)
    if not raw.startswith(prefix + b"\x05"):
        raise ProjectError("Cannot reproduce the original 7z stream header")
    return raw[len(prefix) :]


def _compress(coders: list[dict], data: bytes) -> bytes:
    # Match the existing native coder chain; do not change its method or properties.
    filters = []
    for coder in reversed(coders):
        method = SupportedMethods.get_filter_id(coder)
        if method not in (lzma.FILTER_LZMA1, lzma.FILTER_LZMA2, lzma.FILTER_X86):
            raise ProjectError("Unsupported backup compression for editing")
        props = coder["properties"]
        spec = lzma._decode_filter_properties(method, props) if props else {"id": method}
        filters.append(spec)
    return lzma.compress(data, format=lzma.FORMAT_RAW, filters=filters)


def _repack(
    archive: py7zr.SevenZipFile, out: BinaryIO, changes: dict[str, bytes]
) -> dict[str, bytes]:
    streams = archive.header.main_streams
    pack, folders, subs = streams.packinfo, streams.unpackinfo.folders, streams.substreamsinfo
    if (
        not subs
        or not all(subs.digestsdefined)
        or any(f.crc is not None for f in folders)
        or pack.crcs
    ):
        raise ProjectError("Unsupported backup checksum layout for editing")
    tail = _file_info(archive)
    members = archive.header.files_info.files
    names = [f["filename"] for f in members if not f["emptystream"]]
    if len({f["filename"].casefold() for f in members}) != len(members):
        raise ProjectError("Duplicate backup member")
    if not changes.keys() <= set(names):
        raise ProjectError("Cannot add files to a backup")
    source = _folders(archive, set(names))
    expected = {}
    offset = archive.afterheader
    out.seek(offset)
    first = 0
    for i, count in enumerate(subs.num_unpackstreams_folders):
        packed = pack.packsizes[i]
        if packed > MAX_STREAM:
            raise ProjectError("Oversize packed backup stream")
        # Some empty folders consume packed bytes but no name and no digest.
        rewrite = any(name in changes for name in names[first : first + count])
        parts = []
        for j in range(first, first + count):
            name, content = next(source)
            if name in changes:
                if len(changes[name]) != len(content):
                    raise ProjectError("Backup table size would change")
                content = changes[name]
                subs.digests[j] = crc32(content)
            expected[name] = hashlib.sha256(content).digest()
            if rewrite:
                parts.append(content)
        if rewrite:
            chunk = _compress(folders[i].coders, b"".join(parts))
            pack.packsizes[i] = len(chunk)
        else:
            archive.fp.seek(offset)
            chunk = archive.fp.read(packed)
            if len(chunk) != packed:
                raise ProjectError("Truncated packed backup stream")
        out.write(chunk)
        offset += packed
        first += count

    sig = archive.sig_header
    sig.nextheaderofs = out.tell() - archive.afterheader
    header = _stream_header(archive) + tail
    out.write(header)
    sig.calccrc(len(header), crc32(header))
    sig.write(out)
    return expected


def write_backup(source: Path, staged: Path, changes: dict[str, bytes]) -> None:
    """Write to a private staging file and verify *all* streams, not just selected tables."""
    try:
        if changes:
            with py7zr.SevenZipFile(source, "r") as archive, staged.open("xb") as out:
                expected = _repack(archive, out, changes)
        else:
            with source.open("rb") as stream, staged.open("xb") as out:
                shutil.copyfileobj(stream, out)
        with py7zr.SevenZipFile(staged, "r") as archive:
            names = {f["filename"] for f in archive.header.files_info.files}
            actual = {
                name: hashlib.sha256(data).digest() for name, data in _folders(archive, names)
            }
        if changes and actual != expected:
            raise ProjectError("Backup verification failed")
    except (ArchiveError, EOFError, IndexError, KeyError, lzma.LZMAError, StructError) as exc:
        raise ProjectError("Cannot rewrite 7z backup") from exc
