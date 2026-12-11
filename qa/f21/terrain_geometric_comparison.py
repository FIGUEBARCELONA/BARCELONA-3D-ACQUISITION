#!/usr/bin/env python3
"""F21 reproducible 5 m vs 8 m LiDAR TIN and official barrio coverage audit."""
from __future__ import annotations
import argparse, csv, hashlib, json, math, re, unicodedata
from pathlib import Path
from datetime import datetime, timezone
import laspy
import numpy as np
from pyproj import Transformer
from rasterio.enums import MergeAlg
from rasterio.features import rasterize
from rasterio.transform import from_origin
from scipy.ndimage import label
from scipy.spatial import Delaunay, QhullError
from shapely.geometry import shape
from shapely.ops import transform as transform_geom, unary_union
from shapely import contains_xy

TILE_RE=re.compile(r"full1km(\d+)-2021-2023\.laz$",re.I)
WANTED={"01":"raval","08":"antiga esquerra de l eixample","09":"nova esquerra de l eixample","10":"sant antoni"}

def sha(path):
    h=hashlib.sha256()
    with Path(path).open("rb") as f:
        for b in iter(lambda:f.read(8*1024*1024),b""): h.update(b)
    return h.hexdigest()

def norm(s):
    s=unicodedata.normalize("NFKD",str(s)).encode("ascii","ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+"," ",s).strip()

def scene_bounds(report):
    if report.get("status")!="COMPLETE" or len(report.get("building_meshes",[]))!=4 or len(report.get("topography_lines",[]))!=10:
        raise SystemExit("Municipal geometry report is incomplete.")
    b=[]
    for x in report["building_meshes"]: b.append((x["geospatial_bounds"]["min"],x["geospatial_bounds"]["max"]))
    for x in report["topography_lines"]: b.append((x["geometry"]["geospatial_bounds"]["world_min"],x["geometry"]["geospatial_bounds"]["world_max"]))
    lo=[min(float(v[0][i]) for v in b) for i in range(3)]
    hi=[max(float(v[1][i]) for v in b) for i in range(3)]
    return dict(xmin=lo[0],ymin=lo[1],xmax=hi[0],ymax=hi[1],zmin=lo[2],zmax=hi[2]),[(lo[i]+hi[i])/2 for i in range(3)]

def update_grid(dist,xyz,valid,width,x0,y0,cell,scene,x,y,z):
    inside=(x>=scene["xmin"])&(x<=scene["xmax"])&(y>=scene["ymin"])&(y<=scene["ymax"])
    if not inside.any(): return
    x,y,z=x[inside],y[inside],z[inside]
    ix=np.floor((x-x0)/cell).astype(np.int64); iy=np.floor((y-y0)/cell).astype(np.int64)
    ids=iy*width+ix
    cx=x0+(ix.astype(np.float64)+.5)*cell; cy=y0+(iy.astype(np.float64)+.5)*cell
    d=(x-cx)**2+(y-cy)**2
    order=np.lexsort((d,ids)); si=ids[order]
    first=np.empty(si.shape,dtype=bool); first[0]=True; first[1:]=si[1:]!=si[:-1]
    chosen=order[first]; cid=ids[chosen]; rows=cid//width; cols=cid%width
    replace=d[chosen]<dist[rows,cols]
    if replace.any():
        rows,cols,sel=rows[replace],cols[replace],chosen[replace]
        dist[rows,cols]=d[sel]; xyz[rows,cols,0]=x[sel]; xyz[rows,cols,1]=y[sel]; xyz[rows,cols,2]=z[sel]
        valid[rows,cols]=True

def find_laz(old,new,expected):
    found={}
    for p in list(Path(old).rglob("*.laz"))+list(Path(new).rglob("*.laz")):
        m=TILE_RE.search(p.name)
        if m:
            if m.group(1) in found: raise SystemExit(f"Duplicate LAZ tile {m.group(1)}")
            found[m.group(1)]=p
    if set(found)!=set(expected): raise SystemExit(f"LAZ set mismatch: missing={sorted(set(expected)-set(found))}")
    return found

