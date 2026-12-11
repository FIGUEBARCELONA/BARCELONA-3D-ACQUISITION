#!/usr/bin/env python3
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import pathlib
import re
import time
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone

ROOT = pathlib.Path("data/F21_ICGC_WINDOWS")
REPORT = pathlib.Path("reports/F21_ICGC_WINDOWS")
ROOT.mkdir(parents=True, exist_ok=True)
REPORT.mkdir(parents=True, exist_ok=True)

BBOX = (429589.59657332767, 4580784.473179082, 430477.97575666854, 4581852.874554151)
TILES = {
    "429580": (429000, 4580000),
    "429581": (429000, 4581000),
    "430580": (430000, 4580000),
    "430581": (430000, 4581000),
}
HEADERS = {
    "User-Agent": "F21-Barcelona-3D-ICGC-Recovery/1.0",
    "Accept": "*/*",
}

manifest = {
    "project": "Barcelona 3D — F21 pilot",
    "generated_utc": datetime.now(timezone.utc).isoformat(),
    "bbox": {"crs": "EPSG:25831", "xmin": BBOX[0], "ymin": BBOX[1], "xmax": BBOX[2], "ymax": BBOX[3]},
    "source_series": {
        "lidar": "ICGC Territorial LiDAR v3r1 2021-2023",
        "orthophoto": "ICGC Ortofoto Local v2r0 COG",
    },
    "assets": [],
    "checks": [],
    "failures": [],
    "orthophoto": {"status": "PENDING", "layers": [], "candidates": [], "downloads": []},
    "notes": [
        "This Windows-hosted runner is an independent network route; it does not modify main or rewrite any source.",
        "The LiDAR v3r1 simultaneous 15 cm orthoimage is not substituted for the separate 10 cm Ortofoto Local COG series.",
        "Original downloads are preserved byte-for-byte; no reprojection or conversion is performed.",
        "No Three.js runtime import is claimed by this acquisition workflow.",
    ],
}

def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()

def download(url: str, dest: pathlib.Path, category: str, expected_ext: str | None = None) -> dict:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers=HEADERS)
    last_error = None
    for attempt in range(1, 3):
        temp = dest.with_name(dest.name + ".part")
        try:
            with urllib.request.urlopen(req, timeout=240) as response:
                status = getattr(response, "status", 200)
                if status != 200:
                    raise RuntimeError(f"HTTP {status}")
                headers = dict(response.headers.items())
                digest = hashlib.sha256()
                total = 0
                with temp.open("wb") as out:
                    while True:
                        block = response.read(1024 * 1024)
                        if not block:
                            break
                        out.write(block)
                        digest.update(block)
                        total += len(block)
                if total < 128:
                    raise RuntimeError(f"Suspiciously small response: {total} bytes")
                with temp.open("rb") as f:
                    first = f.read(512)
                if first.lstrip().lower().startswith((b"<!doctype html", b"<html")):
                    raise RuntimeError("Server returned HTML instead of the requested binary")
                temp.replace(dest)
                record = {
                    "category": category,
                    "url": url,
                    "path": str(dest),
                    "bytes": total,
                    "sha256": digest.hexdigest(),
                    "http_status": status,
                    "content_type": headers.get("Content-Type"),
                    "content_disposition": headers.get("Content-Disposition"),
                    "expected_extension": expected_ext,
                    "signature_hex": first[:16].hex(),
                    "status": "DOWNLOADED",
                }
                manifest["assets"].append(record)
                return record
        except Exception as exc:
            last_error = repr(exc)
            try:
                temp.unlink(missing_ok=True)
            except Exception:
                pass
            if attempt < 2:
                time.sleep(3 * attempt)
    failure = {"category": category, "url": url, "path": str(dest), "status": "FAILED", "error": last_error}
    manifest["failures"].append(failure)
    print("DOWNLOAD FAILED:", json.dumps(failure, ensure_ascii=False))
    return failure

