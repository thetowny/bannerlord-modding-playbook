#!/usr/bin/env python3
"""End-to-end static deployment verifier for ChangshanWhiteDragon v0.6.2.

Validates the deployed Mount & Blade II: Bannerlord 1.5.7 module directory:
  1. Strict Items.xsd validation (0 errors, 0 warnings), 11 Items, 0 CraftedItems, no dup IDs
     - cwd_zhaoyun_barding uses the v4-r2 mesh/reins and keeps 46/76/50/44 armor stats
     - cwd_zhaoyun_horse uses merged cwd_zhaoyun_v4_horse (body + tail) and keeps every
       stat/material, with AdditionalMeshes containing ONLY cwd_zhaoyun_v4_horse_mane
     - the other 9 items are frozen against an exact canonical digest (no stat drift)
  2. SubModule.xml structure (v0.6.2, exact deps, single zhaoyun_items XmlNode, no legacy nodes)
  3. Full TPAC resolution across the 6 deployed AssetPackages + Native/SandBoxCore:
     - All mesh / holster_mesh / holster_mesh_with_weapon / flying_mesh / reins_mesh /
       AdditionalMeshes / horse Materials + automatic cwd_zhaoyun_v4_armour_slim
     - cwd_v4_barding.tpac SHA256/size and its two v4-r2 geometries
     - Per-TPAC SHA256/size pins for all 6 packages (3 v0.6.2 cloth rebuilds + 3 frozen)
     - Inline CLOTH segment (b97e0f10-...) accounting: horse body/tail 5 + mane 24 = 29,
       helmet white tassel 1, lance tassel 1 (grand total 31)
     - 5 GPU cloth anti-regression invariants across all 31 CLOTH segments via cloth_codec.py:
       buffer parity (counts[1]==V, skinned counts[4]==V), non-empty skeletons, 0 graph-coloring
       collisions (constraint_sets & dummy_particle_sets), min(vertex_area_sums)>=1.0,
       header.hash!=0 & byte-exact serialize(parse(raw)) roundtrip with 0 trailing bytes
     - cwd_zhaoyun_v4_horse_hair_n texture format == BC7
     - All body_name / holster_body_name physics shapes (bo_*), 5 unique bodies, 3/3 PhysX
     - Cross-package duplicate package GUID, asset GUID, (kind, name), and Native shadowing checks
  4. Module hygiene: no Assets/ dir, no .backup/.before-*/.pre-* residuals, no deprecated files
  5. Three-way bin/ DLL parity: SHA256 + 41 reflected literal constants + no hard
     0Harmony/MonoMod reference (pure-vanilla safe), vs the v6-0-rbm build artifact
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import importlib.util
from io import BytesIO
import math
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET


DEFAULT_GAME_ROOT = Path(os.environ["BANNERLORD_DIR"]) if os.environ.get("BANNERLORD_DIR") else None
DEFAULT_MOD_DIR = Path(os.environ["MOD_DIR"]) if os.environ.get("MOD_DIR") else None
DEFAULT_WORK_DIR = Path(os.environ["WORK_DIR"]) if os.environ.get("WORK_DIR") else None
DEFAULT_SOURCE_DLL = Path(os.environ["SOURCE_DLL"]) if os.environ.get("SOURCE_DLL") else None
DEFAULT_CLOTH_CODEC_PATH = Path(__file__).resolve().parent / "cloth_codec.py"
DEFAULT_EXPECTED_VERSION = "v0.6.2"

GEOMETRY_KIND = uuid.UUID("a08f8b97-197c-4bea-b95b-53846cae834e").bytes_le
MATERIAL_KIND = uuid.UUID("1db01393-6902-4f19-83ba-b37a39830717").bytes_le
TEXTURE_KIND = uuid.UUID("c974cbcb-5f1c-49f6-9a32-2b5b6c92c2e8").bytes_le
PHYSICS_BODY_KIND = uuid.UUID("e8528e0e-64b6-4e61-bae0-7569c0452aea").bytes_le

# Inline GPU-cloth DataSegment type. Every simulated mesh carries one CLOTH segment
# whose payload is the exact cooked cloth preset (constraints / rest lengths / sets).
CLOTH_SEGMENT_KIND = uuid.UUID("b97e0f10-df49-4666-8f1d-ada6630d4b4e").bytes_le
VERTICES_SEGMENT_KIND = uuid.UUID("bb1df897-584f-4770-abf2-663fe449f247").bytes_le
EDIT_DATA_SEGMENT_KIND = uuid.UUID("3d41985f-24d2-4fc1-82e4-6a6e0da3f4e2").bytes_le
MISC_SEGMENT_KIND = uuid.UUID("644030f6-8a42-4c86-b935-9b9daa9391c2").bytes_le
PIXELS_SEGMENT_KINDS = {
    uuid.UUID("70ee4e2c-79e4-4b2d-8d54-d53ecd2a559c").bytes_le,
    uuid.UUID("54d56503-9944-4140-ad17-55bbd9ce9e39").bytes_le,
}

# Required DataSegment type GUIDs for Bannerlord 1.5.7 PhysicsShape preload.
# Missing either cooked PhysX segment causes PhysicsShape.ProcessPreloadQueue
# to hang forever waiting for completed_count == submitted_count when entering battle.
REQUIRED_PHYSICS_SEGMENTS = (
    "86a5d575-5dc1-4542-a52f-3865aa8fb4fa",  # shape metadata / base
    "df27d12f-d074-45b8-a4ed-8068c0f4988d",  # cooked PhysX segment A
    "8283cbbb-3a79-40ea-aead-7f5a2ceb747f",  # cooked PhysX segment B
)

KIND_LABELS = {
    GEOMETRY_KIND: "GEOMETRY",
    MATERIAL_KIND: "MATERIAL",
    TEXTURE_KIND: "TEXTURE",
    PHYSICS_BODY_KIND: "PHYSICS_BODY",
}

EXPECTED_ITEM_IDS = [
    "cwd_zhaoyun_lance",
    "cwd_zhaoyun_sword",
    "cwd_zhaoyun_bow",
    "cwd_zhaoyun_arrows",
    "cwd_zhaoyun_helmet",
    "cwd_zhaoyun_pauldrons",
    "cwd_zhaoyun_armour",
    "cwd_zhaoyun_bracers",
    "cwd_zhaoyun_greaves",
    "cwd_zhaoyun_horse",
    "cwd_zhaoyun_barding",
]

EXPECTED_TPACS = [
    "changshan_white_dragon.tpac",
    "cwd_v4_armor.tpac",
    "cwd_v4_barding.tpac",
    "cwd_v4_horse_cloth.tpac",
    "cwd_v4_weapons.tpac",
    "white_dragon_reworked.tpac",
]

# SHA256 / size pins for all 6 deployed packages. The three v0.6.2 cloth rebuilds
# (armor / weapons / horse) plus the three byte-frozen v0.6.0 carriers; any package
# swap, re-export or accidental overwrite fails the run.
EXPECTED_TPAC_FILES = {
    "changshan_white_dragon.tpac": ("9DFF74BD707BBF78A81273357C9461394F101DD6B3E6E69C37D1224A1A79C7AE", 82843403),
    "cwd_v4_armor.tpac": ("C0958331D21A7ADFD2F7B8E7432BA8B591959F1672858BDFCA72DFAF958E5FD5", 38678629),
    "cwd_v4_barding.tpac": ("C763F2452851F022E73B83B72B5891D490E7010440354541C75ED908C3BE767B", 14272377),
    "cwd_v4_horse_cloth.tpac": ("608CFBD7937CA51F3D17A4E048D9713FCD21F009BC863657CA90BE01506914D5", 11585119),
    "cwd_v4_weapons.tpac": ("665B99884E7164D8735F6EFDB0BE427CCA18429F707053D8FEF1E515AEF27A33", 24955103),
    "white_dragon_reworked.tpac": ("A9A72709740CB4A4898101BC058A76AE7ED4E9CCDBF886F507F06C326FA7899D", 59918156),
}

# Inline CLOTH segments per package -> asset. Merged horse body+tail has 5 LOD0 tail
# CLOTH strips + 24 mane strips = 29; helmet white tassel and lance tassel are 1 each.
EXPECTED_CLOTH_BY_TPAC = {
    "cwd_v4_horse_cloth.tpac": {
        "cwd_zhaoyun_v4_horse": 5,
        "cwd_zhaoyun_v4_horse_mane": 24,
    },
    "cwd_v4_armor.tpac": {"cwd_zhaoyun_v4_helmet": 1},
    "cwd_v4_weapons.tpac": {"cwd_zhaoyun_v4_lance": 1},
}
EXPECTED_CLOTH_SKELETONS = {
    "cwd_zhaoyun_v4_helmet": "empire_helmet_g",
    "cwd_zhaoyun_v4_horse": "horse_body",
    "cwd_zhaoyun_v4_horse_mane": "horse_neck_head",
    "cwd_zhaoyun_v4_lance": "",
}
MIN_VERTEX_AREA_SUM = 1.0
EXPECTED_HORSE_CLOTH_TOTAL = 29
EXPECTED_CLOTH_TOTAL = 31

EXPECTED_HORSE_ADDITIONAL_MESHES = [
    ("cwd_zhaoyun_v4_horse_mane", "false"),
]
EXPECTED_HORSE_TOP = {
    "mesh": "cwd_zhaoyun_v4_horse",
    "item_category": "noble_horse",
    "is_merchandise": "false",
    "subtype": "horse",
    "weight": "495",
    "difficulty": "0",
    "Type": "Horse",
}
EXPECTED_HORSE_COMPONENT = {
    "monster": "Monster.horse",
    "maneuver": "88",
    "speed": "64",
    "charge_damage": "28",
    "body_length": "109",
    "is_mountable": "true",
    "extra_health": "280",
    "modifier_group": "horse",
}

EXPECTED_BARDING_TPAC = "cwd_v4_barding.tpac"
EXPECTED_BARDING_MESH = "cwd_zhaoyun_v4_barding"
EXPECTED_BARDING_REIN_MESH = "cwd_zhaoyun_v4_barding_rein"
EXPECTED_BARDING_ARMOR = {
    "body_armor": "46",
    "head_armor": "76",
    "arm_armor": "50",
    "leg_armor": "44",
    "mane_cover_type": "none",
    "family_type": "1",
    "modifier_group": "plate",
    "material_type": "Plate",
}
EXPECTED_BARDING_TOP = {
    "subtype": "body_armor",
    "weight": "22.0",
    "difficulty": "0",
    "appearance": "0.6",
    "tier_override": "5",
    "Type": "HorseHarness",
    "is_merchandise": "false",
}

# Frozen canonical digests:
# - FROZEN_9_ITEMS_SHA256: the 9 weapon + armor <Item> elements (byte-identical since v0.6.0)
# - FROZEN_ITEMS_SHA256: all 10 non-barding <Item> elements (v0.6.2 horse merged body+tail)
FROZEN_9_ITEMS_SHA256 = "1C5387BC9A5487795B88E21DAFB8AB63855AD9BADEEBD405915F78B932E2634E"
FROZEN_ITEMS_SHA256 = "467472E615B5C28EB88FFE598A3718099916F4F3FDA5A384BC1E6DE3D6361E8D"

# Critical R1 literal constants compiled into all three bin/ DLL copies.
EXPECTED_DLL_CONSTANTS = {
    "ChangshanWhiteDragon.EquipmentPatcher.LANCE_ID": "cwd_zhaoyun_lance",
    "ChangshanWhiteDragon.EquipmentPatcher.SWORD_ID": "cwd_zhaoyun_sword",
    "ChangshanWhiteDragon.EquipmentPatcher.BOW_ID": "cwd_zhaoyun_bow",
    "ChangshanWhiteDragon.EquipmentPatcher.ARROWS_ID": "cwd_zhaoyun_arrows",
    "ChangshanWhiteDragon.EquipmentPatcher.LANCE_USAGE_COUCH": "polearm_couch",
    "ChangshanWhiteDragon.EquipmentPatcher.LANCE_USAGE_1H_SHIELD": "onehanded_polearm_block_long_rshield_thrust",
    "ChangshanWhiteDragon.EquipmentPatcher.SWORD_USAGE_2H": "twohanded_block_swing_thrust",
    "ChangshanWhiteDragon.EquipmentPatcher.SWORD_2H_SWING_DAMAGE": "124",
    "ChangshanWhiteDragon.EquipmentPatcher.SWORD_2H_THRUST_DAMAGE": "82",
    "ChangshanWhiteDragon.EquipmentPatcher.LANCE_HANDLING": "100",
    "ChangshanWhiteDragon.EquipmentPatcher.SWORD_HANDLING": "110",
    "ChangshanWhiteDragon.EquipmentPatcher.VANILLA_BOW_MISSILE_SPEED": "100",
    "ChangshanWhiteDragon.EquipmentPatcher.VANILLA_BOW_THRUST_SPEED": "106",
    "ChangshanWhiteDragon.EquipmentPatcher.VANILLA_BOW_DIFFICULTY": "0",
    "ChangshanWhiteDragon.EquipmentPatcher.VANILLA_ARROWS_THRUST_DAMAGE": "7",
    # v0.6.0 青釭剑「削铁如泥」方案 3
    "ChangshanWhiteDragon.SwordTraitPatcher.SWORD_ID": "cwd_zhaoyun_sword",
    "ChangshanWhiteDragon.SwordTraitPatcher.SWORD_USAGE_2H": "twohanded_block_swing_thrust",
    "ChangshanWhiteDragon.SwordTraitPatcher.SWORD_ARMOR_IGNORE_RATIO": "0.6",
    "ChangshanWhiteDragon.SwordTraitPatcher.SWORD_SHIELD_DAMAGE_MULT": "1.6",
    "ChangshanWhiteDragon.SwordTraitPatcher.SWORD_TRAIT_FLAGS": "BonusAgainstShield|CanCrushThrough",
    "ChangshanWhiteDragon.SwordTraitPatcher.SWORD_TRAIT_HARMONY_ID": "cwd.changshan.sword.trait.v1",
    "ChangshanWhiteDragon.SwordTraitPatcher.HARMONY_PRIORITY": "900",
}
MIN_DLL_CONSTANT_COUNT = 30
EXPECTED_DLL_CONSTANT_COUNT = 41

DLL_INJECTED_USAGES = [
    "polearm_couch",
    "onehanded_polearm_block_long_rshield_thrust",
    "twohanded_block_swing_thrust",
]

DEPRECATED_FILES = [
    "ModuleData/zhaoyun_lance.xml",
    "ModuleData/zhaoyun_crafting_pieces.xml",
    "ModuleData/crafting_templates.xsl",
    "ModuleData/weapon_descriptions.xsl",
    "AssetPackages/changshan_helmet.tpac",
    "AssetPackages/cwd_layered_bracer.tpac",
    "AssetPackages/white_dragon_designed.tpac",
]

RESIDUAL_PATTERNS = [
    re.compile(r"\.v\d+-backup$", re.IGNORECASE),
    re.compile(r"\.backup($|\.)", re.IGNORECASE),
    re.compile(r"\.before-", re.IGNORECASE),
    re.compile(r"\.pre-", re.IGNORECASE),
    re.compile(r"\.(bak|tmp|orig)$", re.IGNORECASE),
]


class Reader(BytesIO):
    def get(self, fmt: str):
        size = struct.calcsize("<" + fmt)
        raw = self.read(size)
        if len(raw) != size:
            raise EOFError(f"Unexpected EOF reading {fmt}")
        vals = struct.unpack("<" + fmt, raw)
        return vals[0] if len(vals) == 1 else vals

    def string(self) -> str:
        length = self.get("I")
        return self.read(length).decode("utf-8", errors="replace")

    def strings(self) -> list[str]:
        return [self.string() for _ in range(self.get("I"))]


@dataclass
class TpacAsset:
    source: str
    package_guid: str
    kind: bytes
    guid: str
    name: str
    segments: tuple[tuple[str, int, int], ...] = ()
    segment_types: tuple[bytes, ...] = ()
    path: Path | None = None
    meta: bytes = b""
    cloth_segments: tuple[tuple[bytes, int, int, int, int, int], ...] = ()
    all_segments: tuple[tuple[bytes, bytes, int, int, int, int, int, int], ...] = ()


def read_tpac_assets(path: Path, source_label: str) -> tuple[str, list[TpacAsset]]:
    keep_meta = source_label.startswith("MOD:")
    with path.open("rb") as f:
        header = f.read(36)
        if len(header) < 36:
            raise ValueError(f"Truncated TPAC header: {path}")
        magic, version, pkg_bytes, count, meta_size, _ = struct.unpack("<4sI16sIII", header)
        if magic != b"TPAC" or version not in (1, 2):
            raise ValueError(f"Unsupported TPAC header ({magic!r}, v{version}): {path}")
        pkg_guid = str(uuid.UUID(bytes_le=pkg_bytes)).upper()
        reader = Reader(f.read(meta_size))

    items: list[TpacAsset] = []
    for _ in range(count):
        kind, guid_bytes = reader.get("16s16s")
        if version == 2:
            reader.get("I")
        name = reader.string()
        meta_len = reader.get("Q")
        if keep_meta and kind in (GEOMETRY_KIND, TEXTURE_KIND, MATERIAL_KIND):
            meta_bytes = reader.read(meta_len)
        else:
            reader.seek(meta_len, 1)
            meta_bytes = b""
        reader.seek(8, 1)  # checksum
        seg_count = reader.get("I")
        segs: list[tuple[str, int, int]] = []
        seg_types: list[bytes] = []
        cloth_segs: list[tuple[bytes, int, int, int, int, int]] = []
        all_segs: list[tuple[bytes, bytes, int, int, int, int, int, int]] = []
        for _s in range(seg_count):
            off, actual_size, storage_size, seg_guid, seg_type, unk, sver, sflg = reader.get("3Q16s16sQIB")
            seg_types.append(seg_type)
            if kind == PHYSICS_BODY_KIND:
                segs.append((str(uuid.UUID(bytes_le=seg_type)).lower(), actual_size, storage_size))
            if keep_meta:
                all_segs.append((seg_guid, seg_type, off, actual_size, storage_size, unk, sver, sflg))
                if seg_type == CLOTH_SEGMENT_KIND:
                    cloth_segs.append((seg_guid, off, actual_size, storage_size, sflg, sver))
        dep_count = reader.get("I")
        reader.seek(dep_count * 48, 1)
        items.append(
            TpacAsset(
                source=source_label,
                package_guid=pkg_guid,
                kind=kind,
                guid=str(uuid.UUID(bytes_le=guid_bytes)).upper(),
                name=name,
                segments=tuple(segs),
                segment_types=tuple(seg_types),
                path=path if keep_meta else None,
                meta=meta_bytes if keep_meta else b"",
                cloth_segments=tuple(cloth_segs),
                all_segments=tuple(all_segs),
            )
        )
    return pkg_guid, items


def _lz4_block_decompress(src: bytes) -> bytes:
    out = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        lit_len = token >> 4
        if lit_len == 15:
            while i < n:
                b = src[i]
                i += 1
                lit_len += b
                if b != 255:
                    break
        out.extend(src[i : i + lit_len])
        i += lit_len
        if i >= n:
            break
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while i < n:
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        pos = len(out) - offset
        for _ in range(match_len):
            out.append(out[pos])
            pos += 1
    return bytes(out)


def read_tpac_segment(path: Path, offset: int, actual_size: int, storage_size: int, compression: int) -> bytes:
    with path.open("rb") as f:
        f.seek(offset)
        data = f.read(storage_size)
    if compression == 1:
        try:
            import lz4.block
            data = lz4.block.decompress(data, uncompressed_size=actual_size)
        except ModuleNotFoundError:
            data = _lz4_block_decompress(data)
    elif compression != 0:
        raise ValueError(f"Unsupported TPAC segment compression {compression} in {path}")
    if len(data) != actual_size:
        raise ValueError(f"Segment size mismatch in {path}: {len(data)} != {actual_size}")
    return data


def parse_geometry_cloth_meta(meta: bytes) -> tuple[str, dict[bytes, tuple[str, int, tuple[int, ...]]]]:
    r = Reader(meta)
    ver = r.get("I")
    r.seek(20, 1)
    skeleton = r.string()
    r.seek(16, 1)
    if ver:
        r.seek(4, 1)
        if r.get("I"):
            r.string()
    submeshes: dict[bytes, tuple[str, int, tuple[int, ...]]] = {}
    for _ in range(r.get("I")):
        r.seek(1, 1)
        lod = r.get("i")
        r.seek(4, 1)
        r.seek(16, 1)
        sv = r.get("I")
        mid = r.read(16)
        nm = r.string()
        r.seek(4, 1)
        r.strings()
        r.seek(16, 1)
        r.seek(64, 1)
        counts = r.get("5i")
        r.seek(60, 1)
        r.strings()
        r.seek(4, 1)
        r.string()
        r.seek(42, 1)
        if sv:
            r.seek(9, 1)
        submeshes[mid] = (nm, lod, counts)
    return skeleton, submeshes


def parse_texture_meta(meta: bytes) -> tuple[int, int, int, int, str, list[str]]:
    r = Reader(meta)
    r.seek(24, 1)
    r.string()
    r.seek(13, 1)
    flags = r.strings()
    r.seek(5, 1)
    width, height, _, mips, arrays = r.get("IIIBH")
    fmt = r.string()
    return width, height, mips, arrays, fmt, flags


def load_cloth_codec(codec_path: Path):
    if not codec_path.is_file():
        raise FileNotFoundError(f"Missing cloth_codec.py at {codec_path}")
    spec = importlib.util.spec_from_file_location("cwd_cloth_codec", str(codec_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load cloth_codec from {codec_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def count_constraint_set_collisions(obj: dict) -> int:
    cons = obj["constraints"]
    collisions = 0
    for cs in obj["constraint_sets"]:
        seen: set[int] = set()
        for prefix in ("stretching", "shearing", "bending", "stitching"):
            start = int(cs.get(prefix + "_start", 0))
            count = int(cs.get(prefix + "_count", 0))
            for u, v in cons[start : start + count]:
                if u in seen:
                    collisions += 1
                seen.add(u)
                if v in seen:
                    collisions += 1
                seen.add(v)
    return collisions


def count_dummy_set_collisions(obj: dict) -> int:
    tris = obj["virtual_particle_triangles"]
    collisions = 0
    for ds in obj["dummy_particle_sets"]:
        seen: set[int] = set()
        start = int(ds["element_start"])
        count = int(ds["element_count"])
        for tri in tris[start : start + count]:
            for v in tri:
                if v in seen:
                    collisions += 1
                seen.add(v)
    return collisions


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def frozen_items_digest(root: ET.Element, exclude_ids: set[str] | None = None) -> str:
    """Canonical digest of <Item> elements excluding specified IDs."""
    excluded = {"cwd_zhaoyun_barding"} if exclude_ids is None else exclude_ids
    h = hashlib.sha256()
    for el in root.findall("Item"):
        if el.attrib.get("id") in excluded:
            continue
        h.update(ET.tostring(el))
    return h.hexdigest().upper()


def read_dll_constants(dll_path: Path, game_root: Path) -> tuple[dict[str, str], str | None]:
    """Reflect literal (const) fields from a managed DLL via ReflectionOnlyLoad.

    Loads in a throwaway Windows PowerShell process, resolving TaleWorlds
    dependencies from the game's bin folders. No code is executed.
    """
    ps_script = r"""
