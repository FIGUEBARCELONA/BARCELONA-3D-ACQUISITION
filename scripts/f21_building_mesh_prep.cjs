const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");
const { read } = require("cadkit-wasm/node");
const THREE = require("three");

const SOURCE = path.resolve("sources/data/F21_CARTOBCN");
const OUT = path.resolve("data/F21_THREEJS_GEOMETRY");
const REPORT = path.resolve("reports/F21_THREEJS_GEOMETRY");
const conversionPath = path.join(REPORT, "F21_LIBREDWG_CONVERSION.json");
const reportPath = path.join(REPORT, "F21_THREEJS_GEOMETRY_REPORT.json");

function sha256File(file) {
  const h = crypto.createHash("sha256");
  h.update(fs.readFileSync(file));
  return h.digest("hex");
}
function writeTyped(file, typed) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, Buffer.from(typed.buffer, typed.byteOffset, typed.byteLength));
  return { path: file, bytes: typed.byteLength, sha256: sha256File(file), elements: typed.length };
}
function worldBounds(bounds) {
  if (!bounds || !bounds.origin || !bounds.min || !bounds.max) return null;
  const origin = bounds.origin, min = bounds.min, max = bounds.max;
  return {
    origin,
    relative_min: min,
    relative_max: max,
    world_min: [origin[0] + min[0], origin[1] + min[1], origin[2] + min[2]],
    world_max: [origin[0] + max[0], origin[1] + max[1], origin[2] + max[2]],
    max_error: bounds.maxError,
  };
}
function makeMeshGeometry(positions, normals, colors, indices) {
  if (positions.length === 0 || indices.length === 0) throw new Error("No surface vertices or indices returned");
  if (positions.length % 3 !== 0) throw new Error("positions length is not divisible by 3");
  if (indices.length % 3 !== 0) throw new Error("indices length is not divisible by 3");
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  if (normals.length === positions.length) {
    geometry.setAttribute("normal", new THREE.BufferAttribute(normals, 3));
  } else {
    geometry.computeVertexNormals();
  }
  if (colors.length === positions.length) {
    geometry.setAttribute("color", new THREE.BufferAttribute(colors, 3, true));
  }
  geometry.setIndex(new THREE.BufferAttribute(indices, 1));
  geometry.computeBoundingBox();
  geometry.computeBoundingSphere();
  const object = new THREE.Mesh(geometry, new THREE.MeshStandardMaterial({ vertexColors: colors.length === positions.length }));
  if (!object.isMesh || !geometry.boundingBox || !geometry.boundingSphere) {
    throw new Error("Three.js BufferGeometry validation failed");
  }
  return { geometry, object };
}

if (!fs.existsSync(conversionPath)) throw new Error("Missing LibreDWG conversion report");
if (!fs.existsSync(reportPath)) throw new Error("Missing base Three.js topography report");
const conversion = JSON.parse(fs.readFileSync(conversionPath, "utf8"));
const report = JSON.parse(fs.readFileSync(reportPath, "utf8"));
report.generated_utc = new Date().toISOString();
report.pipeline.dwg_decoder = "GNU LibreDWG 0.15 (separate CLI; GPL-3.0-or-later)";
report.pipeline.cad_geometry_reader = "cadkit-wasm 0.5.8";
report.pipeline.threejs = "0.182.0";
report.pipeline.three_revision = THREE.REVISION;
report.conversion_summary = conversion.summary;
report.building_meshes = [];

