#!/usr/bin/env python3
from __future__ import annotations
import concurrent.futures, hashlib, json, pathlib, re, shutil, subprocess, time, urllib.request, zipfile
from datetime import datetime, timezone

ROOT=pathlib.Path("data/F21_CARTOBCN")
REPORT=pathlib.Path("reports/F21_CARTOBCN")
ROOT.mkdir(parents=True,exist_ok=True); REPORT.mkdir(parents=True,exist_ok=True)
SHEETS=["O17D","O18B","O18D","P17C","P18A","P18C"]
NEIGHBOURHOODS={"10":"Sant_Antoni","01":"el_Raval","08":"Antiga_Esquerra_Eixample","09":"Nova_Esquerra_Eixample"}
SHEET_BOUNDS={
"O17D":[429285.127,4581652.300,429986.401,4582121.665],
"O18B":[429280.604,4581189.710,429981.927,4581659.066],
"O18D":[429276.090,4580727.110,429977.454,4581196.476],
"P17C":[429981.927,4581645.594,430683.161,4582114.890],
"P18A":[429977.454,4581182.995,430678.737,4581652.300],
"P18C":[429972.980,4580720.415,430674.303,4581189.710],
}
BARRIO_BOUNDS={
"10":[428881.008,4580718.405,430408.288,4581983.155],
"01":[430018.618,4580195.745,431677.342,4581936.984],
"08":[428405.997,4581521.077,430220.330,4582987.305],
"09":[428282.674,4580773.298,429644.565,4582461.567],
}
BBOX=[429589.59657332767,4580784.473179082,430477.97575666854,4581852.874554151]
HEADERS={"User-Agent":"F21-Barcelona-3D-source-recovery/1.1","Accept":"*/*"}
manifest={"project":"Barcelona 3D — F21 pilot","generated_utc":datetime.now(timezone.utc).isoformat(),"crs":"EPSG:25831","bbox":BBOX,"status":"RUNNING","assets":[],"failures":[],"checks":[],"notes":["Original municipal files are preserved byte-for-byte.","Product 69 sheet-series downloads are separate from product 93 current neighbourhood topography.","Product 146 3D building models are separate from the topographic DGN files.","No engine import is claimed by this acquisition workflow."]}

def sha(path):
 h=hashlib.sha256()
 with pathlib.Path(path).open("rb") as f:
  for b in iter(lambda:f.read(1024*1024),b""):h.update(b)
 return h.hexdigest()

def download(item):
 category,url,path,ext=item
 path=pathlib.Path(path);path.parent.mkdir(parents=True,exist_ok=True)
 req=urllib.request.Request(url,headers=HEADERS)
 last=None
 for attempt in range(1,3):
  try:
   with urllib.request.urlopen(req,timeout=60) as r:
    headers=dict(r.headers.items());h=hashlib.sha256();n=0;tmp=path.with_name(path.name+".part")
    with tmp.open("wb") as out:
     while True:
      b=r.read(1024*1024)
      if not b:break
      out.write(b);h.update(b);n+=len(b)
    if n<128:raise RuntimeError(f"short response {n} bytes")
    first=tmp.read_bytes()[:32]
    if first.lstrip().lower().startswith((b"<html",b"<!doctype html")):raise RuntimeError("HTML response, not source binary")
    tmp.replace(path)
    return {"category":category,"url":url,"path":str(path),"bytes":n,"sha256":h.hexdigest(),"content_type":headers.get("Content-Type"),"content_disposition":headers.get("Content-Disposition"),"signature_hex":first[:16].hex(),"status":"DOWNLOADED","extension":ext}
  except Exception as e:
   last=repr(e);time.sleep(attempt)
 return {"category":category,"url":url,"path":str(path),"status":"FAILED","error":last}

tasks=[]
for c in SHEETS:
 tasks.append((f"sheet_dgn_{c}",f"https://w20.bcn.cat/CartoBCN/getFile.ashx?prod=69.{c}.15",ROOT/"sheets_DGN"/f"{c}_Topografic_ETRS89.dgn",".dgn"))
 tasks.append((f"sheet_dwg_{c}",f"https://w20.bcn.cat/CartoBCN/getFile.ashx?prod=69.{c}.18",ROOT/"sheets_DWG"/f"{c}_Topografic_ETRS89.dwg",".dwg"))