$ErrorActionPreference = 'Stop'
$dll = $env:CWD_DLL_PATH
$root = $env:CWD_GAME_ROOT
$handler = [System.ResolveEventHandler]{
  param($sender, $e)
  $name = (New-Object System.Reflection.AssemblyName($e.Name)).Name
  $direct = Join-Path (Join-Path $root 'bin\Win64_Shipping_Client') "$name.dll"
  if (Test-Path $direct) { return [System.Reflection.Assembly]::ReflectionOnlyLoadFrom($direct) }
  $hits = Get-ChildItem (Join-Path $root 'Modules') -Directory -ErrorAction SilentlyContinue |
    ForEach-Object { Join-Path $_.FullName "bin\Win64_Shipping_Client\$name.dll" } |
    Where-Object { Test-Path $_ }
  if ($hits) { return [System.Reflection.Assembly]::ReflectionOnlyLoadFrom($hits[0]) }
  return $null
}
[System.AppDomain]::CurrentDomain.add_ReflectionOnlyAssemblyResolve($handler)
$asm = [System.Reflection.Assembly]::ReflectionOnlyLoadFrom($dll)
try { $types = $asm.GetTypes() }
catch [System.Reflection.ReflectionTypeLoadException] {
  $types = $_.Exception.Types | Where-Object { $_ -ne $null }
}
foreach ($t in $types) {
  try { $fs = $t.GetFields([System.Reflection.BindingFlags]'Public,NonPublic,Static') } catch { continue }
  foreach ($f in $fs) {
    if (-not $f.IsLiteral) { continue }
    try {
      $v = $f.GetRawConstantValue()
      Write-Output ("CONST|{0}.{1}|{2}" -f $t.FullName, $f.Name, $v)
    } catch {}
  }
}
"""
    env = os.environ.copy()
    env["CWD_DLL_PATH"] = str(dll_path)
    env["CWD_GAME_ROOT"] = str(game_root)
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        return {}, f"PowerShell reflection failed (rc={proc.returncode}): {proc.stderr.strip()}"

    consts: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if not line.startswith("CONST|"):
            continue
        parts = line.split("|", 2)
        if len(parts) == 3:
            consts[parts[1]] = parts[2]
    if not consts:
        return {}, f"No literal constants reflected: stdout={proc.stdout.strip()!r} stderr={proc.stderr.strip()!r}"
    return consts, None


def read_dll_references(dll_path: Path) -> tuple[list[str], str | None]:
    """Read the managed assembly references without loading dependencies."""
    ps_script = r"""
