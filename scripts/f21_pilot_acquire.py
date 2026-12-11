#!/usr/bin/env python3
"""Recover original F21 source datasets and produce a byte/CRS/coverage manifest.

This script preserves source files verbatim. It does not modify or reproject originals.
"""
from __future__ import annotations
import csv
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone

ROOT = pathlib.Path("data/F21")
REPORT = pathlib.Path("reports/F21")
ROOT.mkdir(parents=True, exist_ok=True)
REPORT.mkdir(parents=True, exist_ok=True)

BBOX = {
    "crs": "EPSG:25831",
    "xmin": 429589.59657332767,
    "ymin": 4580784.473179082,
    "xmax": 430477.97575666854,
    "ymax": 4581852.874554151,
}
SHEETS = ["O17D", "O18B", "O18D", "P17C", "P18A", "P18C"]
NEIGHBOURHOODS = {
    "10": "Sant_Antoni",
    "01": "el_Raval",
    "08": "Antiga_Esquerra_Eixample",
    "09": "Nova_Esquerra_Eixample",
}
LIDAR_TILES = {
    "429580": (429000, 430000, 4580000, 4581000),
    "429581": (429000, 430000, 4581000, 4582000),
    "430580": (430000, 431000, 4580000, 4581000),
    "430581": (430000, 431000, 4581000, 4582000),
}
BASE_HEADERS = {
    "User-Agent": "F21-Barcelona-3D-source-recovery/1.0",
    "Accept": "*/*",
}

manifest = {
    "project": "Barcelona 3D — F21 pilot",
    "generated_utc": datetime.now(timezone.utc).isoformat(),
    "bbox": BBOX,
    "status": "RUNNING",
    "assets": [],
    "checks": [],
    "failures": [],
    "orthophoto": {"status": "PENDING", "metadata": None, "intersecting_features": [], "downloads": []},
    "notes": [
        "Original downloads are preserved byte-for-byte; no source is reprojected or rewritten.",
        "The 6 product-69 sheet downloads and the 4 current product-93 neighbourhood topographic DGN files are separate distributions.",
        "The 4 product-146 building DWG packages are separate from the topographic DGN source.",
        "No engine import is claimed by this acquisition workflow."
    ],
}

def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

def download(url: str, dest: pathlib.Path, category: str, expected_ext: str | None = None) -> dict:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers=BASE_HEADERS)
    last_error = None
    for attempt in range(1, 5):
        try:
            with urllib.request.urlopen(req, timeout=300) as response:
                status = getattr(response, "status", 200)
                if status != 200:
                    raise RuntimeError(f"HTTP {status}")
                headers = dict(response.headers.items())
                temp = dest.with_name(dest.name + ".part")
                h = hashlib.sha256()
                total = 0
                with temp.open("wb") as out:
                    while True:
                        block = response.read(1024 * 1024)
                        if not block:
                            break
                        out.write(block)
                        h.update(block)
                        total += len(block)
                if total < 128:
                    raise RuntimeError(f"Suspiciously small response: {total} bytes")
                head = temp.read_bytes()[:512]
                if head.lstrip().lower().startswith((b"<!doctype html", b"<html", b"<?xml")) and b"html" in head.lower():
                    raise RuntimeError("Server returned an HTML page instead of the requested binary")
                temp.replace(dest)
                record = {
                    "category": category,
                    "url": url,
                    "path": str(dest),
                    "bytes": total,
                    "sha256": h.hexdigest(),
                    "http_status": status,
                    "content_type": headers.get("Content-Type"),
                    "content_disposition": headers.get("Content-Disposition"),
                    "expected_extension": expected_ext,
                    "signature_hex": head[:16].hex(),
                    "download_status": "DOWNLOADED",
                }
                manifest["assets"].append(record)
                return record
        except Exception as exc:
            last_error = repr(exc)
            time.sleep(attempt * 2)
    failure = {"category": category, "url": url, "path": str(dest), "error": last_error}
    manifest["failures"].append(failure)
    print("DOWNLOAD FAILED:", json.dumps(failure, ensure_ascii=False))
    return {"download_status": "FAILED", **failure}