tasks = [
    (
        "lidar_metadata",
        "https://datacloud.ide.cat/metadades/lidar-territorial-metadades.zip",
        ROOT / "metadata" / "lidar-territorial-metadades.zip",
        ".zip",
    ),
    (
        "ortho_local_metadata",
        "https://datacloud.ide.cat/metadades/orto-local-v2r0-metadades.gpkg",
        ROOT / "metadata" / "orto-local-v2r0-metadades.gpkg",
        ".gpkg",
    ),
]
for tile, (xmin, ymin) in TILES.items():
    parent = f"full10km{int(tile[:3]) // 10}{int(tile[3:]) // 10:02d}"
    filename = f"lidar-territorial-v3r1-full1km{tile}-2021-2023.laz"
    url = f"https://datacloud.icgc.cat/datacloud/lidar-territorial/laz_unzip/{parent}/{filename}"
    tasks.append((f"lidar_1km_{tile}", url, ROOT / "lidar" / filename, ".laz"))

with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
    results = list(pool.map(lambda item: download(item[1], item[2], item[0], item[3]), tasks))

# Validate the LiDAR metadata archive without altering its contents.
lidar_meta = ROOT / "metadata" / "lidar-territorial-metadades.zip"
if lidar_meta.exists():
    try:
        with zipfile.ZipFile(lidar_meta) as z:
            bad = z.testzip()
            if bad:
                raise RuntimeError(f"ZIP CRC failure in {bad}")
            members = []
            for info in z.infolist():
                p = pathlib.PurePosixPath(info.filename)
                if p.is_absolute() or ".." in p.parts:
                    raise RuntimeError(f"Unsafe archive path: {info.filename}")
                members.append({"name": info.filename, "bytes": info.file_size, "crc32": f"{info.CRC:08x}"})
            z.extractall(ROOT / "metadata" / "lidar-territorial-metadades")
        manifest["checks"].append({"category": "lidar_metadata", "zip_crc": "PASS", "members": members})
    except Exception as exc:
        manifest["failures"].append({"category": "lidar_metadata_validation", "error": repr(exc)})

# Read the LAZ headers; source bytes remain unchanged.
laz_reports = []
try:
    import laspy
    for tile in TILES:
        matches = list((ROOT / "lidar").glob(f"*full1km{tile}-2021-2023.laz"))
        for path in matches:
            try:
                with laspy.open(path) as reader:
                    h = reader.header
                    crs = h.parse_crs()
                    xmin, ymin = TILES[tile]
                    bounds = [float(x) for x in h.mins[:2]] + [float(x) for x in h.maxs[:2]]
                    inside_tile = (
                        bounds[0] >= xmin - 2 and bounds[1] >= ymin - 2
                        and bounds[2] <= xmin + 1002 and bounds[3] <= ymin + 1002
                    )
                    rec = {
                        "tile": tile,
                        "path": str(path),
                        "bytes": path.stat().st_size,
                        "sha256": sha256_file(path),
                        "las_version": str(h.version),
                        "point_format": str(h.point_format),
                        "point_count": int(h.point_count),
                        "mins_xyz": [float(x) for x in h.mins],
                        "maxs_xyz": [float(x) for x in h.maxs],
                        "scales": [float(x) for x in h.scales],
                        "offsets": [float(x) for x in h.offsets],
                        "crs_epsg": crs.to_epsg() if crs else None,
                        "crs_wkt": crs.to_wkt() if crs else None,
                        "bounds_within_expected_1km_tile": inside_tile,
                        "status": "HEADER_READ_OK",
                    }
                    laz_reports.append(rec)
                    manifest["checks"].append({"type": "laz_header", **rec})
            except Exception as exc:
                laz_reports.append({"tile": tile, "path": str(path), "status": "HEADER_READ_FAILED", "error": repr(exc)})
except Exception as exc:
    manifest["failures"].append({"category": "laspy_dependency_or_header_inspection", "error": repr(exc)})

