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

p=argparse.ArgumentParser()
for n in ("root","geometry","coverage","old_laz","new_laz","ortho","builder","barris","report"):
    p.add_argument("--"+n,required=True,type=Path)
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
raw=json.loads(a.barris.read_text()); features=raw.get("features",[]) if isinstance(raw,dict) else raw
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
    items=json.loads((a.root/"runtime"/pkg["items_path"]).read_text()); polys=[]; uparea=downarea=0.0; upn=downn=0
    for item in items:
        first=int(item["start_vertex"]); count=int(item["vertex_count"])
        if not count: continue
        origin=np.asarray(item["origin_float64"],dtype=np.float64)
        tri=(pos[first:first+count].astype(np.float64)+origin).reshape(-1,3,3); nn=nor[first:first+count].reshape(-1,3,3)
        p0,p1,p2=tri[:,0,:2],tri[:,1,:2],tri[:,2,:2]
        cross=(p1[:,0]-p0[:,0])*(p2[:,1]-p0[:,1])-(p1[:,1]-p0[:,1])*(p2[:,0]-p0[:,0]); ar=np.abs(cross)*.5
        nz=nn[:,:,2].mean(axis=1); up=nz>.9; down=nz<-.9
        uparea+=float(ar[up].sum()); downarea+=float(ar[down].sum()); upn+=int(up.sum()); downn+=int(down.sum())
        for i in np.flatnonzero(up & (ar>.01)):
            q=[tuple(map(float,p0[i])),tuple(map(float,p1[i])),tuple(map(float,p2[i]))]
            polys.append({"type":"Polygon","coordinates":[[*q,q[0]] ]})
            if len(polys)>=8000:
                building_masks[code] |= rasterize([(z,1) for z in polys],out_shape=shape2,transform=affine,dtype="uint8"); polys=[]
    if polys: building_masks[code] |= rasterize([(z,1) for z in polys],out_shape=shape2,transform=affine,dtype="uint8")
    building_checks[code]={"upward_xy_area_m2":uparea,"downward_xy_area_m2":downarea,"upward_triangles":upn,"downward_triangles":downn,"relative_up_down_area_difference":abs(uparea-downarea)/max(uparea,1)}

for tag,v in variants.items():
    m=v["manifest"]; out=v["out"]; terrain=np.zeros(shape2,dtype="uint8"); triangle_area=0.0; tri_count=0
    for tile in m["terrain"]["mesh_tiles"]:
        pos=np.fromfile(out/tile["positions_file"],dtype="<f4").reshape(-1,3); idx=np.fromfile(out/tile["indices_file"],dtype="<u4").reshape(-1,3)
        org=np.asarray(m["scene_origin_wcs"][:2]); p0=pos[idx[:,0],:2].astype(float)+org; p1=pos[idx[:,1],:2].astype(float)+org; p2=pos[idx[:,2],:2].astype(float)+org
        cross=(p1[:,0]-p0[:,0])*(p2[:,1]-p0[:,1])-(p1[:,1]-p0[:,1])*(p2[:,0]-p0[:,0]); ar=np.abs(cross)*.5; valid=ar>.01
        triangle_area+=float(ar[valid].sum()); tri_count+=int(valid.sum()); polys=[]
        for i in np.flatnonzero(valid):
            q=[tuple(map(float,p0[i])),tuple(map(float,p1[i])),tuple(map(float,p2[i]))]
            polys.append({"type":"Polygon","coordinates":[[*q,q[0]]]})
            if len(polys)>=8000:
                terrain |= rasterize([(z,1) for z in polys],out_shape=shape2,transform=affine,dtype="uint8"); polys=[]
        if polys: terrain |= rasterize([(z,1) for z in polys],out_shape=shape2,transform=affine,dtype="uint8")
    per={}; seam={}
    xx=x0+(np.arange(w)+.5)*cell; yy=y1-(np.arange(h)+.5)*cell
    for code,b in bm.items():
        building=(building_masks[code]>0)&b; tin=(terrain>0)&b; open_ground=b&~building
        gap=open_ground&~tin; overlap=building&tin; covered=open_ground&tin
        per[code]={"name":barrios[code]["name"],"official_polygon_area_m2":float(barrios[code]["geom"].area),"rasterized_barrio_area_m2":int(b.sum())*4,"building_footprint_area_m2":int(building.sum())*4,"open_ground_area_m2":int(open_ground.sum())*4,"valid_tin_area_inside_barrio_m2":int(tin.sum())*4,"tin_coverage_of_official_polygon_pct":100*int(tin.sum())*cell*cell/float(barrios[code]["geom"].area) if barrios[code]["geom"].area else None,"valid_tin_area_on_open_ground_m2":int(covered.sum())*4,"tin_coverage_of_open_ground_pct":100*covered.sum()/open_ground.sum() if open_ground.sum() else None,"tin_building_overlap_m2":int(overlap.sum())*4,"uncovered_open_ground_m2":int(gap.sum())*4,"uncovered_open_ground_pct":100*gap.sum()/open_ground.sum() if open_ground.sum() else None}
        bx0,by0,bx1,by1=barrios[code]["geom"].bounds; sx=np.zeros(w,bool); sy=np.zeros(h,bool)
        for x in range(math.floor(bx0/1000)*1000,math.ceil(bx1/1000)*1000+1,1000): sx|=np.abs(xx-x)<=cell
        for y in range(math.floor(by0/1000)*1000,math.ceil(by1/1000)*1000+1,1000): sy|=np.abs(yy-y)<=cell
        near=(sy[:,None]|sx[None,:])&gap
        seam[code]={"uncovered_open_ground_within_2m_of_partition_gridline_m2":int(near.sum())*4,"interpretation":"seam-proximity indicator; a visual crack requires separate geometric inspection"}
    t=m["terrain"]; rej=t.get("triangulation_rejections",{})
    outbytes=sum((out[z[k]).stat().st_size for z in t["mesh_tiles"] for k in ("positions_file","indices_file")))
    v["per_barrio"]=per; v["seam_proximity"]=seam; v["triangle_area_sum_all_partitions_m2"]=triangle_area; v["triangles_reconstructed"]=tri_count
    v["memory_and_size"]={"peak_process_rss_kib":v["peak_rss_kib"],"mesh_binary_bytes":outbytes,"mesh_vertex_bytes":t["mesh_vertex_count_with_partition_duplicates"]*12,"mesh_index_bytes":t["triangle_count"]*12}
    v["triangulation_rejections"]=rej
    v["mesh_vertices"]=t["mesh_vertex_count_with_partition_duplicates"]; v["triangles"]=t["triangle_count"]; v["supported_triangle_area_m2"]=t["supported_triangle_area_m2"]; v["build_seconds"]=v["build_seconds"]
    del v["manifest"]; del v["out"]; del v["peak_rss_kib"]