def extract_zip(path: pathlib.Path, dest: pathlib.Path, category: str) -> dict:
    try:
        if not zipfile.is_zipfile(path):
            raise RuntimeError("Downloaded file is not a ZIP archive")
        with zipfile.ZipFile(path) as z:
            bad = z.testzip()
            if bad:
                raise RuntimeError(f"ZIP CRC failure in {bad}")
            members = []
            for info in z.infolist():
                # Prevent path traversal; preserve the archive but only extract safe members.
                p = pathlib.PurePosixPath(info.filename)
                if p.is_absolute() or ".." in p.parts:
                    raise RuntimeError(f"Unsafe archive member path: {info.filename}")
                members.append({"name": info.filename, "bytes": info.file_size, "crc32": f"{info.CRC:08x}"})
            z.extractall(dest)
        result = {"category": category, "archive": str(path), "extracted_to": str(dest), "members": members, "crc": "PASS"}
        manifest["checks"].append(result)
        return result
    except Exception as exc:
        result = {"category": category, "archive": str(path), "status": "FAILED", "error": repr(exc)}
        manifest["failures"].append(result)
        return result

def run(cmd: list[str], timeout: int = 180) -> dict:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return {"command": cmd, "returncode": p.returncode, "stdout": p.stdout[-12000:], "stderr": p.stderr[-12000:]}
    except Exception as exc:
        return {"command": cmd, "error": repr(exc)}

def inspect_dgn(path: pathlib.Path) -> dict:
    out = {"path": str(path), "sha256": sha256_file(path), "bytes": path.stat().st_size}
    try:
        import ezdgn
        doc = ezdgn.read_v8(str(path))
        models = []
        all_xy = []
        for model in doc.models:
            counts = {}
            model_points = []
            for entity in model.entities:
                kind = str(entity.dxftype())
                level = str(getattr(entity, "level", ""))
                key = f"{level}:{kind}"
                counts[key] = counts.get(key, 0) + 1
                data = getattr(entity, "data", None)
                if data is None:
                    continue
                for attr in ("vertices", "points", "coordinates"):
                    if not hasattr(data, attr):
                        continue
                    values = getattr(data, attr)
                    try:
                        if callable(values):
                            values = values()
                        for v in values:
                            q = getattr(v, "master", None)
                            if q is not None and len(q) >= 2:
                                xy = (float(q[0]), float(q[1]))
                            elif isinstance(v, (tuple, list)) and len(v) >= 2:
                                xy = (float(v[0]), float(v[1]))
                            else:
                                continue
                            if all(map(lambda z: abs(z) < 1e10, xy)):
                                model_points.append(xy)
                    except Exception:
                        pass
            if model_points:
                xs = [p[0] for p in model_points]
                ys = [p[1] for p in model_points]
                bounds = [min(xs), min(ys), max(xs), max(ys)]
                all_xy.extend(model_points)
            else:
                bounds = None
            models.append({
                "name": str(getattr(getattr(model, "metadata", None), "name", "")),
                "dimension": str(getattr(getattr(model, "metadata", None), "dimension", "")),
                "master_unit": str(getattr(getattr(model, "metadata", None), "master_unit", "")),
                "entity_count": len(model.entities),
                "entity_counts_by_level_and_type": counts,
                "coordinate_bounds_xy": bounds,
                "coordinate_points_sampled": len(model_points),
            })
        out.update({"reader": "ezdgn 0.3.0", "status": "READ_OK", "models": models})
        if all_xy:
            xs = [p[0] for p in all_xy]
            ys = [p[1] for p in all_xy]
            out["all_models_bounds_xy"] = [min(xs), min(ys), max(xs), max(ys)]
        else:
            out["coordinate_bounds_status"] = "NO_MASTER_COORDINATES_EXTRACTED"
    except Exception as exc:
        out.update({"reader": "ezdgn 0.3.0", "status": "READ_FAILED_OR_UNSUPPORTED", "error": repr(exc)})
    return out

