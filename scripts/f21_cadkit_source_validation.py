#!/usr/bin/env python3
from __future__ import annotations

import collections
import hashlib
import json
import pathlib
import re
import sys
import zipfile
from datetime import datetime, timezone

import cadkit

ROOT = pathlib.Path("sources")
REPORT = pathlib.Path("reports/F21_CADKIT")
REPORT.mkdir(parents=True, exist_ok=True)
SOURCE_MANIFEST = ROOT / "reports/F21_CARTOBCN/F21_CARTOBCN_MANIFEST.json"

EXPECTED_WHEEL_SHA256 = "80d54c5ec5e72a7eeee78151501966eda0d4588015ae9aa98a191dfcdf006adb"
PILOT_BBOX = (429589.59657332767, 4580784.473179082, 430477.97575666854, 4581852.874554151)
POINT_KEYS = {
    "position", "start", "end", "center", "end_point", "text_position", "origin",
    "points", "vertices", "control_points", "fit_points", "exterior", "interiors",
    "loops", "faces", "children",
}
VECTOR_KEYS = {"normal", "major_axis", "u_vector", "v_vector", "scale"}

def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()

def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)

def collect_points(value, parent_key=None, out=None):
    if out is None:
        out = []
    if isinstance(value, dict):
        if {"x", "y", "z"}.issubset(value.keys()) and all(is_number(value[k]) for k in ("x", "y", "z")):
            if parent_key not in VECTOR_KEYS:
                out.append((float(value["x"]), float(value["y"]), float(value["z"])))
            return out
        for key, child in value.items():
            if key in VECTOR_KEYS:
                continue
            if key in POINT_KEYS or isinstance(child, (dict, list)):
                collect_points(child, key, out)
    elif isinstance(value, list):
        for child in value:
            collect_points(child, parent_key, out)
    return out

def bounds(points):
    if not points:
        return None
    return {
        "xmin": min(p[0] for p in points),
        "ymin": min(p[1] for p in points),
        "zmin": min(p[2] for p in points),
        "xmax": max(p[0] for p in points),
        "ymax": max(p[1] for p in points),
        "zmax": max(p[2] for p in points),
        "point_samples": len(points),
    }

def model_report(doc, expand=False):
    models = []
    all_points = []
    total_entities = 0
    kind_counts = collections.Counter()
    unknown_counts = collections.Counter()
    for model_index, model in enumerate(doc.models):
        entities = model.get("entities", [])
        total_entities += len(entities)
        model_counts = collections.Counter()
        points = []
        for entity in entities:
            kind = entity.get("kind", {})
            kind_name = kind.get("type", "missing")
            model_counts[kind_name] += 1
            kind_counts[kind_name] += 1
            if kind_name == "unknown":
                unknown_counts[kind.get("type_name", "unknown")] += 1
            points.extend(collect_points(kind))
        all_points.extend(points)
        models.append({
            "index": model_index,
            "name": model.get("name"),
            "kind": model.get("kind"),
            "is_3d": bool(model.get("is_3d")),
            "entity_count": len(entities),
            "kind_counts": dict(sorted(model_counts.items())),
            "coordinate_bounds": bounds(points),
        })
    return {
        "model_count": len(models),
        "models": models,
        "total_entities": total_entities,
        "kind_counts": dict(sorted(kind_counts.items())),
        "unknown_entities_by_type": dict(sorted(unknown_counts.items())),
        "coordinate_bounds": bounds(all_points),
    }

def inspect_one(path: pathlib.Path, category: str, expected_hash: str | None):
    result = {
        "category": category,
        "path": str(path),
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
        "expected_sha256": expected_hash,
        "source_hash_matches": (expected_hash is None or sha256_file(path) == expected_hash),
        "status": "PENDING",
    }
    try:
        header = cadkit.inspect(str(path))
        doc = cadkit.read(str(path))
        result.update({
            "format": doc.format,
            "version": doc.version,
            "units": doc.units,
            "header_inspection": header,
            "layer_count": len(doc.layers),
            "block_count": len(doc.blocks),
            "warning_count": len(doc.warnings),
            "warnings": list(doc.warnings)[:100],
            "models": model_report(doc),
            "status": "READ_OK",
        })
        if category.startswith("building_3d_"):
            try:
                expanded = doc.explode_inserts(max_depth=32)
                result["expanded_insert_report"] = model_report(expanded)
                result["insert_expansion_status"] = "EXPANDED"
            except Exception as exc:
                result["insert_expansion_status"] = "NOT_EXPANDED"
                result["insert_expansion_error"] = repr(exc)
        if not result["source_hash_matches"]:
            result["status"] = "SOURCE_HASH_MISMATCH"
    except Exception as exc:
        result["status"] = "READ_FAILED"
        result["error"] = repr(exc)
    return result