(REPORT / "laz_header_report.json").write_text(json.dumps(laz_reports, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

# Query the official Ortofoto Local metadata for COGs intersecting the pilot bbox.
ortho_meta = ROOT / "metadata" / "orto-local-v2r0-metadades.gpkg"
if ortho_meta.exists():
    try:
        import pyogrio
        layers = pyogrio.list_layers(ortho_meta)
        candidates = {}
        for layer_info in layers:
            layer = str(layer_info[0])
            gdf = pyogrio.read_dataframe(ortho_meta, layer=layer, bbox=BBOX)
            rows = []
            for _, row in gdf.iterrows():
                props = {}
                for col in gdf.columns:
                    if col == getattr(gdf, "geometry", None):
                        continue
                    value = row[col]
                    if isinstance(value, str):
                        props[col] = value
                        if re.search(r"\.(tif|tiff)(?:$|[?#])", value, re.I):
                            url = value if value.startswith(("http://", "https://")) else (
                                "https://datacloud.icgc.cat/datacloud/orto-local/tif_unzip/"
                                + urllib.parse.quote(value.lstrip("/"), safe="/-_.()")
                            )
                            candidates[url] = {"layer": layer, "field": col, "filename_or_url": value}
                rows.append(props)
            manifest["orthophoto"]["layers"].append({"layer": layer, "intersecting_rows": len(rows), "sample_properties": rows[:10]})
        manifest["orthophoto"]["candidates"] = list(candidates.values())
        for i, (url, source) in enumerate(candidates.items()):
            name = pathlib.PurePosixPath(urllib.parse.urlparse(url).path).name or f"ortho_local_{i}.tif"
            result = download(url, ROOT / "orthophoto_cogs" / name, f"ortho_local_cog_{i}", pathlib.Path(name).suffix)
            manifest["orthophoto"]["downloads"].append({"source": source, "result": result})
        manifest["orthophoto"]["status"] = (
            "COGS_DOWNLOADED" if any(x["result"].get("status") == "DOWNLOADED" for x in manifest["orthophoto"]["downloads"])
            else "METADATA_RECOVERED_COG_DOWNLOAD_FAILED_OR_NO_INTERSECTIONS"
        )
    except Exception as exc:
        manifest["orthophoto"]["status"] = "METADATA_READ_FAILED"
        manifest["orthophoto"]["error"] = repr(exc)
        manifest["failures"].append({"category": "ortho_metadata_query", "error": repr(exc)})

# Re-hash every completed original after inspection.
for asset in manifest["assets"]:
    path = pathlib.Path(asset["path"])
    asset["exists_after_inspection"] = path.exists()
    if path.exists():
        asset["final_bytes"] = path.stat().st_size
        asset["final_sha256"] = sha256_file(path)

downloaded_laz = sum(
    1 for a in manifest["assets"]
    if a["category"].startswith("lidar_1km_") and a.get("status") == "DOWNLOADED"
)
downloaded_meta = sum(
    1 for a in manifest["assets"]
    if a["category"] in ("lidar_metadata", "ortho_local_metadata") and a.get("status") == "DOWNLOADED"
)
cog_count = sum(
    1 for a in manifest["assets"]
    if a["category"].startswith("ortho_local_cog_") and a.get("status") == "DOWNLOADED"
)
manifest["summary"] = {
    "lidar_tiles_expected": 4,
    "lidar_tiles_downloaded": downloaded_laz,
    "metadata_files_expected": 2,
    "metadata_files_downloaded": downloaded_meta,
    "orthophoto_cogs_downloaded": cog_count,
    "asset_records": len(manifest["assets"]),
    "failed_downloads": sum(1 for a in manifest["assets"] if a.get("status") == "FAILED"),
    "laz_headers_read_ok": sum(1 for r in laz_reports if r.get("status") == "HEADER_READ_OK"),
    "orthophoto_status": manifest["orthophoto"]["status"],
    "runtime_import_status": "NOT_PERFORMED_RUNTIME_PATH_NOT_ESTABLISHED",
}
manifest["status"] = (
    "COMPLETE"
    if downloaded_laz == 4 and downloaded_meta == 2 and cog_count > 0
    and not manifest["failures"]
    and all(r.get("status") == "HEADER_READ_OK" and r.get("crs_epsg") == 25831 for r in laz_reports)
    else "PARTIAL"
)
(REPORT / "F21_ICGC_WINDOWS_MANIFEST.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
(REPORT / "F21_ICGC_WINDOWS_MANIFEST.sha256").write_text(
    sha256_file(REPORT / "F21_ICGC_WINDOWS_MANIFEST.json") + "  F21_ICGC_WINDOWS_MANIFEST.json\n",
    encoding="utf-8",
)
print(json.dumps(manifest["summary"], ensure_ascii=False, indent=2))
print("OVERALL:", manifest["status"])
if manifest["status"] != "COMPLETE":
    raise SystemExit(2)