# 1) Six 1:1000 topographic map sheets, product 69, both native CAD distributions.
sheet_dir = ROOT / "topographic_sheets"
for code in SHEETS:
    download(
        f"https://w20.bcn.cat/CartoBCN/getFile.ashx?prod=69.{code}.15",
        sheet_dir / "DGN" / f"{code}_Topografic_ETRS89.dgn",
        f"topographic_sheet_dgn_{code}", ".dgn"
    )
    download(
        f"https://w20.bcn.cat/CartoBCN/getFile.ashx?prod=69.{code}.18",
        sheet_dir / "DWG" / f"{code}_Topografic_ETRS89.dwg",
        f"topographic_sheet_dwg_{code}", ".dwg"
    )

# 2) Current municipal topographic 1:1000 DGN, distributed by the 4 actual intersecting neighbourhoods.
for code, label in NEIGHBOURHOODS.items():
    download(
        f"https://w20.bcn.cat/CartoBCN/getFile.ashx?prod=93.{code}.1",
        ROOT / "current_topography_by_neighbourhood" / f"{code}_{label}_Topo1000.dgn",
        f"current_topography_neighbourhood_{code}", ".dgn"
    )

# 3) Four 3D building-model DWG packages, product 146.
for code, label in NEIGHBOURHOODS.items():
    archive = ROOT / "buildings_3d" / f"Barri_{code}_MTM_DWG.zip"
    record = download(
        f"https://w20.bcn.cat/CartoBCN/getFile.ashx?prod=146.{code}.47",
        archive,
        f"building_3d_dwg_{code}", ".zip"
    )
    if record.get("download_status") == "DOWNLOADED":
        extract_zip(archive, archive.parent / f"Barri_{code}_MTM_DWG", f"building_3d_dwg_{code}")

# 4) Four 1 km LiDAR LAZ tiles; tile IDs are the lower-left UTM kilometre indices.
lidar_meta = download(
    "https://datacloud.ide.cat/metadades/lidar-territorial-metadades.zip",
    ROOT / "metadata" / "lidar-territorial-metadades.zip",
    "lidar_tile_metadata", ".zip"
)
if lidar_meta.get("download_status") == "DOWNLOADED":
    extract_zip(ROOT / "metadata" / "lidar-territorial-metadades.zip",
                ROOT / "metadata" / "lidar-territorial-metadades",
                "lidar_tile_metadata")
for tile, bounds in LIDAR_TILES.items():
    e_block = int(tile[:3]) // 10
    n_block = int(tile[3:]) // 10
    parent = f"full10km{e_block}{n_block:02d}"
    url = (
        "https://datacloud.icgc.cat/datacloud/lidar-territorial/laz_unzip/"
        f"{parent}/lidar-territorial-v3r1-full1km{tile}-2021-2023.laz"
    )
    download(url, ROOT / "lidar" / f"lidar-territorial-v3r1-full1km{tile}-2021-2023.laz",
             f"lidar_1km_{tile}", ".laz")