for (const source of conversion.building_sources) {
  const barrio = source.barrio;
  const dxf = source.normalized_dxf_path;
  const sourceDwg = path.join(SOURCE, "building_3D_DWG", "Barri_" + barrio + "_MTM_DWG", "Barri_" + barrio + "_MTM_DWG.dwg");
  const entry = {
    barrio,
    source_dwg: sourceDwg,
    source_dwg_bytes: fs.existsSync(sourceDwg) ? fs.statSync(sourceDwg).size : null,
    source_dwg_sha256: fs.existsSync(sourceDwg) ? sha256File(sourceDwg) : null,
    normalized_dxf: dxf,
    normalized_dxf_bytes: fs.existsSync(dxf) ? fs.statSync(dxf).size : null,
    normalized_dxf_sha256: fs.existsSync(dxf) ? sha256File(dxf) : null,
    dxf_scan: source.dxf_scan,
    status: "PENDING",
  };
  let doc;
  let surface;
  const dir = path.join(OUT, "building_3d_" + barrio);
  fs.rmSync(dir, { recursive: true, force: true });
  try {
    if (!fs.existsSync(dxf)) throw new Error("Normalized DXF missing");
    doc = read(fs.readFileSync(dxf));
    const info = doc.info();
    const stats = doc.stats(0);
    const bbox = doc.bbox(0);
    entry.info = info;
    entry.stats = stats;
    entry.bbox = bbox;
    if (!stats || !stats.entities || stats.entities === 0) {
      entry.status = "CADKIT_READ_ZERO_ENTITIES";
    } else {
      surface = doc.surfaceMesh({
        model: 0,
        maxDepth: 32,
        expandInserts: true,
        maxWork: 20000000,
        tolerance: 0.001,
        maxSegments: 4000000,
        maxTriangles: 4000000,
        maxGeometryWork: 200000000,
        polylines: "auto",
        wires: true,
        outlines: true,
      });
      const meshReport = surface.report();
      const meshBounds = surface.bounds();
      const positions = surface.positions();
      const normals = surface.normals();
      const colors = surface.colors();
      const indices = surface.indices();
      const segments = surface.segments();
      const segmentColors = surface.segmentColors();
      const triangleItems = surface.triangleItems();
      const segmentItems = surface.segmentItems();

      if (positions.length === 0 || indices.length === 0 || meshReport.triangles === 0) {
        entry.status = "NO_TRIANGULATED_SURFACES";
        entry.geometry = { surface_mesh_report: meshReport, geospatial_bounds: worldBounds(meshBounds) };
      } else {
        const built = makeMeshGeometry(positions, normals, colors, indices);
        fs.mkdirSync(dir, { recursive: true });
        const buffers = {
          positions: writeTyped(path.join(dir, "positions.f32"), positions),
          indices: writeTyped(path.join(dir, "indices.u32"), indices),
          triangle_items: writeTyped(path.join(dir, "triangle_items.u32"), triangleItems),
        };
        if (normals.length === positions.length) buffers.normals = writeTyped(path.join(dir, "normals.f32"), normals);
        if (colors.length === positions.length) buffers.colors = writeTyped(path.join(dir, "colors.u8"), colors);
        if (segments.length > 0) buffers.segments = writeTyped(path.join(dir, "segments.f32"), segments);
        if (segmentColors.length > 0) buffers.segment_colors = writeTyped(path.join(dir, "segment_colors.u8"), segmentColors);
        if (segmentItems.length > 0) buffers.segment_items = writeTyped(path.join(dir, "segment_items.u32"), segmentItems);
        entry.geometry = {
          object_type: built.object.type,
          vertex_count: built.geometry.getAttribute("position").count,
          triangle_count: built.geometry.index.count / 3,
          index_count: built.geometry.index.count,
          local_bounds: {
            min: built.geometry.boundingBox.min.toArray(),
            max: built.geometry.boundingBox.max.toArray(),
            sphere_center: built.geometry.boundingSphere.center.toArray(),
            sphere_radius: built.geometry.boundingSphere.radius,
          },
          geospatial_bounds: worldBounds(meshBounds),
          surface_mesh_report: meshReport,
          layer_ranges: surface.layers(),
          buffers,
        };
        entry.status = (
          info.format === "dxf" &&
          meshReport.triangles > 0 &&
          meshReport.faces > 0 &&
          !meshReport.truncated &&
          meshReport.degenerate === 0
        ) ? "THREEJS_MESH_READY" : "PARTIAL_GEOMETRY";
        built.geometry.dispose();
      }
    }
  } catch (error) {
    entry.status = "FAILED";
    entry.error = String(error && error.stack || error);
  } finally {
    if (surface) surface.free();
    if (doc) doc.free();
  }
  report.building_meshes.push(entry);
}

const readyBuildings = report.building_meshes.filter(x => x.status === "THREEJS_MESH_READY").length;
const readyLines = (report.topography_lines || []).filter(x => x.status === "THREEJS_LINES_READY").length;
const bufferCount = (report.building_meshes || []).reduce((n, x) => n + Object.keys(x.geometry?.buffers || {}).length, 0)
  + (report.topography_lines || []).reduce((n, x) => n + Object.keys(x.geometry?.buffers || {}).length, 0);
report.summary = {
  building_packages_expected: 4,
  building_packages_threejs_mesh_ready: readyBuildings,
  topography_dgn_expected: 10,
  topography_dgn_threejs_lines_ready: readyLines,
  total_buffers_written: bufferCount,
  three_revision: THREE.REVISION,
  runtime_import: "NOT_PERFORMED",
};
report.status = (readyBuildings === 4 && readyLines === 10) ? "COMPLETE" : "PARTIAL";
fs.writeFileSync(reportPath, JSON.stringify(report, null, 2) + "\n");
fs.writeFileSync(
  path.join(REPORT, "F21_THREEJS_GEOMETRY_REPORT.sha256"),
  crypto.createHash("sha256").update(fs.readFileSync(reportPath)).digest("hex") + "  F21_THREEJS_GEOMETRY_REPORT.json\n"
);
console.log(JSON.stringify(report.summary, null, 2));
console.log("STATUS:", report.status);
if (report.status !== "COMPLETE") process.exit(2);