$ErrorActionPreference = 'Stop'
$asm = [System.Reflection.Assembly]::ReflectionOnlyLoadFrom($env:CWD_DLL_PATH)
$asm.GetReferencedAssemblies() | ForEach-Object { Write-Output ("REF|" + $_.Name) }
"""
    env = os.environ.copy()
    env["CWD_DLL_PATH"] = str(dll_path)
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        return [], f"PowerShell reference reader failed (rc={proc.returncode}): {proc.stderr.strip()}"
    refs = [line[4:] for line in proc.stdout.splitlines() if line.startswith("REF|")]
    if not refs:
        return [], f"No assembly references read: stdout={proc.stdout.strip()!r} stderr={proc.stderr.strip()!r}"
    return refs, None


def validate_xml_with_xsd(xml_path: Path, xsd_path: Path) -> tuple[list[str], list[str]]:
    """Validate XML against W3C XSD 1.0 using Windows .NET XmlSchemaSet (same engine as Bannerlord)."""
    ps_script = r"""
$ErrorActionPreference = 'Stop'
$xmlPath = $env:CWD_XML_PATH
$xsdPath = $env:CWD_XSD_PATH
$errors = New-Object System.Collections.Generic.List[string]
$warnings = New-Object System.Collections.Generic.List[string]

$schemas = New-Object System.Xml.Schema.XmlSchemaSet
[void]$schemas.Add($null, $xsdPath)

$settings = New-Object System.Xml.XmlReaderSettings
$settings.ValidationType = [System.Xml.ValidationType]::Schema
$settings.Schemas = $schemas
$settings.ValidationFlags = $settings.ValidationFlags -bor [System.Xml.Schema.XmlSchemaValidationFlags]::ReportValidationWarnings

$handler = [System.Xml.Schema.ValidationEventHandler]{
    param($sender, $e)
    $msg = "Line $($e.Exception.LineNumber), Pos $($e.Exception.LinePosition): $($e.Message)"
    if ($e.Severity -eq [System.Xml.Schema.XmlSeverityType]::Error) {
        $errors.Add($msg)
    } else {
        $warnings.Add($msg)
    }
}
$settings.add_ValidationEventHandler($handler)

