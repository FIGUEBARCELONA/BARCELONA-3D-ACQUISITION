#!/usr/bin/env python3
"""Rebuild 5 m and 8 m F21 TINs from identical verified source data and compare barrio coverage."""
import argparse, hashlib, json, math, re, subprocess, sys, time
from pathlib import Path
import numpy as np
from shapely.geometry import shape
from shapely.ops import transform
from pyproj import Transformer
from rasterio.features import rasterize
from rasterio.transform import from_origin
from scipy.ndimage import label as connected_components


def line_profile_segments(tri_xyz: np.ndarray, axis: int, coordinate: float,
                          low: float, high: float, tolerance: float = 1e-8) -> np.ndarray:
    """Return TIN cross-section segments [u0,u1,z0,z1] along one partition seam."""
    n = len(tri_xyz)
    points = np.full((n, 6, 2), np.nan, dtype=np.float64)
    counts = np.zeros(n, dtype=np.uint8)
    other = 1 - axis
    for i, j in ((0, 1), (1, 2), (2, 0)):
        a = tri_xyz[:, i, :]
        b = tri_xyz[:, j, :]
        x0 = a[:, axis]
        x1 = b[:, axis]
        same = (np.abs(x0 - coordinate) <= tolerance) & (np.abs(x1 - coordinate) <= tolerance)
        rows = np.flatnonzero(same)
        if len(rows):
            slots = counts[rows]
            points[rows, slots, 0] = a[rows, other]
            points[rows, slots, 1] = a[rows, 2]
            counts[rows] += 1
            slots = counts[rows]
            points[rows, slots, 0] = b[rows, other]
            points[rows, slots, 1] = b[rows, 2]
            counts[rows] += 1
        crosses = ((np.minimum(x0, x1) - tolerance <= coordinate) &
                   (np.maximum(x0, x1) + tolerance >= coordinate) &
                   (~same) & (np.abs(x1 - x0) > tolerance))
        rows = np.flatnonzero(crosses)
        if len(rows):
            t = (coordinate - x0[rows]) / (x1[rows] - x0[rows])
            u = a[rows, other] + t * (b[rows, other] - a[rows, other])
            z = a[rows, 2] + t * (b[rows, 2] - a[rows, 2])
            slots = counts[rows]
            points[rows, slots, 0] = u
            points[rows, slots, 1] = z
            counts[rows] += 1
    u = points[:, :, 0]
    z = points[:, :, 1]
    min_idx = np.argmin(np.where(np.isfinite(u), u, np.inf), axis=1)
    max_idx = np.argmax(np.where(np.isfinite(u), u, -np.inf), axis=1)
    u0 = u[np.arange(n), min_idx]
    u1 = u[np.arange(n), max_idx]
    z0 = z[np.arange(n), min_idx]
    z1 = z[np.arange(n), max_idx]
    keep = (counts >= 2) & np.isfinite(u0) & np.isfinite(u1) & (u1 - u0 > 1e-7) & (u1 > low) & (u0 < high)
    if not np.any(keep):
        return np.empty((0, 4), dtype=np.float64)
    u0, u1, z0, z1 = u0[keep], u1[keep], z0[keep], z1[keep]
    clipped0, clipped1 = np.maximum(u0, low), np.minimum(u1, high)
    span = u1 - u0
    return np.column_stack((
        clipped0, clipped1,
        z0 + ((clipped0 - u0) / span) * (z1 - z0),
        z0 + ((clipped1 - u0) / span) * (z1 - z0),
    ))


