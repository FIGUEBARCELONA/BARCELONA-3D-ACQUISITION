const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");
const { read } = require("cadkit-wasm/node");
const THREE = require("three");

const SOURCE = path.resolve("sources/data/F21_CARTOBCN");
const CONVERTED = path.resolve("work/F21_LIBREDWG");
const OUT = path.resolve("data/F21_THREEJS_GEOMETRY");
const REPORT = path.resolve("reports/F21_THREEJS_GEOMETRY");
fs.mkdirSync(OUT, { recursive: true });
fs.mkdirSync(REPORT, { recursive: true });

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
  const origin = bounds.origin;
  const min = bounds.min;
  const max = bounds.max;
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
  if (positions.length % 3 !== 0) throw new Error("positions length is not divisible by 3");
  if (normals.length !== positions.length) throw new Error("normal/position length mismatch");
  if (colors.length !== positions.length) throw new Error("color/position length mismatch");
  if (indices.length % 3 !== 0) throw new Error("indices length is not divisible by 3");
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  geometry.setAttribute("normal", new THREE.BufferAttribute(normals, 3));
  geometry.setAttribute("color", new THREE.BufferAttribute(colors, 3, true));
  geometry.setIndex(new THREE.BufferAttribute(indices, 1));
  geometry.computeBoundingBox();
  geometry.computeBoundingSphere();
  const object = new THREE.Mesh(geometry, new THREE.MeshStandardMaterial({ vertexColors: true }));
  if (!object.isMesh || !geometry.boundingBox || !geometry.boundingSphere) {
    throw new Error("Three.js BufferGeometry validation failed");
  }
  return { geometry, object };
}
function makeLineGeometry(segments, colors, components) {
  if (segments.length % components !== 0) throw new Error("line segment coordinate length mismatch");
  if (colors.length !== segments.length) throw new Error("line color/position length mismatch");
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(segments, components));
  geometry.setAttribute("color", new THREE.BufferAttribute(colors, components, true));
  geometry.computeBoundingBox();
  geometry.computeBoundingSphere();
  const object = new THREE.LineSegments(geometry, new THREE.LineBasicMaterial({ vertexColors: true }));
  if (!object.isLineSegments || !geometry.boundingBox) {
    throw new Error("Three.js LineSegments validation failed");
  }
  return { geometry, object };
}

const report = {
  project: "Barcelona 3D — F21 pilot",
  generated_utc: new Date().toISOString(),
  pipeline: {
    dwg_decoder: "GNU LibreDWG 0.15 (separate CLI; GPL-3.0-or-later)",
    cad_geometry_reader: "cadkit-wasm 0.5.8",
    threejs: "0.182.0",
    three_revision: THREE.REVISION,
    source_crs: "EPSG:25831",
    source_units: "metre",
    floating_origin_policy: "Float32 positions remain relative to each geometry origin; Float64 origin is stored in metadata.",
  },
  building_meshes: [],
  topography_lines: [],
  limitations: [
    "This creates detached Three.js-compatible geometry buffers; it does not modify or import into the canonical runtime.",
    "Original DGN/DWG files remain unchanged and authoritative.",
    "The building DWG is decoded by LibreDWG to DXF before cadkit-wasm triangulates standard DXF MESH entities.",
  ],
};

function processBuilding(barrio) {
  const dxf = path.join(CONVERTED, "Barri_" + barrio + "_MTM_DWG.dxf");
  const source = path.join(SOURCE, "building_3D_DWG", "Barri_" + barrio + "_MTM_DWG", "Barri_" + barrio + "_MTM_DWG.dwg");
  const entry = {
    barrio,
    source_dwg: source,
    source_dwg_bytes: fs.statSync(source).size,
    source_dwg_sha256: sha256File(source),
    intermediate_dxf: dxf,
    intermediate_dxf_bytes: fs.statSync(dxf).size,
    intermediate_dxf_sha256: sha256File(dxf),
    status: "PENDING",
  };
  let doc;
  let surface;
  try {
    doc = read(fs.readFileSync(dxf));
    const info = doc.info();
    const stats = doc.stats(0);
    const bbox = doc.bbox(0);
    entry.info = info;
    entry.stats = stats;
    entry.bbox = bbox;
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

    const built = makeMeshGeometry(positions, normals, colors, indices);
    const builtLines = makeLineGeometry(segments, segmentColors, 3);
    const dir = path.join(OUT, "building_3d_" + barrio);
    fs.mkdirSync(dir, { recursive: true });
    const buffers = {
      positions: writeTyped(path.join(dir, "positions.f32"), positions),
      normals: writeTyped(path.join(dir, "normals.f32"), normals),
      colors: writeTyped(path.join(dir, "colors.u8"), colors),
      indices: writeTyped(path.join(dir, "indices.u32"), indices),
      triangle_items: writeTyped(path.join(dir, "triangle_items.u32"), triangleItems),
      segments: writeTyped(path.join(dir, "segments.f32"), segments),
      segment_colors: writeTyped(path.join(dir, "segment_colors.u8"), segmentColors),
      segment_items: writeTyped(path.join(dir, "segment_items.u32"), segmentItems),
    };
    entry.geometry = {
      object_type: built.object.type,
      vertex_count: built.geometry.getAttribute("position").count,
      triangle_count: built.geometry.index.count / 3,
      index_count: built.geometry.index.count,
      line_segment_count: builtLines.geometry.getAttribute("position").count / 2,
      line_object_type: builtLines.object.type,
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
      meshReport.degenerate === 0 &&
      built.geometry.index.count > 0
    ) ? "THREEJS_MESH_READY" : "PARTIAL_GEOMETRY";
    built.geometry.dispose();
    builtLines.geometry.dispose();
  } catch (error) {
    entry.status = "FAILED";
    entry.error = String(error && error.stack || error);
  } finally {
    if (surface) surface.free();
    if (doc) doc.free();
  }
  report.building_meshes.push(entry);
}

