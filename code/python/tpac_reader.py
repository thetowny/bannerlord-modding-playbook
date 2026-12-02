"""Minimal read-only TPAC reader for Bannerlord 1.5.7 cloth tooling.

This module is intentionally dependency-free.  It reads package metadata,
decompresses segments (raw or LZ4 block), parses geometry mesh records
(including the 42-byte cloth parameter block) and parses the 14-buffer vertex
stream.  It never writes to the game files.

The TPAC layout is documented in
``guides/07-gpu-cloth-reverse-engineering.md``.
"""

from __future__ import annotations

import struct
import uuid
from pathlib import Path
from typing import Any, Iterator

from cloth_codec import ClothCodecError, lz4_block_decompress

CLOTH = uuid.UUID("b97e0f10-df49-4666-8f1d-ada6630d4b4e").bytes_le
VERTICES = uuid.UUID("bb1df897-584f-4770-abf2-663fe449f247").bytes_le
EDIT = uuid.UUID("3d41985f-24d2-4fc1-82e4-6a6e0da3f4e2").bytes_le
MISC = uuid.UUID("644030f6-8a42-4c86-b935-9b9daa9391c2").bytes_le
GEOMETRY = uuid.UUID("a08f8b97-197c-4bea-b95b-53846cae834e").bytes_le


class _Reader:
    __slots__ = ("data", "pos")

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def read(self, count: int) -> bytes:
        value = self.data[self.pos:self.pos + count]
        if len(value) != count:
            raise EOFError(f"want {count} bytes at 0x{self.pos:x} of {len(self.data)}")
        self.pos += count
        return value

    def get(self, fmt: str):
        size = struct.calcsize("<" + fmt)
        values = struct.unpack("<" + fmt, self.read(size))
        return values[0] if len(values) == 1 else values

    def string(self) -> str:
        return self.read(self.get("I")).decode("utf-8")

    def strings(self) -> list[str]:
        return [self.string() for _ in range(self.get("I"))]

    def skip(self, count: int) -> None:
        self.read(count)


class Asset:
    __slots__ = (
        "path", "package", "kind", "guid", "version", "name", "meta",
        "checksum", "segments", "dependencies",
    )

    def __init__(self, path, package, kind, guid, version, name, meta, checksum, segments, dependencies):
        self.path = path
        self.package = package
        self.kind = kind
        self.guid = guid
        self.version = version
        self.name = name
        self.meta = meta
        self.checksum = checksum
        self.segments = segments
        self.dependencies = dependencies


def read_package(path: str | Path) -> Iterator[Asset]:
    """Yield every asset record from a ``.tpac`` file (metadata only)."""
    path = Path(path)
    with path.open("rb") as handle:
        header = handle.read(36)
        magic, version, package, count, metadata_size, _ = struct.unpack("<4sI16sIII", header)
        if magic != b"TPAC" or version not in (1, 2):
            raise ClothCodecError(f"unsupported TPAC package {path}")
        reader = _Reader(handle.read(metadata_size))
    for _ in range(count):
        kind, guid = reader.get("16s16s")
        asset_version = reader.get("I") if version == 2 else 0
        name = reader.string()
        meta = reader.read(reader.get("Q"))
        checksum = reader.read(8)
        segments = [reader.get("3Q16s16sQIB") for _ in range(reader.get("I"))]
        dependencies = reader.read(48 * reader.get("I"))
        yield Asset(path, package, kind, guid, asset_version, name, meta, checksum, segments, dependencies)


def read_segment(asset: Asset, segment: tuple) -> bytes:
    """Read and decompress one 69-byte segment record."""
    offset, size, stored, _owner, _kind, _u0, _u1, compression = segment
    with asset.path.open("rb") as handle:
        handle.seek(offset)
        data = handle.read(stored)
    if compression == 1:
        data = lz4_block_decompress(data, size)
    elif compression != 0:
        raise ClothCodecError(f"unknown compression {compression} in {asset.name}")
    if len(data) != size:
        raise ClothCodecError(f"short segment in {asset.name}")
    return data


def cloth_segments(asset: Asset) -> list[tuple]:
    return [segment for segment in asset.segments if segment[4] == CLOTH]