def open_ground_seam_intervals(mask: np.ndarray, axis: int, coordinate: float,
                                low: float, high: float, x0: float, y1: float,
                                cell: float) -> list[tuple[float, float]]:
    """Intervals along a partition seam where either adjacent 2 m cell is open ground."""
    if axis == 0:
        col = int(round((coordinate - x0) / cell))
        if col <= 0 or col >= mask.shape[1]: return []
        valid = mask[:, col-1] | mask[:, col]
        centres = y1 - (np.arange(mask.shape[0]) + 0.5) * cell
    else:
        row = int(round((y1 - coordinate) / cell))
        if row <= 0 or row >= mask.shape[0]: return []
        valid = mask[row-1, :] | mask[row, :]
        centres = x0 + (np.arange(mask.shape[1]) + 0.5) * cell
    raw = []
    for centre, is_open in zip(centres, valid):
        if not is_open: continue
        a = max(low, float(centre - cell * 0.5))
        b = min(high, float(centre + cell * 0.5))
        if b > a: raw.append((a, b))
    raw.sort()
    merged = []
    for a, b in raw:
        if merged and a <= merged[-1][1] + 1e-6:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def compare_seam_profiles(a: np.ndarray, b: np.ndarray, low: float, high: float,
                          valid_intervals: list[tuple[float, float]] | None = None,
                          z_tolerance_m: float = 0.02,
                          global_topology: bool = False) -> dict:
    """Compare profiles at shared tile edges, separating height continuity from source coverage."""
    intervals = valid_intervals if valid_intervals is not None else [(low, high)]
    expected = float(sum(max(0.0, hi-lo) for lo, hi in intervals))
    if expected <= 0:
        return {"status":"NOT_APPLICABLE","height_continuity_status":"NOT_APPLICABLE",
                "coverage_status":"NOT_APPLICABLE","overlap_length_m":float(high-low),
                "open_ground_expected_length_m":0.0,"open_ground_profile_coverage_pct":None,
                "compared_length_m":0.0,"left_only_length_m":0.0,"right_only_length_m":0.0,
                "uncovered_length_m":0.0,"height_mismatch_over_tolerance_length_m":0.0,
                "max_absolute_height_difference_m":None,"mean_absolute_height_difference_m":None,
                "height_tolerance_m":z_tolerance_m,"compared_intervals":0}
    compared = left_only = right_only = uncovered = mismatch = 0.0
    max_delta = abs_delta_integral = 0.0
    interval_count = 0
    for valid_low, valid_high in intervals:
        pieces = [np.asarray([valid_low, valid_high], dtype=np.float64)]
        if len(a): pieces.append(a[:, :2].ravel())
        if len(b): pieces.append(b[:, :2].ravel())
        breaks = np.unique(np.concatenate(pieces))
        breaks = breaks[(breaks >= valid_low - 1e-7) & (breaks <= valid_high + 1e-7)]
        for u0, u1 in zip(breaks[:-1], breaks[1:]):
            if u1-u0 <= 1e-7: continue
            mid=(u0+u1)*0.5
            ia=np.flatnonzero((a[:,0]<=mid)&(a[:,1]>=mid)) if len(a) else np.empty(0,dtype=int)
            ib=np.flatnonzero((b[:,0]<=mid)&(b[:,1]>=mid)) if len(b) else np.empty(0,dtype=int)
            length=float(u1-u0)
            if len(ia) and len(ib):
                sa,sb=a[ia[0]],b[ib[0]]
                za0=sa[2]+((u0-sa[0])/(sa[1]-sa[0]))*(sa[3]-sa[2])
                za1=sa[2]+((u1-sa[0])/(sa[1]-sa[0]))*(sa[3]-sa[2])
                zb0=sb[2]+((u0-sb[0])/(sb[1]-sb[0]))*(sb[3]-sb[2])
                zb1=sb[2]+((u1-sb[0])/(sb[1]-sb[0]))*(sb[3]-sb[2])
                d0,d1=abs(float(za0-zb0)),abs(float(za1-zb1))
                delta_max=max(d0,d1)
                compared+=length; interval_count+=1
                max_delta=max(max_delta,delta_max)
                abs_delta_integral+=length*(d0+d1)*0.5
                if delta_max>z_tolerance_m: mismatch+=length
            elif len(ia): left_only+=length
            elif len(ib): right_only+=length
            else: uncovered+=length
    covered=compared+left_only+right_only
    coverage_pct=100*covered/expected
    mean_delta=abs_delta_integral/compared if compared else None
    if compared:
        height_status="PASS" if max_delta<=z_tolerance_m else "WARNING"
    else:
        height_status="PASS_GLOBAL_TOPOLOGY" if global_topology else "NOT_ASSESSED"
    coverage_status="PASS" if covered>=expected*0.999 and uncovered<=0.02 else "INCOMPLETE"
    status="PASS" if height_status.startswith("PASS") and coverage_status=="PASS" else (
        "WARNING_COVERAGE" if height_status.startswith("PASS") else (
            "NOT_ASSESSED" if height_status=="NOT_ASSESSED" else "WARNING_HEIGHT_MISMATCH"
        )
    )
    return {"status":status,"height_continuity_status":height_status,"coverage_status":coverage_status,
            "overlap_length_m":float(high-low),"open_ground_expected_length_m":expected,
            "open_ground_profile_coverage_pct":coverage_pct,
            "compared_length_m":compared,"left_only_length_m":left_only,"right_only_length_m":right_only,
            "uncovered_length_m":uncovered,"height_mismatch_over_tolerance_length_m":mismatch,
            "max_absolute_height_difference_m":max_delta if compared else None,
            "mean_absolute_height_difference_m":mean_delta,"height_tolerance_m":z_tolerance_m,
            "compared_intervals":interval_count}




p=argparse.ArgumentParser()
for n in ("root","geometry","coverage","old_laz","new_laz","ortho","builder","barris","report"):
    p.add_argument("--"+n.replace("_","-"),"--"+n,required=True,type=Path)