function processTopography(file, label, folder) {
  const source = path.join(SOURCE, folder, file);
  const entry = {
    label,
    source_dgn: source,
    source_dgn_bytes: fs.statSync(source).size,
    source_dgn_sha256: sha256File(source),
    status: "PENDING",
  };
  let doc;
  let lines;
  try {
    doc = read(fs.readFileSync(source));
    const info = doc.info();
    const stats = doc.stats(0);
    lines = doc.lineBuffer({
      model: 0,
      maxDepth: 32,
      expandInserts: true,
      maxWork: 20000000,
      tolerance: 0.001,
      maxSegments: 4000000,
      threeD: true,
      background: null,
    });
    const lineReport = lines.report();
    const lineBounds = lines.bounds();
    const segments = lines.segments();
    const colors = lines.segmentColors();
    const components = lines.components();
    const built = makeLineGeometry(segments, colors, components);
    const dir = path.join(OUT, "topography_lines", label);
    fs.mkdirSync(dir, { recursive: true });
    const buffers = {
      segments: writeTyped(path.join(dir, "segments.f32"), segments),
      colors: writeTyped(path.join(dir, "colors.u8"), colors),
    };
    entry.info = info;
    entry.stats = stats;
    entry.geometry = {
      object_type: built.object.type,
      components_per_endpoint: components,
      endpoint_count: built.geometry.getAttribute("position").count,
      line_segment_count: built.geometry.getAttribute("position").count / 2,
      local_bounds: {
        min: built.geometry.boundingBox.min.toArray(),
        max: built.geometry.boundingBox.max.toArray(),
      },
      geospatial_bounds: worldBounds(lineBounds),
      line_buffer_report: lineReport,
      buffers,
    };
    entry.status = (
      info.format === "dgn_v8" &&
      lineReport.segments > 0 &&
      !lineReport.truncated &&
      built.geometry.getAttribute("position").count > 0
    ) ? "THREEJS_LINES_READY" : "PARTIAL_GEOMETRY";
    built.geometry.dispose();
  } catch (error) {
    entry.status = "FAILED";
    entry.error = String(error && error.stack || error);
  } finally {
    if (lines) lines.free();
    if (doc) doc.free();
  }
  report.topography_lines.push(entry);
}

for (const barrio of ["01", "08", "09", "10"]) processBuilding(barrio);

const currentDgn = [
  ["01_el_Raval_Topo1000.dgn", "current_01_el_raval", "current_topography_DGN"],
  ["08_Antiga_Esquerra_Eixample_Topo1000.dgn", "current_08_antiga_esquerra", "current_topography_DGN"],
  ["09_Nova_Esquerra_Eixample_Topo1000.dgn", "current_09_nova_esquerra", "current_topography_DGN"],
  ["10_Sant_Antoni_Topo1000.dgn", "current_10_sant_antoni", "current_topography_DGN"],
];
for (const [file, label, folder] of currentDgn) processTopography(file, label, folder);

const sheetDgn = [
  ["O17D_Topografic_ETRS89.dgn", "sheet_O17D", "sheets_DGN"],
  ["O18B_Topografic_ETRS89.dgn", "sheet_O18B", "sheets_DGN"],
  ["O18D_Topografic_ETRS89.dgn", "sheet_O18D", "sheets_DGN"],
  ["P17C_Topografic_ETRS89.dgn", "sheet_P17C", "sheets_DGN"],
  ["P18A_Topografic_ETRS89.dgn", "sheet_P18A", "sheets_DGN"],
  ["P18C_Topografic_ETRS89.dgn", "sheet_P18C", "sheets_DGN"],
];
for (const [file, label, folder] of sheetDgn) processTopography(file, label, folder);

const readyBuildings = report.building_meshes.filter(x => x.status === "THREEJS_MESH_READY").length;
const readyLines = report.topography_lines.filter(x => x.status === "THREEJS_LINES_READY").length;
report.summary = {
  building_packages_expected: 4,
  building_packages_threejs_mesh_ready: readyBuildings,
  topography_dgn_expected: 10,
  topography_dgn_threejs_lines_ready: readyLines,
  total_buffers_written: [...report.building_meshes, ...report.topography_lines]
    .reduce((n, x) => n + Object.keys(x.geometry?.buffers || {}).length, 0),
  three_revision: THREE.REVISION,
  runtime_import: "NOT_PERFORMED",
};
report.status = (readyBuildings === 4 && readyLines === 10) ? "COMPLETE" : "PARTIAL";
fs.writeFileSync(path.join(REPORT, "F21_THREEJS_GEOMETRY_REPORT.json"), JSON.stringify(report, null, 2) + "\n");
fs.writeFileSync(
  path.join(REPORT, "F21_THREEJS_GEOMETRY_REPORT.sha256"),
  crypto.createHash("sha256").update(fs.readFileSync(path.join(REPORT, "F21_THREEJS_GEOMETRY_REPORT.json"))).digest("hex") + "  F21_THREEJS_GEOMETRY_REPORT.json\n"
);
console.log(JSON.stringify(report.summary, null, 2));
console.log("STATUS:", report.status);
if (report.status !== "COMPLETE") process.exit(2);
