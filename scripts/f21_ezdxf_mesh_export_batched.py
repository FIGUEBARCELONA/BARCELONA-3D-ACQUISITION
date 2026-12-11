#!/usr/bin/env python3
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
            return list(mapbox_earcut_3d(points)), deviation, False
        except Exception:
            pass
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

            # Pass 1: retain one Float64 origin and exact WCS bounds per source MESH entity.
            entity_spatial = []
            layer_counts = collections.Counter()
            subdivision_histogram = collections.Counter()
            total_source_vertices = 0
            total_source_faces = 0
            xmin = ymin = zmin = float("inf")
            xmax = ymax = zmax = float("-inf")

            for entity_index, entity in enumerate(entities):
                layer = entity.dxf.get("layer", "0")
                layer_counts[layer] += 1
                subdivision_histogram[int(entity.dxf.get("subdivision_levels", 0) or 0)] += 1
                vertices = [as_vec3(v) for v in entity.vertices]
                faces_count = len(entity.faces)
                total_source_vertices += len(vertices)
                total_source_faces += faces_count
                if not vertices:
                    raise RuntimeError(f"MESH entity {entity.dxf.get('handle')} has no source vertices.")
                exmin = min(float(v.x) for v in vertices)
                eymin = min(float(v.y) for v in vertices)
                ezmin = min(float(v.z) for v in vertices)
                exmax = max(float(v.x) for v in vertices)
                eymax = max(float(v.y) for v in vertices)
                ezmax = max(float(v.z) for v in vertices)
                eorigin = ((exmin + exmax) / 2.0, (eymin + eymax) / 2.0, (ezmin + ezmax) / 2.0)
                entity_spatial.append({
                    "origin": eorigin,
                    "min": (exmin, eymin, ezmin),
                    "max": (exmax, eymax, ezmax),
                    "face_count": faces_count,
                })
                xmin, ymin, zmin = min(xmin, exmin), min(ymin, eymin), min(zmin, ezmin)
                xmax, ymax, zmax = max(xmax, exmax), max(ymax, eymax), max(zmax, ezmax)

            if not math.isfinite(xmin) or total_source_vertices == 0:
                raise RuntimeError("MESH entities have no finite source vertices.")
            scene_origin = ((xmin + xmax) / 2.0, (ymin + ymax) / 2.0, (zmin + zmax) / 2.0)

            positions = array.array("f")
            normals = array.array("f")
            items = []
            face_size_histogram = collections.Counter()
            total_triangles = 0
            degenerate_faces = 0
            degenerate_face_details = []
            float32_collapsed_triangles = 0
            float32_collapsed_details = []
            nonplanar_faces = 0
            fallback_faces = 0
            untriangulable_faces = 0
            max_planarity = 0.0
            max_local_abs = 0.0
            invalid_entities = 0

            # Pass 2: each MESH entity has its own Float64 origin. Positions are local
            # Float32 values; normals are recomputed from those exact stored Float32 values.
            for entity_index, entity in enumerate(entities):
                spatial = entity_spatial[entity_index]
                entity_origin = spatial["origin"]
                try:
                    builder = MeshBuilder.from_mesh(entity)
                    start_vertex = len(positions) // 3
                    entity_triangles = 0
                    entity_faces = 0
                    entity_degenerate_faces = 0
                    entity_collapsed = 0
                    entity_nonplanar = 0
                    entity_fallback = 0

                    for face_index, face in enumerate(builder.faces_as_vertices()):
                        points = [as_vec3(p) for p in face]
                        entity_faces += 1
                        if len(points) < 3:
                            degenerate_faces += 1
                            entity_degenerate_faces += 1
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

                        if not triangles:
                            area2_max = polygon_area2_max(points)
                            reason = "ZERO_AREA_SOURCE_FACE" if area2_max <= DEGENERATE_AREA2_EPSILON else "SOURCE_FACE_TRIANGULATION_FAILED"
                            degenerate_faces += 1
                            entity_degenerate_faces += 1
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
                            local = [
                                (float(p.x) - entity_origin[0], float(p.y) - entity_origin[1], float(p.z) - entity_origin[2])
                                for p in (a, b, c)
                            ]
                            for lx, ly, lz in local:
                                max_local_abs = max(max_local_abs, abs(lx), abs(ly), abs(lz))
                                positions.extend((lx, ly, lz))

                            # Read back the Float32-rounded coordinates from the array itself.
                            offset = len(positions) - 9
                            ax, ay, az = positions[offset], positions[offset + 1], positions[offset + 2]
                            bx, by, bz = positions[offset + 3], positions[offset + 4], positions[offset + 5]
                            cx, cy, cz = positions[offset + 6], positions[offset + 7], positions[offset + 8]
                            abx, aby, abz = bx - ax, by - ay, bz - az
                            acx, acy, acz = cx - ax, cy - ay, cz - az
                            nx = aby * acz - abz * acy
                            ny = abz * acx - abx * acz
                            nz = abx * acy - aby * acx
                            area2 = math.sqrt(nx * nx + ny * ny + nz * nz)

                            if area2 <= DEGENERATE_AREA2_EPSILON:
                                float32_collapsed_triangles += 1
                                entity_collapsed += 1
                                normals.extend((0.0, 0.0, 0.0) * 3)
                                float32_collapsed_details.append({
                                    "entity_index": entity_index,
                                    "handle": entity.dxf.get("handle"),
                                    "face_index": face_index,
                                    "triangle_index": triangle_index,
                                    "vertices_wcs": [[float(p.x), float(p.y), float(p.z)] for p in (a, b, c)],
                                    "max_area2_after_float32_m2": area2,
                                    "reason": "TRIANGLE_COLLAPSED_AFTER_ENTITY_LOCAL_FLOAT32_ENCODING",
                                })
                            else:
                                normal = (nx / area2, ny / area2, nz / area2)
                                normals.extend(normal * 3)
                            entity_triangles += 1
                            total_triangles += 1

                    end_vertex = len(positions) // 3
                    entity_local_min = tuple(spatial["min"][i] - entity_origin[i] for i in range(3))
                    entity_local_max = tuple(spatial["max"][i] - entity_origin[i] for i in range(3))
                    entity_translation = tuple(entity_origin[i] - scene_origin[i] for i in range(3))
                    items.append({
                        "source_entity_index": entity_index,
                        "handle": entity.dxf.get("handle"),
                        "layer": entity.dxf.get("layer", "0"),
                        "color_index": entity.dxf.get("color"),
                        "true_color": entity.dxf.get("true_color"),
                        "subdivision_levels": int(entity.dxf.get("subdivision_levels", 0) or 0),
                        "start_vertex": start_vertex,
                        "vertex_count": end_vertex - start_vertex,
                        "triangle_count": entity_triangles,
                        "face_count": entity_faces,
                        "degenerate_count": entity_degenerate_faces,
                        "float32_collapsed_triangle_count": entity_collapsed,
                        "nonplanar_face_count": entity_nonplanar,
                        "fan_fallback_face_count": entity_fallback,
                        "entity_origin_float64": entity_origin,
                        "entity_origin_relative_to_scene_origin": entity_translation,
                        "entity_world_bounds": {"min": spatial["min"], "max": spatial["max"]},
                        "entity_local_bounds": {"min": entity_local_min, "max": entity_local_max},
                    })
                except Exception as exc:
                    invalid_entities += 1
                    items.append({
                        "source_entity_index": entity_index,
                        "handle": entity.dxf.get("handle"),
                        "layer": entity.dxf.get("layer", "0"),
                        "start_vertex": len(positions) // 3,
                        "vertex_count": 0,
                        "triangle_count": 0,
                        "face_count": 0,
                        "degenerate_count": 0,
                        "float32_collapsed_triangle_count": 0,
                        "entity_origin_float64": entity_origin,
                        "entity_origin_relative_to_scene_origin": tuple(entity_origin[i] - scene_origin[i] for i in range(3)),
                        "status": "ENTITY_EXPORT_FAILED",
                        "error": repr(exc),
                    })

            if total_triangles == 0 or len(positions) == 0:
                raise RuntimeError("No valid triangles were emitted from the source MESH faces.")
            if len(positions) != len(normals):
                raise RuntimeError("Position and normal buffer lengths differ.")
            if len(positions) % 9 != 0:
                raise RuntimeError("Packed local-coordinate triangle buffer is not divisible by 9 floats.")

            position_file = out_dir / "positions.f32"
            normal_file = out_dir / "normals.f32"
            buffers = {
                "positions": write_array(position_file, positions),
                "normals": write_array(normal_file, normals),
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
                    "method": "Original MESH WCS vertices/faces; mapbox earcut for planar n-gons; source-vertex fan only for non-planar faces",
                    "planarity_tolerance_m": TOLERANCE_M,
                    "flat_shaded_face_normals": True,
                    "normals_recomputed_from_stored_float32_positions": True,
                    "triangle_winding": "preserved_from_source_face_triangulation",
                },
                "geospatial": {
                    "crs": "EPSG:25831",
                    "origin_float64": scene_origin,
                    "scene_origin_float64": scene_origin,
                    "position_encoding": "PER_MESH_ENTITY_LOCAL_FLOAT32",
                    "entity_transform": "entity_origin_float64 minus scene_origin_float64",
                    "world_bounds": {"min": [xmin, ymin, zmin], "max": [xmax, ymax, zmax]},
                    "float32_error_bound_m": max_local_abs * (2 ** -23),
                    "max_entity_local_abs_m": max_local_abs,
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
                    "vertex_count": len(positions) // 3,
                    "triangle_count": total_triangles,
                    "degenerate_triangles": 0,
                    "degenerate_faces": degenerate_faces,
                    "degenerate_face_details": degenerate_face_details,
                    "float32_collapsed_triangles": float32_collapsed_triangles,
                    "float32_collapsed_details": float32_collapsed_details,
                    "nonplanar_faces": nonplanar_faces,
                    "fan_fallback_faces": fallback_faces,
                    "untriangulable_faces": untriangulable_faces,
                    "max_planarity_error_m": max_planarity,
                    "invalid_entities": invalid_entities,
                    "buffers": buffers,
                    "items_path": (out_dir / "mesh_items.json").as_posix(),
                },
            }
            items_path = out_dir / "mesh_items.json"
            items_path.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            meta["exported_geometry"]["items_sha256"] = sha256_file(items_path)
            meta_path = out_dir / "mesh_meta.json"
            meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            zero_area_faces_only = (
                degenerate_faces == len(degenerate_face_details)
                and all(x.get("max_area2_m2", 0.0) <= DEGENERATE_AREA2_EPSILON for x in degenerate_face_details)
            )
            if subdivision_histogram.get(0, 0) != len(entities):
                status = "SUBDIVISION_PENDING"
            elif invalid_entities or float32_collapsed_triangles or nonplanar_faces or fallback_faces or untriangulable_faces:
                status = "PARTIAL_MESH_BUFFERS"
            elif degenerate_faces and zero_area_faces_only:
                status = "MESH_BUFFERS_PREPARED_WITH_ZERO_AREA_FACES_OMITTED"
            elif degenerate_faces:
                status = "PARTIAL_MESH_BUFFERS"
            else:
                status = "MESH_BUFFERS_PREPARED"

            entry.update({
                "status": status,
                "mesh_entity_count": len(entities),
                "source_vertex_count": total_source_vertices,
                "source_face_count": total_source_faces,
                "triangle_count": total_triangles,
                "vertex_count": len(positions) // 3,
                "degenerate_faces": degenerate_faces,
                "zero_area_faces_omitted": sum(1 for x in degenerate_face_details if x.get("max_area2_m2", 0.0) <= DEGENERATE_AREA2_EPSILON),
                "float32_collapsed_triangles": float32_collapsed_triangles,
                "nonplanar_faces": nonplanar_faces,
                "fan_fallback_faces": fallback_faces,
                "untriangulable_faces": untriangulable_faces,
                "max_planarity_error_m": max_planarity,
                "invalid_entities": invalid_entities,
                "layer_entity_counts": dict(sorted(layer_counts.items())),
                "subdivision_levels_histogram": dict(sorted(subdivision_histogram.items())),
                "geospatial_bounds": meta["geospatial"]["world_bounds"],
                "scene_origin_float64": scene_origin,
                "float32_error_bound_m": meta["geospatial"]["float32_error_bound_m"],
                "buffers": buffers,
                "items_path": items_path.as_posix(),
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

    # Establish one shared pilot scene origin so the four building batches and all
    # ten DGN linework packages use the same local Three.js coordinate frame.
    scene_mins = []
    scene_maxs = []
    for building in report["building_meshes"]:
        bounds = building.get("geospatial_bounds")
        if bounds:
            scene_mins.append(bounds["min"])
            scene_maxs.append(bounds["max"])
    for line in report.get("topography_lines", []):
        source_path = str(line.get("source_dgn", "")).replace("\\", "/")
        if "sources/" in source_path:
            line["source_dgn"] = source_path[source_path.index("sources/"):]
        geometry = line.get("geometry", {})
        for buffer in geometry.get("buffers", {}).values():
            buffer_path = str(buffer.get("path", "")).replace("\\", "/")
            marker_path = "data/F21_THREEJS_GEOMETRY/"
            if marker_path in buffer_path:
                buffer["path"] = buffer_path[buffer_path.index(marker_path):]
        bounds = geometry.get("geospatial_bounds")
        if bounds and bounds.get("world_min") and bounds.get("world_max"):
            scene_mins.append(bounds["world_min"])
            scene_maxs.append(bounds["world_max"])
    if not scene_mins:
        raise RuntimeError("Cannot establish a shared pilot scene origin: no source bounds were reported.")
    pilot_min = [min(v[i] for v in scene_mins) for i in range(3)]
    pilot_max = [max(v[i] for v in scene_maxs) for i in range(3)]
    pilot_origin = [(pilot_min[i] + pilot_max[i]) / 2.0 for i in range(3)]
    report["pilot_scene"] = {
        "crs": "EPSG:25831",
        "units": "metre",
        "origin_float64": pilot_origin,
        "world_bounds": {"min": pilot_min, "max": pilot_max},
        "positioning": "All assets are positioned relative to this shared Float64 pilot origin.",
    }

    for building in report["building_meshes"]:
        if not building.get("meta_path") or not building.get("items_path"):
            continue
        meta_path = pathlib.Path(building["meta_path"])
        items_path = pathlib.Path(building["items_path"])
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        items = json.loads(items_path.read_text(encoding="utf-8"))
        barrio_origin = meta["geospatial"]["scene_origin_float64"]
        barrio_translation = [barrio_origin[i] - pilot_origin[i] for i in range(3)]
        for item in items:
            entity_origin = item.get("entity_origin_float64")
            if entity_origin is not None:
                item["entity_origin_relative_to_pilot_scene_origin"] = [
                    entity_origin[i] - pilot_origin[i] for i in range(3)
                ]
        items_path.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        meta["geospatial"]["pilot_scene_origin_float64"] = pilot_origin
        meta["geospatial"]["barrio_scene_translation_relative_to_pilot_scene_origin"] = barrio_translation
        meta["exported_geometry"]["items_sha256"] = sha256_file(items_path)
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        building["pilot_scene_origin_float64"] = pilot_origin
        building["barrio_scene_translation_relative_to_pilot_scene_origin"] = barrio_translation
        building["items_sha256"] = sha256_file(items_path)
        building["meta_sha256"] = sha256_file(meta_path)

    for line in report.get("topography_lines", []):
        bounds = line.get("geometry", {}).get("geospatial_bounds")
        if bounds and bounds.get("origin"):
            bounds["origin_relative_to_pilot_scene_origin"] = [
                bounds["origin"][i] - pilot_origin[i] for i in range(3)
            ]

    ready_statuses = {"MESH_BUFFERS_PREPARED", "MESH_BUFFERS_PREPARED_WITH_ZERO_AREA_FACES_OMITTED"}
    ready = sum(1 for x in report["building_meshes"] if x["status"] in ready_statuses)
    zero_area_faces_omitted = sum(x.get("zero_area_faces_omitted", 0) for x in report["building_meshes"])
    collapsed_total = sum(x.get("float32_collapsed_triangles", 0) for x in report["building_meshes"])
    lines_ready = sum(1 for x in report.get("topography_lines", []) if x.get("status") == "THREEJS_LINES_READY")
    report["pipeline"]["building_mesh_reader"] = f"ezdxf {ezdxf.__version__}"
    report["pipeline"]["building_mesh_export"] = "Per-entity Float64 origins + local Float32 positions and per-entity transforms for THREE.BatchedMesh"
    report["pipeline"]["building_mesh_batcher"] = "THREE.BatchedMesh 0.182.0"
    report["conversion_summary"] = conversion.get("summary")
    report["summary"] = {
        "building_packages_expected": 4,
        "building_packages_buffers_prepared": ready,
        "building_mesh_entities": sum(x.get("mesh_entity_count", 0) for x in report["building_meshes"]),
        "building_source_faces": sum(x.get("source_face_count", 0) for x in report["building_meshes"]),
        "building_triangles": sum(x.get("triangle_count", 0) for x in report["building_meshes"]),
        "zero_area_source_faces_omitted": zero_area_faces_omitted,
        "float32_collapsed_triangles": collapsed_total,
        "topography_dgn_expected": 10,
        "topography_dgn_threejs_lines_ready": lines_ready,
        "total_buffers_written": sum(len(x.get("buffers", {})) for x in report["building_meshes"])
            + sum(len(x.get("geometry", {}).get("buffers", {})) for x in report.get("topography_lines", [])),
        "three_revision": "182",
        "runtime_import": "NOT_PERFORMED",
    }
    report["status"] = "COMPLETE" if ready == 4 and lines_ready == 10 and collapsed_total == 0 else "PARTIAL"
    MAIN_REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (REPORT_DIR / "F21_EZDXF_BATCHED_MESH_EXPORT.json").write_text(json.dumps({
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "ezdxf_version": ezdxf.__version__,
        "building_results": output_summary,
        "summary": report["summary"],
        "status": report["status"],
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (REPORT_DIR / "F21_EZDXF_BATCHED_MESH_EXPORT.sha256").write_text(
        sha256_file(REPORT_DIR / "F21_EZDXF_BATCHED_MESH_EXPORT.json") + "  F21_EZDXF_BATCHED_MESH_EXPORT.json\n",
        encoding="utf-8",
    )
    print("BATCHED_BUILDING_RESULTS:")
    print(json.dumps(output_summary, ensure_ascii=False, indent=2))
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    print("STATUS:", report["status"])
    if report["status"] != "COMPLETE":
        raise SystemExit(2)

if __name__ == "__main__":
    main()
