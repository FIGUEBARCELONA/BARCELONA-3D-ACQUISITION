#!/usr/bin/env python3
# Precision contract: entity-local Float32 geometry plus orthonormal per-triangle fallback for thin source faces.
from __future__ import annotations

import array
import collections
import gc
import hashlib
import json
import math
import pathlib
import shutil
import sys
from datetime import datetime, timezone

import ezdxf
from ezdxf.math import Vec3
from ezdxf.math.triangulation import mapbox_earcut_3d
from ezdxf.render.mesh import MeshBuilder

SOURCE = pathlib.Path("sources/data/F21_CARTOBCN")
OUT = pathlib.Path("data/F21_THREEJS_GEOMETRY")
REPORT_DIR = pathlib.Path("reports/F21_THREEJS_GEOMETRY")
CONVERSION_REPORT = REPORT_DIR / "F21_LIBREDWG_CONVERSION.json"
MAIN_REPORT = REPORT_DIR / "F21_THREEJS_GEOMETRY_REPORT.json"
TOLERANCE_M = 0.001
DEGENERATE_AREA2_EPSILON = 1e-10

def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()

def as_vec3(value):
    if hasattr(value, "x") and hasattr(value, "y") and hasattr(value, "z"):
        return Vec3(float(value.x), float(value.y), float(value.z))
    return Vec3(float(value[0]), float(value[1]), float(value[2]))

def polygon_normal(points):
    if len(points) < 3:
        return None
    p0 = points[0]
    for i in range(1, len(points) - 1):
        n = (points[i] - p0).cross(points[i + 1] - p0)
        if n.magnitude > DEGENERATE_AREA2_EPSILON:
            return n.normalize()
    return None

def polygon_area2_max(points):
    if len(points) < 3:
        return 0.0
    p0 = points[0]
    return max(((points[i] - p0).cross(points[i + 1] - p0)).magnitude for i in range(1, len(points) - 1))

def planarity_error(points, normal):
    if normal is None or len(points) < 4:
        return 0.0
    p0 = points[0]
    return max(abs((p - p0).dot(normal)) for p in points)

def triangulate_face(points):
    if len(points) < 3:
        return [], 0.0, False
    normal = polygon_normal(points)
    if normal is None:
        return [], 0.0, False
    deviation = planarity_error(points, normal)
    if len(points) == 3:
        return [(points[0], points[1], points[2])], deviation, False
    if deviation <= TOLERANCE_M:
        try:
            triangles = list(mapbox_earcut_3d(points))
            return triangles, deviation, False
        except Exception:
            pass
    # Preserve every original vertex for warped faces or a failed polygon tessellation.
    # This is a deterministic fan over the source polygon, not an extrusion or reconstruction.
    triangles = [(points[0], points[i], points[i + 1]) for i in range(1, len(points) - 1)]
    return triangles, deviation, deviation > TOLERANCE_M

def write_array(path: pathlib.Path, values: array.array):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as f:
        values.tofile(f)
    return {"path": path.as_posix(), "bytes": path.stat().st_size, "sha256": sha256_file(path), "elements": len(values)}

