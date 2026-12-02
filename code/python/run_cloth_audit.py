"""Reproduce TPAC CLOTH segment roundtrip & validation audits from the CLI.

Examples::

    python run_cloth_audit.py --modules "$BANNERLORD_DIR/Modules" --full --out cloth_audit_full.json
    python run_cloth_audit.py --tpac "$MOD_DIR/AssetPackages/cwd_v4_armor.tpac"
    python run_cloth_audit.py --manifest sample_manifest.json --modules "$BANNERLORD_DIR/Modules"

Environment variables:

* ``BANNERLORD_DIR`` - Bannerlord installation directory (uses ``<BANNERLORD_DIR>/Modules``)
* ``MOD_DIR``        - optional target mod directory to scan alongside ``--modules``
* ``WORK_DIR``       - optional base directory for output reports

The script is strictly read-only on game/mod files. It verifies:

* ``serialize(parse(raw)) == raw`` (0-byte roundtrip) and 0 trailing bytes;
* ``validate_cloth_segment(...)`` structural & solver invariants;
* mesh-meta 42-byte cloth block & 9-byte sub-record roundtrips;
* optionally, every CLOTH segment in every installed module (1,069 on 1.5.7 baseline).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import cloth_codec as cc  # noqa: E402
import tpac_reader as tp  # noqa: E402


DEFAULT_MODULES = (
    Path(os.environ["BANNERLORD_DIR"]) / "Modules"
    if os.environ.get("BANNERLORD_DIR")
    else None
)
DEFAULT_MOD_DIR = Path(os.environ["MOD_DIR"]) if os.environ.get("MOD_DIR") else None
DEFAULT_WORK_DIR = Path(os.environ["WORK_DIR"]) if os.environ.get("WORK_DIR") else None


def _audit_single_segment(asset: tp.Asset, segment: tuple, raw: bytes, mesh: dict | None) -> dict:
    obj = cc.parse_cloth_segment(raw)
    out = cc.serialize_cloth_segment(obj)
    digest = hashlib.sha256(raw).hexdigest()
    meta_ok = True
    if mesh is not None:
        block = cc.parse_cloth_meta_block(mesh["cloth_block"])
        meta_ok = cc.serialize_cloth_meta_block(block) == mesh["cloth_block"]
        if mesh["subversion"]:
            sub9 = cc.parse_cloth_meta_sub9(mesh["sub9"])
            meta_ok = meta_ok and cc.serialize_cloth_meta_sub9(sub9) == mesh["sub9"]
    return {
        "asset": asset.name,
        "pack": asset.path.name,
        "size": len(raw),
        "layout": obj["layout"],
        "sver": segment[6],
        "C": obj["header"]["constraint_count"],
        "V": obj["header"]["vertex_count"],
        "S": obj["header"]["simulation_start_index"],
        "T": obj["header"]["triangle_count"],
        "sha256": digest,
        "roundtrip": out == raw,
        "leftover": len(obj["leftover"]),
        "meta_block": meta_ok,
        "validation_issues": cc.validate_cloth_segment(obj),
    }


def audit_tpac(pack_path: Path) -> list[dict]:
    results = []
    for asset in tp.read_package(pack_path):
        segs = tp.cloth_segments(asset)
        if not segs:
            continue
        _ver, _skel, meshes, _tail = tp.parse_mesh_meta(asset)
        for seg in segs:
            raw = tp.read_segment(asset, seg)
            mesh = next((m for m in meshes if m["mesh_id"] == seg[3]), None)
            entry = _audit_single_segment(asset, seg, raw, mesh)
            status = "OK" if entry["roundtrip"] and entry["leftover"] == 0 and entry["meta_block"] else "FAIL"
            print(
                f"[{status}] {entry['asset']:42s} {entry['size']:8d} B  "
                f"{entry['layout']} sver={entry['sver']} C={entry['C']}"
            )
            results.append(entry)
    return results


def audit_manifest(modules: Path, manifest_path: Path) -> list[dict]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    results = []
    for spec in manifest["samples"]:
        pack = modules / spec["pack"]
        asset = tp.load_asset(pack, spec["asset"])
        segment = tp.cloth_segments(asset)[spec["segment_index"]]
        raw = tp.read_segment(asset, segment)
        _ver, _skel, meshes, _tail = tp.parse_mesh_meta(asset)
        mesh = next((m for m in meshes if m["mesh_id"] == segment[3]), None)
        entry = _audit_single_segment(asset, segment, raw, mesh)
        entry["sha256_expected"] = spec["sha256"]
        status = (
            "OK"
            if entry["roundtrip"] and entry["leftover"] == 0 and entry["sha256"] == spec["sha256"]
            else "FAIL"
        )
        print(f"[{status}] {spec['asset']:42s} {entry['size']:8d} B  {entry['layout']}  C={entry['C']}")
        results.append(entry)
    return results


def audit_full(modules: Path, extra_mod_dir: Path | None = None) -> dict:
    total = matched = 0
    layouts = {"v1": 0, "v2": 0}
    issues_count = 0
    roots = sorted([p for p in modules.iterdir() if p.is_dir()], key=lambda p: p.name.lower())
    if extra_mod_dir is not None and extra_mod_dir.is_dir() and extra_mod_dir.resolve() not in {r.resolve() for r in roots}:
        roots.append(extra_mod_dir)
    for root in roots:
        for pack in sorted(root.rglob("*.tpac")):
            for asset in tp.read_package(pack):
                for segment in tp.cloth_segments(asset):
                    raw = tp.read_segment(asset, segment)
                    obj = cc.parse_cloth_segment(raw)
                    total += 1
                    layouts[obj["layout"]] += 1
                    if cc.serialize_cloth_segment(obj) == raw and not obj["leftover"]:
                        matched += 1
                    if cc.validate_cloth_segment(obj):
                        issues_count += 1
    print(f"[{'OK' if matched == total else 'FAIL'}] full corpus {matched}/{total} segments, layouts={layouts}, issues={issues_count}")
    return {"segments": total, "matched": matched, "layouts": layouts, "issues_count": issues_count}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--modules", type=Path, default=DEFAULT_MODULES,
                        help="Bannerlord Modules directory (or set BANNERLORD_DIR)")
    parser.add_argument("--mod-dir", type=Path, default=DEFAULT_MOD_DIR,
                        help="Optional mod directory to include (or set MOD_DIR)")
    parser.add_argument("--tpac", type=Path, default=None,
                        help="Inspect all CLOTH segments inside a single .tpac package")
    parser.add_argument("--manifest", type=Path, default=None,
                        help="Optional sample_manifest.json for pinned SHA256 regression checks")
    parser.add_argument("--full", action="store_true",
                        help="Scan every .tpac under --modules (and --mod-dir)")
    parser.add_argument("--out", type=Path, default=None,
                        help="Optional JSON report path (relative paths resolve under WORK_DIR if set)")
    args = parser.parse_args()

    if args.tpac is None and args.modules is None:
        parser.error("Provide --tpac, or --modules (or set BANNERLORD_DIR)")

    report: dict = {}
    ok = True

    if args.tpac is not None:
        if not args.tpac.is_file():
            print(f"TPAC not found: {args.tpac}", file=sys.stderr)
            return 2
        items = audit_tpac(args.tpac)
        report["tpac"] = {"path": str(args.tpac), "segments": items}
        ok = ok and all(r["roundtrip"] and r["leftover"] == 0 and r["meta_block"] for r in items)

    if args.manifest is not None:
        if args.modules is None:
            parser.error("--manifest requires --modules or BANNERLORD_DIR")
        selected = audit_manifest(args.modules, args.manifest)
        report["selected"] = selected
        ok = ok and all(
            r["roundtrip"] and r["leftover"] == 0 and r["meta_block"] and r["sha256"] == r["sha256_expected"]
            for r in selected
        )

    if args.full:
        if args.modules is None or not args.modules.is_dir():
            print(f"Modules directory not found: {args.modules}", file=sys.stderr)
            return 2
        full_res = audit_full(args.modules, args.mod_dir)
        report["full_scan"] = full_res
        ok = ok and (full_res["matched"] == full_res["segments"])

    if not report and args.modules is not None:
        # Default when only --modules/--mod-dir is given: scan mod_dir or modules
        full_res = audit_full(args.modules, args.mod_dir)
        report["full_scan"] = full_res
        ok = ok and (full_res["matched"] == full_res["segments"])

    if args.out:
        out_path = args.out
        if not out_path.is_absolute() and DEFAULT_WORK_DIR is not None:
            out_path = DEFAULT_WORK_DIR / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"report written to {out_path}")

    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
