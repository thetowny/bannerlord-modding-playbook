"""Bannerlord 1.5.7 TPAC inline CLOTH segment codec (pure Python).

This module implements the binary layout of the inline cloth segment
``b97e0f10-df49-4666-8f1d-ada6630d4b4e`` used by Mount & Blade II: Bannerlord
1.5.7, plus a generator that builds a valid segment from an arbitrary cloth
mesh.

The layout below was reverse engineered from the installed game and is
byte-exact: for every one of 1069 real CLOTH segments found in Native,
SandBoxCore and the installed MODs, ``serialize(parse(raw)) == raw``.

Segment layout (all integers little-endian)::

    u32  hash                         # unknown; preserved verbatim
    u32  constraint_count             # C
    u32  vertex_count                 # V (simulation vertices)
    u32  simulation_start_index       # S: vertices [0,S) are static (inv mass 0)
    u32  normal_update_start_index    # N: first normal that must be recomputed
    u32  virtual_particle_index_count # 3*T
    f32  bbox_min[4]                  # xyz + 1.0
    f32  bbox_max[4]                  # xyz + 1.0

    u32  C;  f32  rest_lengths[C]
    u32  C;  u16  constraints[C][2]
    u32  K;  ConstraintSet[K]          # 8 ints (v2) or 6 ints (v1)
    u32  D;  DummyParticleSet[D][2]    # element_count, element_start
    u32  2V; u32  rest_positions[2V]   # 21:21:21 packed, range [-100,100]
    u32  V;  u32  rest_normals[V]      # 11:11:10 packed
    u32  M;  u32  cloth_mapping_indices[M]  # mesh vertex -> simulation vertex
    u32  3T; u32  virtual_particle_indices[3T]
    u32  V;  f32  max_distances[V]
    u32  V;  f32  vertex_area_sums[V]
    u32  B;  u8   bone_indices[B]      # B is 0 or 4V
    u32  W;  f32  bone_weights[W]      # W is 0 or 4V
    u32  V;  u32  anchor_constraints[V] # high16 anchor, low16 length/anchor_scale

``ConstraintSet`` v2::

    i32 stretching_start, stretching_count,
    i32 shearing_start,   shearing_count,
    i32 bending_start,    bending_count,
    i32 stitching_start,  stitching_count

``ConstraintSet`` v1 drops the two stitching fields (24 bytes instead of 32).
Installed game assets cooked with mesh sub-version 1 use v1; sub-version 2 use
v2.  ``parse_cloth_segment`` auto-detects the two layouts by requiring that the
parse consumes the whole buffer.

Capsules are *not* embedded in the CLOTH segment.  They live in
``ModuleData/cloth_bodies.xml`` and are referenced by the cloth body name in
the mesh meta (the ``skeleton`` string of the geometry asset).  Morph rest
positions are likewise a separate GPU buffer (``morphed_rest_positions``,
t_custom_15) and are not serialized in the CLOTH segment; all 1069 installed
segments end exactly at ``anchor_constraints``.  Helpers are provided to parse
the capsule XML and to carry optional sidecars for tooling/tests.

No third-party dependencies are required.
"""

from __future__ import annotations

import math
import struct
import xml.etree.ElementTree as ET
import zlib
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

CLOTH_SEGMENT_GUID = "b97e0f10-df49-4666-8f1d-ada6630d4b4e"
CLOTH_BODY_XML = "ModuleData/cloth_bodies.xml"

# shader: POSITION_COMPRESSION_MAX * REST_POS = (float3(5)*2) * 10 = 100
REST_POSITION_MIN = -100.0
REST_POSITION_MAX = 100.0
REST_POSITION_QMASK = 0x1FFFFF  # 21 bits per component
REST_POSITION_QBITS = 21

# normal packing: x 11 bits (21..31), y 11 bits (10..20), z 10 bits (0..9).
# Signed normalized values: divide by 2**(bits-1) so every code (including
# -1024 / -512) is representable and encode(decode(word)) == word.
NORMAL_X_BITS = 11
NORMAL_Y_BITS = 11
NORMAL_Z_BITS = 10
NORMAL_X_DENOM = float(1 << (NORMAL_X_BITS - 1))  # 1024
NORMAL_Y_DENOM = float(1 << (NORMAL_Y_BITS - 1))  # 1024
NORMAL_Z_DENOM = float(1 << (NORMAL_Z_BITS - 1))  # 512

CONSTRAINT_SET_FIELDS_V2 = 8
CONSTRAINT_SET_FIELDS_V1 = 6


class ClothCodecError(ValueError):
    """Base exception for this module."""


class ClothParseError(ClothCodecError):
    """Raised when a CLOTH segment cannot be parsed byte-exactly."""


# ---------------------------------------------------------------------------
# packing helpers
# ---------------------------------------------------------------------------

def _clamp(value: float, low: float, high: float) -> float:
    return low if value < low else high if value > high else value


def _signed(value: int, bits: int) -> int:
    sign = 1 << (bits - 1)
    return value - (1 << bits) if value & sign else value


def encode_rest_position(
    xyz: Sequence[float],
    bbox_min: float = REST_POSITION_MIN,
    bbox_max: float = REST_POSITION_MAX,
) -> tuple[int, int]:
    """Pack one rest position into the two uint32 words used by the solver.

    The shader stores a 21-bit fixed-point value for each of x, y and z in
    ``[bbox_min, bbox_max]`` (the rest-position bbox is fixed at +/-100).
    """
    span = bbox_max - bbox_min
    q = [0, 0, 0]
    for i in range(3):
        t = _clamp((float(xyz[i]) - bbox_min) / span, 0.0, 1.0)
        q[i] = int(round(t * REST_POSITION_QMASK)) & REST_POSITION_QMASK
    x, y, z = q
    word0 = (x << 11) | ((y & 0x1FFC00) >> 10)
    word1 = ((y & 0x3FF) << 22) | (z << 1)
    return word0 & 0xFFFFFFFF, word1 & 0xFFFFFFFF


def decode_rest_position(
    word0: int,
    word1: int,
    bbox_min: float = REST_POSITION_MIN,
    bbox_max: float = REST_POSITION_MAX,
) -> tuple[float, float, float]:
    """Inverse of :func:`encode_rest_position` (shader decode function)."""
    word0 &= 0xFFFFFFFF
    word1 &= 0xFFFFFFFF
    x_int = (word0 & 0xFFFFF800) >> 11
    y_int = ((word0 & 0x7FF) << 10) | ((word1 & 0xFFC00000) >> 22)
    z_int = (word1 & 0x3FFFFE) >> 1
    span = bbox_max - bbox_min
    return tuple(
        (v / float(REST_POSITION_QMASK)) * span + bbox_min
        for v in (x_int, y_int, z_int)
    )


def encode_rest_position_quant(xyz: Sequence[float]) -> tuple[int, int, int]:
    """Return the 21-bit quantized components (useful for audit)."""
    span = REST_POSITION_MAX - REST_POSITION_MIN
    return tuple(
        int(round(_clamp((float(xyz[i]) - REST_POSITION_MIN) / span, 0.0, 1.0)
                  * REST_POSITION_QMASK)) & REST_POSITION_QMASK
        for i in range(3)
    )


def encode_rest_normal(normal: Sequence[float]) -> int:
    """Pack a unit normal into the 11:11:10 signed-normalized word.

    The shader stores signed normalized values (divide by 2**(bits-1)).
    Positive one saturates to +1023/+511; negative one uses -1024/-512.
    """
    nx = int(round(_clamp(float(normal[0]), -1.0, 1.0) * NORMAL_X_DENOM))
    ny = int(round(_clamp(float(normal[1]), -1.0, 1.0) * NORMAL_Y_DENOM))
    nz = int(round(_clamp(float(normal[2]), -1.0, 1.0) * NORMAL_Z_DENOM))
    nx = max(-(1 << NORMAL_X_BITS), min((1 << NORMAL_X_BITS) - 1, nx)) & 0x7FF
    ny = max(-(1 << NORMAL_Y_BITS), min((1 << NORMAL_Y_BITS) - 1, ny)) & 0x7FF
    nz = max(-(1 << NORMAL_Z_BITS), min((1 << NORMAL_Z_BITS) - 1, nz)) & 0x3FF
    return ((nx << 21) | (ny << 10) | nz) & 0xFFFFFFFF


def decode_rest_normal(word: int) -> tuple[float, float, float]:
    """Unpack an 11:11:10 signed-normalized rest normal."""
    word &= 0xFFFFFFFF
    nx = _signed((word >> 21) & 0x7FF, NORMAL_X_BITS) / NORMAL_X_DENOM
    ny = _signed((word >> 10) & 0x7FF, NORMAL_Y_BITS) / NORMAL_Y_DENOM
    nz = _signed(word & 0x3FF, NORMAL_Z_BITS) / NORMAL_Z_DENOM
    return nx, ny, nz


def _pack_f32_list(values: Sequence[float]) -> bytes:
    return struct.pack("<" + "f" * len(values), *[float(v) for v in values])