def vertex_segment(asset: Asset, mesh_id: bytes) -> tuple | None:
    for segment in asset.segments:
        if segment[3] == mesh_id and segment[4] == VERTICES:
            return segment
    return None


def parse_mesh_meta(asset: Asset) -> tuple[int, str, list[dict[str, Any]], bytes]:
    """Parse a GEOMETRY asset meta into (version, skeleton, mesh records, tail).

    Each mesh record includes ``cloth_block`` (42 bytes) and ``sub9`` (9 bytes
    when ``subversion`` > 0), which are the mesh-meta cloth parameters.
    """
    reader = _Reader(asset.meta)
    version = reader.get("I")
    reader.skip(20)
    skeleton = reader.string()
    reader.skip(16)
    if version:
        reader.skip(4)
        if reader.get("I"):
            reader.string()
    mesh_count = reader.get("I")
    meshes: list[dict[str, Any]] = []
    for _ in range(mesh_count):
        reader.skip(1)
        lod = reader.get("i")
        reader.skip(4)
        second_material = reader.read(16)
        subversion = reader.get("I")
        mesh_id = reader.read(16)
        name = reader.string()
        reader.skip(4)
        flags = reader.strings()
        material = reader.read(16)
        reader.skip(64)
        counts = reader.get("5i")
        reader.skip(60)
        color_flags = reader.strings()
        reader.skip(4)
        cloth_material = reader.string()
        cloth_block = reader.read(42)
        sub9 = reader.read(9) if subversion else b""
        meshes.append({
            "lod": lod,
            "mesh_id": mesh_id,
            "name": name,
            "flags": flags,
            "material": material if material != bytes(16) else second_material,
            "counts": counts,
            "color_flags": color_flags,
            "cloth_material": cloth_material,
            "cloth_block": cloth_block,
            "subversion": subversion,
            "sub9": sub9,
        })
    tail = asset.meta[reader.pos:]
    return version, skeleton, meshes, tail


def parse_vertices(asset: Asset, mesh_id: bytes, index_size: int = 2) -> dict[str, Any] | None:
    """Parse the VERTICES segment for ``mesh_id``.

    Returns index count, indices, the 14 buffers and a helper ``positions``
    list.  Buffer offsets are relative to the start of the offset table.
    ``index_size`` is 2 for meshes with fewer than 65535 vertices (all vanilla
    cloth meshes and the project meshes) and 4 otherwise.
    """
    if index_size not in (2, 4):
        raise ClothCodecError("index_size must be 2 or 4")
    segment = vertex_segment(asset, mesh_id)
    if segment is None:
        return None
    data = read_segment(asset, segment)
    reader = _Reader(data)
    index_count = reader.get("I")
    indices = struct.unpack(
        "<" + (("H" if index_size == 2 else "I") * index_count),
        reader.read(index_count * index_size),
    )
    base = reader.pos
    pairs = struct.unpack("<" + "Q" * 28, reader.read(28 * 8))
    buffers = []
    for offset, length in zip(pairs[0::2], pairs[1::2]):
        buffers.append(data[base + offset:base + offset + length])
    positions = []
    if len(buffers[4]) >= 12:
        values = struct.unpack("<" + "f" * (len(buffers[4]) // 4), buffers[4])
        positions = [values[i:i + 3] for i in range(0, len(values), 3)]
    elif len(buffers[11]) >= 8:
        values = struct.unpack("<" + "e" * (len(buffers[11]) // 2), buffers[11])
        positions = [values[i:i + 3] for i in range(0, len(values), 4)]
    return {
        "index_count": index_count,
        "indices": indices,
        "buffers": buffers,
        "positions": positions,
        "raw": data,
    }


def load_asset(pack_path: str | Path, name: str) -> Asset:
    for asset in read_package(pack_path):
        if asset.name == name:
            return asset
    raise KeyError(f"{name!r} not found in {pack_path}")


__all__ = [
    "CLOTH",
    "VERTICES",
    "EDIT",
    "MISC",
    "GEOMETRY",
    "Asset",
    "read_package",
    "read_segment",
    "cloth_segments",
    "vertex_segment",
    "parse_mesh_meta",
    "parse_vertices",
    "load_asset",
]