# 5) Local orthophoto metadata and exact source-file lookup.
ortho_meta = download(
    "https://datacloud.ide.cat/metadades/orto-local-v2r0-metadades.gpkg",
    ROOT / "metadata" / "orto-local-v2r0-metadades.gpkg",
    "ortho_local_metadata", ".gpkg"
)
if ortho_meta.get("download_status") == "DOWNLOADED":
    gpkg = ROOT / "metadata" / "orto-local-v2r0-metadades.gpkg"
    info = run(["ogrinfo", "-ro", "-so", str(gpkg)], timeout=120)
    manifest["orthophoto"]["ogrinfo"] = info
    layer_names = re.findall(r"^\s*\d+:\s*([^\s(]+)", info.get("stdout", ""), re.M)
    features = []
    for layer in layer_names:
        gj = REPORT / f"ortho_metadata_{re.sub(r'[^A-Za-z0-9_-]+','_',layer)}.geojson"
        conv = run([
            "ogr2ogr", "-f", "GeoJSON", str(gj), str(gpkg), layer,
            "-spat", str(BBOX["xmin"]), str(BBOX["ymin"]), str(BBOX["xmax"]), str(BBOX["ymax"]),
            "-spat_srs", "EPSG:25831", "-t_srs", "EPSG:25831"
        ], timeout=180)
        manifest["orthophoto"].setdefault("layer_queries", []).append({"layer": layer, "result": conv})
        if conv.get("returncode") == 0 and gj.exists():
            try:
                data = json.loads(gj.read_text(encoding="utf-8"))
                for feat in data.get("features", []):
                    props = feat.get("properties") or {}
                    row = {"layer": layer, "properties": props}
                    features.append(row)
            except Exception as exc:
                manifest["orthophoto"].setdefault("errors", []).append({"layer": layer, "error": repr(exc)})
    manifest["orthophoto"]["intersecting_features"] = features
    file_candidates = []
    for row in features:
        for key, value in (row.get("properties") or {}).items():
            if isinstance(value, str) and re.search(r"\.(tif|tiff|jp2|vrt)(?:$|[?#])", value, re.I):
                file_candidates.append({"layer": row["layer"], "field": key, "filename": value, "properties": row["properties"]})
    unique = {}
    for c in file_candidates:
        unique[c["filename"]] = c
    manifest["orthophoto"]["file_candidates"] = list(unique.values())
    for i, c in enumerate(unique.values()):
        filename = c["filename"].strip()
        url = "https://datacloud.icgc.cat/datacloud/orto-local/tif_unzip/" + urllib.parse.quote(filename, safe="/-_.()")
        dest_name = pathlib.PurePosixPath(filename).name or f"ortho_candidate_{i}.tif"
        rec = download(url, ROOT / "orthophoto" / dest_name, f"ortho_local_candidate_{i}", pathlib.Path(dest_name).suffix)
        manifest["orthophoto"]["downloads"].append({"candidate": c, "result": rec})
    manifest["orthophoto"]["status"] = (
        "ORIGINAL_COGS_DOWNLOADED" if any(x.get("result", {}).get("download_status") == "DOWNLOADED" for x in manifest["orthophoto"]["downloads"])
        else "METADATA_RECOVERED_COG_DOWNLOAD_NOT_RESOLVED"
    )

# 6) Inspect native DGN coordinate bounds and entity inventories.
dgn_reports = []
for path in sorted(list((ROOT / "topographic_sheets" / "DGN").glob("*.dgn")) +
                   list((ROOT / "current_topography_by_neighbourhood").glob("*.dgn"))):
    if path.exists() and path.stat().st_size > 0:
        report = inspect_dgn(path)
        dgn_reports.append(report)
        manifest["checks"].append({"type": "native_dgn_inspection", **report})
(REPORT / "dgn_coordinate_report.json").write_text(json.dumps(dgn_reports, ensure_ascii=False, indent=2) + "\n")

