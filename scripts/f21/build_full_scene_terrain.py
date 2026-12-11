#!/usr/bin/env python3
"""Build a source-backed, full-extent LiDAR terrain mesh for the F21 Three.js viewer.

Every terrain vertex is an actual ICGC class-2 ground return or class-8 model
key point. These are the two LiDAR classes required by ICGC for the 2021-2023
DTM. The script selects the nearest real return to each 2 m XY grid-cell centre,
triangulates the selected points with per-kilometre Delaunay partitions, and
rejects triangles whose longest edge exceeds the configured threshold. It never creates or
interpolates vertices.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
from pathlib import Path

import laspy
import numpy as np
from PIL import Image
from scipy.spatial import Delaunay, QhullError


TILE_PATTERN = re.compile(r"full1km(\d+)-2021-2023\.laz$", re.IGNORECASE)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def geometry_bounds(report: dict) -> tuple[dict, list[float]]:
    if report.get("status") != "COMPLETE":
        raise SystemExit("The municipal geometry report is not COMPLETE.")
    buildings = report.get("building_meshes") or []
    topography = report.get("topography_lines") or []
    if len(buildings) != 4 or len(topography) != 10:
        raise SystemExit("Expected exactly four original building packages and ten DGN layers.")

    bounds = []
    for item in buildings:
        bounds.append((item["geospatial_bounds"]["min"], item["geospatial_bounds"]["max"]))
    for item in topography:
        geo = item["geometry"]["geospatial_bounds"]
        bounds.append((geo["world_min"], geo["world_max"]))

    minimum = [min(float(b[0][axis]) for b in bounds) for axis in range(3)]
    maximum = [max(float(b[1][axis]) for b in bounds) for axis in range(3)]
    scene = {
        "xmin": minimum[0],
        "ymin": minimum[1],
        "xmax": maximum[0],
        "ymax": maximum[1],
        "zmin": minimum[2],
        "zmax": maximum[2],
    }
    origin = [(minimum[i] + maximum[i]) / 2.0 for i in range(3)]
    return scene, origin


def find_laz_files(old_root: Path, new_root: Path, expected_tiles: set[str]) -> dict[str, Path]:
    candidates = list(old_root.rglob("*.laz")) + list(new_root.rglob("*.laz"))
    found: dict[str, Path] = {}
    for path in candidates:
        match = TILE_PATTERN.search(path.name)
        if not match:
            continue
        tile = match.group(1)
        if tile in found:
            raise SystemExit(f"Duplicate original LAZ tile {tile}: {found[tile]} and {path}")
        found[tile] = path

    if set(found) != expected_tiles:
        missing = sorted(expected_tiles - set(found))
        extra = sorted(set(found) - expected_tiles)
        raise SystemExit(f"LAZ set mismatch; missing={missing}, extra={extra}")
    return found


def update_grid(
    best_distance: np.ndarray,
    best_xyz: np.ndarray,
    best_valid: np.ndarray,
    grid_width: int,
    grid_x0: float,
    grid_y0: float,
    cell_size: float,
    scene: dict,
    x: np.ndarray,
    y: np.ndarray,
    z: np.ndarray,
) -> None:
    inside = (
        (x >= scene["xmin"]) & (x <= scene["xmax"]) &
        (y >= scene["ymin"]) & (y <= scene["ymax"])
    )
    if not np.any(inside):
        return

    x = x[inside]
    y = y[inside]
    z = z[inside]
    ix = np.floor((x - grid_x0) / cell_size).astype(np.int64)
    iy = np.floor((y - grid_y0) / cell_size).astype(np.int64)
    cell_ids = iy * grid_width + ix
    centre_x = grid_x0 + (ix.astype(np.float64) + 0.5) * cell_size
    centre_y = grid_y0 + (iy.astype(np.float64) + 0.5) * cell_size
    distance = (x - centre_x) ** 2 + (y - centre_y) ** 2

    order = np.lexsort((distance, cell_ids))
    sorted_ids = cell_ids[order]
    first = np.empty(sorted_ids.shape, dtype=bool)
    first[0] = True
    first[1:] = sorted_ids[1:] != sorted_ids[:-1]
    chosen = order[first]
    chosen_ids = cell_ids[chosen]
    rows = chosen_ids // grid_width
    columns = chosen_ids % grid_width
    chosen_distance = distance[chosen]
    replace = chosen_distance < best_distance[rows, columns]
    if np.any(replace):
        rows = rows[replace]
        columns = columns[replace]
        selected = chosen[replace]
        best_distance[rows, columns] = chosen_distance[replace]
        best_xyz[rows, columns, 0] = x[selected]
        best_xyz[rows, columns, 1] = y[selected]
        best_xyz[rows, columns, 2] = z[selected]
        best_valid[rows, columns] = True


def build_mesh_tiles(
    best_xyz: np.ndarray,
    best_valid: np.ndarray,
    scene: dict,
    origin: list[float],
    out_dir: Path,
    cell_size: float,
    max_edge: float,
    halo: float,
) -> tuple[list[dict], int, int, float, dict]:
    rows, columns = np.nonzero(best_valid)
    all_xyz = best_xyz[rows, columns]
    all_x = all_xyz[:, 0]
    all_y = all_xyz[:, 1]

    x_start = math.floor(scene["xmin"] / 1000.0) * 1000
    y_start = math.floor(scene["ymin"] / 1000.0) * 1000
    x_stop = math.ceil(scene["xmax"] / 1000.0) * 1000
    y_stop = math.ceil(scene["ymax"] / 1000.0) * 1000

    mesh_dir = out_dir / "mesh_tiles"
    mesh_dir.mkdir(parents=True, exist_ok=True)
    mesh_tiles = []
    total_vertices = 0
    total_triangles = 0
    total_area = 0.0
    rejection_counts = {
        "candidate_triangles_in_core": 0,
        "candidate_triangles_including_halo": 0,
        "discarded_max_edge": 0,
        "discarded_max_edge_area_m2": 0.0,
        "max_discarded_edge_length_m": 0.0,
        "discarded_area": 0,
        "discarded_area_m2": 0.0,
        "discarded_outside_partition_core": 0,
        "accepted_triangles": 0,
        "accepted_triangle_area_m2": 0.0,
    }
    edge_limit_squared = max_edge * max_edge

    for tile_y in range(int(y_start), int(y_stop), 1000):
        for tile_x in range(int(x_start), int(x_stop), 1000):
            core = {
                "xmin": max(scene["xmin"], float(tile_x)),
                "ymin": max(scene["ymin"], float(tile_y)),
                "xmax": min(scene["xmax"], float(tile_x + 1000)),
                "ymax": min(scene["ymax"], float(tile_y + 1000)),
            }
            selected = (
                (all_x >= core["xmin"] - halo) & (all_x <= core["xmax"] + halo) &
                (all_y >= core["ymin"] - halo) & (all_y <= core["ymax"] + halo)
            )
            points_xyz = all_xyz[selected]
            if len(points_xyz) < 3:
                raise SystemExit(f"Insufficient ground returns for terrain partition E{tile_x} N{tile_y}.")
            points_xy = points_xyz[:, :2]

            try:
                triangulation = Delaunay(points_xy)
            except QhullError as exc:
                raise SystemExit(f"Delaunay failed for terrain partition E{tile_x} N{tile_y}: {exc}") from exc

            simplices = triangulation.simplices
            triangles_xy = points_xy[simplices]
            a = triangles_xy[:, 0, :]
            b = triangles_xy[:, 1, :]
            c = triangles_xy[:, 2, :]
            ab = b - a
            bc = c - b
            ca = a - c
            ab2 = np.einsum("ij,ij->i", ab, ab)
            bc2 = np.einsum("ij,ij->i", bc, bc)
            ca2 = np.einsum("ij,ij->i", ca, ca)
            max_edge2 = np.maximum(np.maximum(ab2, bc2), ca2)
            cross = ab[:, 0] * (c[:, 1] - a[:, 1]) - ab[:, 1] * (c[:, 0] - a[:, 0])
            area = np.abs(cross) * 0.5
            centroid_x = (a[:, 0] + b[:, 0] + c[:, 0]) / 3.0
            centroid_y = (a[:, 1] + b[:, 1] + c[:, 1]) / 3.0
            within_edge = max_edge2 <= edge_limit_squared
            valid_area = area > 0.02
            in_core = ((centroid_x >= core["xmin"]) & (centroid_x <= core["xmax"]) &
                       (centroid_y >= core["ymin"]) & (centroid_y <= core["ymax"]))
            keep = within_edge & valid_area & in_core
            long_edge_rejected = in_core & ~within_edge
            area_rejected = in_core & within_edge & ~valid_area
            rejection_counts["candidate_triangles_including_halo"] += int(len(simplices))
            rejection_counts["candidate_triangles_in_core"] += int(np.count_nonzero(in_core))
            rejection_counts["discarded_max_edge"] += int(np.count_nonzero(long_edge_rejected))
            rejection_counts["discarded_max_edge_area_m2"] += float(np.sum(area[long_edge_rejected]))
            if np.any(long_edge_rejected):
                rejection_counts["max_discarded_edge_length_m"] = max(
                    rejection_counts["max_discarded_edge_length_m"],
                    float(np.sqrt(np.max(max_edge2[long_edge_rejected]))),
                )
            rejection_counts["discarded_area"] += int(np.count_nonzero(area_rejected))
            rejection_counts["discarded_area_m2"] += float(np.sum(area[area_rejected]))
            rejection_counts["discarded_outside_partition_core"] += int(np.count_nonzero(~in_core))
            rejection_counts["accepted_triangles"] += int(np.count_nonzero(keep))
            rejection_counts["accepted_triangle_area_m2"] += float(np.sum(area[keep]))
            selected_triangles = simplices[keep]
            if len(selected_triangles) == 0:
                raise SystemExit(f"No supported terrain triangles for partition E{tile_x} N{tile_y}.")

            used, inverse = np.unique(selected_triangles.reshape(-1), return_inverse=True)
            used_xyz = points_xyz[used]
            local_positions = np.empty((len(used_xyz), 3), dtype="<f4")
            local_positions[:, 0] = used_xyz[:, 0] - origin[0]
            local_positions[:, 1] = used_xyz[:, 1] - origin[1]
            local_positions[:, 2] = used_xyz[:, 2] - origin[2]
            indices = inverse.astype("<u4", copy=False).reshape(-1, 3)

            tile_id = f"e{tile_x}_n{tile_y}"
            positions_name = f"{tile_id}_positions.f32"
            indices_name = f"{tile_id}_indices.u32"
            local_positions.tofile(mesh_dir / positions_name)
            indices.tofile(mesh_dir / indices_name)

            chosen_area = float(np.sum(area[keep]))
            total_area += chosen_area
            vertex_count = int(len(local_positions))
            triangle_count = int(len(indices))
            total_vertices += vertex_count
            total_triangles += triangle_count
            mesh_tiles.append({
                "id": tile_id,
                "core_bounds_epsg25831": core,
                "positions_file": f"mesh_tiles/{positions_name}",
                "indices_file": f"mesh_tiles/{indices_name}",
                "vertex_count": vertex_count,
                "triangle_count": triangle_count,
                "triangle_area_m2": chosen_area,
                "vertex_bounds_epsg25831": {
                    "xmin": float(np.min(used_xyz[:, 0])),
                    "ymin": float(np.min(used_xyz[:, 1])),
                    "zmin": float(np.min(used_xyz[:, 2])),
                    "xmax": float(np.max(used_xyz[:, 0])),
                    "ymax": float(np.max(used_xyz[:, 1])),
                    "zmax": float(np.max(used_xyz[:, 2])),
                },
            })
            print(json.dumps({
                "terrain_partition": tile_id,
                "vertices": vertex_count,
                "triangles": triangle_count,
                "area_m2": round(chosen_area, 2),
            }))

    expected_partition_count = ((int(x_stop - x_start) // 1000) *
                                (int(y_stop - y_start) // 1000))
    if len(mesh_tiles) != expected_partition_count:
        raise SystemExit(f"Expected {expected_partition_count} terrain partitions, built {len(mesh_tiles)}.")
    return mesh_tiles, total_vertices, total_triangles, total_area, rejection_counts


def build_mesh_tiles_global(
    best_xyz: np.ndarray,
    best_valid: np.ndarray,
    scene: dict,
    origin: list[float],
    out_dir: Path,
    cell_size: float,
    max_edge: float,
) -> tuple[list[dict], int, int, float, dict]:
    """Build one deterministic global Delaunay, then split accepted faces into 1 km runtime tiles."""
    rows, columns = np.nonzero(best_valid)
    all_xyz = best_xyz[rows, columns]
    if len(all_xyz) < 3:
        raise SystemExit("Insufficient source-backed ground returns for global Delaunay.")

    # Translation does not alter Delaunay topology and improves Qhull conditioning.
    points_xy = np.ascontiguousarray(
        all_xyz[:, :2] - np.asarray([scene["xmin"], scene["ymin"]], dtype=np.float64),
        dtype=np.float64,
    )
    try:
        triangulation = Delaunay(points_xy)
    except QhullError as exc:
        raise SystemExit(f"Global Delaunay failed for the full LiDAR scene: {exc}") from exc
    simplices = np.asarray(triangulation.simplices, dtype=np.int32)
    del triangulation

    x_start = math.floor(scene["xmin"] / 1000.0) * 1000
    y_start = math.floor(scene["ymin"] / 1000.0) * 1000
    x_stop = math.ceil(scene["xmax"] / 1000.0) * 1000
    y_stop = math.ceil(scene["ymax"] / 1000.0) * 1000
    tile_triangle_indices: dict[str, list[np.ndarray]] = {}
    for tile_y in range(int(y_start), int(y_stop), 1000):
        for tile_x in range(int(x_start), int(x_stop), 1000):
            tile_triangle_indices[f"e{tile_x}_n{tile_y}"] = []

    rejection_counts = {
        "candidate_triangles_in_core": 0,
        "candidate_triangles_including_halo": int(len(simplices)),
        "discarded_max_edge": 0,
        "discarded_max_edge_area_m2": 0.0,
        "max_discarded_edge_length_m": 0.0,
        "discarded_area": 0,
        "discarded_area_m2": 0.0,
        "discarded_outside_partition_core": 0,
        "accepted_triangles": 0,
        "accepted_triangle_area_m2": 0.0,
    }
    edge_limit_squared = max_edge * max_edge
    chunk_size = 250_000

    for start in range(0, len(simplices), chunk_size):
        tri_indices = simplices[start:start + chunk_size]
        tri_xy = points_xy[tri_indices]
        a, b, c = tri_xy[:, 0, :], tri_xy[:, 1, :], tri_xy[:, 2, :]
        ab, bc, ca = b - a, c - b, a - c
        ab2 = np.einsum("ij,ij->i", ab, ab)
        bc2 = np.einsum("ij,ij->i", bc, bc)
        ca2 = np.einsum("ij,ij->i", ca, ca)
        max_edge2 = np.maximum(np.maximum(ab2, bc2), ca2)
        cross = ab[:, 0] * (c[:, 1] - a[:, 1]) - ab[:, 1] * (c[:, 0] - a[:, 0])
        area = np.abs(cross) * 0.5
        centroid_x = (a[:, 0] + b[:, 0] + c[:, 0]) / 3.0 + scene["xmin"]
        centroid_y = (a[:, 1] + b[:, 1] + c[:, 1]) / 3.0 + scene["ymin"]
        in_scene = (
            (centroid_x >= scene["xmin"]) & (centroid_x <= scene["xmax"]) &
            (centroid_y >= scene["ymin"]) & (centroid_y <= scene["ymax"])
        )
        within_edge = max_edge2 <= edge_limit_squared
        valid_area = area > 0.02
        keep = in_scene & within_edge & valid_area

        long_edge_rejected = in_scene & ~within_edge
        area_rejected = in_scene & within_edge & ~valid_area
        rejection_counts["candidate_triangles_in_core"] += int(np.count_nonzero(in_scene))
        rejection_counts["discarded_max_edge"] += int(np.count_nonzero(long_edge_rejected))
        rejection_counts["discarded_max_edge_area_m2"] += float(np.sum(area[long_edge_rejected]))
        if np.any(long_edge_rejected):
            rejection_counts["max_discarded_edge_length_m"] = max(
                rejection_counts["max_discarded_edge_length_m"],
                float(np.sqrt(np.max(max_edge2[long_edge_rejected]))),
            )
        rejection_counts["discarded_area"] += int(np.count_nonzero(area_rejected))
        rejection_counts["discarded_area_m2"] += float(np.sum(area[area_rejected]))
        rejection_counts["discarded_outside_partition_core"] += int(np.count_nonzero(~in_scene))
        rejection_counts["accepted_triangles"] += int(np.count_nonzero(keep))
        rejection_counts["accepted_triangle_area_m2"] += float(np.sum(area[keep]))

        if not np.any(keep):
            continue
        kept_indices = tri_indices[keep]
        kept_x = np.floor(centroid_x[keep] / 1000.0).astype(np.int64) * 1000
        kept_y = np.floor(centroid_y[keep] / 1000.0).astype(np.int64) * 1000
        kept_x = np.clip(kept_x, x_start, x_stop - 1000)
        kept_y = np.clip(kept_y, y_start, y_stop - 1000)
        tile_pairs = np.column_stack((kept_x, kept_y))
        for tile_x, tile_y in np.unique(tile_pairs, axis=0):
            tile_id = f"e{int(tile_x)}_n{int(tile_y)}"
            if tile_id not in tile_triangle_indices:
                raise SystemExit(f"Global Delaunay produced an unassignable core tile: {tile_id}.")
            owned = (kept_x == tile_x) & (kept_y == tile_y)
            tile_triangle_indices[tile_id].append(kept_indices[owned].copy())

    mesh_dir = out_dir / "mesh_tiles"
    mesh_dir.mkdir(parents=True, exist_ok=True)
    mesh_tiles = []
    total_vertices = total_triangles = 0
    total_area = float(rejection_counts["accepted_triangle_area_m2"])

    for tile_y in range(int(y_start), int(y_stop), 1000):
        for tile_x in range(int(x_start), int(x_stop), 1000):
            core = {
                "xmin": max(scene["xmin"], float(tile_x)),
                "ymin": max(scene["ymin"], float(tile_y)),
                "xmax": min(scene["xmax"], float(tile_x + 1000)),
                "ymax": min(scene["ymax"], float(tile_y + 1000)),
            }
            tile_id = f"e{tile_x}_n{tile_y}"
            chunks = tile_triangle_indices[tile_id]
            if not chunks:
                raise SystemExit(f"No supported global-Delaunay terrain triangles for partition {tile_id}.")
            selected_triangles = np.concatenate(chunks, axis=0)
            used, inverse = np.unique(selected_triangles.reshape(-1), return_inverse=True)
            used_xyz = all_xyz[used]
            local_positions = np.empty((len(used_xyz), 3), dtype="<f4")
            local_positions[:, 0] = used_xyz[:, 0] - origin[0]
            local_positions[:, 1] = used_xyz[:, 1] - origin[1]
            local_positions[:, 2] = used_xyz[:, 2] - origin[2]
            indices = inverse.astype("<u4", copy=False).reshape(-1, 3)

            positions_name = f"{tile_id}_positions.f32"
            indices_name = f"{tile_id}_indices.u32"
            local_positions.tofile(mesh_dir / positions_name)
            indices.tofile(mesh_dir / indices_name)
            tri_xy = points_xy[selected_triangles]
            a, b, c = tri_xy[:, 0, :], tri_xy[:, 1, :], tri_xy[:, 2, :]
            cross = (b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (b[:, 1] - a[:, 1]) * (c[:, 0] - a[:, 0])
            chosen_area = float(np.abs(cross).sum() * 0.5)
            vertex_count = int(len(local_positions))
            triangle_count = int(len(indices))
            total_vertices += vertex_count
            total_triangles += triangle_count
            mesh_tiles.append({
                "id": tile_id,
                "core_bounds_epsg25831": core,
                "positions_file": f"mesh_tiles/{positions_name}",
                "indices_file": f"mesh_tiles/{indices_name}",
                "vertex_count": vertex_count,
                "triangle_count": triangle_count,
                "triangle_area_m2": chosen_area,
                "vertex_bounds_epsg25831": {
                    "xmin": float(np.min(used_xyz[:, 0])),
                    "ymin": float(np.min(used_xyz[:, 1])),
                    "xmax": float(np.max(used_xyz[:, 0])),
                    "ymax": float(np.max(used_xyz[:, 1])),
                },
            })
            del selected_triangles, used, inverse, used_xyz, local_positions, indices

    return mesh_tiles, total_vertices, total_triangles, total_area, rejection_counts


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--geometry-report", required=True, type=Path)
    parser.add_argument("--coverage-manifest", required=True, type=Path)
    parser.add_argument("--old-laz-root", required=True, type=Path)
    parser.add_argument("--new-laz-root", required=True, type=Path)
    parser.add_argument("--orthophoto-root", required=True, type=Path)
    parser.add_argument("--output-root", required=True, type=Path)
    parser.add_argument("--cell-size-m", type=float, default=2.0)
    parser.add_argument("--max-triangle-edge-m", type=float, default=5.0)
    parser.add_argument("--partition-halo-m", type=float, default=10.0)
    parser.add_argument("--triangulation-mode", choices=("global", "partitioned"), default="global")
    parser.add_argument("--point-sample-stride", type=int, default=100)
    args = parser.parse_args()

    if args.cell_size_m <= 0 or args.max_triangle_edge_m <= 0 or args.point_sample_stride < 1:
        raise SystemExit("Cell size, maximum triangle edge and point-sample stride must be positive.")

    geometry = json.loads(args.geometry_report.read_text())
    coverage = json.loads(args.coverage_manifest.read_text())
    scene, origin = geometry_bounds(geometry)
    coverage_bounds = coverage.get("geometry_scene_bounds") or {}
    for key in ("xmin", "ymin", "xmax", "ymax"):
        if abs(float(coverage_bounds.get(key, float("inf"))) - scene[key]) > 0.02:
            raise SystemExit(f"LiDAR coverage bounds disagree with municipal geometry at {key}.")
    if coverage.get("status") != "COMPLETE" or coverage.get("complete") is not True:
        raise SystemExit("The twelve-cell original LiDAR coverage manifest is not COMPLETE.")
    if coverage.get("crs") != "EPSG:25831" or coverage.get("required_tile_count") != 12:
        raise SystemExit("Expected twelve verified original ICGC LiDAR cells in EPSG:25831.")
    tiles = coverage.get("tiles") or []
    if len(tiles) != 12 or any(item.get("complete") is not True for item in tiles):
        raise SystemExit("The full-scene LiDAR manifest does not contain twelve complete tile records.")
    if any(item.get("crs_epsg_from_las") != 25831 or
           item.get("decoded_xy_bounds_match_tile") is not True for item in tiles):
        raise SystemExit("At least one LAZ tile failed its original EPSG:25831 or tile-boundary verification.")

    ortho_manifest_path = args.orthophoto_root / "F21_ORTHOPHOTO_FULL_SCENE_MANIFEST.json"
    ortho_image_path = args.orthophoto_root / "orthophoto_full_scene_50cm_runtime.jpg"
    ortho = json.loads(ortho_manifest_path.read_text())
    if ortho.get("status") != "COMPLETE" or ortho.get("crs") != "EPSG:25831":
        raise SystemExit("The full-scene ICGC orthophoto manifest is not COMPLETE in EPSG:25831.")
    ortho_scene = ortho.get("scene_bounds_exact") or {}
    for key in ("xmin", "ymin", "xmax", "ymax"):
        if abs(float(ortho_scene.get(key, float("inf"))) - scene[key]) > 0.02:
            raise SystemExit(f"Full-scene orthophoto and municipal geometry disagree at {key}.")
    if not ortho_image_path.is_file():
        raise SystemExit("Missing 50 cm/pixel full-scene ICGC runtime orthophoto.")
    expected_preview = (ortho.get("files") or {}).get(ortho_image_path.name, {}).get("sha256")
    if not expected_preview or sha256_file(ortho_image_path).lower() != str(expected_preview).lower():
        raise SystemExit("The full-scene runtime orthophoto does not match its acquisition SHA-256.")
    with Image.open(ortho_image_path) as image:
        if list(image.size) != [
            int(ortho["runtime_preview_dimensions_pixels"]["width"]),
            int(ortho["runtime_preview_dimensions_pixels"]["height"]),
        ]:
            raise SystemExit("Runtime orthophoto dimensions do not match its georeferenced manifest.")
        preview_dimensions = {"width": image.width, "height": image.height}

    expected = {str(item["tile"]): item for item in tiles}
    laz_files = find_laz_files(args.old_laz_root, args.new_laz_root, set(expected))
    grid_x0 = math.floor(scene["xmin"] / args.cell_size_m) * args.cell_size_m
    grid_y0 = math.floor(scene["ymin"] / args.cell_size_m) * args.cell_size_m
    grid_width = int(math.floor((scene["xmax"] - grid_x0) / args.cell_size_m)) + 1
    grid_height = int(math.floor((scene["ymax"] - grid_y0) / args.cell_size_m)) + 1
    grid_shape = (grid_height, grid_width)
    best_distance = np.full(grid_shape, np.inf, dtype=np.float64)
    best_xyz = np.zeros((grid_height, grid_width, 3), dtype=np.float64)
    best_valid = np.zeros(grid_shape, dtype=bool)

    total_points = 0
    total_class_2_ground = 0
    total_class_8_keypoints = 0
    total_terrain_source_points = 0
    sample_positions = []
    sample_rgb = []
    sample_classes = []
    input_records = []

    for tile_id in sorted(expected):
        path = laz_files[tile_id]
        record = expected[tile_id]
        if path.stat().st_size != int(record["file_bytes"]):
            raise SystemExit(f"Original LAZ byte size mismatch for tile {tile_id}.")
        digest = sha256_file(path)
        if digest.lower() != str(record["sha256"]).lower():
            raise SystemExit(f"Original LAZ SHA-256 mismatch for tile {tile_id}.")

        tile_points = 0
        tile_class_2_ground = 0
        tile_class_8_keypoints = 0
        point_offset = 0
        with laspy.open(path) as reader:
            header = reader.header
            crs = header.parse_crs()
            epsg = crs.to_epsg() if crs else None
            if epsg != 25831:
                raise SystemExit(f"Tile {tile_id} LAS header CRS is {epsg}, not EPSG:25831.")
            if str(header.version) != "1.4" or int(header.point_format.id) != 8:
                raise SystemExit(f"Tile {tile_id} is not LAS 1.4 point format 8.")
            if int(header.point_count) != int(record["header_point_count"]):
                raise SystemExit(f"Tile {tile_id} header point count differs from the verified manifest.")
            dimensions = set(header.point_format.dimension_names)
            if not {"red", "green", "blue"}.issubset(dimensions):
                raise SystemExit(f"Tile {tile_id} has no complete RGB point attributes.")

            for chunk in reader.chunk_iterator(1_000_000):
                n = len(chunk)
                x = np.asarray(chunk.x, dtype=np.float64)
                y = np.asarray(chunk.y, dtype=np.float64)
                z = np.asarray(chunk.z, dtype=np.float64)
                classes = np.asarray(chunk.classification, dtype=np.uint8)
                tile_points += n
                point_mask = (
                    (x >= scene["xmin"]) & (x <= scene["xmax"]) &
                    (y >= scene["ymin"]) & (y <= scene["ymax"])
                )

                sample_indices = (np.arange(point_offset, point_offset + n, dtype=np.uint64)
                                  % args.point_sample_stride) == 0
                sample_mask = sample_indices & point_mask
                if np.any(sample_mask):
                    sample_positions.append(np.column_stack((
                        x[sample_mask] - origin[0],
                        y[sample_mask] - origin[1],
                        z[sample_mask] - origin[2],
                    )).astype("<f4"))
                    rgb = np.column_stack((
                        np.asarray(chunk.red, dtype=np.uint16)[sample_mask] >> 8,
                        np.asarray(chunk.green, dtype=np.uint16)[sample_mask] >> 8,
                        np.asarray(chunk.blue, dtype=np.uint16)[sample_mask] >> 8,
                    )).astype(np.uint8)
                    sample_rgb.append(rgb)
                    sample_classes.append(classes[sample_mask])

                class_2_mask = classes == 2
                class_8_mask = classes == 8
                tile_class_2_ground += int(np.count_nonzero(class_2_mask))
                tile_class_8_keypoints += int(np.count_nonzero(class_8_mask))
                terrain_mask = class_2_mask | class_8_mask
                if np.any(terrain_mask):
                    update_grid(
                        best_distance, best_xyz, best_valid, grid_width,
                        grid_x0, grid_y0, args.cell_size_m, scene,
                        x[terrain_mask], y[terrain_mask], z[terrain_mask],
                    )
                point_offset += n

        if tile_points != int(record["decoded_point_count"]):
            raise SystemExit(f"Decoded point count mismatch for tile {tile_id}.")
        if tile_class_2_ground != int(record["ground_class_2_count"]):
            raise SystemExit(f"Ground class-2 count mismatch for tile {tile_id}.")
        total_points += tile_points
        total_class_2_ground += tile_class_2_ground
        total_class_8_keypoints += tile_class_8_keypoints
        total_terrain_source_points += tile_class_2_ground + tile_class_8_keypoints
        input_records.append({
            "tile": tile_id,
            "filename": path.name,
            "file_bytes": path.stat().st_size,
            "sha256": digest,
            "decoded_point_count": tile_points,
            "ground_class_2_count": tile_class_2_ground,
            "model_keypoints_class_8_count": tile_class_8_keypoints,
            "terrain_class_2_and_8_count": tile_class_2_ground + tile_class_8_keypoints,
            "crs": "EPSG:25831",
            "las_version": "1.4",
            "point_format": 8,
        })
        print(json.dumps({
            "verified_laz_tile": tile_id,
            "points": tile_points,
            "ground_class_2": tile_class_2_ground,
            "model_keypoints_class_8": tile_class_8_keypoints,
            "terrain_class_2_and_8": tile_class_2_ground + tile_class_8_keypoints,
            "sha256": digest,
        }))

    if total_points != int(coverage["total_decoded_points"]):
        raise SystemExit("Combined decoded point count does not match the twelve-cell manifest.")
    if total_class_2_ground != int(coverage["total_class_2_ground_points"]):
        raise SystemExit("Combined class-2 ground count does not match the twelve-cell manifest.")
    if total_class_8_keypoints <= 0:
        raise SystemExit("The twelve original LAZ cells contain no class-8 model key points; the ICGC DTM source classes are incomplete.")
    if total_terrain_source_points != total_class_2_ground + total_class_8_keypoints:
        raise SystemExit("Combined class-2 and class-8 terrain source count is inconsistent.")

    valid_cells = int(np.count_nonzero(best_valid))
    if valid_cells < 500_000:
        raise SystemExit(f"Unexpectedly sparse full-scene ground grid: {valid_cells} occupied cells.")

    args.output_root.mkdir(parents=True, exist_ok=True)
    if args.triangulation_mode == "global":
        mesh_tiles, total_vertices, total_triangles, total_area, rejection_counts = build_mesh_tiles_global(
            best_xyz, best_valid, scene, origin, args.output_root,
            args.cell_size_m, args.max_triangle_edge_m,
        )
    else:
        mesh_tiles, total_vertices, total_triangles, total_area, rejection_counts = build_mesh_tiles(
            best_xyz, best_valid, scene, origin, args.output_root,
            args.cell_size_m, args.max_triangle_edge_m, args.partition_halo_m,
        )
    if len(mesh_tiles) != 12 or total_vertices < 500_000 or total_triangles < 500_000:
        raise SystemExit("The full-scene terrain mesh does not meet minimum coverage thresholds.")

    positions = np.concatenate(sample_positions, axis=0).astype("<f4", copy=False)
    rgb = np.concatenate(sample_rgb, axis=0).astype(np.uint8, copy=False)
    classes = np.concatenate(sample_classes, axis=0).astype(np.uint8, copy=False)
    if len(positions) == 0 or len(rgb) != len(positions) or len(classes) != len(positions):
        raise SystemExit("Full-scene LiDAR point sample buffers are inconsistent.")

    point_positions_path = args.output_root / "lidar_sample_positions.f32"
    point_rgb_path = args.output_root / "lidar_sample_rgb.u8"
    point_class_path = args.output_root / "lidar_sample_class.u8"
    positions.tofile(point_positions_path)
    rgb.tofile(point_rgb_path)
    classes.tofile(point_class_path)

    imagery_out = args.output_root.parent.parent / "imagery"
    imagery_out.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ortho_image_path, imagery_out / ortho_image_path.name)
    shutil.copy2(ortho_manifest_path, imagery_out / ortho_manifest_path.name)

    manifest = {
        "status": "COMPLETE",
        "source": "ICGC LiDAR Territorial v3r1 2021-2023 original LAZ",
        "crs": "EPSG:25831",
        "geometry_scene_bounds_epsg25831": scene,
        "scene_origin_wcs": origin,
        "vertical_datum": "Not asserted; original LAS Z values retained unchanged.",
        "source_coverage": {
            "required_tile_count": len(input_records),
            "total_decoded_points": total_points,
            "total_class_2_ground_points": total_class_2_ground,
            "total_class_8_model_key_points": total_class_8_keypoints,
            "total_class_2_and_8_terrain_points": total_terrain_source_points,
            "tiles": input_records,
        },
        "terrain": {
            "method": ("One global Delaunay triangulation over actual ICGC class-2 ground returns and class-8 model key points, selected nearest to each 2 m XY grid-cell centre; accepted triangles are assigned to 1 km runtime partitions by centroid." if args.triangulation_mode == "global" else "Delaunay triangulation in 1 km partitions over actual ICGC class-2 ground returns and class-8 model key points, selected nearest to each 2 m XY grid-cell centre."),
            "triangulation_mode": args.triangulation_mode,
            "source_classes": [2, 8],
            "source_class_names": {"2": "Ground", "8": "Model key points"},
            "grid_cell_size_m": args.cell_size_m,
            "maximum_triangle_edge_m": args.max_triangle_edge_m,
            "partition_halo_m": args.partition_halo_m if args.triangulation_mode == "partitioned" else None,
            "selected_ground_vertices": valid_cells,
            "mesh_vertex_count_with_partition_duplicates": total_vertices,
            "triangle_count": total_triangles,
            "supported_triangle_area_m2": total_area,
            "mesh_partition_count": len(mesh_tiles),
            "synthetic_vertices_added": 0,
            "interpolated_vertices_added": 0,
            "unsupported_long_edges_removed": True,
            "triangulation_rejections": rejection_counts,
            "mesh_tiles": mesh_tiles,
        },
        "point_cloud_sample": {
            "method": "Deterministic one-in-N record sampling across all original LAZ cells, clipped to the geometry scene bounds.",
            "stride": args.point_sample_stride,
            "fraction": 1.0 / args.point_sample_stride,
            "point_count": int(len(positions)),
            "positions_file": point_positions_path.name,
            "rgb_file": point_rgb_path.name,
            "classification_file": point_class_path.name,
        },
        "orthophoto": {
            "source": "ICGC Ortofoto Local WMS",
            "crs": ortho["crs"],
            "source_pixel_size_m": ortho["source_pixel_size_m"],
            "runtime_preview_pixel_size_m": ortho["runtime_preview_pixel_size_m"],
            "runtime_preview_dimensions_pixels": preview_dimensions,
            "runtime_preview_file": ortho_image_path.name,
            "mosaic_bbox_snapped_0_25m": ortho["mosaic_bbox_snapped_0_25m"],
            "preview_sha256": sha256_file(imagery_out / ortho_image_path.name),
        },
        "complete": True,
    }
    manifest_path = args.output_root / "F21_LIDAR_FULL_SCENE_MANIFEST.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    print("F21_FULL_SCENE_TERRAIN_RESULT", json.dumps({
        "status": manifest["status"],
        "input_tiles": len(input_records),
        "decoded_points": total_points,
        "ground_class_2_points": total_class_2_ground,
        "model_keypoints_class_8_points": total_class_8_keypoints,
        "terrain_source_class_2_and_8_points": total_terrain_source_points,
        "occupied_ground_cells": valid_cells,
        "mesh_partitions": len(mesh_tiles),
        "mesh_vertices": total_vertices,
        "mesh_triangles": total_triangles,
        "supported_triangle_area_m2": round(total_area, 2),
        "point_cloud_sample_points": len(positions),
        "orthophoto_dimensions": preview_dimensions,
        "orthophoto_crs": ortho["crs"],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