a=p.parse_args()
root=a.root; root.mkdir(parents=True,exist_ok=True)
variants={}
for edge in (5,8):
    tag=f"{edge}m"; out=root/tag/"data/F21_LIDAR_FULL_SCENE"; out.mkdir(parents=True,exist_ok=True)
    cmd=[sys.executable,str(a.builder),"--geometry-report",str(a.geometry),"--coverage-manifest",str(a.coverage),"--old-laz-root",str(a.old_laz),"--new-laz-root",str(a.new_laz),"--orthophoto-root",str(a.ortho),"--output-root",str(out),"--cell-size-m","2","--max-triangle-edge-m",str(edge),"--partition-halo-m","10","--point-sample-stride","100"]
    t=time.monotonic(); run=subprocess.run(["/usr/bin/time","-v",*cmd],text=True,capture_output=True); elapsed=time.monotonic()-t
    (root/tag/"build.stdout.log").write_text(run.stdout); (root/tag/"build.stderr.log").write_text(run.stderr)
    if run.returncode: raise SystemExit(f"{tag} build failed: {run.stderr[-6000:]}")
    m=json.loads((out/"F21_LIDAR_FULL_SCENE_MANIFEST.json").read_text())
    rss=re.search(r"Maximum resident set size \(kbytes\): (\d+)",run.stderr)
    variants[tag]={"manifest":m,"out":out,"build_seconds":elapsed,"peak_rss_kib":int(rss.group(1)) if rss else None,"source_coverage":m["source_coverage"],"triangulation_mode":m["terrain"].get("triangulation_mode")}
    print(json.dumps({"variant":tag,"build_seconds":round(elapsed,1),"peak_rss_kib":variants[tag]["peak_rss_kib"],"vertices":m["terrain"]["mesh_vertex_count_with_partition_duplicates"],"triangles":m["terrain"]["triangle_count"]}),flush=True)

# Four official district-1 barrio polygons, transformed to EPSG:25831 where needed.
raw=json.loads(a.barris.read_text()); features=raw.get("features",raw.get("resultats",[])) if isinstance(raw,dict) else raw
wanted={"01","08","09","10"}
name_codes={"el Raval":"01","l'Antiga Esquerra de l'Eixample":"08","la Nova Esquerra de l'Eixample":"09","Sant Antoni":"10"}
to25831=Transformer.from_crs("EPSG:4326","EPSG:25831",always_xy=True)
barrios={}
for f in features:
    props=f.get("properties",f); geom=f.get("geometry",props.get("geometria"))
    if not geom: continue
    code=props.get("BARRI",props.get("codi",props.get("CODI_BARRI")))
    code=str(code).zfill(2) if code is not None else None
    if code not in wanted: code=name_codes.get(props.get("NOM",props.get("nom")))
    if code not in wanted: continue
    g=shape(geom); bx0,by0,bx1,by1=g.bounds
    if max(abs(bx0),abs(bx1))<180 and max(abs(by0),abs(by1))<90: g=transform(to25831.transform,g)
    if not g.is_valid: g=g.buffer(0)
    barrios[code]={"name":props.get("NOM",props.get("nom",code)),"geom":g}
if set(barrios)!=wanted: raise SystemExit(f"Official boundary set mismatch: {sorted(barrios)}")

# Common 2 m raster grid for both variants.
cell=2.0
minx=min(v["geom"].bounds[0] for v in barrios.values()); miny=min(v["geom"].bounds[1] for v in barrios.values())
maxx=max(v["geom"].bounds[2] for v in barrios.values()); maxy=max(v["geom"].bounds[3] for v in barrios.values())
x0=math.floor(minx/cell)*cell; y0=math.floor(miny/cell)*cell; x1=math.ceil(maxx/cell)*cell; y1=math.ceil(maxy/cell)*cell
w=int(round((x1-x0)/cell)); h=int(round((y1-y0)/cell)); shape2=(h,w); affine=from_origin(x0,y1,cell,cell)
bm={c:rasterize([(v["geom"],1)],out_shape=shape2,transform=affine,dtype="uint8").astype(bool) for c,v in barrios.items()}
geom_report=json.loads(a.geometry.read_text()); building_masks={c:np.zeros(shape2,dtype="uint8") for c in wanted}; building_checks={}
# Reconstruct original building footprints from upward-facing triangles, with per-entity world origins.
for pkg in geom_report["building_meshes"]:
    code=str(pkg["barrio"]).zfill(2)
    if code not in wanted: continue
    pos=np.fromfile(a.root/"runtime"/pkg["buffers"]["positions"]["path"],dtype="<f4").reshape(-1,3)
    nor=np.fromfile(a.root/"runtime"/pkg["buffers"]["normals"]["path"],dtype="<f4").reshape(-1,3)
    items=json.loads((a.root/"runtime"/pkg["items_path"]).read_text()); polys=[]
    uparea=downarea=projected_area=0.0; upn=downn=projectedn=0
    for item in items:
        first=int(item["start_vertex"]); count=int(item["vertex_count"])
        if not count: continue
        origin=np.asarray(item["origin_float64"],dtype=np.float64)
        tri=(pos[first:first+count].astype(np.float64)+origin).reshape(-1,3,3)
        nn=nor[first:first+count].reshape(-1,3,3)
        p0,p1,p2=tri[:,0,:2],tri[:,1,:2],tri[:,2,:2]
        cross=(p1[:,0]-p0[:,0])*(p2[:,1]-p0[:,1])-(p1[:,1]-p0[:,1])*(p2[:,0]-p0[:,0])
        ar=np.abs(cross)*.5
        nz=nn[:,:,2].mean(axis=1); up=nz>.9; down=nz<-.9; projected=ar>.01
        uparea+=float(ar[up].sum()); downarea+=float(ar[down].sum()); projected_area+=float(ar[projected].sum())
        upn+=int(up.sum()); downn+=int(down.sum()); projectedn+=int(projected.sum())
        # Include sloped roofs as well as horizontal roof faces in the projected footprint.
        for i in np.flatnonzero(projected):
            q=[tuple(map(float,p0[i])),tuple(map(float,p1[i])),tuple(map(float,p2[i]))]
            polys.append({"type":"Polygon","coordinates":[[*q,q[0]]]})
            if len(polys)>=8000:
                building_masks[code] |= rasterize([(z,1) for z in polys],out_shape=shape2,transform=affine,dtype="uint8"); polys=[]
    if polys: building_masks[code] |= rasterize([(z,1) for z in polys],out_shape=shape2,transform=affine,dtype="uint8")
    building_checks[code]={"upward_xy_area_m2":uparea,"downward_xy_area_m2":downarea,
        "projected_xy_triangle_area_sum_m2":projected_area,"upward_triangles":upn,
        "downward_triangles":downn,"projected_xy_triangles":projectedn,
        "relative_up_down_area_difference":abs(uparea-downarea)/max(uparea,1)}

