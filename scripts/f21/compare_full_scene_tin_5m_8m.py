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


def compare_seam_profiles(a: np.ndarray, b: np.ndarray, low: float, high: float,
                          z_tolerance_m: float = 0.02) -> dict:
    """Compare two independently built TIN height profiles along a shared partition edge."""
    if high <= low:
        return {"status": "NOT_APPLICABLE", "overlap_length_m": 0.0}
    pieces = [np.asarray([low, high], dtype=np.float64)]
    if len(a): pieces.append(a[:, :2].ravel())
    if len(b): pieces.append(b[:, :2].ravel())
    breaks = np.unique(np.concatenate(pieces))
    breaks = breaks[(breaks >= low - 1e-7) & (breaks <= high + 1e-7)]
    compared = left_only = right_only = uncovered = mismatch = 0.0
    max_delta = abs_delta_integral = 0.0
    intervals = 0
    for u0, u1 in zip(breaks[:-1], breaks[1:]):
        if u1 - u0 <= 1e-7: continue
        mid = (u0 + u1) * 0.5
        ia = np.flatnonzero((a[:, 0] <= mid) & (a[:, 1] >= mid)) if len(a) else np.empty(0, dtype=int)
        ib = np.flatnonzero((b[:, 0] <= mid) & (b[:, 1] >= mid)) if len(b) else np.empty(0, dtype=int)
        length = float(u1 - u0)
        if len(ia) and len(ib):
            sa, sb = a[ia[0]], b[ib[0]]
            za0 = sa[2] + ((u0-sa[0])/(sa[1]-sa[0]))*(sa[3]-sa[2])
            za1 = sa[2] + ((u1-sa[0])/(sa[1]-sa[0]))*(sa[3]-sa[2])
            zb0 = sb[2] + ((u0-sb[0])/(sb[1]-sb[0]))*(sb[3]-sb[2])
            zb1 = sb[2] + ((u1-sb[0])/(sb[1]-sb[0]))*(sb[3]-sb[2])
            d0, d1 = abs(float(za0-zb0)), abs(float(za1-zb1))
            delta_max = max(d0, d1)
            compared += length; intervals += 1
            max_delta = max(max_delta, delta_max)
            abs_delta_integral += length * (d0+d1) * 0.5
            if delta_max > z_tolerance_m: mismatch += length
        elif len(ia): left_only += length
        elif len(ib): right_only += length
        else: uncovered += length
    mean_delta = abs_delta_integral / compared if compared else None
    covered_length = compared + left_only + right_only
    status = "PASS" if covered_length >= (high-low)*0.999 and uncovered <= 0.02 and max_delta <= z_tolerance_m else ("NOT_ASSESSED" if covered_length == 0 else "WARNING")
    return {"status":status,"overlap_length_m":float(high-low),"compared_length_m":compared,
            "left_only_length_m":left_only,"right_only_length_m":right_only,"uncovered_length_m":uncovered,
            "height_mismatch_over_tolerance_length_m":mismatch,
            "max_absolute_height_difference_m":max_delta if compared else None,
            "mean_absolute_height_difference_m":mean_delta,"height_tolerance_m":z_tolerance_m,
            "compared_intervals":intervals}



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
    variants[tag]={"manifest":m,"out":out,"build_seconds":elapsed,"peak_rss_kib":int(rss.group(1)) if rss else None,"source_coverage":m["source_coverage"]}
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
                    seam_comparisons.append({"orientation":"vertical","coordinate_epsg25831":ba["xmax"],"tile_a":ida,"tile_b":idb,"profile":compare_seam_profiles(seam_profiles[ida]["right"],seam_profiles[idb]["left"],lo,hi)})
            if abs(ba["ymax"]-bb["ymin"])<=0.001:
                lo=max(ba["xmin"],bb["xmin"]); hi=min(ba["xmax"],bb["xmax"])
                if hi>lo:
                    seam_comparisons.append({"orientation":"horizontal","coordinate_epsg25831":ba["ymax"],"tile_a":ida,"tile_b":idb,"profile":compare_seam_profiles(seam_profiles[ida]["top"],seam_profiles[idb]["bottom"],lo,hi)})
    per={}; seam={}
    xx=x0+(np.arange(w)+.5)*cell; yy=y1-(np.arange(h)+.5)*cell
    for code,b in bm.items():
        building=(building_masks[code]>0)&b; tin=(terrain>0)&b; open_ground=b&~building
        gap=open_ground&~tin; overlap=building&tin; covered=open_ground&tin
        labels,gap_components=connected_components(gap,structure=np.ones((3,3),dtype=np.uint8))
        gap_sizes=np.bincount(labels.ravel())[1:] if gap_components else np.empty(0,dtype=np.int64)
        per[code]={"name":barrios[code]["name"],"official_polygon_area_m2":float(barrios[code]["geom"].area),"rasterized_barrio_area_m2":int(b.sum())*4,"building_footprint_area_m2":int(building.sum())*4,"open_ground_area_m2":int(open_ground.sum())*4,"valid_tin_area_inside_barrio_m2":int(tin.sum())*4,"tin_coverage_of_official_polygon_pct":100*int(tin.sum())*cell*cell/float(barrios[code]["geom"].area) if barrios[code]["geom"].area else None,"valid_tin_area_on_open_ground_m2":int(covered.sum())*4,"tin_coverage_of_open_ground_pct":100*covered.sum()/open_ground.sum() if open_ground.sum() else None,"tin_building_overlap_m2":int(overlap.sum())*4,"uncovered_open_ground_m2":int(gap.sum())*4,"uncovered_open_ground_pct":100*gap.sum()/open_ground.sum() if open_ground.sum() else None,"uncovered_gap_components_8_connected":int(gap_components),"largest_uncovered_gap_component_m2":int(gap_sizes.max())*4 if len(gap_sizes) else 0}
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
report={"status":"COMPLETE","method":"Both TINs rebuilt from the same twelve verified ICGC LAZ originals, same 2 m grid, class 2+8 returns, EPSG:25831, 1 km partitions and 10 m halo. Per-barrio coverage is rasterized on a common 2 m grid; not a claim of exact vector intersection.","analysis_grid":{"crs":"EPSG:25831","cell_size_m":cell,"width":w,"height":h,"origin_upper_left":[x0,y1]},"official_barrio_source":{"source_file":"custody/dm30/barris_geometria.original.json","source_crs":"EPSG:25831","source_file_sha256":hashlib.sha256(a.barris.read_bytes()).hexdigest(),"codes":sorted(wanted)},"input_identity":{"geometry_sha256":hashlib.sha256(a.geometry.read_bytes()).hexdigest(),"coverage_manifest_sha256":hashlib.sha256(a.coverage.read_bytes()).hexdigest(),"laz_tiles":[{"tile":z["tile"],"sha256":z["sha256"],"decoded_point_count":z["decoded_point_count"]} for z in m8["source_coverage"]["tiles"]]},"building_geometry_checks":building_checks,"variants":variants}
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
        "warning_count":sum(x["profile"]["status"]=="WARNING" for x in checks),
        "not_assessed_count":sum(x["profile"]["status"]=="NOT_ASSESSED" for x in checks),
        "max_absolute_height_difference_m":max((x["profile"]["max_absolute_height_difference_m"] or 0) for x in checks) if checks else None,
        "total_height_mismatch_over_tolerance_length_m":sum(x["profile"]["height_mismatch_over_tolerance_length_m"] for x in checks),
        "single_partition_owned_seam_length_m":sum(x["profile"]["left_only_length_m"]+x["profile"]["right_only_length_m"] for x in checks),
        "uncovered_seam_length_m":sum(x["profile"]["uncovered_length_m"] for x in checks),
    }
