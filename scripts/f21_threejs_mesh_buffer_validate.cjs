const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");
const THREE = require("three");

const REPORT_DIR = path.resolve("reports/F21_THREEJS_GEOMETRY");
const DATA_DIR = path.resolve("data/F21_THREEJS_GEOMETRY");
const REPORT_PATH = path.join(REPORT_DIR, "F21_THREEJS_GEOMETRY_REPORT.json");

function sha256File(file) {
  return crypto.createHash("sha256").update(fs.readFileSync(file)).digest("hex");
}
function typedFloat32(file) {
  const b = fs.readFileSync(file);
  if (b.byteLength % 4 !== 0) throw new Error("Float32 buffer byte length is not divisible by 4: " + file);
  return new Float32Array(b.buffer, b.byteOffset, b.byteLength / 4);
}
function finiteArray(values, label) {
  for (let i = 0; i < values.length; i++) {
    if (!Number.isFinite(values[i])) throw new Error(label + " contains a non-finite value at " + i);
  }
}
function main() {
  const report = JSON.parse(fs.readFileSync(REPORT_PATH, "utf8"));
  const validation = {
    generated_utc: new Date().toISOString(),
    three_version: "0.182.0",
    three_revision: THREE.REVISION,
    buildings: [],
  };

  for (const entry of report.building_meshes || []) {
    const result = { barrio: entry.barrio, status: "PENDING" };
    try {
      const acceptedSourceStatuses = ["MESH_BUFFERS_PREPARED", "MESH_BUFFERS_PREPARED_WITH_ZERO_AREA_FACES_OMITTED"];
      if (!acceptedSourceStatuses.includes(entry.status)) {
        result.status = "SOURCE_EXPORT_NOT_READY";
        result.source_status = entry.status;
        validation.buildings.push(result);
        continue;
      }
      const metaPath = path.resolve(entry.meta_path);
      const meta = JSON.parse(fs.readFileSync(metaPath, "utf8"));
      if (!entry.mesh_count_matches_dxf_scan) throw new Error("ezdxf MESH count does not match the normalized DXF entity scan.");
      if (meta.source_mesh.mesh_entity_count !== entry.mesh_entity_count || entry.mesh_entity_count !== entry.dxf_mesh_entity_count) throw new Error("MESH entity inventory does not reconcile with the source DXF scan.");
      if (meta.source.declared_crs !== "EPSG:25831" || meta.source.units !== "metre") throw new Error("Source CRS or units metadata is not the expected verified value.");
      if (!(meta.geospatial.float32_error_bound_m < 0.001)) throw new Error("Float32 local-coordinate error bound exceeds 1 mm.");
      const posPath = path.resolve(meta.exported_geometry.buffers.positions.path);
      const normPath = path.resolve(meta.exported_geometry.buffers.normals.path);
      const itemsPath = path.resolve(meta.exported_geometry.items_path);
      const positions = typedFloat32(posPath);
      const normals = typedFloat32(normPath);
      if (positions.length === 0 || positions.length % 9 !== 0) throw new Error("Position buffer is not a non-empty triangle list.");
      if (normals.length !== positions.length) throw new Error("Normal and position buffer lengths differ.");
      finiteArray(positions, "positions");
      finiteArray(normals, "normals");

      let minNormalLength = Infinity;
      let maxNormalLength = 0;
      for (let i = 0; i < normals.length; i += 3) {
        const n = Math.hypot(normals[i], normals[i + 1], normals[i + 2]);
        minNormalLength = Math.min(minNormalLength, n);
        maxNormalLength = Math.max(maxNormalLength, n);
      }
      if (minNormalLength < 0.999 || maxNormalLength > 1.001) {
        throw new Error("Face normals are not unit length within tolerance.");
      }

      let minTriangleArea2 = Infinity;
      let maxTriangleArea2 = 0;
      for (let i = 0; i < positions.length; i += 9) {
        const abx = positions[i + 3] - positions[i];
        const aby = positions[i + 4] - positions[i + 1];
        const abz = positions[i + 5] - positions[i + 2];
        const acx = positions[i + 6] - positions[i];
        const acy = positions[i + 7] - positions[i + 1];
        const acz = positions[i + 8] - positions[i + 2];
        const cx = aby * acz - abz * acy;
        const cy = abz * acx - abx * acz;
        const cz = abx * acy - aby * acx;
        const area2 = Math.hypot(cx, cy, cz);
        if (!(area2 > 1e-10)) throw new Error("Exported geometry contains a zero-area triangle at triangle " + (i / 9));
        const nx = normals[i], ny = normals[i + 1], nz = normals[i + 2];
        const alignment = (cx * nx + cy * ny + cz * nz) / area2;
        if (alignment < 0.999) throw new Error("Face normal orientation mismatch at triangle " + (i / 9));
        if (Math.abs(normals[i + 3] - nx) > 1e-6 || Math.abs(normals[i + 4] - ny) > 1e-6 || Math.abs(normals[i + 5] - nz) > 1e-6 || Math.abs(normals[i + 6] - nx) > 1e-6 || Math.abs(normals[i + 7] - ny) > 1e-6 || Math.abs(normals[i + 8] - nz) > 1e-6) {
          throw new Error("Flat-shaded triangle normals differ between vertices at triangle " + (i / 9));
        }
        minTriangleArea2 = Math.min(minTriangleArea2, area2);
        maxTriangleArea2 = Math.max(maxTriangleArea2, area2);
      }

      const geometry = new THREE.BufferGeometry();
      geometry.setAttribute("position", new THREE.BufferAttribute(positions, 3));
      geometry.setAttribute("normal", new THREE.BufferAttribute(normals, 3));
      geometry.computeBoundingBox();
      geometry.computeBoundingSphere();
      const mesh = new THREE.Mesh(geometry, new THREE.MeshStandardMaterial());
      if (!mesh.isMesh || !geometry.boundingBox || !geometry.boundingSphere) {
        throw new Error("Three.js Mesh/BufferGeometry construction failed.");
      }

      const origin = meta.geospatial.origin_float64;
      const sourceBounds = meta.geospatial.world_bounds;
      const localMin = geometry.boundingBox.min.toArray();
      const localMax = geometry.boundingBox.max.toArray();
      const worldMin = [localMin[0] + origin[0], localMin[1] + origin[1], localMin[2] + origin[2]];
      const worldMax = [localMax[0] + origin[0], localMax[1] + origin[1], localMax[2] + origin[2]];
      const tolerance = 0.002;
      const withinSourceBounds = worldMin.every((v, i) => v >= sourceBounds.min[i] - tolerance)
        && worldMax.every((v, i) => v <= sourceBounds.max[i] + tolerance);
      if (!withinSourceBounds) throw new Error("Three.js geometry bounds exceed original MESH source bounds.");

      if (sha256File(posPath) !== meta.exported_geometry.buffers.positions.sha256) throw new Error("Position buffer SHA-256 mismatch.");
      if (sha256File(normPath) !== meta.exported_geometry.buffers.normals.sha256) throw new Error("Normal buffer SHA-256 mismatch.");
      if (sha256File(itemsPath) !== meta.exported_geometry.items_sha256) throw new Error("MESH item map SHA-256 mismatch.");
      const items = JSON.parse(fs.readFileSync(itemsPath, "utf8"));
      if (items.length !== meta.source_mesh.mesh_entity_count) throw new Error("Per-entity inventory does not include every original MESH entity.");
      let expectedStart = 0;
      let itemFaces = 0;
      let itemTriangles = 0;
      let itemDegenerate = 0;
      for (const item of items) {
        if (!Number.isInteger(item.start_vertex) || !Number.isInteger(item.vertex_count) || item.vertex_count < 0) throw new Error("Invalid MESH entity buffer range.");
        if (item.start_vertex !== expectedStart) throw new Error("MESH entity vertex ranges are not contiguous.");
        if (item.vertex_count % 3 !== 0 || item.vertex_count !== item.triangle_count * 3) throw new Error("MESH entity range is not a whole number of source triangles.");
        if (item.triangle_count + item.degenerate_count !== item.face_count) throw new Error("Source face accounting does not reconcile for MESH entity " + item.handle);
        expectedStart += item.vertex_count;
        itemFaces += item.face_count;
        itemTriangles += item.triangle_count;
        itemDegenerate += item.degenerate_count;
      }
      if (expectedStart !== positions.length / 3) throw new Error("MESH entity ranges do not cover the position buffer.");
      if (itemFaces !== meta.source_mesh.source_face_count) throw new Error("Per-entity source face count does not match original MESH inventory.");
      if (itemTriangles !== meta.exported_geometry.triangle_count || itemTriangles !== positions.length / 9) throw new Error("Per-entity triangle count does not match Three.js position buffer.");
      if (itemDegenerate !== meta.exported_geometry.degenerate_faces + meta.exported_geometry.degenerate_triangles) throw new Error("Per-entity degenerate face count does not reconcile.");
      if (meta.source_mesh.source_face_count !== meta.exported_geometry.triangle_count + meta.exported_geometry.degenerate_faces) throw new Error("Source faces do not reconcile to emitted triangles plus omitted zero-area faces.");
      if (meta.source_mesh.face_size_histogram["3"] !== meta.source_mesh.source_face_count) throw new Error("Source MESH contains non-triangle faces outside the validated triangle-only export path.");
      if (meta.exported_geometry.invalid_entities !== 0 || meta.exported_geometry.degenerate_triangles !== 0 || meta.exported_geometry.nonplanar_faces !== 0 || meta.exported_geometry.fan_fallback_faces !== 0 || meta.exported_geometry.untriangulable_faces !== 0) throw new Error("Source geometry contains unresolved export exceptions.");
      const zeroAreaDetails = meta.exported_geometry.degenerate_face_details || [];
      if (zeroAreaDetails.length !== meta.exported_geometry.degenerate_faces) throw new Error("Zero-area source-face diagnostic inventory is incomplete.");
      if (zeroAreaDetails.some(x => x.reason !== "ZERO_AREA_SOURCE_FACE" || x.max_area2_m2 > 1e-10)) throw new Error("At least one omitted source face is not proven zero-area.");
      if (Object.entries(meta.source_mesh.subdivision_levels_histogram).some(([level, count]) => level !== "0" && count > 0)) throw new Error("MESH subdivision levels require exact subdivision-surface evaluation.");
      if (entry.status === "MESH_BUFFERS_PREPARED_WITH_ZERO_AREA_FACES_OMITTED" && zeroAreaDetails.length === 0) throw new Error("Zero-area omission status has no documented omitted faces.");

      result.status = "THREEJS_MESH_VALID";
      result.vertex_count = positions.length / 3;
      result.triangle_count = positions.length / 9;
      result.min_triangle_area2_m2 = minTriangleArea2;
      result.max_triangle_area2_m2 = maxTriangleArea2;
      result.position_sha256 = sha256File(posPath);
      result.normal_sha256 = sha256File(normPath);
      result.items_count = items.length;
      result.min_normal_length = minNormalLength;
      result.max_normal_length = maxNormalLength;
      result.local_bounds = { min: localMin, max: localMax };
      result.world_bounds = { min: worldMin, max: worldMax };
      result.bounding_sphere_radius = geometry.boundingSphere.radius;
      result.float32_error_bound_m = meta.geospatial.float32_error_bound_m;
      result.source_mesh_entities = meta.source_mesh.mesh_entity_count;
      result.source_faces = meta.source_mesh.source_face_count;
      result.zero_area_source_faces_omitted = meta.exported_geometry.degenerate_faces;
      result.zero_area_face_diagnostics = zeroAreaDetails;
      result.nonplanar_faces = meta.exported_geometry.nonplanar_faces;
      result.degenerate_triangles = meta.exported_geometry.degenerate_triangles;
      result.subdivision_levels_histogram = meta.source_mesh.subdivision_levels_histogram;

      entry.threejs_validation = result;
      entry.status = meta.exported_geometry.degenerate_faces > 0 ? "THREEJS_MESH_READY_WITH_ZERO_AREA_FACES_OMITTED" : "THREEJS_MESH_READY";
      geometry.dispose();
      mesh.material.dispose();
    } catch (error) {
      result.status = "FAILED";
      result.error = String(error && error.stack || error);
      entry.threejs_validation = result;
      entry.status = "THREEJS_VALIDATION_FAILED";
    }
    validation.buildings.push(result);
  }

  const readyBuildings = (report.building_meshes || []).filter(x => ["THREEJS_MESH_READY", "THREEJS_MESH_READY_WITH_ZERO_AREA_FACES_OMITTED"].includes(x.status)).length;
  const zeroAreaFacesOmitted = (report.building_meshes || []).reduce((n, x) => n + (x.threejs_validation?.zero_area_source_faces_omitted || 0), 0);
  const readyLines = (report.topography_lines || []).filter(x => x.status === "THREEJS_LINES_READY").length;
  const bufferCount = (report.building_meshes || []).reduce((n, x) => n + Object.keys(x.buffers || {}).length, 0)
    + (report.topography_lines || []).reduce((n, x) => n + Object.keys(x.geometry?.buffers || {}).length, 0);
  report.summary = {
    building_packages_expected: 4,
    building_packages_threejs_mesh_ready: readyBuildings,
    zero_area_source_faces_omitted: zeroAreaFacesOmitted,
    topography_dgn_expected: 10,
    topography_dgn_threejs_lines_ready: readyLines,
    total_buffers_written: bufferCount,
    three_revision: THREE.REVISION,
    runtime_import: "NOT_PERFORMED",
  };
  report.status = readyBuildings === 4 && readyLines === 10 ? "COMPLETE" : "PARTIAL";
  validation.summary = report.summary;
  validation.status = report.status;
  fs.writeFileSync(REPORT_PATH, JSON.stringify(report, null, 2) + "\n");
  fs.writeFileSync(
    path.join(REPORT_DIR, "F21_THREEJS_BUFFER_VALIDATION.json"),
    JSON.stringify(validation, null, 2) + "\n"
  );
  fs.writeFileSync(
    path.join(REPORT_DIR, "F21_THREEJS_GEOMETRY_REPORT.sha256"),
    crypto.createHash("sha256").update(fs.readFileSync(REPORT_PATH)).digest("hex") + "  F21_THREEJS_GEOMETRY_REPORT.json\n"
  );
  console.log("BUILDING_VALIDATION_RESULTS:");
  console.log(JSON.stringify(validation.buildings, null, 2));
  console.log(JSON.stringify(report.summary, null, 2));
  console.log("STATUS:", report.status);
  if (report.status !== "COMPLETE") process.exit(2);
}
main();