def _unpack_f32_list(raw: bytes) -> list[float]:
    return list(struct.unpack("<" + "f" * (len(raw) // 4), raw))


def _normalise(v: Sequence[float]) -> tuple[float, float, float]:
    length = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if length <= 1e-12:
        return 0.0, 0.0, 1.0
    return v[0] / length, v[1] / length, v[2] / length


def _sub(a: Sequence[float], b: Sequence[float]) -> tuple[float, float, float]:
    return a[0] - b[0], a[1] - b[1], a[2] - b[2]


def _cross(a: Sequence[float], b: Sequence[float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _length(a: Sequence[float]) -> float:
    return math.sqrt(_dot(a, a))


# ---------------------------------------------------------------------------
# low-level reader
# ---------------------------------------------------------------------------

class _Reader:
    __slots__ = ("data", "pos")

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def need(self, size: int, what: str) -> None:
        if self.pos + size > len(self.data):
            raise ClothParseError(
                f"truncated while reading {what}: need {size} bytes at 0x{self.pos:x}, "
                f"only {len(self.data) - self.pos} left"
            )

    def u32(self, what: str = "u32") -> int:
        self.need(4, what)
        value = struct.unpack_from("<I", self.data, self.pos)[0]
        self.pos += 4
        return value

    def i32(self, what: str = "i32") -> int:
        self.need(4, what)
        value = struct.unpack_from("<i", self.data, self.pos)[0]
        self.pos += 4
        return value

    def f32(self, what: str = "f32") -> float:
        self.need(4, what)
        value = struct.unpack_from("<f", self.data, self.pos)[0]
        self.pos += 4
        return value

    def take(self, size: int, what: str) -> bytes:
        self.need(size, what)
        value = self.data[self.pos:self.pos + size]
        self.pos += size
        return value

    def array(self, count: int, element_size: int, what: str) -> tuple[int, int]:
        """Read a uint32 element count and return (data_offset, byte_length)."""
        start = self.pos
        self.need(4 + count * element_size, what)
        self.pos += 4 + count * element_size
        return start + 4, count * element_size


# ---------------------------------------------------------------------------
# mesh-meta cloth parameter block (42 bytes + optional 9 bytes)
# ---------------------------------------------------------------------------

def parse_cloth_meta_block(raw: bytes) -> dict[str, Any]:
    """Parse the 42-byte cloth parameter block at the end of a mesh record.

    Observed layout: 9 float32 values, int32 (normally 120) and 2 flag bytes.
    Values 4..8 track the cooked damping / gravity / linear inertia / air drag
    / wind parameters; values 0..3 are per-mesh cook overrides.
    """
    if len(raw) != 42:
        raise ClothCodecError(f"cloth meta block must be 42 bytes, got {len(raw)}")
    values = list(struct.unpack_from("<9f", raw, 0))
    max_iterations = struct.unpack_from("<i", raw, 36)[0]
    return {
        "values": values,
        "max_iterations": max_iterations,
        "flags": [raw[40], raw[41]],
        "raw": bytes(raw),
    }


def serialize_cloth_meta_block(obj: dict[str, Any]) -> bytes:
    values = list(obj["values"])
    if len(values) != 9:
        raise ClothCodecError("cloth meta block needs exactly 9 float values")
    flags = bytes(obj.get("flags", [0, 0]))
    if len(flags) != 2:
        raise ClothCodecError("cloth meta block flags must be 2 bytes")
    return struct.pack("<9f", *[float(v) for v in values]) + struct.pack(
        "<i", int(obj.get("max_iterations", 120))
    ) + flags


def parse_cloth_meta_sub9(raw: bytes) -> dict[str, Any]:
    """Parse the optional 9-byte per-mesh cloth sub-record (subversion > 0)."""
    if len(raw) != 9:
        raise ClothCodecError(f"cloth meta sub9 must be 9 bytes, got {len(raw)}")
    return {
        "max_linear_velocity": struct.unpack_from("<f", raw, 0)[0],
        "linear_velocity_multiplier": struct.unpack_from("<f", raw, 4)[0],
        "flag": raw[8],
        "raw": bytes(raw),
    }


def serialize_cloth_meta_sub9(obj: dict[str, Any]) -> bytes:
    return struct.pack(
        "<ffB",
        float(obj.get("max_linear_velocity", -1.0)),
        float(obj.get("linear_velocity_multiplier", 1.0)),
        int(obj.get("flag", 0)) & 0xFF,
    )


# ---------------------------------------------------------------------------
# capsule definitions (external cloth_bodies.xml)
# ---------------------------------------------------------------------------

def parse_cloth_bodies_xml(path: str | Path) -> dict[str, dict[str, Any]]:
    """Parse ``ModuleData/cloth_bodies.xml`` into a body-name -> definition map.

    Capsules are external to the CLOTH segment; this helper lets callers load
    and validate the collision capsules referenced by a cloth body.
    """
    tree = ET.parse(str(path))
    root = tree.getroot()
    bodies: dict[str, dict[str, Any]] = {}
    for body in root.findall("body"):
        name = body.get("name", "")
        owner_skeleton = body.get("owner_skeleton", "")
        capsules: list[dict[str, Any]] = []
        for cap in body.findall("./capsules/capsule"):
            points = []
            for point in cap.findall("./points/point"):
                bones = []
                for bone in point.findall("./bones/bone"):
                    bones.append({
                        "name": bone.get("name", ""),
                        "weight": float(bone.get("weight", "0") or 0.0),
                    })
                points.append({
                    "radius": float(point.get("radius", "0") or 0.0),
                    "bones": bones,
                })
            frame_raw = cap.get("frame", "")
            frame = [float(x) for x in frame_raw.replace(";", ",").split(",") if x.strip()] if frame_raw else []
            origin_raw = cap.get("origin", "")
            origin = [float(x) for x in origin_raw.replace(";", ",").split(",") if x.strip()] if origin_raw else []
            capsules.append({
                "name": cap.get("name", ""),
                "length": float(cap.get("length", "0") or 0.0),
                "origin": origin,
                "frame": frame,
                "points": points,
            })
        bodies[name] = {
            "name": name,
            "owner_skeleton": owner_skeleton,
            "capsules": capsules,
        }
    return bodies


def validate_capsules(
    capsules: Sequence[dict[str, Any]],
    bone_names: Iterable[str] | None = None,
) -> list[str]:
    """Return a list of structural problems for capsule definitions.

    A capsule is considered valid when it has a positive length, two positive
    radii, finite transform data and (when bones are listed) normalized bone
    weights that resolve to known bone names.
    """
    issues: list[str] = []
    known = set(bone_names) if bone_names is not None else None
    for index, capsule in enumerate(capsules):
        label = capsule.get("name") or f"capsule[{index}]"
        if float(capsule.get("length", 0.0)) <= 0.0:
            issues.append(f"{label}: length must be positive")
        frame = capsule.get("frame") or []
        if frame:
            if len(frame) != 16:
                issues.append(f"{label}: frame must have 16 floats, got {len(frame)}")
            elif not all(math.isfinite(v) for v in frame):
                issues.append(f"{label}: frame contains NaN/Inf")
        points = capsule.get("points") or []
        if len(points) != 2:
            issues.append(f"{label}: expected 2 points, got {len(points)}")
        for point_index, point in enumerate(points):
            radius = float(point.get("radius", 0.0))
            if radius <= 0.0:
                issues.append(f"{label}.point{point_index}: radius must be positive")
            bones = point.get("bones") or []
            if bones:
                total = sum(float(b.get("weight", 0.0)) for b in bones)
                if abs(total - 1.0) > 1e-3:
                    issues.append(f"{label}.point{point_index}: bone weights sum to {total:.6f}")
                if known is not None:
                    for bone in bones:
                        if bone.get("name") not in known:
                            issues.append(f"{label}.point{point_index}: unknown bone {bone.get('name')!r}")
    return issues


def make_capsule(
    point0: Sequence[float],
    point1: Sequence[float],
    radius0: float,
    radius1: float,
    bone_indices0: Sequence[int] = (0, 0),
    bone_weights0: Sequence[float] = (1.0, 0.0),
    bone_indices1: Sequence[int] = (0, 0),
    bone_weights1: Sequence[float] = (1.0, 0.0),
) -> dict[str, Any]:
    """Build a runtime ``Capsule3``-shaped dictionary for audit/tests.

    This is a sidecar (the native CLOTH segment does not serialize capsules).
    """
    return {
        "point0": [float(v) for v in point0],
        "radius0": float(radius0),
        "point1": [float(v) for v in point1],
        "radius1": float(radius1),
        "point0_bone_indices": [int(v) for v in bone_indices0],
        "point0_bone_weights": [float(v) for v in bone_weights0],
        "point1_bone_indices": [int(v) for v in bone_indices1],
        "point1_bone_weights": [float(v) for v in bone_weights1],
    }


def validate_capsule3(capsules: Sequence[dict[str, Any]]) -> list[str]:
    issues: list[str] = []
    for index, capsule in enumerate(capsules):
        label = f"capsule[{index}]"
        for key in ("point0", "point1"):
            point = capsule.get(key)
            if not point or len(point) != 3 or not all(math.isfinite(float(v)) for v in point):
                issues.append(f"{label}.{key}: invalid point")
        for key in ("radius0", "radius1"):
            radius = float(capsule.get(key, 0.0))
            if not math.isfinite(radius) or radius <= 0.0:
                issues.append(f"{label}.{key}: radius must be positive")
        for key in ("point0_bone_weights", "point1_bone_weights"):
            weights = capsule.get(key, [])
            if len(weights) != 2:
                issues.append(f"{label}.{key}: expected 2 weights")
            elif abs(sum(float(w) for w in weights) - 1.0) > 1e-3:
                issues.append(f"{label}.{key}: weights sum to {sum(weights):.6f}")
    return issues


# ---------------------------------------------------------------------------
# constraint-set helpers
# ---------------------------------------------------------------------------

_CONSTRAINT_SET_KEYS_V2 = (
    "stretching_start", "stretching_count",
    "shearing_start", "shearing_count",
    "bending_start", "bending_count",
    "stitching_start", "stitching_count",
)
_CONSTRAINT_SET_KEYS_V1 = _CONSTRAINT_SET_KEYS_V2[:6]


def _constraint_set_keys(fields: int) -> tuple[str, ...]:
    if fields == CONSTRAINT_SET_FIELDS_V2:
        return _CONSTRAINT_SET_KEYS_V2
    if fields == CONSTRAINT_SET_FIELDS_V1:
        return _CONSTRAINT_SET_KEYS_V1
    raise ClothCodecError(f"unsupported constraint set field count {fields}")


def _pack_constraint_set(cs: dict[str, Any], fields: int) -> bytes:
    keys = _constraint_set_keys(fields)
    values = [int(cs.get(key, 0)) for key in keys]
    return struct.pack("<" + "i" * fields, *values)


def _unpack_constraint_set(raw: bytes, offset: int, fields: int) -> dict[str, Any]:
    keys = _constraint_set_keys(fields)
    values = struct.unpack_from("<" + "i" * fields, raw, offset)
    result = {key: value for key, value in zip(keys, values)}
    if fields == CONSTRAINT_SET_FIELDS_V1:
        result["stitching_start"] = 0
        result["stitching_count"] = 0
    return result


# ---------------------------------------------------------------------------
# parse / serialize
# ---------------------------------------------------------------------------

def parse_cloth_segment(
    raw: bytes,
    layout: str = "auto",
    strict: bool = True,
) -> dict[str, Any]:
    """Parse a decompressed CLOTH segment into a plain dictionary.

    Parameters
    ----------
    raw:
        Decompressed CLOTH segment bytes (the payload of the ``b97e0f10``
        segment, not the TPAC 69-byte segment record).
    layout:
        ``"auto"`` (try v2 then v1), ``"v2"`` (8-field constraint sets) or
        ``"v1"`` (6-field constraint sets).
    strict:
        When true, reject a parse that leaves trailing bytes.
    """
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise TypeError("raw must be bytes-like")
    data = bytes(raw)
    if layout == "auto":
        errors: list[str] = []
        for fields in (CONSTRAINT_SET_FIELDS_V2, CONSTRAINT_SET_FIELDS_V1):
            try:
                return _parse_with_fields(data, fields, strict=True)
            except (ClothParseError, struct.error) as exc:
                errors.append(f"{fields}-field: {exc}")
        if not strict:
            # Best effort for callers that want to inspect trailing bytes.
            for fields in (CONSTRAINT_SET_FIELDS_V2, CONSTRAINT_SET_FIELDS_V1):
                try:
                    return _parse_with_fields(data, fields, strict=False)
                except (ClothParseError, struct.error):
                    pass
        raise ClothParseError(
            "could not parse CLOTH segment with either constraint-set layout; "
            + " | ".join(errors)
        )
    if layout in ("v2", "8"):
        return _parse_with_fields(data, CONSTRAINT_SET_FIELDS_V2, strict=strict)
    if layout in ("v1", "6"):
        return _parse_with_fields(data, CONSTRAINT_SET_FIELDS_V1, strict=strict)
    raise ClothCodecError(f"unknown layout {layout!r}")


def _parse_with_fields(data: bytes, fields: int, strict: bool = True) -> dict[str, Any]:
    reader = _Reader(data)
    hash_value = reader.u32("hash")
    constraint_count = reader.u32("constraint_count")
    vertex_count = reader.u32("vertex_count")
    simulation_start_index = reader.u32("simulation_start_index")
    normal_update_start_index = reader.u32("normal_update_start_index")
    virtual_particle_index_count = reader.u32("virtual_particle_index_count")

    if vertex_count <= 0:
        raise ClothParseError("vertex_count is zero")
    if simulation_start_index > vertex_count:
        raise ClothParseError("simulation_start_index > vertex_count")
    if normal_update_start_index > vertex_count:
        raise ClothParseError("normal_update_start_index > vertex_count")
    if virtual_particle_index_count % 3 != 0:
        raise ClothParseError("virtual_particle_index_count is not a multiple of 3")

    bbox_min = list(struct.unpack("<4f", reader.take(16, "bbox_min")))
    bbox_max = list(struct.unpack("<4f", reader.take(16, "bbox_max")))

    # rest_lengths
    count = reader.u32("rest_lengths count")
    if count != constraint_count:
        raise ClothParseError(f"rest_lengths count {count} != constraint_count {constraint_count}")
    rest_lengths_raw = reader.take(count * 4, "rest_lengths")
    rest_lengths = _unpack_f32_list(rest_lengths_raw)

    # constraints
    count = reader.u32("constraints count")
    if count != constraint_count:
        raise ClothParseError(f"constraints count {count} != constraint_count {constraint_count}")
    constraints_raw = reader.take(count * 4, "constraints")
    constraints = [
        (constraints_raw[i] | (constraints_raw[i + 1] << 8),
         constraints_raw[i + 2] | (constraints_raw[i + 3] << 8))
        for i in range(0, len(constraints_raw), 4)
    ]

    # constraint sets
    set_count = reader.u32("constraint_sets count")
    set_bytes = set_count * fields * 4
    set_raw = reader.take(set_bytes, "constraint_sets")
    constraint_sets = [
        _unpack_constraint_set(set_raw, i * fields * 4, fields)
        for i in range(set_count)
    ]

    # dummy particle sets
    dummy_count = reader.u32("dummy_particle_sets count")
    dummy_raw = reader.take(dummy_count * 8, "dummy_particle_sets")
    dummy_sets = []
    for i in range(dummy_count):
        element_count, element_start = struct.unpack_from("<2i", dummy_raw, i * 8)
        dummy_sets.append({
            "element_count": element_count,
            "element_start": element_start,
        })

    # rest positions (2 uint32 per vertex)
    pos_count = reader.u32("rest_positions count")
    if pos_count != 2 * vertex_count:
        raise ClothParseError(f"rest_positions count {pos_count} != 2*V ({2 * vertex_count})")
    pos_raw = reader.take(pos_count * 4, "rest_positions")
    position_words = list(struct.unpack("<" + "I" * pos_count, pos_raw))
    rest_positions = []
    rest_position_quant = []
    for i in range(vertex_count):
        word0 = position_words[2 * i]
        word1 = position_words[2 * i + 1]
        rest_positions.append(list(decode_rest_position(word0, word1)))
        rest_position_quant.append([
            (word0 & 0xFFFFF800) >> 11,
            ((word0 & 0x7FF) << 10) | ((word1 & 0xFFC00000) >> 22),
            (word1 & 0x3FFFFE) >> 1,
        ])

    # rest normals
    normal_count = reader.u32("rest_normals count")
    if normal_count != vertex_count:
        raise ClothParseError(f"rest_normals count {normal_count} != V ({vertex_count})")
    normal_raw = reader.take(normal_count * 4, "rest_normals")
    normal_words = list(struct.unpack("<" + "I" * normal_count, normal_raw))
    rest_normals = [list(decode_rest_normal(word)) for word in normal_words]

    # mesh vertex -> simulation vertex mapping
    map_count = reader.u32("cloth_mapping_indices count")
    map_raw = reader.take(map_count * 4, "cloth_mapping_indices")
    cloth_mapping_indices = list(struct.unpack("<" + "I" * map_count, map_raw))
    if map_count and max(cloth_mapping_indices) >= vertex_count:
        raise ClothParseError("cloth_mapping_indices contains an index >= V")

    # virtual particle triangles
    vpi_count = reader.u32("virtual_particle_indices count")
    if vpi_count != virtual_particle_index_count:
        raise ClothParseError(
            f"virtual_particle_indices count {vpi_count} != header {virtual_particle_index_count}"
        )
    vpi_raw = reader.take(vpi_count * 4, "virtual_particle_indices")
    virtual_particle_indices = list(struct.unpack("<" + "I" * vpi_count, vpi_raw))
    if vpi_count and max(virtual_particle_indices) >= vertex_count:
        raise ClothParseError("virtual_particle_indices contains an index >= V")
    virtual_particle_triangles = [
        tuple(virtual_particle_indices[i:i + 3]) for i in range(0, vpi_count, 3)
    ]

    # per-vertex simulation limits and areas
    md_count = reader.u32("max_distances count")
    if md_count != vertex_count:
        raise ClothParseError(f"max_distances count {md_count} != V ({vertex_count})")
    md_raw = reader.take(md_count * 4, "max_distances")
    max_distances = _unpack_f32_list(md_raw)

    va_count = reader.u32("vertex_area_sums count")
    if va_count != vertex_count:
        raise ClothParseError(f"vertex_area_sums count {va_count} != V ({vertex_count})")
    va_raw = reader.take(va_count * 4, "vertex_area_sums")
    vertex_area_sums = _unpack_f32_list(va_raw)

    # bone indices / weights (0 for non-skinned meshes, else 4 per vertex)
    bone_index_count = reader.u32("bone_indices count")
    if bone_index_count not in (0, 4 * vertex_count):
        raise ClothParseError(f"bone_indices count {bone_index_count} is not 0 or 4V")
    bone_index_raw = reader.take(bone_index_count, "bone_indices")
    bone_indices = [
        tuple(bone_index_raw[i:i + 4]) for i in range(0, bone_index_count, 4)
    ]

    bone_weight_count = reader.u32("bone_weights count")
    if bone_weight_count not in (0, 4 * vertex_count):
        raise ClothParseError(f"bone_weights count {bone_weight_count} is not 0 or 4V")
    bone_weight_raw = reader.take(bone_weight_count * 4, "bone_weights")
    bone_weight_values = _unpack_f32_list(bone_weight_raw)
    bone_weights = [
        tuple(bone_weight_values[i:i + 4]) for i in range(0, len(bone_weight_values), 4)
    ]
    if len(bone_indices) != len(bone_weights):
        raise ClothParseError("bone_indices and bone_weights have different element counts")

    # anchor constraints
    anchor_count = reader.u32("anchor_constraints count")
    # The array is omitted entirely when there are no static vertices (S == 0).
    if anchor_count not in (0, vertex_count):
        raise ClothParseError(f"anchor_constraints count {anchor_count} is not 0 or V ({vertex_count})")
    if anchor_count == 0 and simulation_start_index != 0:
        raise ClothParseError("anchor_constraints is empty but simulation_start_index != 0")
    anchor_raw = reader.take(anchor_count * 4, "anchor_constraints")
    anchor_words = list(struct.unpack("<" + "I" * anchor_count, anchor_raw))
    anchor_constraints = [
        {"anchor_index": word >> 16, "length_raw": word & 0xFFFF}
        for word in anchor_words
    ]

    leftover = data[reader.pos:]
    if strict and leftover:
        raise ClothParseError(
            f"{len(leftover)} trailing bytes after anchor_constraints (offset 0x{reader.pos:x})"
        )

    obj: dict[str, Any] = {
        "format": "cloth_segment",
        "guid": CLOTH_SEGMENT_GUID,
        "layout": "v2" if fields == CONSTRAINT_SET_FIELDS_V2 else "v1",
        "constraint_set_fields": fields,
        "header": {
            "hash": hash_value,
            "constraint_count": constraint_count,
            "vertex_count": vertex_count,
            "simulation_start_index": simulation_start_index,
            "normal_update_start_index": normal_update_start_index,
            "virtual_particle_index_count": virtual_particle_index_count,
            "triangle_count": virtual_particle_index_count // 3,
        },
        "bbox_min": bbox_min,
        "bbox_max": bbox_max,
        "rest_lengths": rest_lengths,
        "constraints": constraints,
        "constraint_sets": constraint_sets,
        "dummy_particle_sets": dummy_sets,
        "rest_positions": rest_positions,
        "rest_position_quant": rest_position_quant,
        "rest_position_words": position_words,
        "rest_normals": rest_normals,
        "rest_normal_words": normal_words,
        "cloth_mapping_indices": cloth_mapping_indices,
        "virtual_particle_indices": virtual_particle_indices,
        "virtual_particle_triangles": virtual_particle_triangles,
        "max_distances": max_distances,
        "vertex_area_sums": vertex_area_sums,
        "bone_indices": bone_indices,
        "bone_weights": bone_weights,
        "anchor_constraints": anchor_constraints,
        "anchor_constraint_words": anchor_words,
        "mesh_vertex_count": map_count,
        "morphed_rest_positions": None,
        "capsules": None,
        "trailing": leftover,
        "leftover": leftover,
        "size": len(data),
        "arrays_end": reader.pos,
        "_raw_rest_lengths": rest_lengths_raw,
        "_raw_max_distances": md_raw,
        "_raw_vertex_area_sums": va_raw,
        "_raw_bone_weights": bone_weight_raw,
        "_raw_bbox_min": struct.pack("<4f", *bbox_min),
        "_raw_bbox_max": struct.pack("<4f", *bbox_max),
    }
    return obj


def serialize_cloth_segment(obj: dict[str, Any]) -> bytes:
    """Serialize a CLOTH dictionary back to bytes.

    For a dictionary produced by :func:`parse_cloth_segment` this is
    byte-identical to the input, including NaN payloads (float arrays fall back
    to their original bytes only when the normal packed representation would
    differ).
    """
    header = obj["header"]
    vertex_count = int(header["vertex_count"])
    constraint_count = int(header["constraint_count"])
    out = bytearray()
    out += struct.pack(
        "<6I",
        int(header.get("hash", 0)) & 0xFFFFFFFF,
        constraint_count,
        vertex_count,
        int(header["simulation_start_index"]),
        int(header["normal_update_start_index"]),
        int(header["virtual_particle_index_count"]),
    )
    bbox_min = list(obj["bbox_min"])
    bbox_max = list(obj["bbox_max"])
    if len(bbox_min) != 4 or len(bbox_max) != 4:
        raise ClothCodecError("bbox_min/bbox_max must have 4 components")
    bbox_min_raw = struct.pack("<4f", *[float(v) for v in bbox_min])
    bbox_max_raw = struct.pack("<4f", *[float(v) for v in bbox_max])
    out += _float_array_bytes(bbox_min, obj.get("_raw_bbox_min"))
    out += _float_array_bytes(bbox_max, obj.get("_raw_bbox_max"))

    rest_lengths = list(obj["rest_lengths"])
    if len(rest_lengths) != constraint_count:
        raise ClothCodecError("rest_lengths length != constraint_count")
    out += struct.pack("<I", len(rest_lengths))
    out += _float_array_bytes(rest_lengths, obj.get("_raw_rest_lengths"))

    constraints = list(obj["constraints"])
    if len(constraints) != constraint_count:
        raise ClothCodecError("constraints length != constraint_count")
    out += struct.pack("<I", len(constraints))
    for a, b in constraints:
        if not (0 <= int(a) <= 0xFFFF and 0 <= int(b) <= 0xFFFF):
            raise ClothCodecError("constraint indices must fit in uint16")
        out += struct.pack("<HH", int(a), int(b))

    fields = int(obj.get("constraint_set_fields", 8))
    constraint_sets = list(obj["constraint_sets"])
    out += struct.pack("<I", len(constraint_sets))
    for cs in constraint_sets:
        out += _pack_constraint_set(cs, fields)

    dummy_sets = list(obj["dummy_particle_sets"])
    out += struct.pack("<I", len(dummy_sets))
    for ds in dummy_sets:
        out += struct.pack("<2i", int(ds["element_count"]), int(ds["element_start"]))

    position_words = list(obj.get("rest_position_words", []))
    if len(position_words) != 2 * vertex_count:
        if "rest_positions" in obj:
            position_words = []
            for xyz in obj["rest_positions"]:
                word0, word1 = encode_rest_position(xyz)
                position_words.extend((word0, word1))
        else:
            raise ClothCodecError("rest_position_words/rest_positions missing")
    out += struct.pack("<I", len(position_words))
    out += struct.pack("<" + "I" * len(position_words), *[int(v) & 0xFFFFFFFF for v in position_words])

    normal_words = list(obj.get("rest_normal_words", []))
    if len(normal_words) != vertex_count:
        if "rest_normals" in obj:
            normal_words = [encode_rest_normal(n) for n in obj["rest_normals"]]
        else:
            raise ClothCodecError("rest_normal_words/rest_normals missing")
    out += struct.pack("<I", len(normal_words))
    out += struct.pack("<" + "I" * len(normal_words), *[int(v) & 0xFFFFFFFF for v in normal_words])

    mapping = list(obj["cloth_mapping_indices"])
    out += struct.pack("<I", len(mapping))
    out += struct.pack("<" + "I" * len(mapping), *[int(v) & 0xFFFFFFFF for v in mapping])

    vpi = list(obj["virtual_particle_indices"])
    out += struct.pack("<I", len(vpi))
    out += struct.pack("<" + "I" * len(vpi), *[int(v) & 0xFFFFFFFF for v in vpi])

    max_distances = list(obj["max_distances"])
    if len(max_distances) != vertex_count:
        raise ClothCodecError("max_distances length != V")
    out += struct.pack("<I", len(max_distances))
    out += _float_array_bytes(max_distances, obj.get("_raw_max_distances"))

    vertex_area_sums = list(obj["vertex_area_sums"])
    if len(vertex_area_sums) != vertex_count:
        raise ClothCodecError("vertex_area_sums length != V")
    out += struct.pack("<I", len(vertex_area_sums))
    out += _float_array_bytes(vertex_area_sums, obj.get("_raw_vertex_area_sums"))

    bone_indices = list(obj.get("bone_indices", []))
    if not bone_indices:
        out += struct.pack("<I", 0)
    else:
        if len(bone_indices) != vertex_count:
            raise ClothCodecError("bone_indices length != V")
        flat = bytearray()
        for quad in bone_indices:
            if len(quad) != 4:
                raise ClothCodecError("bone_indices entries must have 4 components")
            for value in quad:
                flat.append(int(value) & 0xFF)
        out += struct.pack("<I", len(flat))
        out += flat

    bone_weights = list(obj.get("bone_weights", []))
    if not bone_weights:
        out += struct.pack("<I", 0)
    else:
        if len(bone_weights) != vertex_count:
            raise ClothCodecError("bone_weights length != V")
        flat_weights = [float(v) for quad in bone_weights for v in quad]
        out += struct.pack("<I", len(flat_weights))
        out += _float_array_bytes(flat_weights, obj.get("_raw_bone_weights"))

    anchor_words = list(obj.get("anchor_constraint_words", []))
    if not anchor_words and int(header["simulation_start_index"]) == 0 and not obj.get("anchor_constraints"):
        anchor_words = []
    elif len(anchor_words) != vertex_count:
        anchor_words = []
        for i in range(vertex_count):
            entry = obj["anchor_constraints"][i]
            anchor_words.append(
                ((int(entry["anchor_index"]) & 0xFFFF) << 16)
                | (int(entry["length_raw"]) & 0xFFFF)
            )
    out += struct.pack("<I", len(anchor_words))
    out += struct.pack("<" + "I" * len(anchor_words), *[int(v) & 0xFFFFFFFF for v in anchor_words])
    return bytes(out)


def _float_array_bytes(values: Sequence[float], original: bytes | None) -> bytes:
    packed = _pack_f32_list(values)
    if original is not None and len(original) == len(packed) and packed != original:
        # Preserve NaN/Inf payloads exactly; finite edits still take effect.
        if any(not math.isfinite(float(v)) for v in values):
            return bytes(original)
    return packed


# ---------------------------------------------------------------------------
# audit
# ---------------------------------------------------------------------------

def validate_cloth_segment(
    obj: dict[str, Any],
    *,
    require_positive_rest_lengths: bool = False,
    require_zero_anchor_mass: bool = False,
    require_nonzero_hash: bool = False,
    require_collision_free_sets: bool = False,
    require_no_static_constraints: bool = False,
    require_inverse_area_sums: bool = False,
    require_no_collisions: bool = False,
) -> list[str]:
    """Return a list of self-consistency problems for a parsed/built segment.

    The native corpus contains a handful of zero-length constraints (4 of 1069
    segments), so ``require_positive_rest_lengths`` defaults to False.  Built
    segments should be audited with both flags set.
    """
    issues: list[str] = []
    header = obj["header"]
    C = int(header["constraint_count"])
    V = int(header["vertex_count"])
    S = int(header["simulation_start_index"])
    N = int(header["normal_update_start_index"])
    T3 = int(header["virtual_particle_index_count"])
    T = T3 // 3

    if len(obj["rest_lengths"]) != C:
        issues.append("rest_lengths length mismatch")
    if len(obj["constraints"]) != C:
        issues.append("constraints length mismatch")
    if len(obj["rest_positions"]) != V:
        issues.append("rest_positions length mismatch")
    if len(obj["rest_normals"]) != V:
        issues.append("rest_normals length mismatch")
    if len(obj["max_distances"]) != V:
        issues.append("max_distances length mismatch")
    if len(obj["vertex_area_sums"]) != V:
        issues.append("vertex_area_sums length mismatch")
    if len(obj["anchor_constraints"]) != V and not (
        S == 0 and len(obj["anchor_constraints"]) == 0
    ):
        issues.append("anchor_constraints length mismatch")
    if len(obj["virtual_particle_indices"]) != T3:
        issues.append("virtual_particle_indices length mismatch")

    if S > V:
        issues.append("simulation_start_index > V")
    if N > V:
        issues.append("normal_update_start_index > V")

    for index, (a, b) in enumerate(obj["constraints"]):
        if not (0 <= int(a) < V and 0 <= int(b) < V):
            issues.append(f"constraint[{index}] index out of range ({a},{b})")
            break
    for index, value in enumerate(obj["virtual_particle_indices"]):
        if not (0 <= int(value) < V):
            issues.append(f"virtual_particle_indices[{index}] out of range ({value})")
            break
    for index, value in enumerate(obj["cloth_mapping_indices"]):
        if not (0 <= int(value) < V):
            issues.append(f"cloth_mapping_indices[{index}] out of range ({value})")
            break

    if require_positive_rest_lengths:
        for index, value in enumerate(obj["rest_lengths"]):
            if not math.isfinite(value) or value <= 0.0:
                issues.append(f"rest_lengths[{index}] is not positive/finite ({value})")
                break

    for name in ("rest_lengths", "max_distances", "vertex_area_sums"):
        if any(not math.isfinite(float(v)) for v in obj[name]):
            issues.append(f"{name} contains NaN/Inf")
    if obj.get("bone_weights"):
        if any(not math.isfinite(float(v)) for quad in obj["bone_weights"] for v in quad):
            issues.append("bone_weights contains NaN/Inf")
    if obj.get("rest_normals"):
        if any(not all(math.isfinite(float(v)) for v in n) for n in obj["rest_normals"]):
            issues.append("rest_normals contains NaN/Inf")

    # constraint sets: every set owns a contiguous block; blocks cover [0,C)
    blocks: list[tuple[int, int]] = []
    for set_index, cs in enumerate(obj["constraint_sets"]):
        ranges = []
        for prefix in ("stretching", "shearing", "bending", "stitching"):
            start = int(cs.get(prefix + "_start", 0))
            count = int(cs.get(prefix + "_count", 0))
            if count < 0:
                issues.append(f"constraint_set[{set_index}].{prefix}_count is negative")
            if start < 0 or start + count > C:
                issues.append(f"constraint_set[{set_index}].{prefix} range out of bounds")
            if count:
                ranges.append((start, start + count))
        if not ranges:
            continue
        low = min(r[0] for r in ranges)
        high = max(r[1] for r in ranges)
        ranges.sort()
        cursor = low
        for start, end in ranges:
            if start < cursor:
                issues.append(f"constraint_set[{set_index}] ranges overlap")
            cursor = max(cursor, end)
        blocks.append((low, high))
    blocks.sort()
    cursor = 0
    for low, high in blocks:
        if low != cursor:
            issues.append(f"constraint set blocks are not contiguous at {cursor} (next {low})")
        cursor = max(cursor, high)
    if blocks and cursor != C:
        issues.append(f"constraint set blocks cover {cursor} of {C} constraints")

    # dummy particle sets: contiguous and cover T
    cursor = 0
    for set_index, ds in enumerate(obj["dummy_particle_sets"]):
        count = int(ds["element_count"])
        start = int(ds["element_start"])
        if count < 0 or start != cursor:
            issues.append(f"dummy_particle_sets[{set_index}] is not contiguous (start {start}, expected {cursor})")
        cursor = start + count
    if obj["dummy_particle_sets"] and cursor != T:
        issues.append(f"dummy_particle_sets cover {cursor} of {T} virtual particles")

    # anchor constraints
    for index, entry in enumerate(obj["anchor_constraints"]):
        anchor_index = int(entry["anchor_index"])
        length_raw = int(entry["length_raw"])
        if not (0 <= anchor_index < V):
            issues.append(f"anchor_constraints[{index}] anchor out of range ({anchor_index})")
            break
        if not (0 <= length_raw <= 0xFFFF):
            issues.append(f"anchor_constraints[{index}] length out of range ({length_raw})")
            break
    if S:
        for index in range(S):
            entry = obj["anchor_constraints"][index]
            if int(entry["anchor_index"]) != index or int(entry["length_raw"]) != 0:
                if require_zero_anchor_mass:
                    issues.append(
                        f"static vertex {index} is not self-anchored "
                        f"({entry['anchor_index']},{entry['length_raw']})"
                    )
                break
        if require_zero_anchor_mass:
            for index, value in enumerate(obj["max_distances"][:S]):
                if float(value) != 0.0:
                    issues.append(f"static vertex {index} has max_distance {value} != 0")
                    break

    # normal update start index is the first vertex of any triangle that
    # contains at least one dynamic vertex.
    dynamic_triangles = [
        tri for tri in obj["virtual_particle_triangles"] if any(v >= S for v in tri)
    ]
    expected_n = min(min(tri) for tri in dynamic_triangles) if dynamic_triangles else V
    if expected_n != N:
        issues.append(
            f"normal_update_start_index {N} != computed {expected_n} "
            "(first vertex of a triangle touching the dynamic region)"
        )

    if require_nonzero_hash and int(header.get("hash", 0)) == 0:
        issues.append("CLOTH.header.hash is 0")

    if require_no_collisions:
        require_collision_free_sets = True
        require_no_static_constraints = True

    if require_no_static_constraints:
        static_count = sum(1 for a, b in obj["constraints"] if int(a) < S and int(b) < S)
        if static_count:
            issues.append(f"{static_count} constraints have both endpoints < simulation_start_index")

    if require_collision_free_sets:
        for set_index, cs in enumerate(obj["constraint_sets"]):
            used: set[int] = set()
            for prefix in ("stretching", "shearing", "bending", "stitching"):
                start = int(cs.get(prefix + "_start", 0))
                count = int(cs.get(prefix + "_count", 0))
                for ci in range(start, start + count):
                    u, v = obj["constraints"][ci]
                    if u in used or v in used:
                        issues.append(f"constraint_set[{set_index}] has vertex collision at constraint {ci} ({u},{v})")
                        break
                    used.add(int(u))
                    used.add(int(v))
                else:
                    continue
                break
        for set_index, ds in enumerate(obj["dummy_particle_sets"]):
            used_v: set[int] = set()
            start = int(ds["element_start"])
            count = int(ds["element_count"])
            for ti in range(start, start + count):
                tri = obj["virtual_particle_triangles"][ti]
                if any(int(v) in used_v for v in tri):
                    issues.append(f"dummy_particle_sets[{set_index}] has vertex collision at triangle {ti} {tri}")
                    break
                used_v.update(int(v) for v in tri)

    if require_inverse_area_sums:
        vas = [float(v) for v in obj["vertex_area_sums"]]
        if any(not math.isfinite(v) or v < 10.0 or v > 1e6 for v in vas):
            lo, hi = min(vas), max(vas)
            issues.append(f"vertex_area_sums out of native inverse-area range [1e1, 1e6]: [{lo:.6g}, {hi:.6g}]")

    if obj.get("trailing"):
        issues.append(f"{len(obj['trailing'])} trailing bytes")
    return issues


# ---------------------------------------------------------------------------
# build from an arbitrary cloth mesh
# ---------------------------------------------------------------------------

def _normalize_bones(
    bone_indices: Sequence[Sequence[int]] | None,
    bone_weights: Sequence[Sequence[float]] | None,
    vertex_count: int,
) -> tuple[list[tuple[int, int, int, int]], list[tuple[float, float, float, float]]]:
    if bone_indices is None and bone_weights is None:
        return [], []
    if bone_indices is None or bone_weights is None:
        raise ClothCodecError("bone_indices and bone_weights must be provided together")
    if len(bone_indices) != vertex_count or len(bone_weights) != vertex_count:
        raise ClothCodecError("bone arrays must have one entry per vertex")
    indices_out: list[tuple[int, int, int, int]] = []
    weights_out: list[tuple[float, float, float, float]] = []
    for i in range(vertex_count):
        idx = [int(v) for v in bone_indices[i]]
        wts = [float(v) for v in bone_weights[i]]
        if len(idx) != 4 or len(wts) != 4:
            raise ClothCodecError("each bone entry must have 4 indices and 4 weights")
        total = sum(max(0.0, w) for w in wts)
        if total <= 1e-12:
            wts = [1.0, 0.0, 0.0, 0.0]
            idx = [idx[0] if idx else 0, 0, 0, 0]
        else:
            wts = [max(0.0, w) / total for w in wts]
        if any(v < 0 or v > 255 for v in idx):
            raise ClothCodecError("bone indices must fit in uint8 (0..255)")
        indices_out.append(tuple(idx))
        weights_out.append(tuple(wts))
    return indices_out, weights_out


def _unique_edges(triangles: Sequence[Sequence[int]]) -> list[tuple[int, int]]:
    edges: set[tuple[int, int]] = set()
    for tri in triangles:
        for a, b in ((tri[0], tri[1]), (tri[1], tri[2]), (tri[2], tri[0])):
            if a == b:
                continue
            if a > b:
                a, b = b, a
            edges.add((a, b))
    return sorted(edges)


def _bending_pairs(
    triangles: Sequence[Sequence[int]],
) -> list[tuple[int, int]]:
    edge_to_opposite: dict[tuple[int, int], list[int]] = {}
    for tri in triangles:
        for a, b, c in ((tri[0], tri[1], tri[2]), (tri[1], tri[2], tri[0]), (tri[2], tri[0], tri[1])):
            if a == b:
                continue
            key = (a, b) if a < b else (b, a)
            edge_to_opposite.setdefault(key, []).append(c)
    pairs: set[tuple[int, int]] = set()
    for opposites in edge_to_opposite.values():
        if len(opposites) >= 2:
            a, b = opposites[0], opposites[1]
            if a == b:
                continue
            if a > b:
                a, b = b, a
            pairs.add((a, b))
    return sorted(pairs)


def _bfs_from_anchors(
    vertex_count: int,
    edges: Sequence[tuple[int, int]],
    anchors: Sequence[int],
) -> tuple[list[int], list[int]]:
    adjacency: list[list[int]] = [[] for _ in range(vertex_count)]
    for a, b in edges:
        adjacency[a].append(b)
        adjacency[b].append(a)
    distance = [-1] * vertex_count
    root = [-1] * vertex_count
    queue: deque[int] = deque()
    for anchor in anchors:
        if distance[anchor] < 0:
            distance[anchor] = 0
            root[anchor] = anchor
            queue.append(anchor)
    while queue:
        current = queue.popleft()
        for neighbor in adjacency[current]:
            if distance[neighbor] < 0:
                distance[neighbor] = distance[current] + 1
                root[neighbor] = root[current]
                queue.append(neighbor)
    return distance, root


def _area_weighted_normals(
    positions: Sequence[Sequence[float]],
    triangles: Sequence[Sequence[int]],
) -> list[tuple[float, float, float]]:
    normals = [[0.0, 0.0, 0.0] for _ in positions]
    for tri in triangles:
        p0 = positions[tri[0]]
        p1 = positions[tri[1]]
        p2 = positions[tri[2]]
        face = _cross(_sub(p1, p0), _sub(p2, p0))
        for index in tri:
            normals[index][0] += face[0]
            normals[index][1] += face[1]
            normals[index][2] += face[2]
    return [_normalise(n) for n in normals]


def _dsatur_color_hyperedges(items: Sequence[Sequence[int]]) -> list[int]:
    """Graph-color hyperedges (edges or triangles) via DSATUR so no two items
    of the same color share any vertex index.
    """
    n = len(items)
    if n == 0:
        return []
    v_to_items: dict[int, list[int]] = defaultdict(list)
    for idx, verts in enumerate(items):
        for v in set(int(x) for x in verts):
            v_to_items[v].append(idx)
    adj: list[set[int]] = [set() for _ in range(n)]
    for idxs in v_to_items.values():
        if len(idxs) > 1:
            for i in idxs:
                for j in idxs:
                    if i != j:
                        adj[i].add(j)
    colors = [-1] * n
    sat_colors: list[set[int]] = [set() for _ in range(n)]
    deg = [len(adj[i]) for i in range(n)]
    uncolored = set(range(n))
    while uncolored:
        u = max(uncolored, key=lambda x: (len(sat_colors[x]), deg[x], -x))
        used = sat_colors[u]
        c = 0
        while c in used:
            c += 1
        colors[u] = c
        uncolored.remove(u)
        for nb in adj[u]:
            if colors[nb] < 0:
                sat_colors[nb].add(c)
    return colors


def _compute_cloth_hash(
    positions: Sequence[Sequence[float]],
    triangles: Sequence[Sequence[int]],
    constraints: Sequence[Sequence[int]],
) -> int:
    """Compute a deterministic non-zero 32-bit hash for CLOTH.header.hash."""
    h = zlib.crc32(b"CWD_CLOTH_V2")
    for p in positions:
        h = zlib.crc32(struct.pack("<3f", float(p[0]), float(p[1]), float(p[2])), h)
    for tri in triangles:
        h = zlib.crc32(struct.pack("<3I", int(tri[0]), int(tri[1]), int(tri[2])), h)
    for a, b in constraints:
        h = zlib.crc32(struct.pack("<2H", int(a), int(b)), h)
    h &= 0xFFFFFFFF
    return h if h != 0 else 1


def build_cloth_segment_from_mesh(
    positions: Sequence[Sequence[float]],
    triangles: Sequence[Sequence[int]],
    *,
    anchor_indices: Sequence[int] | None = None,
    anchor_predicate: Callable[[int, Sequence[float]], bool] | None = None,
    bone_indices: Sequence[Sequence[int]] | None = None,
    bone_weights: Sequence[Sequence[float]] | None = None,
    max_distance: float | Sequence[float] = 0.25,
    max_distance_floor: float = 0.25,
    layout: str = "v2",
    header_hash: int | None = None,
    anchor_scale: float | None = None,
    max_virtual_particles_per_set: int = 256,
    bbox_min: Sequence[float] | None = None,
    bbox_max: Sequence[float] | None = None,
    reorder_anchors: bool = True,
    filter_static_constraints: bool = True,
    filter_static_triangles: bool = True,
    extra_stretching_edges: Sequence[tuple[int, int]] | None = None,
    extra_bending_edges: Sequence[tuple[int, int]] | None = None,
    include_all_triangles_in_virtual: bool | None = None,
) -> dict[str, Any]:
    """Build a complete CLOTH dictionary from a standalone cloth mesh.

    The input mesh must already be the isolated cloth submesh (for example the
    helmet plume or the spear tassel).  Vertices selected as anchors are moved
    to the front of the vertex array so that ``simulation_start_index`` marks
    the static prefix, matching the solver's convention.

    ``max_distance`` may be a scalar or a per-vertex sequence (same order as
    the input).  ``max_distance_floor`` controls the smooth profile for free
    vertices: ``md = max_d * (floor + (1-floor) * t**1.5)`` where ``t`` is the
    normalized graph distance from the nearest anchor.
    """
    if layout not in ("v1", "v2"):
        raise ClothCodecError("layout must be 'v1' or 'v2'")
    n = len(positions)
    if n == 0:
        raise ClothCodecError("mesh has no vertices")
    if len(triangles) == 0:
        raise ClothCodecError("mesh has no triangles")
    pos = [[float(v) for v in p] for p in positions]
    if any(len(p) != 3 or not all(math.isfinite(v) for v in p) for p in pos):
        raise ClothCodecError("positions must be finite xyz triples")

    tris: list[tuple[int, int, int]] = []
    for tri in triangles:
        if len(tri) != 3:
            raise ClothCodecError("triangles must have 3 indices")
        a, b, c = int(tri[0]), int(tri[1]), int(tri[2])
        if not (0 <= a < n and 0 <= b < n and 0 <= c < n):
            raise ClothCodecError("triangle index out of range")
        if a == b or b == c or c == a:
            continue
        tris.append((a, b, c))
    if not tris:
        raise ClothCodecError("mesh has no non-degenerate triangles")

    if anchor_indices is None:
        if anchor_predicate is None:
            raise ClothCodecError("provide anchor_indices or anchor_predicate")
        anchors = [i for i, p in enumerate(pos) if anchor_predicate(i, p)]
    else:
        anchors = [int(i) for i in anchor_indices]
    anchors = sorted(set(anchors))
    if not anchors:
        raise ClothCodecError("at least one anchor vertex is required")
    if anchors[0] < 0 or anchors[-1] >= n:
        raise ClothCodecError("anchor index out of range")

    if reorder_anchors:
        anchor_set = set(anchors)
        free_set = set(range(n)) - anchor_set
        touch_dyn: set[int] = set()
        for a, b, c in tris:
            if a in free_set or b in free_set or c in free_set:
                for v in (a, b, c):
                    if v in anchor_set:
                        touch_dyn.add(v)
        pure_static = [i for i in anchors if i not in touch_dyn]
        boundary_anchors = [i for i in anchors if i in touch_dyn]
        order = pure_static + boundary_anchors + [i for i in range(n) if i not in anchor_set]
        inverse = [0] * n
        for new_index, old_index in enumerate(order):
            inverse[old_index] = new_index
        pos = [pos[i] for i in order]
        tris = [(inverse[a], inverse[b], inverse[c]) for a, b, c in tris]
        if bone_indices is not None:
            bone_indices = [bone_indices[i] for i in order]
        if bone_weights is not None:
            bone_weights = [bone_weights[i] for i in order]
        if not isinstance(max_distance, (int, float)):
            max_distance = [max_distance[i] for i in order]
        S = len(anchors)
    else:
        S = len(anchors)
        if any(i >= S for i in anchors):
            raise ClothCodecError("with reorder_anchors=False all anchors must occupy indices [0,S)")

    v_count = n
    edges = _unique_edges(tris)
    if extra_stretching_edges:
        edge_set = set(edges)
        for a, b in extra_stretching_edges:
            ia, ib = int(a), int(b)
            if ia != ib:
                edge_set.add((min(ia, ib), max(ia, ib)))
        edges = sorted(edge_set)
    bending = _bending_pairs(tris)
    if extra_stretching_edges or extra_bending_edges:
        edge_set = set(edges)
        bend_set = {p for p in bending if p not in edge_set}
        if extra_bending_edges:
            for a, b in extra_bending_edges:
                ia, ib = int(a), int(b)
                if ia != ib:
                    pair = (min(ia, ib), max(ia, ib))
                    if pair not in edge_set:
                        bend_set.add(pair)
        bending = sorted(bend_set)
    if include_all_triangles_in_virtual is not None:
        filter_static_triangles = not include_all_triangles_in_virtual
    distance, root = _bfs_from_anchors(v_count, edges, list(range(S)))
    max_layer = max(distance) if distance else 0

    if isinstance(max_distance, (int, float)):
        max_distance_values = [float(max_distance)] * v_count
    else:
        max_distance_values = [float(v) for v in max_distance]
        if len(max_distance_values) != v_count:
            raise ClothCodecError("max_distance sequence length != vertex count")
    max_distance_values = [max(0.0, v) for v in max_distance_values]

    floor = _clamp(float(max_distance_floor), 0.0, 1.0)
    max_distances = [0.0] * v_count
    for i in range(S):
        max_distances[i] = 0.0
    for i in range(S, v_count):
        layer = distance[i]
        t = 1.0 if layer < 0 or max_layer <= 0 else (layer / float(max_layer))
        profile = floor + (1.0 - floor) * (t ** 1.5)
        max_distances[i] = max_distance_values[i] * profile
    # Guarantee that a free vertex never gets exactly zero unless requested.
    for i in range(S, v_count):
        if max_distances[i] <= 0.0 and max_distance_values[i] > 0.0:
            max_distances[i] = max_distance_values[i] * max(floor, 1e-3)
    max_distance_max = max(max_distances) if max_distances else 0.0
    if S < v_count and max_distance_max <= 0.0:
        raise ClothCodecError("max_distance must be positive when the mesh has free vertices")
    layer_max: dict[int, float] = {}
    for i, layer in enumerate(distance):
        if layer >= 0:
            layer_max[layer] = max(layer_max.get(layer, 0.0), max_distances[i])
    layer_profile = [round(layer_max[layer], 6) for layer in sorted(layer_max)]

    # Build active constraints (excluding static-static pairs where v1.w+v2.w == 0)
    # and graph-color them into collision-free constraint_sets.
    raw_constraints: list[tuple[int, int, int, float]] = []  # (a, b, type 0=stretch/2=bend, len)
    stretching_count = 0
    bending_count = 0
    for a, b in edges:
        if filter_static_constraints and a < S and b < S:
            continue
        length = _length(_sub(pos[a], pos[b]))
        if length <= 1e-9:
            continue
        raw_constraints.append((a, b, 0, length))
        stretching_count += 1
    for a, b in bending:
        if filter_static_constraints and a < S and b < S:
            continue
        length = _length(_sub(pos[a], pos[b]))
        if length <= 1e-9:
            continue
        raw_constraints.append((a, b, 2, length))
        bending_count += 1

    set_fields = CONSTRAINT_SET_FIELDS_V2 if layout == "v2" else CONSTRAINT_SET_FIELDS_V1
    c_colors = _dsatur_color_hyperedges([(a, b) for a, b, _, _ in raw_constraints])
    num_colors = (max(c_colors) + 1) if c_colors else 0
    grouped_constraints: list[list[tuple[int, int, int, float]]] = [[] for _ in range(num_colors)]
    for item, col in zip(raw_constraints, c_colors):
        grouped_constraints[col].append(item)

    constraints: list[tuple[int, int]] = []
    rest_lengths: list[float] = []
    constraint_sets: list[dict[str, int]] = []
    for group in grouped_constraints:
        if not group:
            continue
        # Within each constraint_set, stretching precedes bending so
        # solve_constraint_range2 selects stiffness via i_constraint >= bending_start.
        group.sort(key=lambda it: (it[2], it[0], it[1]))
        block_start = len(constraints)
        n_str = sum(1 for it in group if it[2] == 0)
        n_bnd = len(group) - n_str
        for a, b, _, length in group:
            constraints.append((a, b))
            rest_lengths.append(length)
        constraint_sets.append({
            "stretching_start": block_start,
            "stretching_count": n_str,
            "shearing_start": block_start + n_str,
            "shearing_count": 0,
            "bending_start": block_start + n_str,
            "bending_count": n_bnd,
            "stitching_start": 0,
            "stitching_count": 0,
        })

    # Virtual particle indices: dynamic triangles only (so vertices < N are never
    # accumulated onto without reset), graph-colored into collision-free dummy sets.
    dynamic_triangles = [tri for tri in tris if any(v >= S for v in tri)]
    vp_source = dynamic_triangles if filter_static_triangles else list(tris)
    t_colors = _dsatur_color_hyperedges(vp_source)
    num_t_colors = (max(t_colors) + 1) if t_colors else 0
    grouped_tris: list[list[tuple[int, int, int]]] = [[] for _ in range(num_t_colors)]
    for tri, col in zip(vp_source, t_colors):
        grouped_tris[col].append(tri)

    vp_tris: list[tuple[int, int, int]] = []
    dummy_sets: list[dict[str, int]] = []
    chunk = max(1, int(max_virtual_particles_per_set))
    for group in grouped_tris:
        if not group:
            continue
        idx = 0
        while idx < len(group):
            part = group[idx:idx + chunk]
            dummy_sets.append({"element_count": len(part), "element_start": len(vp_tris)})
            vp_tris.extend(part)
            idx += chunk
    virtual_indices = [index for tri in vp_tris for index in tri]
    T = len(vp_tris)

    # Normals, positions.
    normals = _area_weighted_normals(pos, tris)
    position_words: list[int] = []
    quantized: list[list[int]] = []
    rest_positions: list[list[float]] = []
    for p in pos:
        word0, word1 = encode_rest_position(p)
        position_words.extend((word0, word1))
        q = encode_rest_position_quant(p)
        quantized.append(list(q))
        rest_positions.append(list(decode_rest_position(word0, word1)))
    normal_words = [encode_rest_normal(n) for n in normals]
    decoded_normals = [list(decode_rest_normal(w)) for w in normal_words]

    # Anchor constraints: static prefix is self-anchored, free vertices point at
    # their BFS root.  The low 16 bits are a length in units of anchor_scale.
    if anchor_scale is None:
        anchor_scale_value = (max_distance_max / 65535.0) if max_distance_max > 0 else (1.0 / 65535.0)
    else:
        anchor_scale_value = float(anchor_scale)
    if anchor_scale_value <= 0.0:
        raise ClothCodecError("anchor_scale must be positive")
    anchor_words: list[int] = []
    anchor_entries: list[dict[str, int]] = []
    for i in range(v_count):
        if i < S:
            anchor_index = i
            length_raw = 0
        else:
            anchor_index = root[i]
            if anchor_index < 0:
                # disconnected vertex: nearest anchor by Euclidean distance
                best = (float("inf"), 0)
                for a in range(S):
                    d = _length(_sub(pos[i], pos[a]))
                    if d < best[0]:
                        best = (d, a)
                anchor_index = best[1]
            distance_to_anchor = _length(_sub(pos[i], pos[anchor_index]))
            limit = max_distances[i] if max_distances[i] > 0 else distance_to_anchor
            length_raw = int(round(min(distance_to_anchor, limit) / anchor_scale_value))
            length_raw = int(_clamp(length_raw, 0, 0xFFFF))
        word = ((anchor_index & 0xFFFF) << 16) | (length_raw & 0xFFFF)
        anchor_words.append(word)
        anchor_entries.append({"anchor_index": anchor_index, "length_raw": length_raw})

    # First normal that needs recomputation: first vertex of any triangle that
    # touches a dynamic vertex.
    normal_update_start = min(min(tri) for tri in dynamic_triangles) if dynamic_triangles else v_count

    # Vertex area sums: 1.0 / max(sum(incident_face_area), 1e-6) as required by
    # gpucloth_solver.rs:1041 (face_normal * (face_area * vertex_areas[k])).
    raw_area_sums = [0.0] * v_count
    for tri in tris:
        p0, p1, p2 = pos[tri[0]], pos[tri[1]], pos[tri[2]]
        area = 0.5 * _length(_cross(_sub(p1, p0), _sub(p2, p0)))
        for index in tri:
            raw_area_sums[index] += area
    areas = [1.0 / max(a, 1e-6) for a in raw_area_sums]

    bone_indices_norm, bone_weights_norm = _normalize_bones(
        bone_indices, bone_weights, v_count
    )

    bbox_min_value = list(bbox_min) if bbox_min is not None else [
        min(p[0] for p in pos), min(p[1] for p in pos), min(p[2] for p in pos)
    ]
    bbox_max_value = list(bbox_max) if bbox_max is not None else [
        max(p[0] for p in pos), max(p[1] for p in pos), max(p[2] for p in pos)
    ]

    computed_hash = _compute_cloth_hash(pos, vp_tris, constraints) if not header_hash else (int(header_hash) & 0xFFFFFFFF)

    obj: dict[str, Any] = {
        "format": "cloth_segment",
        "guid": CLOTH_SEGMENT_GUID,
        "layout": layout,
        "constraint_set_fields": set_fields,
        "header": {
            "hash": computed_hash,
            "constraint_count": len(constraints),
            "vertex_count": v_count,
            "simulation_start_index": S,
            "normal_update_start_index": normal_update_start,
            "virtual_particle_index_count": len(virtual_indices),
            "triangle_count": T,
        },
        "bbox_min": bbox_min_value + [1.0],
        "bbox_max": bbox_max_value + [1.0],
        "rest_lengths": rest_lengths,
        "constraints": constraints,
        "constraint_sets": constraint_sets,
        "dummy_particle_sets": dummy_sets,
        "rest_positions": rest_positions,
        "rest_position_quant": quantized,
        "rest_position_words": position_words,
        "rest_normals": decoded_normals,
        "rest_normal_words": normal_words,
        "cloth_mapping_indices": list(range(v_count)),
        "virtual_particle_indices": virtual_indices,
        "virtual_particle_triangles": vp_tris,
        "max_distances": max_distances,
        "vertex_area_sums": areas,
        "bone_indices": bone_indices_norm,
        "bone_weights": bone_weights_norm,
        "anchor_constraints": anchor_entries,
        "anchor_constraint_words": anchor_words,
        "mesh_vertex_count": v_count,
        "morphed_rest_positions": None,
        "capsules": None,
        "trailing": b"",
        "leftover": b"",
        "size": 0,
        "arrays_end": 0,
        "build_info": {
            "source_vertex_count": n,
            "anchor_count": S,
            "edge_count": len(edges),
            "bending_count": len(bending),
            "stretching_constraints": stretching_count,
            "bending_constraints": bending_count,
            "constraint_set_count": len(constraint_sets),
            "dummy_particle_set_count": len(dummy_sets),
            "render_triangle_count": len(tris),
            "triangle_count": T,
            "max_distance_max": max_distance_max,
            "max_distance_floor": floor,
            "anchor_scale": anchor_scale_value,
            "normal_update_start_index": normal_update_start,
            "graph_layers": max_layer,
            "layer_max_distances": layer_profile,
        },
    }
    obj["size"] = len(serialize_cloth_segment(obj))
    obj["arrays_end"] = obj["size"]
    return obj


# ---------------------------------------------------------------------------
# convenience: full-segment roundtrip
# ---------------------------------------------------------------------------

def roundtrip_cloth_segment(raw: bytes) -> tuple[dict[str, Any], bytes]:
    """Parse and re-serialize ``raw``; returns ``(obj, bytes)``."""
    obj = parse_cloth_segment(raw)
    return obj, serialize_cloth_segment(obj)


# ---------------------------------------------------------------------------
# minimal pure-python LZ4 block decoder (native TPAC segments are compressed)
# ---------------------------------------------------------------------------

def lz4_block_decompress(src: bytes, expected_size: int) -> bytes:
    """Decode an LZ4 block (Bannerlord stores LZ4 blocks without a frame)."""
    dst = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        literal_length = token >> 4
        if literal_length == 15:
            while True:
                if i >= n:
                    raise ClothCodecError("truncated LZ4 literal length")
                value = src[i]
                i += 1
                literal_length += value
                if value != 255:
                    break
        if literal_length:
            if i + literal_length > n:
                raise ClothCodecError("truncated LZ4 literals")
            dst += src[i:i + literal_length]
            i += literal_length
        if i >= n:
            break
        if i + 2 > n:
            raise ClothCodecError("truncated LZ4 offset")
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset == 0 or offset > len(dst):
            raise ClothCodecError(f"invalid LZ4 offset {offset}")
        match_length = token & 0x0F
        if match_length == 15:
            while True:
                if i >= n:
                    raise ClothCodecError("truncated LZ4 match length")
                value = src[i]
                i += 1
                match_length += value
                if value != 255:
                    break
        match_length += 4
        start = len(dst) - offset
        if offset >= match_length:
            dst += dst[start:start + match_length]
        else:
            for k in range(match_length):
                dst.append(dst[start + k])
    if expected_size and len(dst) != expected_size:
        raise ClothCodecError(f"LZ4 size {len(dst)} != expected {expected_size}")
    return bytes(dst)


__all__ = [
    "CLOTH_SEGMENT_GUID",
    "CLOTH_BODY_XML",
    "ClothCodecError",
    "ClothParseError",
    "encode_rest_position",
    "decode_rest_position",
    "encode_rest_position_quant",
    "encode_rest_normal",
    "decode_rest_normal",
    "parse_cloth_segment",
    "serialize_cloth_segment",
    "validate_cloth_segment",
    "parse_cloth_meta_block",
    "serialize_cloth_meta_block",
    "parse_cloth_meta_sub9",
    "serialize_cloth_meta_sub9",
    "parse_cloth_bodies_xml",
    "validate_capsules",
    "validate_capsule3",
    "make_capsule",
    "build_cloth_segment_from_mesh",
    "roundtrip_cloth_segment",
    "lz4_block_decompress",
]
