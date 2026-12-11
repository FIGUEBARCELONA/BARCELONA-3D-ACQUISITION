#!/usr/bin/env python3
from __future__ import annotations

import collections
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import urllib.request
import zipfile
from datetime import datetime, timezone

ROOT = pathlib.Path("sources")
TOOLS = pathlib.Path("tools/F21_LIBREDWG_015")
WORK = pathlib.Path("work/F21_LIBREDWG")
REPORT = pathlib.Path("reports/F21_THREEJS_GEOMETRY")
WORK.mkdir(parents=True, exist_ok=True)
REPORT.mkdir(parents=True, exist_ok=True)
TOOLS.mkdir(parents=True, exist_ok=True)

LIBREDWG_URL = "https://github.com/LibreDWG/libredwg/releases/download/0.15/libredwg-0.15-win64.zip"
LIBREDWG_SHA256 = "d1470a554df855d6adc6423e6e6dc564ff1ac64506d552c34816ce6b454e23da"
SOURCE_MANIFEST = ROOT / "reports/F21_CARTOBCN/F21_CARTOBCN_MANIFEST.json"

def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()

def safe_extract(zf: zipfile.ZipFile, dest: pathlib.Path):
    for info in zf.infolist():
        target = (dest / info.filename).resolve()
        if dest.resolve() not in target.parents and target != dest.resolve():
            raise RuntimeError(f"Unsafe archive path: {info.filename}")
    zf.extractall(dest)

def normalize_dxf(src: pathlib.Path, dest: pathlib.Path):
    endings = {"crcrlf": 0, "crlf": 0, "lf": 0}
    total_in = 0
    total_out = 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as fin, dest.open("wb") as fout:
        for line in fin:
            total_in += len(line)
            if line.endswith(b"\r\r\n"):
                endings["crcrlf"] += 1
            elif line.endswith(b"\r\n"):
                endings["crlf"] += 1
            elif line.endswith(b"\n"):
                endings["lf"] += 1
            clean = line.rstrip(b"\r\n") + b"\n"
            fout.write(clean)
            total_out += len(clean)
    return {"input_bytes": total_in, "output_bytes": total_out, "line_endings": endings}

def scan_dxf_entities(path: pathlib.Path):
    sections = []
    counts = collections.Counter()
    current_section = None
    first_entities = []
    with path.open("rb") as f:
        while True:
            code_line = f.readline()
            if not code_line:
                break
            value_line = f.readline()
            if not value_line:
                break
            code = code_line.strip()
            value = value_line.strip()
            if code == b"0" and value == b"SECTION":
                next_code = f.readline()
                next_value = f.readline()
                if not next_code or not next_value:
                    break
                if next_code.strip() == b"2":
                    current_section = next_value.strip().decode("ascii", "replace")
                    sections.append(current_section)
                continue
            if code == b"0" and value == b"ENDSEC":
                current_section = None
                continue
            if code == b"0" and value == b"EOF":
                break
            if current_section == "ENTITIES" and code == b"0":
                name = value.decode("ascii", "replace")
                counts[name] += 1
                if len(first_entities) < 30:
                    first_entities.append(name)
    return {
        "sections": sections,
        "entity_count": sum(counts.values()),
        "mesh_entity_count": counts.get("MESH", 0),
        "entity_type_counts": dict(sorted(counts.items())),
        "first_entity_types": first_entities,
    }