# Restrict partition-seam QA to open ground inside the four official barrio polygons.
open_ground_union=np.zeros(shape2,dtype=bool)
for code,b in bm.items():
    open_ground_union |= b & ~(building_masks[code]>0)

for tag,v in variants.items():
    m=v["manifest"]; out=v["out"]; terrain=np.zeros(shape2,dtype="uint8"); triangle_area=0.0; tri_count=0
    seam_profiles={}; tile_bounds={}; scene_origin=np.asarray(m["scene_origin_wcs"],dtype=np.float64)
    for tile in m["terrain"]["mesh_tiles"]:
        pos=np.fromfile(out/tile["positions_file"],dtype="<f4").reshape(-1,3)
        idx=np.fromfile(out/tile["indices_file"],dtype="<u4").reshape(-1,3)
        tri_xyz=pos[idx].astype(np.float64)+scene_origin
        p0,p1,p2=tri_xyz[:,0,:2],tri_xyz[:,1,:2],tri_xyz[:,2,:2]
        cross=(p1[:,0]-p0[:,0])*(p2[:,1]-p0[:,1])-(p1[:,1]-p0[:,1])*(p2[:,0]-p0[:,0]); ar=np.abs(cross)*.5; valid=ar>.01
        triangle_area+=float(ar[valid].sum()); tri_count+=int(valid.sum()); polys=[]
        for i in np.flatnonzero(valid):
            q=[tuple(map(float,p0[i])),tuple(map(float,p1[i])),tuple(map(float,p2[i]))]
            polys.append({"type":"Polygon","coordinates":[[*q,q[0]]]})
            if len(polys)>=8000:
                terrain |= rasterize([(z,1) for z in polys],out_shape=shape2,transform=affine,dtype="uint8"); polys=[]
        if polys: terrain |= rasterize([(z,1) for z in polys],out_shape=shape2,transform=affine,dtype="uint8")
        core=tile["core_bounds_epsg25831"]; tile_bounds[tile["id"]]=core
        seam_profiles[tile["id"]]={
            "left":line_profile_segments(tri_xyz,0,core["xmin"],core["ymin"],core["ymax"]),
            "right":line_profile_segments(tri_xyz,0,core["xmax"],core["ymin"],core["ymax"]),
            "bottom":line_profile_segments(tri_xyz,1,core["ymin"],core["xmin"],core["xmax"]),
            "top":line_profile_segments(tri_xyz,1,core["ymax"],core["xmin"],core["xmax"]),
        }
    seam_comparisons=[]
    tile_ids=list(tile_bounds)
    for ida in tile_ids:
        ba=tile_bounds[ida]
        for idb in tile_ids:
            if ida==idb: continue
            bb=tile_bounds[idb]
            if abs(ba["xmax"]-bb["xmin"])<=0.001:
                lo=max(ba["ymin"],bb["ymin"]); hi=min(ba["ymax"],bb["ymax"])
                if hi>lo:
                    intervals=open_ground_seam_intervals(open_ground_union,0,ba["xmax"],lo,hi,x0,y1,cell)
                    seam_comparisons.append({"orientation":"vertical","coordinate_epsg25831":ba["xmax"],"tile_a":ida,"tile_b":idb,"profile":compare_seam_profiles(seam_profiles[ida]["right"],seam_profiles[idb]["left"],lo,hi,valid_intervals=intervals,global_topology=(m["terrain"].get("triangulation_mode")=="global"))})
            if abs(ba["ymax"]-bb["ymin"])<=0.001:
                lo=max(ba["xmin"],bb["xmin"]); hi=min(ba["xmax"],bb["xmax"])
                if hi>lo:
                    intervals=open_ground_seam_intervals(open_ground_union,1,ba["ymax"],lo,hi,x0,y1,cell)
                    seam_comparisons.append({"orientation":"horizontal","coordinate_epsg25831":ba["ymax"],"tile_a":ida,"tile_b":idb,"profile":compare_seam_profiles(seam_profiles[ida]["top"],seam_profiles[idb]["bottom"],lo,hi,valid_intervals=intervals,global_topology=(m["terrain"].get("triangulation_mode")=="global"))})
    per={}; seam={}
    xx=x0+(np.arange(w)+.5)*cell; yy=y1-(np.arange(h)+.5)*cell
    for code,b in bm.items():
        building=(building_masks[code]>0)&b; tin=(terrain>0)&b; open_ground=b&~building
        gap=open_ground&~tin; overlap=building&tin; covered=open_ground&tin
        labels,gap_components=connected_components(gap,structure=np.ones((3,3),dtype=np.uint8))
        gap_sizes=np.bincount(labels.ravel())[1:] if gap_components else np.empty(0,dtype=np.int64)
        per[code]={"name":barrios[code]["name"],"official_polygon_area_m2":float(barrios[code]["geom"].area),"rasterized_barrio_area_m2":int(b.sum())*4,"building_footprint_area_m2":int(building.sum())*4,"open_ground_area_m2":int(open_ground.sum())*4,"valid_tin_area_inside_barrio_m2":int(tin.sum())*4,"tin_coverage_of_official_polygon_pct":100*int(tin.sum())*cell*cell/float(barrios[code]["geom"].area) if barrios[code]["geom"].area else None,"valid_tin_area_on_open_ground_m2":int(covered.sum())*4,"tin_coverage_of_open_ground_pct":100*covered.sum()/open_ground.sum() if open_ground.sum() else None,"tin_building_overlap_m2":int(overlap.sum())*4,"tin_building_overlap_pct_of_building_footprint":100*overlap.sum()/building.sum() if building.sum() else None,"tin_building_overlap_pct_of_tin_area":100*overlap.sum()/tin.sum() if tin.sum() else None,"uncovered_open_ground_m2":int(gap.sum())*4,"uncovered_open_ground_pct":100*gap.sum()/open_ground.sum() if open_ground.sum() else None,"uncovered_gap_components_8_connected":int(gap_components),"largest_uncovered_gap_component_m2":int(gap_sizes.max())*4 if len(gap_sizes) else 0}
        bx0,by0,bx1,by1=barrios[code]["geom"].bounds; sx=np.zeros(w,bool); sy=np.zeros(h,bool)
        for x in range(math.floor(bx0/1000)*1000,math.ceil(bx1/1000)*1000+1,1000): sx|=np.abs(xx-x)<=cell
        for y in range(math.floor(by0/1000)*1000,math.ceil(by1/1000)*1000+1,1000): sy|=np.abs(yy-y)<=cell
        near=(sy[:,None]|sx[None,:])&gap
        seam[code]={"uncovered_open_ground_within_2m_of_partition_gridline_m2":int(near.sum())*4,"interpretation":"seam-proximity indicator; a visual crack requires separate geometric inspection"}
    t=m["terrain"]; rej=t.get("triangulation_rejections",{})
    outbytes=sum((out / z[k]).stat().st_size for z in t["mesh_tiles"] for k in ("positions_file","indices_file"))
    v["per_barrio"]=per; v["seam_proximity"]=seam; v["partition_seam_continuity"]=seam_comparisons; v["triangle_area_sum_all_partitions_m2"]=triangle_area; v["triangles_reconstructed"]=tri_count
    v["memory_and_size"]={"peak_process_rss_kib":v["peak_rss_kib"],"mesh_binary_bytes":outbytes,"mesh_vertex_bytes":t["mesh_vertex_count_with_partition_duplicates"]*12,"mesh_index_bytes":t["triangle_count"]*12}
    v["triangulation_rejections"]=rej
    v["mesh_vertices"]=t["mesh_vertex_count_with_partition_duplicates"]; v["triangles"]=t["triangle_count"]; v["supported_triangle_area_m2"]=t["supported_triangle_area_m2"]; v["build_seconds"]=v["build_seconds"]
    del v["manifest"]; del v["out"]; del v["peak_rss_kib"]