for c,n in NEIGHBOURHOODS.items():
 tasks.append((f"current_topography_{c}",f"https://w20.bcn.cat/CartoBCN/getFile.ashx?prod=93.{c}.1",ROOT/"current_topography_DGN"/f"{c}_{n}_Topo1000.dgn",".dgn"))
 tasks.append((f"building_3d_{c}",f"https://w20.bcn.cat/CartoBCN/getFile.ashx?prod=146.{c}.47",ROOT/"building_3D_DWG"/f"Barri_{c}_MTM_DWG.zip",".zip"))

with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
 results=list(ex.map(download,tasks))
manifest["assets"].extend(results)
for r in results:
 if r["status"]!="DOWNLOADED":manifest["failures"].append(r)

# Validate and extract building ZIPs.
for r in results:
 if r["status"]=="DOWNLOADED" and r["category"].startswith("building_3d_"):
  p=pathlib.Path(r["path"])
  try:
   assert zipfile.is_zipfile(p),"not ZIP"
   with zipfile.ZipFile(p) as z:
    bad=z.testzip()
    if bad:raise RuntimeError(f"CRC error: {bad}")
    members=[]
    for info in z.infolist():
     name=pathlib.PurePosixPath(info.filename)
     if name.is_absolute() or ".." in name.parts:raise RuntimeError("unsafe archive member")
     members.append({"name":info.filename,"bytes":info.file_size,"crc32":f"{info.CRC:08x}"})
    target=p.parent/p.stem;z.extractall(target)
   manifest["checks"].append({"category":r["category"],"zip_crc":"PASS","members":members,"extracted_to":str(target)})
  except Exception as e:manifest["failures"].append({"category":r["category"],"zip_check":"FAILED","error":repr(e)})

def inspect_dgn(path):
 out={"path":str(path),"bytes":path.stat().st_size,"sha256":sha(path)}
 try:
  import ezdgn
  doc=ezdgn.read_v8(str(path));models=[];allxy=[]
  for m in doc.models:
   counts={};pts=[]
   for ent in m.entities:
    k=f"{getattr(ent,'level','')}:{ent.dxftype()}";counts[k]=counts.get(k,0)+1
    d=getattr(ent,"data",None)
    if d is None:continue
    for attr in ("vertices","points","coordinates"):
     if not hasattr(d,attr):continue
     try:
      vals=getattr(d,attr)
      if callable(vals):vals=vals()
      for v in vals:
       q=getattr(v,"master",None)
       if q is not None and len(q)>=2:p=(float(q[0]),float(q[1]))
       elif isinstance(v,(list,tuple)) and len(v)>=2:p=(float(v[0]),float(v[1]))
       else:continue
       if abs(p[0])<1e10 and abs(p[1])<1e10:pts.append(p)
     except Exception:pass
   bounds=[min(p[0] for p in pts),min(p[1] for p in pts),max(p[0] for p in pts),max(p[1] for p in pts)] if pts else None
   if pts:allxy.extend(pts)
   models.append({"name":str(getattr(getattr(m,"metadata",None),"name","")),"dimension":str(getattr(getattr(m,"metadata",None),"dimension","")),"master_unit":str(getattr(getattr(m,"metadata",None),"master_unit","")),"entities":len(m.entities),"counts":counts,"bounds_xy":bounds,"coordinate_samples":len(pts)})
  out.update({"status":"READ_OK","models":models})
  if allxy:out["bounds_xy"]=[min(p[0] for p in allxy),min(p[1] for p in allxy),max(p[0] for p in allxy),max(p[1] for p in allxy)]
 except Exception as e:out.update({"status":"READ_FAILED_OR_UNSUPPORTED","error":repr(e)})
 return out