report["comparison"]["per_barrio"]={}
for code in sorted(wanted):
    report["comparison"]["per_barrio"][code]={}
    for metric in ("valid_tin_area_inside_barrio_m2","tin_coverage_of_official_polygon_pct","tin_coverage_of_open_ground_pct","tin_building_overlap_m2","uncovered_open_ground_m2","uncovered_open_ground_pct","uncovered_gap_components_8_connected","largest_uncovered_gap_component_m2"):
        x=variants["5m"]["per_barrio"][code][metric]; y=variants["8m"]["per_barrio"][code][metric]
        report["comparison"]["per_barrio"][code][metric]={"5m":x,"8m":y,"delta_8m_minus_5m":(y-x) if x is not None and y is not None else None}
for tag,v in variants.items():
    report["variants"][tag]["source_coverage"]={"required_tile_count":v["source_coverage"]["required_tile_count"],"total_decoded_points":v["source_coverage"]["total_decoded_points"],"total_class_2_ground_points":v["source_coverage"]["total_class_2_ground_points"],"total_class_8_model_key_points":v["source_coverage"]["total_class_8_model_key_points"],"tiles":[{"tile":z["tile"],"sha256":z["sha256"],"decoded_point_count":z["decoded_point_count"]} for z in v["source_coverage"]["tiles"]]}
    report["variants"][tag]["per_barrio"]=v["per_barrio"]
a.report.parent.mkdir(parents=True,exist_ok=True); a.report.write_text(json.dumps(report,indent=2,ensure_ascii=False)+"\n")
print(json.dumps({"status":"COMPLETE","report":str(a.report),"comparison":report["comparison"]},indent=2))