# Source checksums prove both runs used the same original twelve LAZ tiles.
m5=variants["5m"]; m8=variants["8m"]
source5=[(z["tile"],z["sha256"],z["decoded_point_count"]) for z in m5["source_coverage"]["tiles"]]
source8=[(z["tile"],z["sha256"],z["decoded_point_count"]) for z in m8["source_coverage"]["tiles"]]
if source5 != source8 or len(source5) != 12:
    raise SystemExit("The 5 m and 8 m builds do not have identical twelve-cell LAZ source identities.")
report={"status":"COMPLETE","method":"Both TINs rebuilt from the same twelve verified ICGC LAZ originals, same 2 m grid, class 2+8 returns and EPSG:25831. One global Delaunay topology is built per variant; accepted triangles are assigned to 1 km runtime tiles by centroid. Per-barrio coverage is rasterized on a common 2 m grid; not a claim of exact vector intersection.","analysis_grid":{"crs":"EPSG:25831","cell_size_m":cell,"width":w,"height":h,"origin_upper_left":[x0,y1]},"official_barrio_source":{"source_file":"custody/dm30/barris_geometria.original.json","source_crs":"EPSG:25831","source_file_sha256":hashlib.sha256(a.barris.read_bytes()).hexdigest(),"codes":sorted(wanted)},"input_identity":{"geometry_sha256":hashlib.sha256(a.geometry.read_bytes()).hexdigest(),"coverage_manifest_sha256":hashlib.sha256(a.coverage.read_bytes()).hexdigest(),"laz_tiles":[{"tile":z["tile"],"sha256":z["sha256"],"decoded_point_count":z["decoded_point_count"]} for z in m8["source_coverage"]["tiles"]]},"building_geometry_checks":building_checks,"variants":variants}
for key in ("mesh_vertices","triangles","supported_triangle_area_m2","build_seconds"):
    report.setdefault("comparison",{})[key]={"5m":m5[key],"8m":m8[key],"delta_8m_minus_5m":m8[key]-m5[key]}