$reader = [System.Xml.XmlReader]::Create($xmlPath, $settings)
try {
    while ($reader.Read()) {}
} finally {
    $reader.Close()
}
foreach ($w in $warnings) { Write-Output "WARN|$w" }
foreach ($er in $errors)  { Write-Output "ERR|$er" }
Write-Output "DONE|$($errors.Count)|$($warnings.Count)"
"""
    env = os.environ.copy()
    env["CWD_XML_PATH"] = str(xml_path)
    env["CWD_XSD_PATH"] = str(xsd_path)
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    if proc.returncode != 0:
        return [f"PowerShell XSD validator failed (rc={proc.returncode}): {proc.stderr.strip()}"], []

    errors: list[str] = []
    warnings: list[str] = []
    saw_done = False
    for line in proc.stdout.splitlines():
        if line.startswith("ERR|"):
            errors.append(line[4:])
        elif line.startswith("WARN|"):
            warnings.append(line[5:])
        elif line.startswith("DONE|"):
            saw_done = True
    if not saw_done:
        errors.append(f"XSD validator produced unexpected output: {proc.stdout.strip()} {proc.stderr.strip()}")
    return errors, warnings


class CheckReport:
    def __init__(self) -> None:
        self.passed: list[str] = []
        self.failed: list[str] = []

    def ok(self, msg: str) -> None:
        self.passed.append(msg)
        print(f"  [PASS] {msg}")

    def fail(self, msg: str) -> None:
        self.failed.append(msg)
        print(f"  [FAIL] {msg}")

    def check(self, cond: bool, ok_msg: str, fail_msg: str) -> None:
        if cond:
            self.ok(ok_msg)
        else:
            self.fail(fail_msg)


def verify_gpu_cloth_invariants(
    rep: CheckReport,
    cloth_assets: list[TpacAsset],
    cloth_codec_path: Path,
) -> None:
    """Enforce the 5 GPU cloth anti-regression invariants on every inline CLOTH segment."""
    try:
        cloth_codec = load_cloth_codec(cloth_codec_path)
    except Exception as exc:
        rep.fail(f"Failed to load cloth_codec.py ({cloth_codec_path}): {exc}")
        return

    checked_count = 0
    buf_failures: list[str] = []
    skel_failures: list[str] = []
    collision_failures: list[str] = []
    area_failures: list[str] = []
    roundtrip_failures: list[str] = []
    min_vas_seen: float | None = None

    for asset in sorted(cloth_assets, key=lambda a: (a.source, a.name)):
        if asset.path is None or not asset.meta:
            buf_failures.append(f"{asset.name}: missing TPAC path/meta")
            continue
        skeleton, submeshes = parse_geometry_cloth_meta(asset.meta)
        expected_skel = EXPECTED_CLOTH_SKELETONS.get(asset.name)
        if expected_skel is None:
            skel_failures.append(f"{asset.name}: unexpected cloth-bearing geometry (skeleton={skeleton!r})")
        elif skeleton != expected_skel:
            skel_failures.append(f"{asset.name}: skeleton={skeleton!r} != {expected_skel!r}")
        elif expected_skel != "" and not skeleton:
            skel_failures.append(f"{asset.name}: empty skeleton")

        for seg_guid, off, actual_size, storage_size, comp, sver in asset.cloth_segments:
            checked_count += 1
            sub_info = submeshes.get(seg_guid)
            sub_label = f"{asset.name}/{sub_info[0]}" if sub_info else f"{asset.name}/{uuid.UUID(bytes_le=seg_guid)}"

            if sver != 1:
                roundtrip_failures.append(f"{sub_label}: CLOTH TPAC segment sver={sver} != 1 (triggers TaleWorlds.Native 0x6ae9a v0 overrun)")
                continue

            raw = read_tpac_segment(asset.path, off, actual_size, storage_size, comp)
            try:
                # Never use layout="auto": enforce exact sver-selected layout (sver>=1 -> v2 / 32B constraint_set)
                obj = cloth_codec.parse_cloth_segment(raw, layout="v2", strict=True)
            except Exception as exc:
                roundtrip_failures.append(f"{sub_label}: parse failed ({exc})")
                continue

            header = obj["header"]
            v_count = int(header["vertex_count"])
            chash = int(header["hash"])

            # (e) hash != 0 & byte-exact serialize(parse(raw)) with 0 leftover bytes
            if chash == 0:
                roundtrip_failures.append(f"{sub_label}: CLOTH.header.hash == 0")
            if obj.get("trailing") or obj.get("leftover"):
                roundtrip_failures.append(f"{sub_label}: non-zero trailing bytes")
            try:
                reserialized = cloth_codec.serialize_cloth_segment(obj)
                if reserialized != raw:
                    roundtrip_failures.append(
                        f"{sub_label}: serialize(parse(raw)) mismatch ({len(reserialized)} vs {len(raw)} bytes)"
                    )
            except Exception as exc:
                roundtrip_failures.append(f"{sub_label}: serialize failed ({exc})")

            # (a) buffer parity: counts[1] == V for all; counts[4] == V for skinned cloth
            if sub_info is None:
                buf_failures.append(f"{sub_label}: mesh_id not found in geometry meta")
            else:
                _nm, _lod, counts = sub_info
                if counts[1] != v_count:
                    buf_failures.append(f"{sub_label}: counts[1]={counts[1]} != CLOTH.V={v_count}")
                is_skinned = bool(obj.get("bone_indices") or obj.get("bone_weights") or skeleton)
                if is_skinned:
                    if counts[4] != v_count:
                        buf_failures.append(f"{sub_label}: counts[4]={counts[4]} != CLOTH.V={v_count}")
                    if len(obj.get("bone_indices", [])) != v_count or len(obj.get("bone_weights", [])) != v_count:
                        buf_failures.append(
                            f"{sub_label}: bone arrays len=({len(obj.get('bone_indices', []))}, "
                            f"{len(obj.get('bone_weights', []))}) != CLOTH.V={v_count}"
                        )
                else:
                    if counts[4] != 0 or obj.get("bone_indices") or obj.get("bone_weights"):
                        buf_failures.append(f"{sub_label}: unskinned cloth has non-empty bone data/counts[4]={counts[4]}")

            # (c) parallel graph coloring: 0 intra-set collisions in constraint_sets & dummy_particle_sets
            c_col = count_constraint_set_collisions(obj)
            d_col = count_dummy_set_collisions(obj)
            if c_col != 0 or d_col != 0:
                collision_failures.append(f"{sub_label}: constraint_collisions={c_col}, dummy_collisions={d_col}")

            # (d) vertex_area_sums reciprocal scale: finite and min >= 1.0 (no 1e-6 collapse)
            vas = obj["vertex_area_sums"]
            if len(vas) != v_count:
                area_failures.append(f"{sub_label}: len(vertex_area_sums)={len(vas)} != {v_count}")
            elif not all(math.isfinite(x) for x in vas):
                area_failures.append(f"{sub_label}: non-finite vertex_area_sums")
            else:
                local_min = min(vas)
                min_vas_seen = local_min if min_vas_seen is None else min(min_vas_seen, local_min)
                if local_min < MIN_VERTEX_AREA_SUM:
                    area_failures.append(f"{sub_label}: min(vertex_area_sums)={local_min:.6g} < {MIN_VERTEX_AREA_SUM}")

    rep.check(
        checked_count == EXPECTED_CLOTH_TOTAL,
        f"Parsed all {checked_count} inline CLOTH segments via cloth_codec.py",
        f"Parsed {checked_count} inline CLOTH segments != expected {EXPECTED_CLOTH_TOTAL}",
    )
    rep.check(
        checked_count == EXPECTED_CLOTH_TOTAL and not buf_failures,
        f"Cloth invariant [a] buffer parity: all {checked_count} counts[1]==V & 30 skinned counts[4]==V",
        f"Cloth invariant [a] buffer parity failed: {buf_failures}",
    )
    rep.check(
        checked_count == EXPECTED_CLOTH_TOTAL and not skel_failures,
        "Cloth invariant [b] skeletons valid: helmet='empire_helmet_g', horse='horse_body', mane='horse_neck_head'",
        f"Cloth invariant [b] skeleton check failed: {skel_failures}",
    )
    rep.check(
        checked_count == EXPECTED_CLOTH_TOTAL and not collision_failures,
        f"Cloth invariant [c] parallel graph coloring: 0 collisions across all {checked_count} constraint_sets & dummy_particle_sets",
        f"Cloth invariant [c] graph-coloring collisions: {collision_failures}",
    )
    rep.check(
        checked_count == EXPECTED_CLOTH_TOTAL and not area_failures and min_vas_seen is not None,
        f"Cloth invariant [d] vertex_area_sums reciprocal scale OK (global min={min_vas_seen:.3f} >= {MIN_VERTEX_AREA_SUM})",
        f"Cloth invariant [d] vertex_area_sums check failed: {area_failures}",
    )
    rep.check(
        checked_count == EXPECTED_CLOTH_TOTAL and not roundtrip_failures,
        f"Cloth invariant [e] all {checked_count} CLOTH.header.hash!=0 & byte-exact serialize(parse(raw)) 0 leftover bytes",
        f"Cloth invariant [e] hash/roundtrip failed: {roundtrip_failures}",
    )




def _native_rgl_simulate_cloth(raw: bytes, sver: int) -> None:
    """Exact sequential simulation of TaleWorlds.Native.dll 0x6adc0 + 0x727740.

    Matches:
      - 0x6ade0: 6-uint32 header + 8-float bbox (56 bytes)
      - 0x6ae8c: rest_lengths (u32 count * 4)
      - 0x6ae98: constraints  (u32 count * 4)
      - 0x6ae9a: cmp sver, 1; jae v2 -> v0 reads 24B/set, v2 reads 32B/set
      - 0x6b010..0x6b080: dummy_sets (*8), rest_positions (*4), rest_normals (*4),
        cloth_mapping_indices (*4), virtual_particle_indices (*4),
        max_distances (*4), vertex_area_sums (*4),
        bone_indices (*1), bone_weights (*4), anchor_constraints (*4).
    Every array read simulates 32-bit byte-length arithmetic and asserts 0 overrun
    and 0 remaining bytes.
    """
    n = len(raw)
    pos = 0

    def read_void(length: int, what: str) -> bytes:
        nonlocal pos
        if length < 0 or pos + length > n:
            raise ValueError(f"rglBuffer::read_void overrun in {what} (len={length} remaining={n - pos})")
        chunk = raw[pos : pos + length]
        pos += length
        return chunk

    def read_u32(what: str) -> int:
        return struct.unpack("<I", read_void(4, what))[0]

    def read_arr(elem_size: int, what: str) -> int:
        cnt = read_u32(f"{what}.count")
        byte_len = (cnt * elem_size) & 0xFFFFFFFF  # matches 32-bit esi/r8d in 0x6c910..0x6d460
        read_void(byte_len, f"{what}[cnt={cnt}]")
        return cnt

    read_void(56, "cloth_header_bbox")
    read_arr(4, "rest_lengths")
    read_arr(4, "constraints")
    read_arr(32 if sver >= 1 else 24, "constraint_sets")
    read_arr(8, "dummy_particle_sets")
    read_arr(4, "rest_position_words")
    read_arr(4, "rest_normal_words")
    read_arr(4, "cloth_mapping_indices")
    read_arr(4, "virtual_particle_indices")
    read_arr(4, "max_distances")
    read_arr(4, "vertex_area_sums")
    read_arr(1, "bone_indices")
    read_arr(4, "bone_weights")
    read_arr(4, "anchor_constraints")
    if pos != n:
        raise ValueError(f"CLOTH trailing bytes after sequential read: {n - pos} remaining")


def verify_native_binary_readers(rep: CheckReport, mod_assets: list[TpacAsset]) -> None:
    """Simulate TaleWorlds.Native.dll sequential readers across ALL mod TPAC assets & segments."""
    geom_count = 0
    vert_count = 0
    edit_count = 0
    cloth_count = 0
    misc_count = 0
    pix_count = 0
    mat_count = 0
    failures: list[str] = []

    for asset in sorted(mod_assets, key=lambda a: (a.source, a.name)):
        if asset.path is None:
            failures.append(f"{asset.source}/{asset.name}: missing TPAC path")
            continue

        if asset.kind == GEOMETRY_KIND:
            geom_count += 1
            try:
                r = Reader(asset.meta)
                ver = r.get("I")
                r.seek(20, 1)
                r.string()
                r.seek(16, 1)
                if ver:
                    r.seek(4, 1)
                    if r.get("I"):
                        r.string()
                mc = r.get("I")
                submeshes: dict[bytes, tuple[str, tuple[int, ...], list[str]]] = {}
                for _ in range(mc):
                    r.seek(1, 1)
                    _lod = r.get("i")
                    r.seek(4, 1)
                    _sec = r.read(16)
                    sv = r.get("I")
                    mid = r.read(16)
                    mname = r.string()
                    r.seek(4, 1)
                    mflags = r.strings()
                    _mat = r.read(16)
                    r.seek(64, 1)
                    counts = r.get("5i")
                    r.seek(60, 1)
                    r.strings()
                    r.seek(4, 1)
                    r.string()
                    r.seek(42, 1)
                    if sv:
                        r.seek(9, 1)
                    submeshes[mid] = (mname, counts, mflags)
                rem_meta = len(asset.meta) - r.tell()
                if rem_meta != 22:
                    failures.append(f"{asset.source}/{asset.name}: GEOMETRY meta tail={rem_meta} != 22")
            except Exception as exc:
                failures.append(f"{asset.source}/{asset.name}: GEOMETRY meta read failed: {exc}")
                continue

            for seg_guid, seg_type, off, actual_size, storage_size, _unk, sver, comp in asset.all_segments:
                try:
                    raw = read_tpac_segment(asset.path, off, actual_size, storage_size, comp)
                except Exception as exc:
                    failures.append(f"{asset.source}/{asset.name}: segment decompress failed: {exc}")
                    continue

                if seg_type == CLOTH_SEGMENT_KIND:
                    cloth_count += 1
                    sub = submeshes.get(seg_guid)
                    sub_lbl = f"{asset.name}/{sub[0]}" if sub else f"{asset.name}"
                    if sver != 1:
                        failures.append(f"{asset.source}/{sub_lbl}: CLOTH sver={sver} != 1")
                    try:
                        _native_rgl_simulate_cloth(raw, sver)
                    except Exception as exc:
                        failures.append(f"{asset.source}/{sub_lbl}: CLOTH native sim failed: {exc}")
                elif seg_type == VERTICES_SEGMENT_KIND:
                    vert_count += 1
                    sub = submeshes.get(seg_guid)
                    if sub is None:
                        failures.append(f"{asset.source}/{asset.name}: VERTICES owner GUID not in GEOMETRY meta")
                        continue
                    mname, counts, _ = sub
                    try:
                        vr = Reader(raw)
                        idx_cnt = vr.get("I")
                        if idx_cnt != counts[2] * 3:
                            failures.append(f"{asset.source}/{asset.name}/{mname}: VERTICES idx_cnt={idx_cnt} != {counts[2]*3}")
                        idx_bytes = 4 if counts[3] >= 65535 else 2
                        vr.seek(idx_cnt * idx_bytes, 1)
                        pairs = [vr.get("QQ") for _ in range(14)]
                        cursor = 224
                        for boff, blen in pairs:
                            if boff != cursor:
                                failures.append(f"{asset.source}/{asset.name}/{mname}: VERTICES offset {boff} != {cursor}")
                                break
                            cursor += blen
                            vr.seek(blen, 1)
                        if vr.tell() != len(raw):
                            failures.append(f"{asset.source}/{asset.name}/{mname}: VERTICES trailing {len(raw) - vr.tell()} bytes")
                    except Exception as exc:
                        failures.append(f"{asset.source}/{asset.name}/{mname}: VERTICES read failed: {exc}")
                elif seg_type == EDIT_DATA_SEGMENT_KIND:
                    edit_count += 1
                    sub = submeshes.get(seg_guid)
                    if sub is None:
                        failures.append(f"{asset.source}/{asset.name}: EDIT_DATA owner GUID not in GEOMETRY meta")
                        continue
                    mname, counts, _ = sub
                    try:
                        er = Reader(raw)
                        pos_c = er.get("I")
                        er.seek(pos_c * 16, 1)
                        pad_c = er.get("I")
                        er.seek(pad_c * 16, 1)
                        vert_c = er.get("I")
                        er.seek(vert_c * 92, 1)
                        face_c = er.get("I")
                        er.seek(face_c * 12, 1)
                        morph_f, bone_c = er.get("II")
                        er.seek(bone_c * 20, 1)
                        if pos_c != counts[1] or vert_c != counts[3] or face_c != counts[2]:
                            failures.append(
                                f"{asset.source}/{asset.name}/{mname}: EDIT_DATA counts ({pos_c},{face_c},{vert_c}) != meta ({counts[1]},{counts[2]},{counts[3]})"
                            )
                        if morph_f != 0:
                            failures.append(f"{asset.source}/{asset.name}/{mname}: unexpected morph_frames={morph_f}")
                        trail = len(raw) - er.tell()
                        if trail != 4:
                            failures.append(f"{asset.source}/{asset.name}/{mname}: EDIT_DATA trailer={trail} != 4")
                    except Exception as exc:
                        failures.append(f"{asset.source}/{asset.name}/{mname}: EDIT_DATA read failed: {exc}")
                elif seg_type == MISC_SEGMENT_KIND:
                    misc_count += 1
                    try:
                        mr = Reader(raw)
                        mc2 = mr.get("I")
                        for _ in range(mc2):
                            mr.string()
                            mr.string()
                        if mr.tell() != len(raw):
                            failures.append(f"{asset.source}/{asset.name}: MISC trailing {len(raw) - mr.tell()} bytes")
                    except Exception as exc:
                        failures.append(f"{asset.source}/{asset.name}: MISC read failed: {exc}")

        elif asset.kind == TEXTURE_KIND:
            try:
                tw, th, tmips, tarr, tfmt, _ = parse_texture_meta(asset.meta)
                bpb = 8 if tfmt == "DXT1" else 16
                exp_bytes = tarr * sum(
                    max(1, (max(1, tw >> lvl) + 3) // 4) * max(1, (max(1, th >> lvl) + 3) // 4) * bpb
                    for lvl in range(tmips)
                )
            except Exception as exc:
                failures.append(f"{asset.source}/{asset.name}: TEXTURE meta failed: {exc}")
                continue
            for _sg, seg_type, off, actual_size, storage_size, _unk, _sver, comp in asset.all_segments:
                if seg_type in PIXELS_SEGMENT_KINDS:
                    pix_count += 1
                    try:
                        raw = read_tpac_segment(asset.path, off, actual_size, storage_size, comp)
                        if len(raw) != exp_bytes:
                            failures.append(f"{asset.source}/{asset.name}: PIXELS len={len(raw)} != {exp_bytes}")
                    except Exception as exc:
                        failures.append(f"{asset.source}/{asset.name}: PIXELS read failed: {exc}")

        elif asset.kind == MATERIAL_KIND:
            mat_count += 1
            try:
                mr = Reader(asset.meta)
                mr.get("I")
                mr.seek(24, 1)
                mr.strings()
                mr.get("I")
                mr.strings()
                mr.string()
                mr.seek(16, 1)
                sc = mr.get("I")
                mr.seek(sc * 20, 1)
                if mr.tell() > len(asset.meta):
                    failures.append(f"{asset.source}/{asset.name}: MATERIAL meta overrun")
            except Exception as exc:
                failures.append(f"{asset.source}/{asset.name}: MATERIAL meta failed: {exc}")

    rep.check(
        not failures and cloth_count == EXPECTED_CLOTH_TOTAL,
        f"Native sequential binary readers (0 overrun / 0 shift / 0 trailing): "
        f"{geom_count} GEOM, {vert_count} VERTICES, {edit_count} EDIT_DATA, "
        f"{cloth_count} CLOTH (all sver==1), {misc_count} MISC, {pix_count} PIXELS, {mat_count} MAT",
        f"Native sequential binary reader failures: {failures}",
    )


def verify(
    game_root: Path,
    mod_dir: Path,
    source_dll: Path | None,
    expected_version: str = DEFAULT_EXPECTED_VERSION,
    worktree_mode: bool = False,
    cloth_codec_path: Path = DEFAULT_CLOTH_CODEC_PATH,
) -> int:
    rep = CheckReport()

    mode_label = "Staging" if worktree_mode else "Deployment"
    print(f"=== ChangshanWhiteDragon {expected_version} {mode_label} Verification ===")
    print(f"Game Root : {game_root}")
    print(f"Mod Dir   : {mod_dir}")
    print()

    # ------------------------------------------------------------------
    # 1. Items.xsd & zhaoyun_items.xml structural verification
    # ------------------------------------------------------------------
    print("[1/5] XML Schema & zhaoyun_items.xml")
    items_xml = mod_dir / "ModuleData" / "zhaoyun_items.xml"
    items_xsd = game_root / "XmlSchemas" / "Items.xsd"
    rep.check(items_xml.is_file(), f"Found {items_xml.name}", f"Missing {items_xml}")
    rep.check(items_xsd.is_file(), f"Found {items_xsd.name}", f"Missing {items_xsd}")

    if items_xml.is_file() and items_xsd.is_file():
        xsd_errs, xsd_warns = validate_xml_with_xsd(items_xml, items_xsd)
        rep.check(
            len(xsd_errs) == 0 and len(xsd_warns) == 0,
            "Items.xsd strict validation: 0 errors, 0 warnings",
            f"Items.xsd validation failed: {len(xsd_errs)} errors, {len(xsd_warns)} warnings -> {xsd_errs + xsd_warns}",
        )

    tree = ET.parse(items_xml)
    root = tree.getroot()
    items = root.findall("Item")
    crafted = root.findall("CraftedItem")
    item_ids = [el.attrib.get("id", "") for el in items]
    dup_ids = [i for i in set(item_ids) if item_ids.count(i) > 1]

    rep.check(len(items) == 11, "Item count == 11", f"Expected 11 Items, found {len(items)}")
    rep.check(len(crafted) == 0, "CraftedItem count == 0", f"Expected 0 CraftedItems, found {len(crafted)}")
    rep.check(len(dup_ids) == 0, "No duplicate Item IDs", f"Duplicate Item IDs: {dup_ids}")
    rep.check(
        set(item_ids) == set(EXPECTED_ITEM_IDS),
        "All 11 expected cwd_zhaoyun_* IDs present",
        f"ID set mismatch: missing={set(EXPECTED_ITEM_IDS) - set(item_ids)}, extra={set(item_ids) - set(EXPECTED_ITEM_IDS)}",
    )

    items_by_id = {el.attrib["id"]: el for el in items}
    lance_weapon = items_by_id["cwd_zhaoyun_lance"].find("ItemComponent/Weapon")
    rep.check(
        lance_weapon is not None and lance_weapon.attrib.get("weapon_length") == "310",
        "cwd_zhaoyun_lance L3 weapon_length=310",
        "cwd_zhaoyun_lance missing weapon_length=310",
    )
    bow_el = items_by_id["cwd_zhaoyun_bow"]
    rep.check(
        bow_el.attrib.get("holster_mesh") == "",
        'cwd_zhaoyun_bow holster_mesh="" (no bow bag)',
        f"cwd_zhaoyun_bow holster_mesh expected empty, got {bow_el.attrib.get('holster_mesh')!r}",
    )

    # v0.6.0 barding: v4-r2 mesh/reins wired in, every armor/top-level stat unchanged.
    barding_el = items_by_id.get("cwd_zhaoyun_barding")
    barding_armor_el = barding_el.find("ItemComponent/Armor") if barding_el is not None else None
    rep.check(
        barding_el is not None and barding_el.attrib.get("mesh") == EXPECTED_BARDING_MESH,
        f"cwd_zhaoyun_barding mesh={EXPECTED_BARDING_MESH}",
        f"cwd_zhaoyun_barding mesh expected {EXPECTED_BARDING_MESH!r}, got {barding_el.attrib.get('mesh') if barding_el is not None else None!r}",
    )
    rep.check(
        barding_armor_el is not None and barding_armor_el.attrib.get("reins_mesh") == EXPECTED_BARDING_REIN_MESH,
        f"cwd_zhaoyun_barding reins_mesh={EXPECTED_BARDING_REIN_MESH}",
        f"cwd_zhaoyun_barding reins_mesh expected {EXPECTED_BARDING_REIN_MESH!r}, got {barding_armor_el.attrib.get('reins_mesh') if barding_armor_el is not None else None!r}",
    )
    if barding_el is not None and barding_armor_el is not None:
        armor_drift = {
            k: (v, barding_armor_el.attrib.get(k))
            for k, v in EXPECTED_BARDING_ARMOR.items()
            if barding_armor_el.attrib.get(k) != v
        }
        top_drift = {
            k: (v, barding_el.attrib.get(k))
            for k, v in EXPECTED_BARDING_TOP.items()
            if barding_el.attrib.get(k) != v
        }
        rep.check(
            not armor_drift and not top_drift,
            "cwd_zhaoyun_barding stats unchanged (46/76/50/44, none/1/Plate, 22kg)",
            f"cwd_zhaoyun_barding stat drift: armor={armor_drift}, top={top_drift}",
        )

    # v0.6.2 horse: merged cwd_zhaoyun_v4_horse (body + tail) and every horse stat frozen;
    # AdditionalMeshes contains ONLY cwd_zhaoyun_v4_horse_mane (affected_by_cover=false).
    horse_el = items_by_id.get("cwd_zhaoyun_horse")
    horse_comp = horse_el.find("ItemComponent/Horse") if horse_el is not None else None
    horse_top_drift = {
        k: (v, horse_el.attrib.get(k))
        for k, v in EXPECTED_HORSE_TOP.items()
        if horse_el is None or horse_el.attrib.get(k) != v
    }
    horse_comp_drift = {
        k: (v, horse_comp.attrib.get(k) if horse_comp is not None else None)
        for k, v in EXPECTED_HORSE_COMPONENT.items()
        if horse_comp is None or horse_comp.attrib.get(k) != v
    }
    rep.check(
        not horse_top_drift and not horse_comp_drift,
        "cwd_zhaoyun_horse mesh + stats verified (cwd_zhaoyun_v4_horse, 88/64/28/109/280, 495kg)",
        f"cwd_zhaoyun_horse stat drift: top={horse_top_drift}, horse={horse_comp_drift}",
    )

    horse_additional = [
        (m.attrib.get("name", ""), m.attrib.get("affected_by_cover", ""))
        for m in (horse_comp.findall("AdditionalMeshes/Mesh") if horse_comp is not None else [])
    ]
    rep.check(
        len(horse_additional) == 1 and horse_additional == EXPECTED_HORSE_ADDITIONAL_MESHES,
        "cwd_zhaoyun_horse AdditionalMeshes count == 1 (only cwd_zhaoyun_v4_horse_mane, affected_by_cover=false)",
        f"cwd_zhaoyun_horse AdditionalMeshes mismatch: {horse_additional}",
    )
    rep.check(
        not root.findall(".//Mesh[@name='cwd_zhaoyun_reworked_mane']")
        and not root.findall(".//Mesh[@name='cwd_zhaoyun_v4_horse_tail']"),
        "Legacy cwd_zhaoyun_reworked_mane and deprecated cwd_zhaoyun_v4_horse_tail not referenced",
        "Legacy mane or separate horse_tail mesh is still referenced in XML",
    )
    horse_materials = [
        (
            m.attrib.get("name", ""),
            [
                (mm.attrib.get("mesh_multiplier", ""), mm.attrib.get("percentage", ""))
                for mm in m.findall("MeshMultipliers/MeshMultiplier")
            ],
        )
        for m in (horse_comp.findall("Materials/Material") if horse_comp is not None else [])
    ]
    rep.check(
        horse_materials == [("horse_white_mat", [("FFF1F1F1", "1.0")])],
        "cwd_zhaoyun_horse material tint unchanged (horse_white_mat / FFF1F1F1 / 1.0)",
        f"cwd_zhaoyun_horse material drift: {horse_materials}",
    )

    actual_9_digest = frozen_items_digest(root, {"cwd_zhaoyun_barding", "cwd_zhaoyun_horse"})
    rep.check(
        actual_9_digest == FROZEN_9_ITEMS_SHA256,
        f"Other 9 items (weapons + armor) frozen vs v0.6.0/v0.6.1: {FROZEN_9_ITEMS_SHA256}",
        f"Other 9 items drifted: digest {actual_9_digest} != {FROZEN_9_ITEMS_SHA256}",
    )
    actual_frozen_digest = frozen_items_digest(root)
    rep.check(
        actual_frozen_digest == FROZEN_ITEMS_SHA256,
        f"All 10 non-barding items match v0.6.2 canonical digest {FROZEN_ITEMS_SHA256}",
        f"Non-barding items drifted: digest {actual_frozen_digest} != {FROZEN_ITEMS_SHA256}",
    )

    # Verify all item_usage values (XML + DLL injected) exist in Native item_usage_sets.xml
    usage_xml = game_root / "Modules" / "Native" / "ModuleData" / "item_usage_sets.xml"
    if usage_xml.is_file():
        usage_tree = ET.parse(usage_xml)
        valid_usages = {el.attrib["id"] for el in usage_tree.getroot().findall("item_usage_set") if "id" in el.attrib}
        used_usages = [w.attrib["item_usage"] for w in root.findall(".//Weapon") if w.attrib.get("item_usage")]
        missing_usages = [u for u in used_usages + DLL_INJECTED_USAGES if u not in valid_usages]
        rep.check(
            len(missing_usages) == 0,
            f"All {len(used_usages)} XML + {len(DLL_INJECTED_USAGES)} DLL item_usage IDs valid in Native",
            f"Unknown item_usage IDs: {missing_usages}",
        )

    # ------------------------------------------------------------------
    # 2. SubModule.xml verification
    # ------------------------------------------------------------------
    print("\n[2/5] SubModule.xml")
    sub_xml = mod_dir / "SubModule.xml"
    rep.check(sub_xml.is_file(), "Found SubModule.xml", f"Missing {sub_xml}")
    sub_root = ET.parse(sub_xml).getroot()

    mod_id = sub_root.findtext("Id") or (sub_root.find("Id").attrib.get("value") if sub_root.find("Id") is not None else "")
    mod_ver = sub_root.find("Version").attrib.get("value") if sub_root.find("Version") is not None else ""
    rep.check(mod_id == "ChangshanWhiteDragon", f"Id={mod_id}", f"Unexpected Id={mod_id!r}")
    rep.check(mod_ver == expected_version, f"Version={expected_version}", f"Expected Version={expected_version}, got {mod_ver!r}")

    deps = [el.attrib.get("Id", "") for el in sub_root.findall("DependedModules/DependedModule")]
    expected_deps = ["Native", "SandBoxCore", "Sandbox", "StoryMode"]
    rep.check(
        deps == expected_deps,
        f"DependedModules exact match ({', '.join(deps)}, Sandbox lowercase b)",
        f"DependedModules mismatch: got {deps}, expected {expected_deps}",
    )

    xml_nodes = sub_root.findall("Xmls/XmlNode")
    parsed_nodes = []
    missing_xml_targets = []
    for node in xml_nodes:
        xn = node.find("XmlName")
        xid = xn.attrib.get("id", "") if xn is not None else ""
        xpath = xn.attrib.get("path", "") if xn is not None else ""
        parsed_nodes.append((xid, xpath))
        target_xml = mod_dir / "ModuleData" / f"{xpath}.xml"
        target_xsl = mod_dir / "ModuleData" / f"{xpath}.xsl"
        if not (target_xml.is_file() or target_xsl.is_file()):
            missing_xml_targets.append(f"{xid}:{xpath}")

    rep.check(
        parsed_nodes == [("Items", "zhaoyun_items")],
        "Xmls has single clean node: Items -> zhaoyun_items (no legacy lance/crafting nodes)",
        f"Unexpected Xmls nodes: {parsed_nodes}",
    )
    rep.check(
        len(missing_xml_targets) == 0,
        "Every XmlNode target exists in ModuleData/",
        f"Broken XmlNode targets: {missing_xml_targets}",
    )

    # ------------------------------------------------------------------
    # 3. TPAC resolution & cross-package integrity
    # ------------------------------------------------------------------
    print("\n[3/5] TPAC Assets, Collision Bodies & Cross-Package Integrity")
    mod_ap = mod_dir / "AssetPackages"
    mod_tpacs = sorted(mod_ap.glob("*.tpac"))
    if worktree_mode:
        # Staging directory intentionally excludes large v4 .tpac binaries; use live game AssetPackages
        # for mesh resolution while validating the staging XML & Native PhysX bodies.
        live_ap = game_root / "Modules" / "ChangshanWhiteDragon" / "AssetPackages"
        mod_tpacs = sorted(live_ap.glob("*.tpac")) if live_ap.is_dir() else mod_tpacs
    tpac_names = sorted(p.name for p in mod_tpacs)
    rep.check(
        len(mod_tpacs) == len(EXPECTED_TPACS) and tpac_names == sorted(EXPECTED_TPACS),
        f"AssetPackages exactly {len(EXPECTED_TPACS)} ({', '.join(tpac_names)})",
        f"Expected TPACs {sorted(EXPECTED_TPACS)}, found {tpac_names}",
    )

    tpac_by_name = {p.name: p for p in mod_tpacs}
    for name in EXPECTED_TPACS:
        expected_hash, expected_size = EXPECTED_TPAC_FILES[name]
        path = tpac_by_name.get(name)
        if path is None:
            rep.fail(f"Missing {name} in AssetPackages")
            continue
        actual_hash = sha256_file(path)
        actual_size = path.stat().st_size
        rep.check(
            actual_hash == expected_hash and actual_size == expected_size,
            f"{name} SHA256/size == {expected_hash} / {expected_size}",
            f"{name} mismatch: sha={actual_hash} size={actual_size} "
            f"(expected sha={expected_hash} size={expected_size})",
        )

    mod_pkg_guids: dict[str, str] = {}
    mod_asset_guids: dict[str, tuple[str, str]] = {}
    mod_kind_name: dict[tuple[bytes, str], list[str]] = defaultdict(list)
    all_assets_by_kind_name: dict[tuple[bytes, str], list[TpacAsset]] = defaultdict(list)

    dup_pkg_guids: list[str] = []
    dup_asset_guids: list[str] = []
    cloth_by_tpac: dict[str, dict[str, int]] = defaultdict(dict)

    for p in mod_tpacs:
        pkg_guid, assets = read_tpac_assets(p, f"MOD:{p.name}")
        if pkg_guid in mod_pkg_guids:
            dup_pkg_guids.append(f"{pkg_guid} ({mod_pkg_guids[pkg_guid]} vs {p.name})")
        mod_pkg_guids[pkg_guid] = p.name
        for a in assets:
            if a.guid in mod_asset_guids:
                dup_asset_guids.append(f"{a.guid} ({a.name}: {mod_asset_guids[a.guid][0]} vs {p.name})")
            mod_asset_guids[a.guid] = (p.name, a.name)
            mod_kind_name[(a.kind, a.name)].append(p.name)
            all_assets_by_kind_name[(a.kind, a.name)].append(a)
            cloth_count = a.segment_types.count(CLOTH_SEGMENT_KIND)
            if cloth_count:
                cloth_by_tpac[p.name][a.name] = cloth_count

    # Index Native and SandBoxCore TPACs
    base_pkg_guids: dict[str, str] = {}
    base_asset_guids: dict[str, str] = {}
    base_kind_name: dict[tuple[bytes, str], list[str]] = defaultdict(list)

    for base_mod in ("Native", "SandBoxCore"):
        base_ap = game_root / "Modules" / base_mod / "AssetPackages"
        for p in sorted(base_ap.glob("*.tpac")):
            pkg_guid, assets = read_tpac_assets(p, f"{base_mod}:{p.name}")
            base_pkg_guids[pkg_guid] = f"{base_mod}:{p.name}"
            for a in assets:
                base_asset_guids[a.guid] = f"{base_mod}:{p.name}/{a.name}"
                base_kind_name[(a.kind, a.name)].append(f"{base_mod}:{p.name}")
                all_assets_by_kind_name[(a.kind, a.name)].append(a)

    # Collect all referenced meshes, materials, and bodies from zhaoyun_items.xml
    mesh_refs: list[tuple[str, str, str]] = []
    body_refs: list[tuple[str, str, str]] = []
    mat_refs: list[tuple[str, str, str]] = []

    for item in items:
        iid = item.attrib["id"]
        for attr in ("mesh", "holster_mesh", "holster_mesh_with_weapon", "flying_mesh"):
            val = item.attrib.get(attr, "")
            if val:
                mesh_refs.append((iid, attr, val))
        for attr in ("body_name", "holster_body_name", "shield_body_name"):
            val = item.attrib.get(attr, "")
            if val:
                body_refs.append((iid, attr, val))
        for armor in item.findall("ItemComponent/Armor"):
            reins = armor.attrib.get("reins_mesh", "")
            if reins:
                mesh_refs.append((iid, "reins_mesh", reins))
        for add_m in item.findall("ItemComponent/Horse/AdditionalMeshes/Mesh"):
            mname = add_m.attrib.get("name", "")
            if mname:
                mesh_refs.append((iid, "AdditionalMeshes", mname))
        for hmat in item.findall("ItemComponent/Horse/Materials/Material"):
            matname = hmat.attrib.get("name", "")
            if matname:
                mat_refs.append((iid, "Horse/Material", matname))

    # Engine auto-switches BodyArmor mesh to <mesh>_slim when HandArmor is equipped
    mesh_refs.append(("cwd_zhaoyun_armour", "auto_slim_variant", "cwd_zhaoyun_v4_armour_slim"))

    missing_meshes = []
    for iid, field, name in mesh_refs:
        hits = all_assets_by_kind_name.get((GEOMETRY_KIND, name), [])
        if not hits:
            missing_meshes.append(f"{iid}.{field}={name}")
    rep.check(
        len(missing_meshes) == 0,
        f"All {len(mesh_refs)} referenced GEOMETRY meshes (incl. cwd_zhaoyun_v4_armour_slim) resolved",
        f"Missing GEOMETRY meshes: {missing_meshes}",
    )

    barding_geoms = {}
    for geom in (EXPECTED_BARDING_MESH, EXPECTED_BARDING_REIN_MESH):
        hits = all_assets_by_kind_name.get((GEOMETRY_KIND, geom), [])
        barding_geoms[geom] = [a.source for a in hits]
    rep.check(
        all(srcs and all(s.endswith(EXPECTED_BARDING_TPAC) for s in srcs) for srcs in barding_geoms.values()),
        f"v4-r2 barding geometries {EXPECTED_BARDING_MESH} + {EXPECTED_BARDING_REIN_MESH} resolve inside {EXPECTED_BARDING_TPAC}",
        f"Barding geometry source mismatch: {barding_geoms}",
    )

    horse_cloth_tpac = "cwd_v4_horse_cloth.tpac"
    horse_geoms = {
        name: [a.source for a in all_assets_by_kind_name.get((GEOMETRY_KIND, name), [])]
        for name in ("cwd_zhaoyun_v4_horse", "cwd_zhaoyun_v4_horse_mane")
    }
    rep.check(
        all(srcs and all(s.endswith(horse_cloth_tpac) for s in srcs) for srcs in horse_geoms.values()),
        f"Dynamic horse geometries {', '.join(horse_geoms)} resolve inside {horse_cloth_tpac}",
        f"Horse cloth geometry source mismatch: {horse_geoms}",
    )
    rep.check(
        (GEOMETRY_KIND, "cwd_zhaoyun_v4_horse_tail") not in mod_kind_name,
        "Deprecated separate cwd_zhaoyun_v4_horse_tail asset removed from mod TPACs",
        f"Unexpected cwd_zhaoyun_v4_horse_tail in {mod_kind_name.get((GEOMETRY_KIND, 'cwd_zhaoyun_v4_horse_tail'))}",
    )

    hair_n_hits = [
        a for a in all_assets_by_kind_name.get((TEXTURE_KIND, "cwd_zhaoyun_v4_horse_hair_n"), [])
        if a.source.endswith(horse_cloth_tpac)
    ]
    if len(hair_n_hits) == 1 and hair_n_hits[0].meta:
        tw, th, tmips, tarr, tfmt, tflags = parse_texture_meta(hair_n_hits[0].meta)
        rep.check(
            (tw, th, tmips, tarr, tfmt, tflags) == (512, 512, 10, 1, "BC7", ["dont_degrade"]),
            f"cwd_zhaoyun_v4_horse_hair_n texture == BC7 ({tw}x{th}, {tmips} mips, flags={tflags})",
            f"cwd_zhaoyun_v4_horse_hair_n texture mismatch: {(tw, th, tmips, tarr, tfmt, tflags)}",
        )
    else:
        rep.fail(f"Missing or ambiguous cwd_zhaoyun_v4_horse_hair_n in {horse_cloth_tpac}: {len(hair_n_hits)}")

    missing_mats = []
    for iid, field, name in mat_refs:
        hits = all_assets_by_kind_name.get((MATERIAL_KIND, name), [])
        if not hits:
            missing_mats.append(f"{iid}.{field}={name}")
    rep.check(
        len(missing_mats) == 0,
        f"All {len(mat_refs)} referenced MATERIAL entries resolved",
        f"Missing MATERIAL entries: {missing_mats}",
    )

    # Inline CLOTH (GPU cloth) segments: 5 horse body/tail LOD0 strips + 24 mane strips = 29
    # in the horse package, plus the helmet white tassel and the dragon-gall lance tassel at 1 each.
    cloth_mismatches = []
    for tpac_name, per_asset in EXPECTED_CLOTH_BY_TPAC.items():
        actual = dict(cloth_by_tpac.get(tpac_name, {}))
        for asset_name, expected_count in per_asset.items():
            actual_count = actual.get(asset_name)
            if actual_count != expected_count:
                cloth_mismatches.append(
                    f"{tpac_name}/{asset_name}: expected {expected_count}, got {actual_count}"
                )
    rep.check(
        not cloth_mismatches,
        "Inline CLOTH segments per asset match: horse body/tail 5 + mane 24, helmet tassel 1, lance tassel 1",
        f"Inline CLOTH segment mismatch: {cloth_mismatches}",
    )

    horse_cloth_total = sum(cloth_by_tpac.get(horse_cloth_tpac, {}).values())
    rep.check(
        horse_cloth_total == EXPECTED_HORSE_CLOTH_TOTAL,
        f"{horse_cloth_tpac} inline CLOTH total == {EXPECTED_HORSE_CLOTH_TOTAL} (5 body/tail + 24 mane)",
        f"{horse_cloth_tpac} inline CLOTH total {horse_cloth_total} != {EXPECTED_HORSE_CLOTH_TOTAL}: "
        f"{dict(cloth_by_tpac.get(horse_cloth_tpac, {}))}",
    )

    total_cloth = sum(sum(per.values()) for per in cloth_by_tpac.values())
    rep.check(
        total_cloth == EXPECTED_CLOTH_TOTAL,
        f"All 6 packages inline CLOTH grand total == {EXPECTED_CLOTH_TOTAL} (29 horse + 1 helmet + 1 lance)",
        f"Inline CLOTH grand total {total_cloth} != {EXPECTED_CLOTH_TOTAL}: {dict(cloth_by_tpac)}",
    )

    unexpected_cloth = [
        f"{tpac_name}/{asset_name} x{count}"
        for tpac_name, per_asset in cloth_by_tpac.items()
        for asset_name, count in per_asset.items()
        if asset_name not in EXPECTED_CLOTH_BY_TPAC.get(tpac_name, {})
    ]
    rep.check(
        not unexpected_cloth,
        "No unexpected inline CLOTH segments in the 3 frozen packages or elsewhere",
        f"Unexpected CLOTH segments: {unexpected_cloth}",
    )

    # 5 GPU cloth anti-regression invariants across all 31 inline CLOTH segments
    mod_assets_all = [
        a for assets_list in all_assets_by_kind_name.values()
        for a in assets_list
        if a.source.startswith("MOD:")
    ]
    cloth_assets = [a for a in mod_assets_all if a.cloth_segments]
    verify_gpu_cloth_invariants(rep, cloth_assets, cloth_codec_path)
    verify_native_binary_readers(rep, mod_assets_all)

    unique_body_names = sorted({name for _iid, _field, name in body_refs})
    rep.check(
        len(unique_body_names) == 5,
        f"Exactly 5 unique collision bodies referenced ({', '.join(unique_body_names)})",
        f"Expected 5 unique PHYSICS_BODY names, found {len(unique_body_names)}: {unique_body_names}",
    )

    missing_bodies = []
    incomplete_physx = []
    for iid, field, name in body_refs:
        hits = all_assets_by_kind_name.get((PHYSICS_BODY_KIND, name), [])
        if not hits:
            missing_bodies.append(f"{iid}.{field}={name}")
            continue
        for asset in hits:
            seg_sizes = {stype: actual for stype, actual, _storage in asset.segments}
            missing_segs = [
                req for req in REQUIRED_PHYSICS_SEGMENTS
                if seg_sizes.get(req, 0) <= 0
            ]
            if missing_segs:
                incomplete_physx.append(
                    f"{iid}.{field}={name} ({asset.source}, segs={len(asset.segments)}, missing={missing_segs})"
                )
    rep.check(
        len(missing_bodies) == 0,
        f"All {len(body_refs)} referenced PHYSICS_BODY collision shapes (bo_*) resolved",
        f"Missing PHYSICS_BODY shapes: {missing_bodies}",
    )
    rep.check(
        len(missing_bodies) == 0 and len(incomplete_physx) == 0,
        f"All {len(body_refs)} referenced PHYSICS_BODY shapes contain complete cooked PhysX DataSegments (3/3 non-empty)",
        f"Incomplete cooked PhysX DataSegments (battle preload hang risk): {incomplete_physx}",
    )

    # Cross-package conflict checks
    dup_mod_names = [
        f"{KIND_LABELS.get(k[0], 'OTHER')}:{k[1]} in {v}"
        for k, v in mod_kind_name.items()
        if len(v) > 1
    ]
    base_pkg_collisions = [
        f"{g} ({p} vs {base_pkg_guids[g]})" for g, p in mod_pkg_guids.items() if g in base_pkg_guids
    ]
    base_guid_collisions = [
        f"{g} ({p}/{n} vs {base_asset_guids[g]})"
        for g, (p, n) in mod_asset_guids.items()
        if g in base_asset_guids
    ]
    base_name_shadows = [
        f"{KIND_LABELS.get(k[0], 'OTHER')}:{k[1]} (MOD:{v} shadows {base_kind_name[k]})"
        for k, v in mod_kind_name.items()
        if k in base_kind_name
    ]

    rep.check(len(dup_pkg_guids) == 0 and len(base_pkg_collisions) == 0,
              "Zero duplicate package GUIDs (mod-internal & vs Native/SandBoxCore)",
              f"Package GUID collisions: {dup_pkg_guids + base_pkg_collisions}")
    rep.check(len(dup_asset_guids) == 0 and len(base_guid_collisions) == 0,
              "Zero duplicate asset GUIDs (mod-internal & vs Native/SandBoxCore)",
              f"Asset GUID collisions: {dup_asset_guids + base_guid_collisions}")
    rep.check(len(dup_mod_names) == 0,
              "Zero duplicate (kind, name) across deployed mod TPACs",
              f"Duplicate mod asset names: {dup_mod_names}")
    rep.check(len(base_name_shadows) == 0,
              "Zero accidental asset name shadowing of Native/SandBoxCore",
              f"Native/SandBoxCore name shadows: {base_name_shadows}")

    # ------------------------------------------------------------------
    # 4. Module hygiene & residual checks
    # ------------------------------------------------------------------
    print("\n[4/5] Module Hygiene & Residual Files")
    rep.check(
        not (mod_dir / "Assets").exists(),
        "No Assets/ directory in module root",
        f"Forbidden Assets/ directory exists at {mod_dir / 'Assets'}",
    )

    present_deprecated = [
        rel for rel in DEPRECATED_FILES
        if not (worktree_mode and rel.startswith("AssetPackages/")) and (mod_dir / rel).exists()
    ]
    rep.check(
        len(present_deprecated) == 0,
        "All deprecated XML/XSL" + ("" if worktree_mode else "/TPAC") + " files removed",
        f"Deprecated files still present: {present_deprecated}",
    )

    residuals = []
    for f in sorted(mod_dir.rglob("*")):
        if not f.is_file():
            continue
        rel = f.relative_to(mod_dir).as_posix()
        if any(pat.search(f.name) for pat in RESIDUAL_PATTERNS):
            residuals.append(rel)
    rep.check(
        len(residuals) == 0,
        "Zero backup/temp residual files (.backup / .v04x-backup / .before-* / .pre-*)",
        f"Residual files found: {residuals}",
    )

    # ------------------------------------------------------------------
    # 5. Three-way bin/ DLL parity: SHA256 + reflected literal constants
    # ------------------------------------------------------------------
    print("\n[5/5] Three-way bin/ DLL Parity (SHA256 + Reflected Constants)")
    dll_client = mod_dir / "bin" / "Win64_Shipping_Client" / "ChangshanWhiteDragon.dll"
    dll_editor = mod_dir / "bin" / "Win64_Shipping_wEditor" / "ChangshanWhiteDragon.dll"
    dll_gaming = mod_dir / "bin" / "Gaming.Desktop.x64_Shipping_Client" / "ChangshanWhiteDragon.dll"
    rep.check(dll_client.is_file(), f"Found {dll_client.relative_to(mod_dir)}", f"Missing {dll_client}")
    rep.check(dll_editor.is_file(), f"Found {dll_editor.relative_to(mod_dir)}", f"Missing {dll_editor}")

    checked_dlls = [("Win64_Shipping_Client", dll_client), ("Win64_Shipping_wEditor", dll_editor)]
    if dll_gaming.is_file() or expected_version != "v0.5.0":
        rep.check(dll_gaming.is_file(), f"Found {dll_gaming.relative_to(mod_dir)}", f"Missing {dll_gaming}")
        if dll_gaming.is_file():
            checked_dlls.append(("Gaming.Desktop.x64_Shipping_Client", dll_gaming))

    if all(p.is_file() for _, p in checked_dlls):
        hashes = {label: sha256_file(p) for label, p in checked_dlls}
        uniq = set(hashes.values())
        rep.check(
            len(uniq) == 1,
            f"All {len(checked_dlls)} bin/ DLLs SHA256 match ({next(iter(uniq))})",
            f"bin/ DLL SHA256 mismatch: {hashes}",
        )
        if source_dll is not None and source_dll.is_file():
            h_src = sha256_file(source_dll)
            rep.check(
                uniq == {h_src},
                f"All bin/ DLLs match build artifact ({h_src})",
                f"DLL mismatch vs source {source_dll}: deployed={hashes}, source={h_src}",
            )

        constants_by_label: dict[str, dict[str, str]] = {}
        reflection_errors: list[str] = []
        for label, p in checked_dlls:
            consts, err = read_dll_constants(p, game_root)
            constants_by_label[label] = consts
            if err is not None:
                reflection_errors.append(f"{label}: {err}")
        rep.check(
            not reflection_errors and all(constants_by_label.values()),
            f"Reflected literal constants from all {len(checked_dlls)} bin/ DLLs",
            f"DLL reflection errors: {reflection_errors}",
        )

        if not reflection_errors and all(constants_by_label.values()):
            counts = {label: len(c) for label, c in constants_by_label.items()}
            rep.check(
                all(n >= MIN_DLL_CONSTANT_COUNT for n in counts.values()),
                f"Each bin/ DLL exposes >= {MIN_DLL_CONSTANT_COUNT} literal constants ({counts})",
                f"Too few reflected constants: {counts}",
            )
            rep.check(
                all(n == EXPECTED_DLL_CONSTANT_COUNT for n in counts.values()),
                f"Each bin/ DLL exposes exactly {EXPECTED_DLL_CONSTANT_COUNT} literal constants ({counts})",
                f"Unexpected literal constant count: {counts} (expected {EXPECTED_DLL_CONSTANT_COUNT})",
            )
            unique_constant_sets = {tuple(sorted(c.items())) for c in constants_by_label.values()}
            rep.check(
                len(unique_constant_sets) == 1,
                f"All {len(checked_dlls)} bin/ DLLs expose identical reflected constants ({len(next(iter(unique_constant_sets)))} fields)",
                "Reflected literal constants differ across the 3 bin/ DLL copies",
            )
            merged = next(iter(constants_by_label.values()))
            drift = {
                key: {"expected": expected, "actual": merged.get(key)}
                for key, expected in EXPECTED_DLL_CONSTANTS.items()
                if merged.get(key) != expected
            }
            rep.check(
                not drift,
                f"All {len(EXPECTED_DLL_CONSTANTS)} critical R1 + sword-trait constants reflected correctly",
                f"Reflected constant drift: {drift}",
            )

            refs, ref_err = read_dll_references(checked_dlls[0][1])
            rep.check(
                ref_err is None and len(refs) > 0,
                f"DLL assembly references readable ({len(refs)} refs)",
                f"DLL reference read failed: {ref_err}",
            )
            forbidden_refs = [
                r for r in refs
                if r.lower() in ("0harmony", "monomod.utils", "monomod.core", "mono.cecil")
            ]
            rep.check(
                ref_err is None and not forbidden_refs,
                "No hard 0Harmony/MonoMod reference (pure-vanilla safe, reflection-only Harmony)",
                f"Hard Harmony dependency found: {forbidden_refs} (refs={refs})",
            )

    # Summary
    print("\n=== SUMMARY ===")
    print(f"PASSED: {len(rep.passed)}  FAILED: {len(rep.failed)}")
    return 0 if len(rep.failed) == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify ChangshanWhiteDragon v0.6.2 deployment (configure via flags or BANNERLORD_DIR/MOD_DIR/WORK_DIR)"
    )
    parser.add_argument("--game-root", type=Path, default=DEFAULT_GAME_ROOT,
                        help="Bannerlord installation root (or set BANNERLORD_DIR)")
    parser.add_argument("--mod-dir", type=Path, default=DEFAULT_MOD_DIR,
                        help="Mod module directory (or set MOD_DIR)")
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR,
                        help="Optional staging/work directory (or set WORK_DIR)")
    parser.add_argument("--source-dll", type=Path, default=DEFAULT_SOURCE_DLL,
                        help="Optional reference DLL for SHA256 parity check (or set SOURCE_DLL)")
    parser.add_argument("--expected-version", default=DEFAULT_EXPECTED_VERSION)
    parser.add_argument("--cloth-codec", type=Path, default=DEFAULT_CLOTH_CODEC_PATH)
    parser.add_argument("--staging", "--worktree", dest="worktree", action="store_true",
                        help="Validate staging module dir (uses live AssetPackages for v4 TPACs)")
    args = parser.parse_args()

    if args.game_root is None:
        parser.error("--game-root or BANNERLORD_DIR environment variable is required")
    mod_dir = args.mod_dir or (args.game_root / "Modules" / "ChangshanWhiteDragon")
    return verify(args.game_root, mod_dir, args.source_dll, args.expected_version, args.worktree, args.cloth_codec)


if __name__ == "__main__":
    sys.exit(main())