def load_barrios(path):
    data=json.loads(Path(path).read_text()); features=data.get("features") if isinstance(data,dict) else data
    if not isinstance(features,list): raise SystemExit("Official barrio source is not a GeoJSON FeatureCollection.")
    if len(features)!=73: raise SystemExit(f"Official barrio layer feature count changed: expected 73, found {len(features)}.")
    selected={}; meta={}
    for f in features:
        props=f.get("properties") or {}
        code=str(props.get("BARRI","")).zfill(2)
        if code not in WANTED: continue
        name=norm(props.get("NOM",""))
        if WANTED[code] not in name: raise SystemExit(f"Official BARRI code/name mismatch: {code} / {props.get('NOM')}")
        if code in selected: raise SystemExit(f"Duplicate official polygon for barrio {code}")
        g=shape(f["geometry"]); crsobj=data.get("crs") if isinstance(data,dict) else None
        cname=str((crsobj or {}).get("properties",{}).get("name","")); m=re.search(r"EPSG(?::|::|/)(\d+)$",cname,re.I)
        if m: src=f"EPSG:{m.group(1)}"
        else:
            x0,y0,x1,y1=g.bounds
            if max(abs(x0),abs(x1))<=180 and max(abs(y0),abs(y1))<=90: src="EPSG:4326"
            elif 200000<x0<700000 and 4000000<y0<5000000: src="EPSG:25831"
            else: raise SystemExit(f"Unrecognised official barrio CRS: {g.bounds}")
        if src!="EPSG:25831": g=transform_geom(Transformer.from_crs(src,"EPSG:25831",always_xy=True).transform,g)
        if not g.is_valid or g.is_empty or g.area<=0: raise SystemExit(f"Invalid official polygon {code}")
        selected[code]=g; meta[code]={"properties":props,"source_crs":src,"area_m2":float(g.area),"bounds":list(g.bounds)}
    if set(selected)!=set(WANTED): raise SystemExit(f"Missing official polygons: {sorted(set(WANTED)-set(selected))}")
    union=unary_union(list(selected.values()))
    return selected,meta,union,float(sum(g.area for g in selected.values())-union.area)

def burn_triangles(target,triangles,indices,affine,merge,batch=10000):
    for start in range(0,len(indices),batch):
        shapes=[]
        for i in indices[start:start+batch]:
            a,b,c=triangles[i]
            ring=[(float(a[0]),float(a[1])),(float(b[0]),float(b[1])),(float(c[0]),float(c[1])),(float(a[0]),float(a[1]))]
            shapes.append(({"type":"Polygon","coordinates":[ring]},1))
        if shapes: rasterize(shapes,out=target,transform=affine,all_touched=False,merge_alg=merge,dtype=target.dtype)

def comp_stats(mask,pixel_area):
    lab,n=label(mask,structure=np.ones((3,3),dtype=np.uint8))
    if n==0: return {"components_8_connected":0,"largest_component_m2":0.0,"components_ge_25m2":0,"components_ge_100m2":0}
    sizes=np.bincount(lab.ravel())[1:]
    return {"components_8_connected":int(n),"largest_component_m2":float(sizes.max()*pixel_area),
            "components_ge_25m2":int((sizes*pixel_area>=25).sum()),"components_ge_100m2":int((sizes*pixel_area>=100).sum())}

def building_mask_build(geometry,runtime_root,affine,out_shape):
    mask=np.zeros(out_shape,dtype=np.uint8); checks={}
    for package in geometry["building_meshes"]:
        code=str(package["barrio"]).zfill(2)
        pos=np.fromfile(runtime_root/package["buffers"]["positions"]["path"],dtype="<f4").reshape(-1,3)
        nor=np.fromfile(runtime_root/package["buffers"]["normals"]["path"],dtype="<f4").reshape(-1,3)
        items=json.loads((runtime_root/package["items_path"]).read_text())
        up=down=0; shapes=[]; lo=np.array([np.inf]*3); hi=np.array([-np.inf]*3)
        for item in items:
            first=int(item["start_vertex"]); n=int(item["vertex_count"])
            if not n: continue
            world=pos[first:first+n].astype(np.float64)+np.asarray(item["origin_float64"],dtype=np.float64)
            tri=world.reshape(-1,3,3); normals=nor[first:first+n].reshape(-1,3,3)
            lo=np.minimum(lo,world.min(axis=0)); hi=np.maximum(hi,world.max(axis=0))
            p0,p1,p2=tri[:,0,:2],tri[:,1,:2],tri[:,2,:2]
            cross=(p1[:,0]-p0[:,0])*(p2[:,1]-p0[:,1])-(p1[:,1]-p0[:,1])*(p2[:,0]-p0[:,0])
            area=np.abs(cross)*.5; nz=normals[:,:,2].mean(axis=1)
            upmask=(nz>.9)&(area>.01); downmask=(nz<-.9)&(area>.01)
            up+=int(upmask.sum()); down+=int(downmask.sum())
            for i in np.flatnonzero(upmask):
                ring=[tuple(map(float,p)) for p in (p0[i],p1[i],p2[i],p0[i])]
                shapes.append(({"type":"Polygon","coordinates":[ring]},1))
                if len(shapes)>=10000:
                    rasterize(shapes,out=mask,transform=affine,all_touched=False,merge_alg=MergeAlg.replace,dtype="uint8"); shapes=[]
        if shapes: rasterize(shapes,out=mask,transform=affine,all_touched=False,merge_alg=MergeAlg.replace,dtype="uint8")
        precision=json.loads((runtime_root/package["precision_items_path"]).read_text())
        precision_up=precision_down=0
        for item in precision:
            v=np.asarray(item["source_world_vertices"],dtype=np.float64); cr=np.cross(v[1]-v[0],v[2]-v[0]); nrm=np.linalg.norm(cr)
            if nrm<1e-12: continue
            nz=cr[2]/nrm
            if nz>.9:
                precision_up+=1; ring=[tuple(map(float,p[:2])) for p in (v[0],v[1],v[2],v[0])]
                rasterize([({"type":"Polygon","coordinates":[ring]},1)],out=mask,transform=affine,all_touched=False,merge_alg=MergeAlg.replace,dtype="uint8")
            elif nz<-.9: precision_down+=1
        b=package["geospatial_bounds"]
        delta=max(float(np.max(np.abs(lo-np.asarray(b["min"])))),float(np.max(np.abs(hi-np.asarray(b["max"])))))
        if delta>.05: raise SystemExit(f"Building WCS bounds mismatch in barrio {code}: {delta}")
        checks[code]={"upward_horizontal_triangles":up,"downward_horizontal_triangles":down,
                      "precision_upward_triangles":precision_up,"precision_downward_triangles":precision_down,
                      "reconstructed_bounds_max_abs_delta_m":delta,"bounds_match_within_0_05m":True}
    return mask,checks