for key in ("peak_process_rss_kib","mesh_binary_bytes","mesh_vertex_bytes","mesh_index_bytes"):
    x=m5["memory_and_size"][key]; y=m8["memory_and_size"][key]
    report["comparison"][key]={"5m":x,"8m":y,"delta_8m_minus_5m":y-x}
for key in ("candidate_triangles_in_core","discarded_max_edge","discarded_max_edge_area_m2","max_discarded_edge_length_m","discarded_area","discarded_area_m2","accepted_triangles"):
    x=m5["triangulation_rejections"][key]; y=m8["triangulation_rejections"][key]
    report["comparison"]["triangulation_"+key]={"5m":x,"8m":y,"delta_8m_minus_5m":y-x}
for tag,v in variants.items():
    checks=v["partition_seam_continuity"]
    report["variants"][tag]["partition_seam_summary"]={
        "seam_count":len(checks),
        "pass_count":sum(x["profile"]["status"]=="PASS" for x in checks),
        "warning_count":sum(x["profile"]["status"].startswith("WARNING") for x in checks),
        "coverage_warning_count":sum(x["profile"]["status"]=="WARNING_COVERAGE" for x in checks),
        "height_mismatch_count":sum(x["profile"]["status"]=="WARNING_HEIGHT_MISMATCH" for x in checks),
        "not_assessed_count":sum(x["profile"]["status"]=="NOT_ASSESSED" for x in checks),
        "not_applicable_count":sum(x["profile"]["status"]=="NOT_APPLICABLE" for x in checks),
        "height_continuity_pass_count":sum(x["profile"]["height_continuity_status"] in ("PASS","PASS_GLOBAL_TOPOLOGY") for x in checks),
        "open_ground_coverage_complete_count":sum(x["profile"]["coverage_status"]=="PASS" for x in checks),
        "open_ground_coverage_incomplete_count":sum(x["profile"]["coverage_status"]=="INCOMPLETE" for x in checks),
        "open_ground_expected_length_m":sum(x["profile"]["open_ground_expected_length_m"] for x in checks),
        "open_ground_profile_coverage_pct":100*sum(x["profile"]["compared_length_m"]+x["profile"]["left_only_length_m"]+x["profile"]["right_only_length_m"] for x in checks)/max(sum(x["profile"]["open_ground_expected_length_m"] for x in checks),1e-9),
        "max_absolute_height_difference_m":max((x["profile"]["max_absolute_height_difference_m"] or 0) for x in checks) if checks else None,
        "total_height_mismatch_over_tolerance_length_m":sum(x["profile"]["height_mismatch_over_tolerance_length_m"] for x in checks),
        "single_partition_owned_seam_length_m":sum(x["profile"]["left_only_length_m"]+x["profile"]["right_only_length_m"] for x in checks),
        "uncovered_seam_length_m":sum(x["profile"]["uncovered_length_m"] for x in checks),
    }
report["comparison"]["per_barrio"]={}
for code in sorted(wanted):
    report["comparison"]["per_barrio"][code]={}
    for metric in ("valid_tin_area_inside_barrio_m2","tin_coverage_of_official_polygon_pct","tin_coverage_of_open_ground_pct","tin_building_overlap_m2","tin_building_overlap_pct_of_building_footprint","tin_building_overlap_pct_of_tin_area","uncovered_open_ground_m2","uncovered_open_ground_pct","uncovered_gap_components_8_connected","largest_uncovered_gap_component_m2"):
        x=variants["5m"]["per_barrio"][code][metric]; y=variants["8m"]["per_barrio"][code][metric]
        report["comparison"]["per_barrio"][code][metric]={"5m":x,"8m":y,"delta_8m_minus_5m":(y-x) if x is not None and y is not None else None}