def main():
    if sys.byteorder != "little":
        raise SystemExit("Float32 export requires a little-endian runner.")
    if not CONVERSION_REPORT.exists() or not MAIN_REPORT.exists():
        raise SystemExit("Missing LibreDWG conversion report or base topography geometry report.")
    conversion = json.loads(CONVERSION_REPORT.read_text(encoding="utf-8"))
    report = json.loads(MAIN_REPORT.read_text(encoding="utf-8"))
    report["building_meshes"] = []
    output_summary = []

    for source in conversion.get("building_sources", []):
        barrio = source["barrio"]
        dxf_path = pathlib.Path(source["normalized_dxf_path"])
        dwg_path = SOURCE / "building_3D_DWG" / f"Barri_{barrio}_MTM_DWG" / f"Barri_{barrio}_MTM_DWG.dwg"
        entry = {
            "barrio": barrio,
            "source_dwg": dwg_path.as_posix(),
            "source_dwg_sha256": sha256_file(dwg_path),
            "normalized_dxf": dxf_path.as_posix(),
            "normalized_dxf_sha256": sha256_file(dxf_path),
            "dxf_mesh_entity_count": source.get("dxf_scan", {}).get("mesh_entity_count", 0),
            "status": "PENDING",
        }
        out_dir = OUT / f"building_3d_{barrio}"
        if out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        doc = None
        try:
            doc = ezdxf.readfile(dxf_path)
            msp = doc.modelspace()
            entities = list(msp.query("MESH"))
            entry["ezdxf_version"] = ezdxf.__version__
            entry["dxf_version"] = doc.dxfversion
            entry["insunits"] = doc.header.get("$INSUNITS")
            entry["mesh_entity_count"] = len(entities)
            entry["mesh_count_matches_dxf_scan"] = len(entities) == entry["dxf_mesh_entity_count"]

            if not entities:
                entry["status"] = "NO_MESH_ENTITIES_IN_MODELSPACE"
                report["building_meshes"].append(entry)
                output_summary.append(entry)
                continue

            # Pass 1: calculate the geospatial bounds from the original MESH vertices.
            xmin = ymin = zmin = float("inf")
            xmax = ymax = zmax = float("-inf")
            layer_counts = collections.Counter()
            subdivision_histogram = collections.Counter()
            total_source_vertices = 0
            total_source_faces = 0
            for entity in entities:
                layer_counts[entity.dxf.get("layer", "0")] += 1
                subdivision = int(entity.dxf.get("subdivision_levels", 0) or 0)
                subdivision_histogram[subdivision] += 1
                total_source_vertices += len(entity.vertices)
                total_source_faces += len(entity.faces)
                for raw_vertex in entity.vertices:
                    v = as_vec3(raw_vertex)
                    x, y, z = float(v.x), float(v.y), float(v.z)
                    xmin, ymin, zmin = min(xmin, x), min(ymin, y), min(zmin, z)
                    xmax, ymax, zmax = max(xmax, x), max(ymax, y), max(zmax, z)

            if not math.isfinite(xmin) or total_source_vertices == 0:
                raise RuntimeError("MESH entities have no finite source vertices.")
            origin = ((xmin + xmax) / 2.0, (ymin + ymax) / 2.0, (zmin + zmax) / 2.0)

            positions = array.array("f")
            normals = array.array("f")
            precision_positions = array.array("f")
            precision_normals = array.array("f")
            precision_items = []
            items = []
            face_size_histogram = collections.Counter()
            total_triangles = 0
            precision_triangle_count = 0
            degenerate_triangles = 0
            degenerate_faces = 0
            degenerate_face_details = []
            untriangulable_faces = 0
            nonplanar_faces = 0
            fallback_faces = 0
            max_planarity = 0.0
            max_local_abs = 0.0
            invalid_entities = 0

            # Pass 2: tessellate each original MESH face and emit flat-shaded triangles.
            for entity_index, entity in enumerate(entities):
                try:
                    entity_source_vertices = [as_vec3(v) for v in entity.vertices]
                    if entity_source_vertices:
                        entity_bounds_min = [min(float(p.x) for p in entity_source_vertices), min(float(p.y) for p in entity_source_vertices), min(float(p.z) for p in entity_source_vertices)]
                        entity_bounds_max = [max(float(p.x) for p in entity_source_vertices), max(float(p.y) for p in entity_source_vertices), max(float(p.z) for p in entity_source_vertices)]
                        entity_origin = [(entity_bounds_min[i] + entity_bounds_max[i]) / 2.0 for i in range(3)]
                    else:
                        entity_bounds_min = list(origin)
                        entity_bounds_max = list(origin)
                        entity_origin = list(origin)
                    entity_max_local_abs = 0.0
                    builder = MeshBuilder.from_mesh(entity)
                    start_vertex = len(positions) // 3
                    precision_start_vertex = len(precision_positions) // 3
                    entity_triangles = 0
                    entity_regular_triangles = 0
                    entity_precision_triangles = 0
                    entity_max_precision_local_abs = 0.0
                    entity_faces = 0
                    entity_degenerate = 0
                    entity_nonplanar = 0
                    entity_fallback = 0
                    for face_index, face in enumerate(builder.faces_as_vertices()):
                        points = [as_vec3(p) for p in face]
                        entity_faces += 1
                        if len(points) < 3:
                            degenerate_faces += 1
                            entity_degenerate += 1
                            degenerate_face_details.append({
                                "entity_index": entity_index,
                                "handle": entity.dxf.get("handle"),
                                "face_index": face_index,
                                "layer": entity.dxf.get("layer", "0"),
                                "vertex_count": len(points),
                                "vertices_wcs": [[float(p.x), float(p.y), float(p.z)] for p in points],
                                "max_area2_m2": 0.0,
                                "reason": "SOURCE_FACE_HAS_FEWER_THAN_THREE_VERTICES",
                            })
                            continue
                        face_size_histogram[len(points)] += 1
                        triangles, deviation, was_nonplanar = triangulate_face(points)
                        max_planarity = max(max_planarity, deviation)
                        if was_nonplanar:
                            nonplanar_faces += 1
                            entity_nonplanar += 1
                        if len(points) > 3 and deviation > TOLERANCE_M:
                            fallback_faces += 1
                            entity_fallback += 1
                        poly_normal = polygon_normal(points)
                        if not triangles:
                            area2_max = polygon_area2_max(points)
                            reason = "ZERO_AREA_SOURCE_FACE" if area2_max <= DEGENERATE_AREA2_EPSILON else "SOURCE_FACE_TRIANGULATION_FAILED"
                            degenerate_faces += 1
                            entity_degenerate += 1
                            if area2_max > DEGENERATE_AREA2_EPSILON:
                                untriangulable_faces += 1
                            degenerate_face_details.append({
                                "entity_index": entity_index,
                                "handle": entity.dxf.get("handle"),
                                "face_index": face_index,
                                "layer": entity.dxf.get("layer", "0"),
                                "vertex_count": len(points),
                                "vertices_wcs": [[float(p.x), float(p.y), float(p.z)] for p in points],
                                "max_area2_m2": area2_max,
                                "reason": reason,
                            })
                            continue
                        for triangle_index, tri in enumerate(triangles):
                            a, b, c = (as_vec3(p) for p in tri)
                            cross = (b - a).cross(c - a)
                            area2 = cross.magnitude
                            if area2 <= DEGENERATE_AREA2_EPSILON:
                                degenerate_triangles += 1
                                entity_degenerate += 1
                                degenerate_face_details.append({
                                    "entity_index": entity_index,
                                    "handle": entity.dxf.get("handle"),
                                    "face_index": face_index,
                                    "triangle_index_in_face": triangle_index,
                                    "layer": entity.dxf.get("layer", "0"),
                                    "vertex_count": 3,
                                    "vertices_wcs": [[float(p.x), float(p.y), float(p.z)] for p in (a, b, c)],
                                    "max_area2_m2": area2,
                                    "reason": "ZERO_AREA_SOURCE_TRIANGLE",
                                })
                                continue
                            if poly_normal is not None and cross.dot(poly_normal) < 0:
                                b, c = c, b
                                cross = -cross
                            normal = cross.normalize()

                            triangle_local_values = []
                            triangle_local_abs = 0.0
                            for p in (a, b, c):
                                lx, ly, lz = float(p.x) - entity_origin[0], float(p.y) - entity_origin[1], float(p.z) - entity_origin[2]
                                triangle_local_abs = max(triangle_local_abs, abs(lx), abs(ly), abs(lz))
                                triangle_local_values.extend((lx, ly, lz))

                            regular_start = len(positions)
                            positions.extend(triangle_local_values)
                            normals.extend((normal.x, normal.y, normal.z) * 3)
                            fa = Vec3(*positions[regular_start:regular_start + 3])
                            fb = Vec3(*positions[regular_start + 3:regular_start + 6])
                            fc = Vec3(*positions[regular_start + 6:regular_start + 9])
                            float32_cross = (fb - fa).cross(fc - fa)
                            float32_area2 = float32_cross.magnitude
                            float32_alignment = float32_cross.dot(normal) / float32_area2 if float32_area2 > DEGENERATE_AREA2_EPSILON else -1.0

                            if float32_area2 <= DEGENERATE_AREA2_EPSILON or float32_alignment < 0.999:
                                del positions[regular_start:]
                                del normals[regular_start:]

                                edge = b - a
                                edge_length = edge.magnitude
                                if edge_length <= DEGENERATE_AREA2_EPSILON:
                                    raise RuntimeError("Cannot construct precision frame for a zero-length triangle edge.")
                                x_axis = edge.normalize()
                                y_axis = normal.cross(x_axis).normalize()
                                delta = c - a
                                local_c = (delta.dot(x_axis), delta.dot(y_axis), delta.dot(normal))
                                local_values = array.array("f", (0.0, 0.0, 0.0, edge_length, 0.0, 0.0, *local_c))
                                qa = Vec3(*local_values[0:3])
                                qb = Vec3(*local_values[3:6])
                                qc = Vec3(*local_values[6:9])
                                local_cross = (qb - qa).cross(qc - qa)
                                local_area2 = local_cross.magnitude
                                if local_area2 <= DEGENERATE_AREA2_EPSILON or local_cross.z / local_area2 < 0.999:
                                    raise RuntimeError("Per-triangle local basis cannot preserve a source triangle in Float32.")

                                precision_vertex_start = len(precision_positions) // 3
                                precision_positions.extend(local_values)
                                precision_normals.extend((0.0, 0.0, 1.0) * 3)
                                precision_local_abs = max(abs(v) for v in local_values)
                                entity_max_precision_local_abs = max(entity_max_precision_local_abs, precision_local_abs)
                                precision_items.append({
                                    "source_entity_index": entity_index,
                                    "handle": entity.dxf.get("handle"),
                                    "face_index": face_index,
                                    "triangle_index_in_face": triangle_index,
                                    "origin_float64": [float(a.x), float(a.y), float(a.z)],
                                    "basis_columns_float64": [
                                        float(x_axis.x), float(x_axis.y), float(x_axis.z),
                                        float(y_axis.x), float(y_axis.y), float(y_axis.z),
                                        float(normal.x), float(normal.y), float(normal.z),
                                    ],
                                    "start_vertex": precision_vertex_start,
                                    "vertex_count": 3,
                                    "float32_error_bound_m": precision_local_abs * (2 ** -23),
                                    "source_world_vertices": [[float(p.x), float(p.y), float(p.z)] for p in (a, b, c)],
                                })
                                precision_triangle_count += 1
                                entity_precision_triangles += 1
                            else:
                                entity_max_local_abs = max(entity_max_local_abs, triangle_local_abs)
                                entity_regular_triangles += 1
                            entity_triangles += 1
                    end_vertex = len(positions) // 3
                    precision_end_vertex = len(precision_positions) // 3
                    max_local_abs = max(max_local_abs, entity_max_local_abs, entity_max_precision_local_abs)
                    items.append({
                            "source_entity_index": entity_index,
                            "handle": entity.dxf.get("handle"),
                            "layer": entity.dxf.get("layer", "0"),
                            "color_index": entity.dxf.get("color"),
                            "true_color": entity.dxf.get("true_color"),
                            "subdivision_levels": int(entity.dxf.get("subdivision_levels", 0) or 0),
                            "start_vertex": start_vertex,
                            "vertex_count": end_vertex - start_vertex,
                            "regular_triangle_count": entity_regular_triangles,
                            "precision_start_vertex": precision_start_vertex,
                            "precision_vertex_count": precision_end_vertex - precision_start_vertex,
                            "precision_triangle_count": entity_precision_triangles,
                            "origin_float64": entity_origin,
                            "source_world_bounds": {"min": entity_bounds_min, "max": entity_bounds_max},
                            "float32_error_bound_m": entity_max_local_abs * (2 ** -23),
                            "precision_float32_error_bound_m": entity_max_precision_local_abs * (2 ** -23),
                            "triangle_count": entity_triangles,
                            "face_count": entity_faces,
                            "degenerate_count": entity_degenerate,
                            "nonplanar_face_count": entity_nonplanar,
                            "fan_fallback_face_count": entity_fallback,
                        })
                    total_triangles += entity_triangles
                except Exception as exc:
                    invalid_entities += 1
                    items.append({
                        "source_entity_index": entity_index,
                        "handle": entity.dxf.get("handle"),
                        "start_vertex": len(positions) // 3,
                        "vertex_count": 0,
                        "regular_triangle_count": 0,
                        "precision_start_vertex": len(precision_positions) // 3,
                        "precision_vertex_count": 0,
                        "precision_triangle_count": 0,
                        "triangle_count": 0,
                        "face_count": 0,
                        "degenerate_count": 0,
                        "layer": entity.dxf.get("layer", "0"),
                        "status": "ENTITY_EXPORT_FAILED",
                        "error": repr(exc),
                    })

            if total_triangles == 0 or (len(positions) == 0 and len(precision_positions) == 0):
                raise RuntimeError("No valid triangles were emitted from the source MESH faces.")
            if len(positions) != len(normals):
                raise RuntimeError("Position and normal buffer lengths differ.")
            if len(positions) % 9 != 0:
                raise RuntimeError("Non-indexed triangle buffer is not divisible by 9 floats.")

            position_file = out_dir / "positions.f32"
            normal_file = out_dir / "normals.f32"
            precision_position_file = out_dir / "precision_positions.f32"
            precision_normal_file = out_dir / "precision_normals.f32"
            precision_items_path = out_dir / "precision_items.json"
            precision_items_path.write_text(json.dumps(precision_items, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")
            buffers = {
                "positions": write_array(position_file, positions),
                "normals": write_array(normal_file, normals),
                "precision_positions": write_array(precision_position_file, precision_positions),
                "precision_normals": write_array(precision_normal_file, precision_normals),
            }
            meta = {
                "project": "Barcelona 3D — F21 pilot",
                "barrio": barrio,
                "source": {
                    "dwg_path": dwg_path.as_posix(),
                    "dwg_sha256": entry["source_dwg_sha256"],
                    "dxf_path": dxf_path.as_posix(),
                    "dxf_sha256": entry["normalized_dxf_sha256"],
                    "dwg_signature": source.get("dwg_signature"),
                    "declared_crs": "EPSG:25831",
                    "units": "metre",
                    "meters_per_unit": 1.0,
                },
                "parser": {"name": "ezdxf", "version": ezdxf.__version__, "license": "MIT"},
                "triangulation": {
                    "method": "MESH WCS vertices/faces; mapbox earcut for planar n-gons; source-vertex fan only for non-planar faces",
                    "planarity_tolerance_m": TOLERANCE_M,
                    "flat_shaded_face_normals": True,
                },
                "geospatial": {
                    "crs": "EPSG:25831",
                    "origin_float64": origin,
                    "world_bounds": {"min": [xmin, ymin, zmin], "max": [xmax, ymax, zmax]},
                    "source_local_bounds_relative_to_scene_origin": {
                        "min": [xmin - origin[0], ymin - origin[1], zmin - origin[2]],
                        "max": [xmax - origin[0], ymax - origin[1], zmax - origin[2]],
                    },
                    "local_coordinate_mode": "PER_MESH_ENTITY_ORIGIN_WITH_PER_TRIANGLE_BASIS_EXCEPTIONS",
                    "float32_error_bound_m": max_local_abs * (2 ** -23),
                },
                "source_mesh": {
                    "mesh_entity_count": len(entities),
                    "source_vertex_count": total_source_vertices,
                    "source_face_count": total_source_faces,
                    "face_size_histogram": dict(sorted(face_size_histogram.items())),
                    "layer_entity_counts": dict(sorted(layer_counts.items())),
                    "subdivision_levels_histogram": dict(sorted(subdivision_histogram.items())),
                },
                "exported_geometry": {
                    "vertex_count": (len(positions) + len(precision_positions)) // 3,
                    "regular_vertex_count": len(positions) // 3,
                    "precision_vertex_count": len(precision_positions) // 3,
                    "triangle_count": total_triangles,
                    "precision_triangle_count": precision_triangle_count,
                    "coordinate_mode": "PER_MESH_ENTITY_ORIGIN; numerically thin triangles use a per-triangle orthonormal local basis",
                    "degenerate_triangles": degenerate_triangles,
                    "degenerate_faces": degenerate_faces,
                    "degenerate_face_details": degenerate_face_details,
                    "untriangulable_faces": untriangulable_faces,
                    "nonplanar_faces": nonplanar_faces,
                    "fan_fallback_faces": fallback_faces,
                    "max_planarity_error_m": max_planarity,
                    "invalid_entities": invalid_entities,
                    "buffers": buffers,
                    "items_path": (out_dir / "mesh_items.json").as_posix(),
                    "precision_items_path": precision_items_path.as_posix(),
                    "precision_items_sha256": sha256_file(precision_items_path),
                },
            }
            items_path = out_dir / "mesh_items.json"
            items_path.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            meta["exported_geometry"]["items_sha256"] = sha256_file(items_path)
            meta_path = out_dir / "mesh_meta.json"
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            status = "MESH_BUFFERS_PREPARED"
            zero_area_faces_only = (
                degenerate_faces + degenerate_triangles == len(degenerate_face_details)
                and all(x.get("max_area2_m2", 0.0) <= DEGENERATE_AREA2_EPSILON for x in degenerate_face_details)
            )
            if subdivision_histogram.get(0, 0) != len(entities):
                status = "SUBDIVISION_PENDING"
            elif invalid_entities or nonplanar_faces or fallback_faces or untriangulable_faces:
                status = "PARTIAL_MESH_BUFFERS"
            elif degenerate_faces + degenerate_triangles and zero_area_faces_only:
                status = "MESH_BUFFERS_PREPARED_WITH_ZERO_AREA_FACES_OMITTED"
            elif degenerate_faces + degenerate_triangles:
                status = "PARTIAL_MESH_BUFFERS"
            entry.update({
                "status": status,
                "mesh_entity_count": len(entities),
                "source_vertex_count": total_source_vertices,
                "source_face_count": total_source_faces,
                "triangle_count": total_triangles,
                "vertex_count": (len(positions) + len(precision_positions)) // 3,
                "regular_vertex_count": len(positions) // 3,
                "precision_vertex_count": len(precision_positions) // 3,
                "precision_triangle_count": precision_triangle_count,
                "degenerate_triangles": degenerate_triangles,
                "degenerate_faces": degenerate_faces,
                "zero_area_faces_omitted": sum(1 for x in degenerate_face_details if x.get("max_area2_m2", 0.0) <= DEGENERATE_AREA2_EPSILON),
                "untriangulable_faces": untriangulable_faces,
                "nonplanar_faces": nonplanar_faces,
                "fan_fallback_faces": fallback_faces,
                "max_planarity_error_m": max_planarity,
                "invalid_entities": invalid_entities,
                "layer_entity_counts": dict(sorted(layer_counts.items())),
                "subdivision_levels_histogram": dict(sorted(subdivision_histogram.items())),
                "geospatial_bounds": meta["geospatial"]["world_bounds"],
                "origin_float64": origin,
                "float32_error_bound_m": meta["geospatial"]["float32_error_bound_m"],
                "buffers": buffers,
                "items_path": items_path.as_posix(),
                "precision_items_path": precision_items_path.as_posix(),
                "meta_path": meta_path.as_posix(),
            })
        except Exception as exc:
            entry["status"] = "FAILED"
            entry["error"] = repr(exc)

        report["building_meshes"].append(entry)
        output_summary.append(entry)
        if "entities" in locals():
            del entities
        if "msp" in locals():
            del msp
        if doc is not None:
            del doc
        gc.collect()

    ready_statuses = {"MESH_BUFFERS_PREPARED", "MESH_BUFFERS_PREPARED_WITH_ZERO_AREA_FACES_OMITTED"}
    ready = sum(1 for x in report["building_meshes"] if x["status"] in ready_statuses)
    zero_area_faces_omitted = sum(x.get("zero_area_faces_omitted", 0) for x in report["building_meshes"])
    lines_ready = sum(1 for x in report.get("topography_lines", []) if x.get("status") == "THREEJS_LINES_READY")
    report["pipeline"]["building_mesh_reader"] = f"ezdxf {ezdxf.__version__}"
    report["pipeline"]["building_mesh_export"] = "WCS MESH faces tessellated to non-indexed flat-shaded buffers; precision-risk triangles rebased to per-triangle orthonormal frames"
    report["conversion_summary"] = conversion.get("summary")
    report["summary"] = {
        "building_packages_expected": 4,
        "building_packages_buffers_prepared": ready,
        "zero_area_source_faces_omitted": zero_area_faces_omitted,
        "precision_triangles_rebased": sum(x.get("precision_triangle_count", 0) for x in report["building_meshes"]),
        "topography_dgn_expected": 10,
        "topography_dgn_threejs_lines_ready": lines_ready,
        "total_buffers_written": sum(
            len(x.get("buffers", {})) for x in report["building_meshes"]
        ) + sum(len(x.get("geometry", {}).get("buffers", {})) for x in report.get("topography_lines", [])),
        "three_revision": "182",
        "runtime_import": "NOT_PERFORMED",
    }
    report["status"] = "COMPLETE" if ready == 4 and lines_ready == 10 else "PARTIAL"
    MAIN_REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (REPORT_DIR / "F21_EZDXF_MESH_EXPORT.json").write_text(json.dumps({
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "ezdxf_version": ezdxf.__version__,
        "building_results": output_summary,
        "summary": report["summary"],
        "status": report["status"],
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (REPORT_DIR / "F21_EZDXF_MESH_EXPORT.sha256").write_text(
        sha256_file(REPORT_DIR / "F21_EZDXF_MESH_EXPORT.json") + "  F21_EZDXF_MESH_EXPORT.json\n",
        encoding="utf-8",
    )
    print("BUILDING_RESULTS:")
    print(json.dumps([{k: v for k, v in x.items() if k not in ("layer_entity_counts",)} for x in output_summary], ensure_ascii=False, indent=2))
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    print("STATUS:", report["status"])
    if report["status"] != "COMPLETE":
        raise SystemExit(2)

if __name__ == "__main__":
    main()
