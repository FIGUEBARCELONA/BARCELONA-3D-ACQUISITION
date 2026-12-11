#!/usr/bin/env python3
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import pathlib
import sqlite3
import struct
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone

OUT = pathlib.Path("data/F21_ICGC_MACOS")
REPORT = pathlib.Path("reports/F21_ICGC_MACOS")
for folder in (OUT / "lidar", OUT / "metadata", OUT / "orthophoto", REPORT):
    folder.mkdir(parents=True, exist_ok=True)

ASSETS = [
    {
        "id": "lidar_metadata",
        "category": "metadata",
        "url": "https://datacloud.ide.cat/metadades/lidar-territorial-metadades.zip",
        "path": OUT / "metadata/lidar-territorial-metadades.zip",
    },
    {
        "id": "lidar_1km_429580",
        "category": "lidar",
        "url": "https://datacloud.icgc.cat/datacloud/lidar-territorial/laz_unzip/full10km4258/lidar-territorial-v3r1-full1km429580-2021-2023.laz",
        "path": OUT / "lidar/lidar-territorial-v3r1-full1km429580-2021-2023.laz",
    },
    {
        "id": "lidar_1km_429581",
        "category": "lidar",
        "url": "https://datacloud.icgc.cat/datacloud/lidar-territorial/laz_unzip/full10km4258/lidar-territorial-v3r1-full1km429581-2021-2023.laz",
        "path": OUT / "lidar/lidar-territorial-v3r1-full1km429581-2021-2023.laz",
    },
    {
        "id": "lidar_1km_430581",
        "category": "lidar",
        "url": "https://datacloud.icgc.cat/datacloud/lidar-territorial/laz_unzip/full10km4358/lidar-territorial-v3r1-full1km430581-2021-2023.laz",
        "path": OUT / "lidar/lidar-territorial-v3r1-full1km430581-2021-2023.laz",
    },
    {
        "id": "lidar_1km_430580",
        "category": "lidar",
        "url": "https://datacloud.icgc.cat/datacloud/lidar-territorial/laz_unzip/full10km4358/lidar-territorial-v3r1-full1km430580-2021-2023.laz",
        "path": OUT / "lidar/lidar-territorial-v3r1-full1km430580-2021-2023.laz",
    },
    {
        "id": "ortho_local_metadata",
        "category": "metadata",
        "url": "https://datacloud.ide.cat/metadades/orto-local-v2r0-metadades.gpkg",
        "path": OUT / "metadata/orto-local-v2r0-metadades.gpkg",
    },
]