# 7) Inspect LAZ headers, point counts, CRS and bounds without rewriting the point clouds.
laz_reports = []
try:
    import laspy
    for path in sorted((ROOT / "lidar").glob("*.laz")):
        try:
            with laspy.open(path) as reader:
                h = reader.header
                crs = h.parse_crs()
                rec = {
                    "path": str(path),
                    "bytes": path.stat().st_size,
                    "sha256": sha256_file(path),
                    "version": str(h.version),
                    "point_format": str(h.point_format),
                    "point_count": int(h.point_count),
                    "mins": [float(x) for x in h.mins],
                    "maxs": [float(x) for x in h.maxs],
                    "scales": [float(x) for x in h.scales],
                    "offsets": [float(x) for x in h.offsets],
                    "crs_wkt": crs.to_wkt() if crs else None,
                    "crs_epsg": crs.to_epsg() if crs else None,
                    "status": "HEADER_READ_OK",
                }
                laz_reports.append(rec)
                manifest["checks"].append({"type": "laz_header", **rec})
        except Exception as exc:
            laz_reports.append({"path": str(path), "status": "HEADER_READ_FAILED", "error": repr(exc)})
except Exception as exc:
    manifest["failures"].append({"category": "laz_inspection_dependency", "error": repr(exc)})
(REPORT / "laz_header_report.json").write_text(json.dumps(laz_reports, ensure_ascii=False, indent=2) + "\n")

# 8) Inspect downloaded building DWG packages: ZIP CRC, member names, signatures, reader availability.
dwg_reader = shutil.which("dwgread")
dwg_reports = []
for archive in sorted((ROOT / "buildings_3d").glob("*.zip")):
    row = {"archive": str(archive), "bytes": archive.stat().st_size, "sha256": sha256_file(archive), "dwgread_available": bool(dwg_reader)}
    extracted = archive.parent / archive.stem
    dwgs = list(extracted.rglob("*.dwg")) if extracted.exists() else []
    row["dwg_members"] = []
    for p in dwgs:
        b = p.read_bytes()[:16]
        item = {"path": str(p), "bytes": p.stat().st_size, "sha256": sha256_file(p), "signature_hex": b.hex()}
        if dwg_reader:
            # Capture help/version only; no speculative conversion command is run.
            item["dwgread_version"] = run([dwg_reader, "--version"], timeout=30)
        row["dwg_members"].append(item)
    row["status"] = "ARCHIVE_CRC_PASS" if extracted.exists() else "ARCHIVE_NOT_EXTRACTED"
    dwg_reports.append(row)
(REPORT / "dwg_package_report.json").write_text(json.dumps(dwg_reports, ensure_ascii=False, indent=2) + "\n")

# 9) Final deterministic manifest.
for record in manifest["assets"]:
    p = pathlib.Path(record["path"])
    record["exists_after_inspection"] = p.exists()
    if p.exists():
        record["final_bytes"] = p.stat().st_size
        record["final_sha256"] = sha256_file(p)

expected_categories = (
    len(SHEETS) * 2
    + len(NEIGHBOURHOODS) * 2
    + len(LIDAR_TILES)
    + 2
)
downloaded = sum(1 for a in manifest["assets"] if a.get("download_status") == "DOWNLOADED")
failed = len(manifest["failures"])
manifest["status"] = "COMPLETE" if downloaded >= expected_categories and failed == 0 else "PARTIAL"
manifest["summary"] = {
    "expected_direct_downloads_minimum": expected_categories,
    "downloaded": downloaded,
    "failed": failed,
    "asset_records": len(manifest["assets"]),
    "lidar_tiles_expected": len(LIDAR_TILES),
    "topographic_sheet_codes": SHEETS,
    "current_topographic_neighbourhoods": NEIGHBOURHOODS,
    "building_3d_neighbourhoods": NEIGHBOURHOODS,
    "orthophoto_status": manifest["orthophoto"]["status"],
    "runtime_import_status": "NOT_PERFORMED_RUNTIME_PATH_NOT_ESTABLISHED",
}
(REPORT / "F21_SOURCE_MANIFEST.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
(REPORT / "F21_SOURCE_MANIFEST.sha256").write_text(sha256_file(REPORT / "F21_SOURCE_MANIFEST.json") + "  F21_SOURCE_MANIFEST.json\n")
print(json.dumps(manifest["summary"], ensure_ascii=False, indent=2))
print("OVERALL:", manifest["status"])