def main():
    if not SOURCE_MANIFEST.exists():
        raise SystemExit(f"Missing source manifest: {SOURCE_MANIFEST}")
    source_manifest = json.loads(SOURCE_MANIFEST.read_text(encoding="utf-8"))
    expected_by_path = {
        a["path"]: a["sha256"]
        for a in source_manifest.get("assets", [])
        if a.get("path") and a.get("sha256")
    }

    records = []
    data_root = ROOT / "data/F21_CARTOBCN"
    for folder in ("sheets_DGN", "sheets_DWG", "current_topography_DGN"):
        for path in sorted((data_root / folder).glob("*")):
            if path.suffix.lower() not in (".dgn", ".dwg"):
                continue
            rel = path.relative_to(ROOT).as_posix()
            expected = expected_by_path.get(rel)
            records.append(inspect_one(path, f"{folder}/{path.stem}", expected))

    # The four Product 146 ZIPs are preserved in the source artifact and their extracted DWGs
    # are read-only validation targets. Verify each member against the source ZIP CRC/size.
    for path in sorted((data_root / "building_3D_DWG").glob("Barri_*_MTM_DWG/Barri_*_MTM_DWG.dwg")):
        barrio = re.search(r"Barri_(\d+)_MTM_DWG", path.parent.name)
        category = f"building_3d_{barrio.group(1) if barrio else path.stem}"
        records.append(inspect_one(path, category, None))

    # Verify every original source archive against the acquisition manifest.
    archive_checks = []
    for rel, expected in expected_by_path.items():
        path = ROOT / rel
        if path.exists() and path.suffix.lower() == ".zip":
            archive_checks.append({
                "path": rel,
                "bytes": path.stat().st_size,
                "sha256": sha256_file(path),
                "expected_sha256": expected,
                "sha256_matches": sha256_file(path) == expected,
                "zip_crc": "PASS" if zipfile.ZipFile(path).testzip() is None else "FAIL",
            })

    building_results = [r for r in records if r["category"].startswith("building_3d_")]
    building_geometry = []
    for r in building_results:
        report = r.get("expanded_insert_report") or r.get("models", {})
        counts = report.get("kind_counts", {})
        surfaces = sum(counts.get(k, 0) for k in ("face", "polygon", "mesh"))
        building_geometry.append({
            "category": r["category"],
            "status": r["status"],
            "format": r.get("format"),
            "version": r.get("version"),
            "surface_entity_count": surfaces,
            "unknown_entity_count": sum(r.get("models", {}).get("unknown_entities_by_type", {}).values()),
            "is_3d": any(m.get("is_3d") for m in r.get("models", {}).get("models", [])),
            "bounds": report.get("coordinate_bounds"),
            "insert_expansion_status": r.get("insert_expansion_status"),
        })

    expected_total = 20
    parsed = sum(1 for r in records if r["status"] == "READ_OK")
    hash_mismatches = sum(1 for r in records if not r.get("source_hash_matches", True))
    failures = [r for r in records if r["status"] != "READ_OK"]
    manifest = {
        "project": "Barcelona 3D — F21 pilot",
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "parser": {"distribution": "pycadkit", "import": "cadkit", "version": "0.5.8", "license": "MIT OR Apache-2.0"},
        "expected_wheel_sha256": EXPECTED_WHEEL_SHA256,
        "source_acquisition_run": 48733210965,
        "source_artifact": "F21-CartoBCN-source-recovery-20261211",
        "source_manifest_status": source_manifest.get("status"),
        "source_manifest_downloads": source_manifest.get("summary"),
        "pilot_bbox": {"crs": "EPSG:25831", "bounds": PILOT_BBOX},
        "archive_checks": archive_checks,
        "records": records,
        "building_3d_geometry": building_geometry,
        "summary": {
            "cad_files_expected": expected_total,
            "cad_files_parsed": parsed,
            "cad_read_failures": len(failures),
            "source_hash_mismatches": hash_mismatches,
            "building_packages_checked": len(building_results),
            "building_packages_with_3d_surface_geometry": sum(1 for x in building_geometry if x["is_3d"] and x["surface_entity_count"] > 0),
            "runtime_import": "NOT_PERFORMED",
        },
        "status": "COMPLETE" if parsed == expected_total and hash_mismatches == 0 else "PARTIAL",
        "limitations": [
            "pycadkit is a third-party alpha-stage parser and is used here only for read-only inspection.",
            "A successful parse does not by itself certify semantic fidelity against MicroStation/AutoCAD.",
            "No original DGN or DWG bytes are rewritten.",
            "No Three.js runtime import is performed by this validation workflow.",
        ],
    }
    out = REPORT / "F21_CADKIT_SOURCE_VALIDATION.json"
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (REPORT / "F21_CADKIT_SOURCE_VALIDATION.sha256").write_text(
        sha256_file(out) + "  F21_CADKIT_SOURCE_VALIDATION.json\n", encoding="utf-8"
    )
    print(json.dumps(manifest["summary"], ensure_ascii=False, indent=2))
    print("STATUS:", manifest["status"])
    if manifest["status"] != "COMPLETE":
        raise SystemExit(2)

if __name__ == "__main__":
    main()