for tag,v in variants.items():
    report["variants"][tag]["source_coverage"]={"required_tile_count":v["source_coverage"]["required_tile_count"],"total_decoded_points":v["source_coverage"]["total_decoded_points"],"total_class_2_ground_points":v["source_coverage"]["total_class_2_ground_points"],"total_class_8_model_key_points":v["source_coverage"]["total_class_8_model_key_points"],"tiles":[{"tile":z["tile"],"sha256":z["sha256"],"decoded_point_count":z["decoded_point_count"]} for z in v["source_coverage"]["tiles"]]}
    report["variants"][tag]["per_barrio"]=v["per_barrio"]
a.report.parent.mkdir(parents=True,exist_ok=True)
a.report.write_text(json.dumps(report,indent=2,ensure_ascii=False)+"\n")

def nfmt(value, digits=2):
    if value is None: return "—"
    if isinstance(value, (int, np.integer)): return f"{int(value):,}".replace(",", ".")
    return f"{float(value):,.{digits}f}".replace(",", "X").replace(".", ",").replace("X", ".")

def bfmt(value):
    value=float(value)
    for unit in ("B","KiB","MiB","GiB","TiB"):
        if value < 1024 or unit=="TiB": return f"{nfmt(value,2)} {unit}"
        value /= 1024

md=[
"# Informe comparatiu de superfícies TIN: límit d'aresta de 5 m contra 8 m",
"",
"**Estat:** informe generat; no equival a acceptació geomètrica global.",
"",
"## Identitat i equivalència de les dades d'entrada",
"",
f"- Cel·les LiDAR originals: **{len(source5)}/12**, amb SHA-256 i recompte de punts coincidents entre les dues reconstruccions.",
f"- Punts descodificats: **{nfmt(m5['source_coverage']['total_decoded_points'],0)}**.",
f"- CRS: **EPSG:25831**; classes LiDAR utilitzades: **2 (Ground) i 8 (Model key points)**.",
f"- Quadrícula de selecció: **2 m**; triangulació Delaunay global; particions de sortida: **1.000 m** assignades pel centroide; sense Delaunay independent per partició.",
f"- Única variable de reconstrucció: aresta màxima del triangle (**5 m** o **8 m**).",
f"- Límits oficials: `custody/dm30/barris_geometria.original.json`, SHA-256 `{report['official_barrio_source']['source_file_sha256']}`.",
"",
"| Cel·la | Punts descodificats | SHA-256 original |",
"|---|---:|---|",
]
for z in m5["source_coverage"]["tiles"]:
    md.append(f"| {z['tile']} | {nfmt(z['decoded_point_count'],0)} | `{z['sha256']}` |")
md += [
"",
"## Resultat global i cost de recursos",
"",
"| Indicador | 5 m | 8 m | Diferència 8 m − 5 m |",
"|---|---:|---:|---:|",
]
for label,key,digits in [
    ("Superfície TIN suportada (m²)","supported_triangle_area_m2",2),
    ("Vèrtexs de malla, incloses duplicacions entre particions","mesh_vertices",0),
    ("Triangles acceptats","triangles",0),
    ("RSS màxim del procés", "peak_process_rss_kib",0),
    ("Mida binària de la malla","mesh_binary_bytes",0),
    ("Temps de reconstrucció (s)","build_seconds",1),
]:
    if key=="peak_process_rss_kib":
        x=m5["memory_and_size"][key]; y=m8["memory_and_size"][key]; d=y-x
        md.append(f"| {label} | {bfmt(x*1024)} | {bfmt(y*1024)} | {bfmt(d*1024)} |")
    elif key=="mesh_binary_bytes":
        x=m5["memory_and_size"][key]; y=m8["memory_and_size"][key]; d=y-x
        md.append(f"| {label} | {bfmt(x)} | {bfmt(y)} | {bfmt(d)} |")
    else:
        x=m5[key]; y=m8[key]
        md.append(f"| {label} | {nfmt(x,digits)} | {nfmt(y,digits)} | {nfmt(y-x,digits)} |")
md += [
"",
"## Cobertura per barri",
"",
"La superfície i els percentatges següents es calculen sobre una màscara raster comuna de 2 m. La cobertura del polígon oficial i la cobertura del terreny obert són indicadors diferents. La intersecció no es presenta com una operació vectorial exacta.",
"",
"| Barri | Resolució | TIN dins polígon (m²) | Cobertura polígon oficial (%) | Cobertura terreny obert (%) |",
"|---|---:|---:|---:|---:|",
]
for code in sorted(wanted):
    name=variants["5m"]["per_barrio"][code]["name"]
    for tag in ("5m","8m"):
        q=variants[tag]["per_barrio"][code]
        md.append(f"| {name} | {tag} | {nfmt(q['valid_tin_area_inside_barrio_m2'])} | {nfmt(q['tin_coverage_of_official_polygon_pct'])} | {nfmt(q['tin_coverage_of_open_ground_pct'])} |")