def sha256_file(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()

def request(url, method="HEAD", headers=None, timeout=30):
    h = {"User-Agent": "F21-ICGC-source-recovery/1.0"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, method=method, headers=h)
    return urllib.request.urlopen(req, timeout=timeout)

def probe(asset):
    result = {"id": asset["id"], "url": asset["url"], "status": "UNREACHABLE"}
    try:
        with request(asset["url"], "HEAD", timeout=25) as response:
            result.update({
                "status": "REACHABLE",
                "http_status": response.status,
                "final_url": response.geturl(),
                "content_length": response.headers.get("Content-Length"),
                "content_type": response.headers.get("Content-Type"),
                "accept_ranges": response.headers.get("Accept-Ranges"),
                "method": "HEAD",
            })
            return result
    except Exception as head_error:
        result["head_error"] = repr(head_error)
    try:
        with request(asset["url"], "GET", {"Range": "bytes=0-0"}, timeout=30) as response:
            response.read(1)
            result.update({
                "status": "REACHABLE",
                "http_status": response.status,
                "final_url": response.geturl(),
                "content_length": response.headers.get("Content-Length"),
                "content_range": response.headers.get("Content-Range"),
                "content_type": response.headers.get("Content-Type"),
                "method": "GET_RANGE",
            })
    except Exception as range_error:
        result["range_error"] = repr(range_error)
    return result

def download(asset, probe_result):
    result = {
        "id": asset["id"],
        "category": asset["category"],
        "url": asset["url"],
        "path": asset["path"].as_posix(),
        "status": "NOT_ATTEMPTED",
    }
    if probe_result.get("status") != "REACHABLE":
        result["status"] = "BLOCKED"
        result["probe"] = probe_result
        return result
    try:
        asset["path"].parent.mkdir(parents=True, exist_ok=True)
        started = time.time()
        h = hashlib.sha256()
        total = 0
        with request(asset["url"], "GET", timeout=180) as response, asset["path"].open("wb") as out:
            result["http_status"] = response.status
            result["final_url"] = response.geturl()
            result["content_type"] = response.headers.get("Content-Type")
            result["content_length_header"] = response.headers.get("Content-Length")
            while True:
                block = response.read(1024 * 1024)
                if not block:
                    break
                out.write(block)
                h.update(block)
                total += len(block)
        result.update({
            "status": "DOWNLOADED",
            "bytes": total,
            "sha256": h.hexdigest(),
            "elapsed_seconds": round(time.time() - started, 2),
        })
        if result.get("content_length_header") and int(result["content_length_header"]) != total:
            result["status"] = "SIZE_MISMATCH"
        if asset["category"] == "lidar" and result["status"] == "DOWNLOADED":
            with asset["path"].open("rb") as f:
                header = f.read(375)
            result["laz_header"] = {
                "signature": header[:4].decode("ascii", "replace"),
                "major_version": header[24] if len(header) > 24 else None,
                "minor_version": header[25] if len(header) > 25 else None,
                "header_size": struct.unpack_from("<H", header, 94)[0] if len(header) >= 96 else None,
                "point_format_raw": header[104] if len(header) > 104 else None,
                "point_format": (header[104] & 0x3F) if len(header) > 104 else None,
                "compressed": bool(header[104] & 0x80) if len(header) > 104 else None,
                "point_record_length": struct.unpack_from("<H", header, 105)[0] if len(header) >= 107 else None,
                "legacy_point_count": struct.unpack_from("<I", header, 107)[0] if len(header) >= 111 else None,
            }
            if result["laz_header"]["signature"] != "LASF" or not result["laz_header"]["compressed"]:
                result["status"] = "DOWNLOADED_HEADER_CHECK_FAILED"
        if asset["category"] == "metadata" and asset["path"].suffix == ".zip":
            with zipfile.ZipFile(asset["path"]) as zf:
                result["zip_entries"] = len(zf.namelist())
                result["zip_crc_error"] = zf.testzip()
                if result["zip_crc_error"]:
                    result["status"] = "DOWNLOADED_CRC_FAILED"
        if asset["category"] == "metadata" and asset["path"].suffix == ".gpkg":
            conn = sqlite3.connect(f"file:{asset['path'].resolve()}?mode=ro", uri=True)
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            schema = {}
            for table in tables:
                escaped = table.replace('"', '""')
                schema[table] = [r[1] for r in conn.execute(f'PRAGMA table_info("{escaped}")')]
            result["gpkg_tables"] = schema
            conn.close()
    except Exception as exc:
        result["status"] = "FAILED"
        result["error"] = repr(exc)
    return result

def main():
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        probe_results = list(pool.map(probe, ASSETS))
    probe_by_id = {x["id"]: x for x in probe_results}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        downloads = list(pool.map(lambda a: download(a, probe_by_id[a["id"]]), ASSETS))

    lidar_ok = sum(1 for x in downloads if x["id"].startswith("lidar_1km_") and x["status"] == "DOWNLOADED")
    meta_ok = sum(1 for x in downloads if x["category"] == "metadata" and x["status"] == "DOWNLOADED")
    manifest = {
        "project": "Barcelona 3D — F21 pilot",
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "runner": "GitHub-hosted macOS runner; no use of the user's local Mac",
        "bbox": {
            "crs": "EPSG:25831",
            "xmin": 429589.59657332767,
            "ymin": 4580784.473179082,
            "xmax": 430477.97575666854,
            "ymax": 4581852.874554151,
        },
        "source_series": {
            "lidar": "ICGC Territorial LiDAR v3r1 2021-2023",
            "orthophoto": "ICGC Ortofoto Local v2r0 COG",
        },
        "probes": probe_results,
        "downloads": downloads,
        "summary": {
            "lidar_tiles_expected": 4,
            "lidar_tiles_downloaded": lidar_ok,
            "metadata_files_expected": 2,
            "metadata_files_downloaded": meta_ok,
            "orthophoto_cogs_downloaded": 0,
            "runtime_import": "NOT_PERFORMED",
        },
        "status": "COMPLETE" if lidar_ok == 4 and meta_ok == 2 else "PARTIAL",
        "notes": [
            "The original LAS/LAZ and GeoPackage metadata are downloaded byte-for-byte; no conversion or reprojection is performed.",
            "The Ortofoto Local COG series is kept separate from the simultaneous 15 cm LiDAR orthophoto.",
            "Orthophoto COG tile selection is pending inspection of the original metadata GeoPackage.",
        ],
    }
    out = REPORT / "F21_ICGC_MACOS_MANIFEST.json"
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (REPORT / "F21_ICGC_MACOS_MANIFEST.sha256").write_text(
        sha256_file(out) + "  F21_ICGC_MACOS_MANIFEST.json\n", encoding="utf-8"
    )
    print("ICGC_PROBES:")
    print(json.dumps(probe_results, ensure_ascii=False, indent=2))
    print("ICGC_DOWNLOADS:")
    print(json.dumps(downloads, ensure_ascii=False, indent=2))
    print(json.dumps(manifest["summary"], ensure_ascii=False, indent=2))
    print("STATUS:", manifest["status"])

if __name__ == "__main__":
    main()