def main():
    if not SOURCE_MANIFEST.exists():
        raise SystemExit(f"Missing source manifest: {SOURCE_MANIFEST}")
    source_manifest = json.loads(SOURCE_MANIFEST.read_text(encoding="utf-8"))
    archive_paths = [
        ROOT / "data/F21_CARTOBCN/building_3D_DWG" / f"Barri_{n}_MTM_DWG.zip"
        for n in ("01", "08", "09", "10")
    ]
    for p in archive_paths:
        if not p.exists():
            raise SystemExit(f"Missing building source archive: {p}")

    binary_zip = TOOLS / "libredwg-0.15-win64.zip"
    if not binary_zip.exists():
        req = urllib.request.Request(LIBREDWG_URL, headers={"User-Agent":"F21-LibreDWG-Validation/1.0"})
        with urllib.request.urlopen(req, timeout=180) as response, binary_zip.open("wb") as out:
            shutil.copyfileobj(response, out)
    binary_sha = sha256_file(binary_zip)
    if binary_sha != LIBREDWG_SHA256:
        raise SystemExit(f"LibreDWG release SHA256 mismatch: {binary_sha}")

    extract_dir = TOOLS / "dist"
    if not extract_dir.exists():
        extract_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(binary_zip) as zf:
            bad = zf.testzip()
            if bad:
                raise RuntimeError(f"LibreDWG binary ZIP CRC failure: {bad}")
            safe_extract(zf, extract_dir)

    executables = list(extract_dir.rglob("dwgread.exe"))
    if not executables:
        raise SystemExit("dwgread.exe not found in verified LibreDWG release ZIP")
    exe = executables[0].resolve()
    env = os.environ.copy()
    env["PATH"] = str(exe.parent) + os.pathsep + env.get("PATH", "")

    version = subprocess.run([str(exe), "--version"], cwd=exe.parent, env=env, capture_output=True, text=True, timeout=60)
    if version.returncode != 0:
        raise SystemExit(f"LibreDWG dwgread --version failed: {version.stderr[-4000:]}")

    results = []
    for barrio in ("01", "08", "09", "10"):
        folder = ROOT / "data/F21_CARTOBCN/building_3D_DWG" / f"Barri_{barrio}_MTM_DWG"
        candidates = list(folder.glob("*.dwg"))
        if len(candidates) != 1:
            results.append({"barrio": barrio, "status": "SOURCE_FILE_CARDINALITY_ERROR", "files": [str(p) for p in candidates]})
            continue
        source = candidates[0].resolve()
        raw_dxf = (WORK / f"Barri_{barrio}_MTM_DWG.raw.dxf").resolve()
        normalized_dxf = (WORK / f"Barri_{barrio}_MTM_DWG.normalized.dxf").resolve()
        cmd = [str(exe), "-O", "DXF", "-o", str(raw_dxf), str(source)]
        proc = subprocess.run(cmd, cwd=exe.parent, env=env, capture_output=True, text=True, timeout=900)
        result = {
            "barrio": barrio,
            "source_dwg": str(source),
            "source_bytes": source.stat().st_size,
            "source_sha256": sha256_file(source),
            "dwg_signature": source.open("rb").read(6).decode("ascii", "replace"),
            "command": ["dwgread", "-O", "DXF", "-o", str(raw_dxf), str(source)],
            "returncode": proc.returncode,
            "stdout_tail": proc.stdout[-6000:],
            "stderr_tail": proc.stderr[-12000:],
            "raw_dxf_path": str(raw_dxf),
            "raw_dxf_exists": raw_dxf.exists(),
            "status": "CONVERSION_FAILED",
        }
        if raw_dxf.exists():
            result["raw_dxf_bytes"] = raw_dxf.stat().st_size
            result["raw_dxf_sha256"] = sha256_file(raw_dxf)
            with raw_dxf.open("rb") as f:
                result["raw_dxf_header"] = f.read(96).decode("ascii", "replace")
            result["normalization"] = normalize_dxf(raw_dxf, normalized_dxf)
            result["normalized_dxf_path"] = str(normalized_dxf)
            result["normalized_dxf_sha256"] = sha256_file(normalized_dxf)
            result["dxf_scan"] = scan_dxf_entities(normalized_dxf)
            if proc.returncode == 0 and result["dxf_scan"]["entity_count"] > 0:
                result["status"] = "DXF_NORMALIZED_WITH_ENTITIES"
            elif proc.returncode == 0:
                result["status"] = "DXF_NORMALIZED_NO_ENTITIES"
        results.append(result)

    manifest = {
        "project": "Barcelona 3D — F21 pilot",
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "tool": {
            "name": "GNU LibreDWG",
            "version": version.stdout.strip() or version.stderr.strip(),
            "release": "0.15",
            "license": "GPL-3.0-or-later",
            "binary_url": LIBREDWG_URL,
            "binary_sha256": binary_sha,
            "exe": str(exe),
        },
        "source_acquisition_run": 48733210965,
        "source_artifact": "F21-CartoBCN-source-recovery-20261211",
        "source_manifest_summary": source_manifest.get("summary"),
        "building_sources": results,
        "summary": {
            "building_dwgs_expected": 4,
            "building_dwgs_with_dxf_entities": sum(1 for r in results if r.get("status") == "DXF_NORMALIZED_WITH_ENTITIES"),
            "building_dwgs_with_mesh_entities": sum(1 for r in results if r.get("dxf_scan", {}).get("mesh_entity_count", 0) > 0),
            "total_dxf_entities": sum(r.get("dxf_scan", {}).get("entity_count", 0) for r in results),
            "total_dxf_mesh_entities": sum(r.get("dxf_scan", {}).get("mesh_entity_count", 0) for r in results),
            "conversion_failures": sum(1 for r in results if r.get("status") not in ("DXF_NORMALIZED_WITH_ENTITIES", "DXF_NORMALIZED_NO_ENTITIES")),
            "runtime_import": "NOT_PERFORMED",
        },
        "status": "COMPLETE" if len(results) == 4 and all(r.get("status") == "DXF_NORMALIZED_WITH_ENTITIES" for r in results) else "PARTIAL",
        "limitations": [
            "The original DWG files are never modified.",
            "Raw LibreDWG DXF output is preserved separately from the normalized derived DXF.",
            "Line endings are normalized only in the derived DXF because the Windows build emits CRCRLF.",
            "DXF entity counts and MESH counts are measured before attempting Three.js geometry construction.",
            "LibreDWG is invoked as a separate executable; it is not linked into the Three.js runtime.",
        ],
    }
    out = REPORT / "F21_LIBREDWG_CONVERSION.json"
    out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (REPORT / "F21_LIBREDWG_CONVERSION.sha256").write_text(
        sha256_file(out) + "  F21_LIBREDWG_CONVERSION.json\n", encoding="utf-8"
    )
    print(json.dumps(manifest["summary"], ensure_ascii=False, indent=2))
    print("STATUS:", manifest["status"])
    if manifest["status"] != "COMPLETE":
        raise SystemExit(2)

if __name__ == "__main__":
    main()