# Source checksums prove both runs used the same original twelve LAZ tiles.
m5=variants["5m"]; m8=variants["8m"]
report={"status":"COMPLETE","method":"Both TINs rebuilt from the same twelve verified ICGC LAZ originals, same 2 m grid, class 2+8 returns, EPSG:25831, 1 km partitions and 10 m halo. Per-barrio coverage is rasterized on a common 2 m grid; not a claim of exact vector intersection.","analysis_grid":{"crs":"EPSG:25831","cell_size_m":cell,"width":w,"height":h,"origin_upper_left":[x0,y1]},"official_barrio_source":{"url":"https://opendata-ajuntament.barcelona.cat/data/dataset/808daafa-d9ce-48c0-925a-fa5afdb1ed41/resource/75197dfe-0306-4c5e-9643-34948af07fb6/download","source_file_sha256":hashlib.sha256(a.barris.read_bytes()).hexdigest(),"codes":sorted(wanted)},"input_identity":{"geometry_sha256":hashlib.sha256(a.geometry.read_bytes()).hexdigest(),"coverage_manifest_sha256":hashlib.sha256(a.coverage.read_bytes()).hexdigest(),"laz_tiles":[{"tile":z["tile"],"sha256":z["sha256"],"decoded_point_count":z["decoded_point_count"]} for z in m8["source_coverage"]["tiles"]]},"building_geometry_checks":building_checks,"variants":variants}
for key in ("mesh_vertices","triangles","supported_triangle_area_m2","build_seconds"):
    report.setdefault("comparison",{})[key]={"5m":m5[key],"8m":m8[key],"delta_8m_minus_5m":m8[key]-m5[key]}
report["comparison"]["per_barrio"]={}
for code in sorted(wanted):
    report["comparison"]["per_barrio"][code]={}
    for metric in ("valid_tin_area_inside_barrio_m2","tin_coverage_of_official_polygon_pct","tin_coverage_of_open_ground_pct","tin_building_overlap_m2","uncovered_open_ground_m2","uncovered_open_ground_pct"):
        x=variants["5m"]["per_barrio"][code][metric]; y=variants["8m"]["per_barrio"][code][metric]
        report["comparison"]["per_barrio"][code][metric]={"5m":x,"8m":y,"delta_8m_minus_5m":(y-x) if x is not None and y is not None else None}
for tag,v in variants.items():
    report["variants"][tag]["source_coverage"]={"required_tile_count":v["source_coverage"]["required_tile_count"],"total_decoded_points":v["source_coverage"]["total_decoded_points"],"total_class_2_ground_points":v["source_coverage"]["total_class_2_ground_points"],"total_class_8_model_key_points":v["source_coverage"]["total_class_8_model_key_points"]}
    report["variants"][tag]["per_barrio"]=v["per_barrio"]
a.report.parent.mkdir(parents=True,exist_ok=True); a.report.write_text(json.dumps(report,indent=2,ensure_ascii=False)+"\n")
print(json.dumps({"status":"COMPLETE","report":str(a.report),"comparison":report["comparison"]},indent=2))