dgn_reports=[]
for path in sorted(list((ROOT/"sheets_DGN").glob("*.dgn"))+list((ROOT/"current_topography_DGN").glob("*.dgn"))):
 if path.exists() and path.stat().st_size:
  r=inspect_dgn(path);dgn_reports.append(r)
  name=path.stem.split("_")[0]
  expected=SHEET_BOUNDS.get(name) or BARRIO_BOUNDS.get(name)
  if r.get("bounds_xy") and expected:
   b=r["bounds_xy"]
   r["expected_source_bounds"]=expected
   r["bounds_within_source_extent_5m"]=(
    b[0]>=expected[0]-5 and b[1]>=expected[1]-5 and b[2]<=expected[2]+5 and b[3]<=expected[3]+5
   )
(REPORT/"dgn_coordinate_report.json").write_text(json.dumps(dgn_reports,ensure_ascii=False,indent=2)+"\n")

# Parse DWG geometry through LibreDWG when available; preserve the source DWG/ZIP regardless.
dwgread=shutil.which("dwgread")
dwg_reports=[]
for zip_path in sorted((ROOT/"building_3D_DWG").glob("*.zip")):
 code=zip_path.name.split("_")[1] if "_" in zip_path.name else ""
 folder=zip_path.parent/zip_path.stem
 for dwg in sorted(folder.rglob("*.dwg")) if folder.exists() else []:
  row={"path":str(dwg),"bytes":dwg.stat().st_size,"sha256":sha(dwg),"dwgread_available":bool(dwgread)}
  if dwgread:
   geo=REPORT/(dwg.stem+"_libredwg.geojson")
   p=subprocess.run([dwgread,"-O","GeoJSON","-o",str(geo),str(dwg)],capture_output=True,text=True,timeout=300)
   row["reader_returncode"]=p.returncode
   row["reader_stderr"]=p.stderr[-3000:]
   if p.returncode==0 and geo.exists():
    try:
     data=json.loads(geo.read_text(encoding="utf-8"))
     coords=[]
     def walk(v):
      if isinstance(v,(list,tuple)):
       if len(v)>=2 and all(isinstance(q,(int,float)) for q in v[:2]):
        coords.append(tuple(float(q) for q in v[:3]))
       else:
        for q in v:walk(q)
     for f in data.get("features",[]):
      walk((f.get("geometry") or {}).get("coordinates"))
     if coords:
      row["feature_count"]=len(data.get("features",[]))
      row["coordinate_bounds"]=[min(p[0] for p in coords),min(p[1] for p in coords),max(p[0] for p in coords),max(p[1] for p in coords)]
      row["z_bounds"]=[min(p[2] for p in coords if len(p)>2),max(p[2] for p in coords if len(p)>2)] if any(len(p)>2 for p in coords) else None
      row["geometry_status"]="GEOJSON_COORDINATES_EXTRACTED"
     else:row["geometry_status"]="NO_COORDINATES_IN_LIBREDWG_GEOJSON"
    except Exception as e:row["geometry_status"]="GEOJSON_PARSE_FAILED";row["geometry_error"]=repr(e)
    try:geo.unlink()
    except Exception:pass
   else:row["geometry_status"]="LIBREDWG_READ_FAILED"
  else:row["geometry_status"]="NO_LIBREDWG_READER"
  dwg_reports.append(row)
(REPORT/"dwg_coordinate_report.json").write_text(json.dumps(dwg_reports,ensure_ascii=False,indent=2)+"\n")

# Final manifest.
manifest["summary"]={"expected_downloads":len(tasks),"downloaded":sum(x["status"]=="DOWNLOADED" for x in results),"failed":sum(x["status"]!="DOWNLOADED" for x in results),"dgn_read_ok":sum(x.get("status")=="READ_OK" for x in dgn_reports),"dgn_reports":len(dgn_reports),"dwg_reports":len(dwg_reports),"libredwg_available":bool(dwgread)}
manifest["status"]="COMPLETE" if manifest["summary"]["downloaded"]==len(tasks) and not manifest["failures"] else "PARTIAL"
(REPORT/"F21_CARTOBCN_MANIFEST.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n")
(REPORT/"F21_CARTOBCN_MANIFEST.sha256").write_text(sha(REPORT/"F21_CARTOBCN_MANIFEST.json")+"  F21_CARTOBCN_MANIFEST.json\n")
print(json.dumps(manifest["summary"],ensure_ascii=False,indent=2))
print("OVERALL:",manifest["status"])