def main():
    ap=argparse.ArgumentParser()
    for name in ("geometry-report","coverage-manifest","old-laz-root","new-laz-root","runtime-root","official-barrio-json","output-root"):
        ap.add_argument("--"+name,required=True,type=Path)
    ap.add_argument("--cell-size-m",type=float,default=2.0)
    ap.add_argument("--raster-cell-size-m",type=float,default=1.0)
    ap.add_argument("--boundary-source-metadata",required=True,type=Path)
    ap.add_argument("--partition-halo-m",type=float,default=10.0)
    a=ap.parse_args()
    geometry=json.loads(a.geometry_report.read_text()); coverage=json.loads(a.coverage_manifest.read_text())
    boundary_source=json.loads(a.boundary_source_metadata.read_text())
    manifest_path=a.runtime_root/"data/F21_LIDAR_FULL_SCENE/F21_LIDAR_FULL_SCENE_MANIFEST.json"
    manifest=json.loads(manifest_path.read_text()); scene,origin=scene_bounds(geometry)
    if coverage.get("status")!="COMPLETE" or coverage.get("complete") is not True or coverage.get("crs")!="EPSG:25831" or coverage.get("required_tile_count")!=12:
        raise SystemExit("Original twelve-cell LiDAR manifest is not COMPLETE in EPSG:25831.")
    tiles=coverage.get("tiles") or []
    if len(tiles)!=12 or any(x.get("complete") is not True for x in tiles): raise SystemExit("LiDAR manifest does not contain twelve complete cells.")
    for k in ("xmin","ymin","xmax","ymax"):
        if abs(float(coverage["geometry_scene_bounds"].get(k,float("inf")))-scene[k])>.02: raise SystemExit(f"LiDAR bounds differ from geometry at {k}.")
        if abs(float(manifest["geometry_scene_bounds_epsg25831"][k])-scene[k])>.02: raise SystemExit(f"8 m runtime bounds differ from geometry at {k}.")
    if manifest.get("status")!="COMPLETE" or manifest.get("crs")!="EPSG:25831": raise SystemExit("Existing 8 m runtime manifest is not COMPLETE.")
    barrios,bmeta,union,overlap_excess=load_barrios(a.official_barrio_json)
    cell=float(a.raster_cell_size_m)
    if cell<=0: raise SystemExit("Raster cell size must be positive.")
    minx,miny,maxx,maxy=union.bounds
    x0=math.floor(minx/cell)*cell; y0=math.floor(miny/cell)*cell; y1=math.ceil(maxy/cell)*cell
    width=int(round((math.ceil(maxx/cell)*cell-x0)/cell)); height=int(round((y1-y0)/cell))
    affine=from_origin(x0,y1,cell,cell); out_shape=(height,width); pixel=cell*cell
    barrio_masks={c:rasterize([(g,1)],out_shape=out_shape,transform=affine,fill=0,dtype="uint8",all_touched=False).astype(bool) for c,g in barrios.items()}
    union_mask=np.zeros(out_shape,dtype=bool)
    for m in barrio_masks.values(): union_mask|=m

    # Recreate the accepted builder's exact selected-return grid from the same 12 SHA-256-verified LAZ cells.
    expected={str(x["tile"]):x for x in tiles}; files=find_laz(a.old_laz_root,a.new_laz_root,set(expected))
    csize=float(a.cell_size_m); gx=math.floor(scene["xmin"]/csize)*csize; gy=math.floor(scene["ymin"]/csize)*csize
    gw=int(math.floor((scene["xmax"]-gx)/csize))+1; gh=int(math.floor((scene["ymax"]-gy)/csize))+1
    dist=np.full((gh,gw),np.inf,dtype=np.float64); xyz=np.zeros((gh,gw,3),dtype=np.float64); valid=np.zeros((gh,gw),dtype=bool)
    total_points=total2=total8=0; input_records=[]
    for tile in sorted(expected):
        path=files[tile]; rec=expected[tile]
        if path.stat().st_size!=int(rec["file_bytes"]) or sha(path).lower()!=str(rec["sha256"]).lower(): raise SystemExit(f"Original LAZ integrity failure: {tile}")
        npoints=n2=n8=0
        with laspy.open(path) as reader:
            h=reader.header; crs=h.parse_crs(); epsg=crs.to_epsg() if crs else None
            if epsg!=25831 or str(h.version)!="1.4" or int(h.point_format.id)!=8 or int(h.point_count)!=int(rec["header_point_count"]):
                raise SystemExit(f"LAZ header validation failed: {tile}")
            for chunk in reader.chunk_iterator(1_000_000):
                xx=np.asarray(chunk.x,dtype=np.float64); yy=np.asarray(chunk.y,dtype=np.float64); zz=np.asarray(chunk.z,dtype=np.float64)
                cls=np.asarray(chunk.classification,dtype=np.uint8); npoints+=len(chunk)
                m2=cls==2; m8=cls==8; n2+=int(m2.sum()); n8+=int(m8.sum())
                m=m2|m8
                if m.any(): update_grid(dist,xyz,valid,gw,gx,gy,csize,scene,xx[m],yy[m],zz[m])
        if npoints!=int(rec["decoded_point_count"]) or n2!=int(rec["ground_class_2_count"]): raise SystemExit(f"Decoded source count mismatch: {tile}")
        total_points+=npoints; total2+=n2; total8+=n8
        input_records.append({"tile":tile,"bytes":path.stat().st_size,"sha256":rec["sha256"],"decoded_points":npoints,"class2_ground":n2,"class8_keypoints":n8})
        print(json.dumps({"verified_tile":tile,"points":npoints,"class2":n2,"class8":n8}))
    if total_points!=int(coverage["total_decoded_points"]) or total2!=int(coverage["total_class_2_ground_points"]): raise SystemExit("Combined LAZ counts do not match verified source manifest.")
    selected=int(valid.sum())
    if selected!=int(manifest["terrain"]["selected_ground_vertices"]): raise SystemExit(f"Selected vertices {selected} differ from runtime manifest.")
    rows,cols=np.nonzero(valid); allxyz=xyz[rows,cols]; ax,ay=allxyz[:,0],allxyz[:,1]

    # Identical Delaunay simplices are filtered twice; only max edge changes.
    xs=list(range(int(math.floor(scene["xmin"]/1000)*1000),int(math.ceil(scene["xmax"]/1000)*1000),1000))
    ys=list(range(int(math.floor(scene["ymin"]/1000)*1000),int(math.ceil(scene["ymax"]/1000)*1000),1000))
    stats={t:dict(triangles=0,vertices_with_partition_duplicates=0,xy_area_m2=0.0,surface_3d_area_m2=0.0,
                  discarded_triangles=0,discarded_xy_area_m2=0.0,discarded_3d_area_m2=0.0) for t in (5,8)}
    per_barrio={c:{str(t):dict(accepted_triangles_centroid=0,accepted_xy_area_centroid_m2=0.0,
                  accepted_3d_area_centroid_m2=0.0,discarded_triangles_centroid=0,discarded_xy_area_centroid_m2=0.0) for t in (5,8)} for c in barrios}
    t5=np.zeros(out_shape,dtype="uint16"); t8=np.zeros(out_shape,dtype="uint16")
    r5=np.zeros(out_shape,dtype="uint8"); r8=np.zeros(out_shape,dtype="uint8")
    partitions=[]; core_count=degenerate_count=0; used_xy={5:[],8:[]}
    for ty in ys:
        for tx in xs:
            core={"xmin":max(scene["xmin"],float(tx)),"ymin":max(scene["ymin"],float(ty)),
                  "xmax":min(scene["xmax"],float(tx+1000)),"ymax":min(scene["ymax"],float(ty+1000))}
            sel=(ax>=core["xmin"]-a.partition_halo_m)&(ax<=core["xmax"]+a.partition_halo_m)&(ay>=core["ymin"]-a.partition_halo_m)&(ay<=core["ymax"]+a.partition_halo_m)
            pxyz=allxyz[sel]; pxy=pxyz[:,:2]
            if len(pxyz)<3: raise SystemExit(f"Insufficient points in partition {tx},{ty}")
            try: tri=Delaunay(pxy)
            except QhullError as e: raise SystemExit(f"Delaunay failed in {tx},{ty}: {e}")
            simp=tri.simplices; tr=pxy[simp]; p0,p1,p2=tr[:,0],tr[:,1],tr[:,2]
            ab=p1-p0; bc=p2-p1; ca=p0-p2
            edge2=np.maximum.reduce((np.einsum("ij,ij->i",ab,ab),np.einsum("ij,ij->i",bc,bc),np.einsum("ij,ij->i",ca,ca)))
            cross=ab[:,0]*(p2[:,1]-p0[:,1])-ab[:,1]*(p2[:,0]-p0[:,0]); area=np.abs(cross)*.5
            cx=(p0[:,0]+p1[:,0]+p2[:,0])/3; cy=(p0[:,1]+p1[:,1]+p2[:,1])/3
            incore=(cx>=core["xmin"])&(cx<=core["xmax"])&(cy>=core["ymin"])&(cy<=core["ymax"])
            goodarea=area>.02; candidate=incore&goodarea; core_count+=int(incore.sum()); degenerate_count+=int((incore&~goodarea).sum())
            xyztri=pxyz[simp]; area3=np.linalg.norm(np.cross(xyztri[:,1]-xyztri[:,0],xyztri[:,2]-xyztri[:,0]),axis=1)*.5
            for t,limit,target,rej in ((5,25.0,t5,r5),(8,64.0,t8,r8)):
                keep=candidate&(edge2<=limit); bad=candidate&~keep
                goodidx=np.flatnonzero(keep); badidx=np.flatnonzero(bad)
                used=np.unique(simp[goodidx].reshape(-1)) if len(goodidx) else np.array([],dtype=np.int64)
                st=stats[t]; st["triangles"]+=len(goodidx); st["vertices_with_partition_duplicates"]+=len(used)
                st["xy_area_m2"]+=float(area[keep].sum()); st["surface_3d_area_m2"]+=float(area3[keep].sum())
                st["discarded_triangles"]+=len(badidx); st["discarded_xy_area_m2"]+=float(area[bad].sum()); st["discarded_3d_area_m2"]+=float(area3[bad].sum())
                if len(used): used_xy[t].append(pxyz[used,:2].astype(np.float64))
                burn_triangles(target,tr,goodidx,affine,MergeAlg.add); burn_triangles(rej,tr,badidx,affine,MergeAlg.replace)
                for code,g in barrios.items():
                    inside=contains_xy(g,cx,cy); accepted=keep&inside; discarded=bad&inside
                    pb=per_barrio[code][str(t)]
                    pb["accepted_triangles_centroid"]+=int(accepted.sum())
                    pb["accepted_xy_area_centroid_m2"]+=float(area[accepted].sum())
                    pb["accepted_3d_area_centroid_m2"]+=float(area3[accepted].sum())
                    pb["discarded_triangles_centroid"]+=int(discarded.sum())
                    pb["discarded_xy_area_centroid_m2"]+=float(area[discarded].sum())
            partitions.append({"id":f"e{tx}_n{ty}","input_vertices_including_halo":len(pxyz),
                "delaunay_simplices":len(simp),"centroid_in_core":int(incore.sum()),"valid_area_candidates":int(candidate.sum()),
                "accepted_5m":int((candidate&(edge2<=25)).sum()),"discarded_over_5m":int((candidate&(edge2>25)).sum()),
                "accepted_8m":int((candidate&(edge2<=64)).sum()),"discarded_over_8m":int((candidate&(edge2>64)).sum()),
                "discarded_xy_area_over_5m_m2":float(area[candidate&(edge2>25)].sum()),
                "discarded_xy_area_over_8m_m2":float(area[candidate&(edge2>64)].sum())})
            print(json.dumps(partitions[-1]))
    base=manifest["terrain"]
    if stats[8]["triangles"]!=int(base["triangle_count"]): raise SystemExit("8 m triangle count does not reconcile to verified runtime.")
    if stats[8]["vertices_with_partition_duplicates"]!=int(base["mesh_vertex_count_with_partition_duplicates"]): raise SystemExit("8 m vertex count does not reconcile to verified runtime.")
    if abs(stats[8]["xy_area_m2"]-float(base["supported_triangle_area_m2"]))>.01: raise SystemExit("8 m area does not reconcile to verified runtime.")

    buildings,bchecks=building_mask_build(geometry,a.runtime_root,affine,out_shape)
    seam=np.zeros(out_shape,dtype=bool); xx=x0+(np.arange(width)+.5)*cell; yy=y1-(np.arange(height)+.5)*cell
    for x in xs[1:]: seam|=np.broadcast_to((np.abs(xx-x)<=10)[None,:],out_shape)
    for y in ys[1:]: seam|=np.broadcast_to((np.abs(yy-y)<=10)[:,None],out_shape)
    seam &= union_mask
    per_results={}
    for code,g in barrios.items():
        bm=barrio_masks[code]; building=(buildings>0)&bm; open_ground=bm&~building
        name=str(bmeta[code]["properties"].get("NOM",code))
        item={"name":name,"official_polygon_area_m2":float(g.area),"rasterized_barrio_area_m2":float(bm.sum()*pixel),
              "rasterization_boundary_delta_m2":float(bm.sum()*pixel-g.area),"building_footprint_area_m2":float(building.sum()*pixel),
              "open_ground_area_m2":float(open_ground.sum()*pixel),"building_mesh_check":bchecks[code],"thresholds":{}}
        for t,terrain,rej in ((5,t5,r5),(8,t8,r8)):
            covered=(terrain>0)&bm; onopen=open_ground&(terrain>0); overlap=building&(terrain>0)
            uncovered=open_ground&(terrain==0); edgegap=uncovered&(rej>0); no_support=uncovered&(rej==0)
            seamopen=open_ground&seam; seamgap=seamopen&(terrain==0); seamover=(terrain>1)&seam&bm
            item["thresholds"][str(t)]={
                "tin_planimetric_covered_area_m2":float(covered.sum()*pixel),
                "tin_coverage_of_official_polygon_pct":float(100*covered.sum()*pixel/g.area),
                "tin_coverage_of_open_ground_pct":float(100*onopen.sum()/open_ground.sum()) if open_ground.sum() else None,
                "tin_on_open_ground_area_m2":float(onopen.sum()*pixel),
                "tin_overlap_building_footprints_m2":float(overlap.sum()*pixel),
                "uncovered_open_ground_m2":float(uncovered.sum()*pixel),
                "uncovered_due_to_edge_filter_m2":float(edgegap.sum()*pixel),
                "uncovered_without_valid_delaunay_triangle_m2":float(no_support.sum()*pixel),
                "edge_rejected_triangle_raster_footprint_m2":float(((rej>0)&bm).sum()*pixel),
                "partition_seam_open_ground_uncovered_m2":float(seamgap.sum()*pixel),
                "partition_seam_overlap_area_m2":float(seamover.sum()*pixel),
                "triangle_counts_and_areas_by_centroid":per_barrio[code][str(t)],
                "uncovered_open_ground_components":comp_stats(uncovered,pixel),
                "edge_filter_gap_components":comp_stats(edgegap,pixel),
                "no_delaunay_support_components":comp_stats(no_support,pixel)}
        per_results[code]=item

    for t in (5,8):
        st=stats[t]; unique=np.unique(np.concatenate(used_xy[t],axis=0),axis=0) if used_xy[t] else np.empty((0,2))
        st["unique_xy_vertices"]=int(len(unique))
        st["position_buffer_bytes"]=st["vertices_with_partition_duplicates"]*12
        st["index_buffer_bytes"]=st["triangles"]*12
        st["uv_buffer_bytes"]=st["vertices_with_partition_duplicates"]*8
        st["computed_normal_buffer_bytes"]=st["vertices_with_partition_duplicates"]*12
        st["mesh_buffers_on_disk_bytes"]=st["position_buffer_bytes"]+st["index_buffer_bytes"]
        st["threejs_gpu_geometry_estimate_bytes"]=st["position_buffer_bytes"]+st["index_buffer_bytes"]+st["uv_buffer_bytes"]+st["computed_normal_buffer_bytes"]
    ortho=manifest["orthophoto"]["runtime_preview_dimensions_pixels"]; texture_bytes=int(ortho["width"]*ortho["height"]*4)
    point_count=int(manifest["point_cloud_sample"]["point_count"]); point_buffers=point_count*16
    for t in (5,8):
        stats[t]["fixed_orthophoto_rgba8_texture_bytes"]=texture_bytes
        stats[t]["fixed_lidar_point_cloud_buffer_bytes"]=point_buffers
        stats[t]["estimated_scene_gpu_bytes_mesh_plus_orthophoto_plus_pointcloud"]=stats[t]["threejs_gpu_geometry_estimate_bytes"]+texture_bytes+point_count*15

    report={"status":"COMPLETE","title":"F21 TIN 5 m versus 8 m geometric comparison","created_utc":datetime.now(timezone.utc).isoformat(),
      "crs":"EPSG:25831","input_identity":{
        "geometry_report_sha256":sha(a.geometry_report),"coverage_manifest_sha256":sha(a.coverage_manifest),
        "runtime_8m_manifest_sha256":sha(manifest_path),"official_barrio_resource_sha256":sha(a.official_barrio_json),
        "official_barrio_resource_url":boundary_source.get("source_url"),"official_barrio_source_metadata":boundary_source,
        "official_boundaries":bmeta,"official_polygon_union_area_m2":float(union.area),
        "official_polygon_overlap_excess_area_m2":overlap_excess,"laz_tiles":input_records,
        "laz_total_decoded_points":total_points,"laz_class2_ground_points":total2,"laz_class8_keypoints":total8,
        "selected_real_grid_vertices":selected,"same_input_for_both_thresholds":True,
        "selection_method":"Nearest original class-2 Ground or class-8 Model Key Point return to each 2 m XY grid-cell centre; no generated/interpolated vertices.",
        "delaunay_method":"One Delaunay tessellation per 1 km partition with 10 m halo; identical simplices for both thresholds; centroid assigned to core; XY area >0.02 m2.",
        "partition_count":len(partitions),"partition_halo_m":a.partition_halo_m,"raster_cell_size_m":cell,
        "runtime_8m_reconciliation":{"status":"MATCHED","triangles_expected":int(base["triangle_count"]),"triangles_rebuilt":stats[8]["triangles"],
          "vertices_expected":int(base["mesh_vertex_count_with_partition_duplicates"]),"vertices_rebuilt":stats[8]["vertices_with_partition_duplicates"],
          "xy_area_expected_m2":float(base["supported_triangle_area_m2"]),"xy_area_rebuilt_m2":stats[8]["xy_area_m2"]}},
      "candidate_triangle_counts":{"delaunay_triangles_with_centroid_in_core":core_count,"degenerate_area_removed":degenerate_count},
      "variants":{str(t):stats[t] for t in (5,8)},"per_barrio":per_results,"partition_diagnostics":partitions,
      "partition_seam_raster_diagnostics":{"strip_half_width_m":10.0,"raster_cell_size_m":cell,
        "per_barrio":{c:{str(t):{"uncovered_open_ground_m2":per_results[c]["thresholds"][str(t)]["partition_seam_open_ground_uncovered_m2"],
                                    "overlap_area_m2":per_results[c]["thresholds"][str(t)]["partition_seam_overlap_area_m2"]} for t in (5,8)} for c in barrios}},
      "notes":[
        "The 5 m and 8 m variants use exactly the same 12 original LAZ files, SHA-256 identities, class filters, 2 m selected-return grid, 1 km partition extents, 10 m halos and Delaunay simplices. Only the maximum accepted triangle edge differs.",
        "Coverage percentage denominator is the exact projected area of each official Ajuntament polygon. Numerator is 1 m cell-centre rasterized TIN coverage in EPSG:25831; raster boundary delta is reported separately.",
        "TIN coverage area is planimetric XY coverage. Separate 3D surface area is calculated from XYZ triangle cross-products and attributed by triangle centroid; it is not the coverage numerator.",
        "Building overlap is a planimetric raster comparison against upward-facing horizontal triangles in original municipal 3D meshes, including retained precision triangles. It is a mesh-footprint proxy, not a cadastral footprint.",
        "Partition discontinuity is measured as uncovered open-ground area and duplicate coverage within 10 m strips around internal 1 km seams. This detects spatial gaps/overlaps; it is not a centimetric Z-step survey.",
        "Memory estimates include position, index, UV and computed-normal buffers used by Three.js. Orthophoto RGBA8 and LiDAR point-cloud buffers are fixed scene costs; browser allocator and driver duplication are excluded."
      ]}
    out=Path(a.output_root); out.mkdir(parents=True,exist_ok=True)
    (out/"F21_TERRAIN_GEOMETRIC_COMPARISON_REPORT.json").write_text(json.dumps(report,indent=2,ensure_ascii=False)+"\n")
    fields=["code","name","threshold_m","official_area_m2","tin_covered_area_m2","coverage_pct_official","open_ground_area_m2",
      "tin_open_ground_area_m2","tin_building_overlap_m2","uncovered_open_ground_m2","edge_filter_gap_m2","no_delaunay_support_m2",
      "accepted_triangles_centroid","discarded_triangles_centroid","discarded_xy_area_centroid_m2","largest_uncovered_component_m2","seam_uncovered_m2"]
    with (out/"F21_TERRAIN_GEOMETRIC_COMPARISON_BY_BARRIO.csv").open("w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=fields); w.writeheader()
        for code,br in per_results.items():
            for t in ("5","8"):
                v=br["thresholds"][t]; q=v["triangle_counts_and_areas_by_centroid"]
                w.writerow(dict(code=code,name=br["name"],threshold_m=t,official_area_m2=br["official_polygon_area_m2"],
                  tin_covered_area_m2=v["tin_planimetric_covered_area_m2"],coverage_pct_official=v["tin_coverage_of_official_polygon_pct"],
                  open_ground_area_m2=br["open_ground_area_m2"],tin_open_ground_area_m2=v["tin_on_open_ground_area_m2"],
                  tin_building_overlap_m2=v["tin_overlap_building_footprints_m2"],uncovered_open_ground_m2=v["uncovered_open_ground_m2"],
                  edge_filter_gap_m2=v["uncovered_due_to_edge_filter_m2"],no_delaunay_support_m2=v["uncovered_without_valid_delaunay_triangle_m2"],
                  accepted_triangles_centroid=q["accepted_triangles_centroid"],discarded_triangles_centroid=q["discarded_triangles_centroid"],
                  discarded_xy_area_centroid_m2=q["discarded_xy_area_centroid_m2"],
                  largest_uncovered_component_m2=v["uncovered_open_ground_components"]["largest_component_m2"],
                  seam_uncovered_m2=v["partition_seam_open_ground_uncovered_m2"]))
    import rasterio
    tif=out/"F21_TERRAIN_GEOMETRIC_COMPARISON_MASKS_1M_EPSG25831.tif"
    profile=dict(driver="GTiff",width=width,height=height,count=6,dtype="uint8",crs="EPSG:25831",transform=affine,
                 tiled=True,blockxsize=512,blockysize=512,compress="DEFLATE",predictor=2)
    with rasterio.open(tif,"w",**profile) as dst:
        dst.write((t5>0).astype("uint8"),1); dst.set_band_description(1,"TIN accepted max edge 5 m")
        dst.write((t8>0).astype("uint8"),2); dst.set_band_description(2,"TIN accepted max edge 8 m")
        dst.write(r5,3); dst.set_band_description(3,"Delaunay triangles rejected above 5 m")
        dst.write(r8,4); dst.set_band_description(4,"Delaunay triangles rejected above 8 m")
        dst.write(buildings,5); dst.set_band_description(5,"Original municipal building footprint proxy")
        dst.write(seam.astype("uint8"),6); dst.set_band_description(6,"10 m strips around 1 km partition seams")
        dst.update_tags(source="Original ICGC LAZ 2021-2023 and original municipal 3D meshes",
          official_barrio_source="Ajuntament de Barcelona Open Data: BarcelonaCiutat_Barris.json",
          raster_cell_size_m=str(cell),crs="EPSG:25831")
    md=["# F21 — Comparació geomètrica TIN 5 m / 8 m","",
      f"Estat: **{report['status']}** · CRS **EPSG:25831** · raster **{cell:g} m** · 12 cel·les LiDAR originals.","",
      "| Mètrica | TIN 5 m | TIN 8 m |","|---|---:|---:|"]
    for label,key,kind in [("Triangles acceptats","triangles","int"),("Vèrtexs amb duplicats de partició","vertices_with_partition_duplicates","int"),
      ("Vèrtexs XY únics","unique_xy_vertices","int"),("Àrea TIN projectada (m²)","xy_area_m2","num"),
      ("Superfície 3D (m²)","surface_3d_area_m2","num"),("Triangles descartats pel límit","discarded_triangles","int"),
      ("Àrea XY descartada (m²)","discarded_xy_area_m2","num"),("Buffers geomètrics en disc (MB)","mesh_buffers_on_disk_bytes","mb"),
      ("Geometria Three.js estimada (MB)","threejs_gpu_geometry_estimate_bytes","mb")]:
        vals=[]
        for t in (5,8):
            v=stats[t][key]; vals.append(f"{v:,}" if kind=="int" else (f"{v/1e6:,.2f}" if kind=="mb" else f"{v:,.2f}"))
        md.append(f"| {label} | {vals[0]} | {vals[1]} |")
    md+=["","## Cobertura per barri","",
      "| Barri | Àrea oficial (m²) | Cobertura 5 m | Cobertura 8 m | Forat obert 5 m (m²) | Forat obert 8 m (m²) | Solapament edificis 5 m (m²) | Solapament edificis 8 m (m²) |",
      "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for code,br in per_results.items():
        v5=br["thresholds"]["5"]; v8=br["thresholds"]["8"]
        md.append(f"| {code} · {br['name']} | {br['official_polygon_area_m2']:,.1f} | {v5['tin_coverage_of_official_polygon_pct']:.2f}% | {v8['tin_coverage_of_official_polygon_pct']:.2f}% | {v5['uncovered_open_ground_m2']:,.1f} | {v8['uncovered_open_ground_m2']:,.1f} | {v5['tin_overlap_building_footprints_m2']:,.1f} | {v8['tin_overlap_building_footprints_m2']:,.1f} |")
    md+=["","## Reconciliació del baseline 8 m","",
      f"**MATCHED**: {stats[8]['triangles']:,} triangles, {stats[8]['vertices_with_partition_duplicates']:,} vèrtexs amb duplicats i {stats[8]['xy_area_m2']:,.2f} m² d'àrea XY, idèntics al manifest del runtime acceptat.","",
      "## Diagnòstic de particions","",
      "Les bandes de 10 m al voltant de cada límit d'1 km es mesuren per buits de terreny o solapaments de cobertura; els valors per barri consten al JSON.","",
      "## Notes metodològiques",""]
    md.extend("- "+x for x in report["notes"])
    md += ["","## Identitat de fonts","",f"- Manifest LAZ SHA-256: {report['input_identity']['coverage_manifest_sha256']}",
      f"- Manifest runtime 8 m SHA-256: {report['input_identity']['runtime_8m_manifest_sha256']}",
      f"- GeoJSON oficial SHA-256: {report['input_identity']['official_barrio_resource_sha256']}",
      f"- Capa municipal: {boundary_source.get('source_layer')} · darrera edició: {boundary_source.get('source_layer_last_edit')}.",
      f"- Catàleg oficial actualitzat: {boundary_source.get('official_catalog_last_updated')}; distribució JSON 2024: {boundary_source.get('distribution_2024_json_download_result')}",""]
    (out/"F21_TERRAIN_GEOMETRIC_COMPARISON_REPORT.md").write_text("\n".join(md))
    print("F21_TERRAIN_GEOMETRIC_COMPARISON_RESULT",json.dumps({"status":"COMPLETE","selected_vertices":selected,
      "variants":{str(t):{k:stats[t][k] for k in ("triangles","vertices_with_partition_duplicates","unique_xy_vertices","xy_area_m2","discarded_triangles","discarded_xy_area_m2","mesh_buffers_on_disk_bytes","threejs_gpu_geometry_estimate_bytes")} for t in (5,8)},
      "report":str(out/"F21_TERRAIN_GEOMETRIC_COMPARISON_REPORT.json"),"geotiff":str(tif)},ensure_ascii=False))

if __name__=="__main__": main()