md += [
"",
"## Buits, triangles descartats i solapament amb edificis",
"",
"| Barri | Resolució | Solapament TIN-edificis (m²) | Terreny obert sense TIN (m²) | % sense TIN | Components de buit | Buit més gran (m²) |",
"|---|---:|---:|---:|---:|---:|---:|",
]
for code in sorted(wanted):
    name=variants["5m"]["per_barrio"][code]["name"]
    for tag in ("5m","8m"):
        q=variants[tag]["per_barrio"][code]
        md.append(f"| {name} | {tag} | {nfmt(q['tin_building_overlap_m2'])} | {nfmt(q['uncovered_open_ground_m2'])} | {nfmt(q['uncovered_open_ground_pct'])} | {nfmt(q['uncovered_gap_components_8_connected'],0)} | {nfmt(q['largest_uncovered_gap_component_m2'])} |")
md += [
"",
"### Filtre d'arestes per reconstrucció",
"",
"| Mètrica | 5 m | 8 m | Diferència 8 m − 5 m |",
"|---|---:|---:|---:|",
]
for key,label in [
    ("candidate_triangles_in_core","Triangles candidats assignats a nucli"),
    ("discarded_max_edge","Triangles descartats per superar l'aresta màxima"),
    ("discarded_max_edge_area_m2","Àrea planimètrica dels triangles descartats per aresta (m²)"),
    ("max_discarded_edge_length_m","Aresta màxima observada entre triangles descartats (m)"),
    ("discarded_area","Triangles descartats pel filtre d'àrea mínima"),
    ("accepted_triangles","Triangles acceptats"),
]:
    x=m5["triangulation_rejections"][key]; y=m8["triangulation_rejections"][key]
    md.append(f"| {label} | {nfmt(x)} | {nfmt(y)} | {nfmt(y-x)} |")
md += [
"",
"La triangulació es calcula una sola vegada per variant sobre els punts originals de tota l’escena. Cada triangle acceptat s’assigna a una única partició de sortida d’1 km pel seu centroide; els límits no es reconstrueixen amb triangulacions independents.",
"",
"## Continuïtat entre particions d'1 km",
"",
"Es comparen els perfils d'altura dels triangles que intersecten cada límit compartit. Els trams coberts per una sola partició són propietat geomètrica normal quan un triangle travessa el límit; només es consideren buits els trams sense cobertura de cap de les dues malles. Tolerància vertical de comparació: **2 cm**.",
"",
"| Resolució | Límit | Continuïtat Z | Cobertura TIN | Tram comparat (m) | Tram sense TIN (m) | Diferència Z màxima (m) |",
"|---|---|---|---:|---:|---:|",
]
for tag in ("5m","8m"):
    for seam_item in variants[tag]["partition_seam_continuity"]:
        q=seam_item["profile"]
        label=f"{seam_item['orientation']} {seam_item['coordinate_epsg25831']:.0f} · {seam_item['tile_a']} / {seam_item['tile_b']}"
        md.append(f"| {tag} | {label} | {q['height_continuity_status']} | {q['coverage_status']} ({nfmt(q['open_ground_profile_coverage_pct'])}%) | {nfmt(q['compared_length_m'])} | {nfmt(q['uncovered_length_m'])} | {nfmt(q['max_absolute_height_difference_m'])} |")
md += [
"",
"## Limitacions i interpretació",
"",
"- Les àrees per barri són estimacions rasteritzades a 2 m sobre el mateix grid; no són interseccions vectorials exactes.",
"- Les petjades d'edifici s'obtenen projectant en XY totes les cares no degenerades dels quatre paquets 3D municipals. El solapament TIN-edifici és planimètric.",
"- Els buits són cel·les de terreny obert dins del polígon oficial sense cobertura de triangles acceptats; es lliuren també el nombre de components i la seva àrea màxima.",
"- La continuïtat vertical i la cobertura de terreny als límits són criteris separats. Amb Delaunay global, els triangles no es tornen a calcular per partició; els trams sense TIN indiquen cobertura de font/filtre insuficient, no un desajust vertical entre dues triangulacions.",
"- La comparació no tria automàticament 5 m o 8 m. La resolució definitiva depèn de cobertura, buits, solapaments, continuïtat i cost de memòria.",
"- Aquesta validació no modifica `main`, no publica cap versió i no declara tancada la validació global.",
"",
]
md_path=a.report.with_suffix(".md")
md_path.write_text("\n".join(md)+"\n")
print(json.dumps({"status":"COMPLETE","report_json":str(a.report),"report_markdown":str(md_path),"comparison":report["comparison"]},indent=2))
