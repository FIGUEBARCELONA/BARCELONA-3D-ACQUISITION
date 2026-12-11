const fs = require("node:fs");
const path = require("node:path");
const crypto = require("node:crypto");
const THREE = require("three");

const REPORT_DIR = path.resolve("reports/F21_THREEJS_GEOMETRY");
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
function assertClose(a, b, tolerance, label) {
  if (Math.abs(a - b) > tolerance) {
    throw new Error(label + " differs by " + Math.abs(a - b) + " (tolerance " + tolerance + ").");
  }
}
function unionBox(target, source) {
  target.min.min(source.min);
  target.max.max(source.max);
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
    let batchedMesh = null;
    let material = null;
    try {
      const accepted = ["MESH_BUFFERS_PREPARED", "MESH_BUFFERS_PREPARED_WITH_ZERO_AREA_FACES_OMITTED"];
      if (!accepted.includes(entry.status)) {
        throw new Error("Source exporter did not produce a complete per-entity local-coordinate package: " + entry.status);
      }

      const metaPath = path.resolve(entry.meta_path);
      const meta = JSON.parse(fs.readFileSync(metaPath, "utf8"));
      if (!entry.mesh_count_matches_dxf_scan) throw new Error("ezdxf MESH count does not match normalized DXF entity scan.");
      if (meta.source.declared_crs !== "EPSG:25831" || meta.source.units !== "metre") throw new Error("Source CRS or units are not the verified expected values.");
      if (meta.geospatial.position_encoding !== "PER_MESH_ENTITY_LOCAL_FLOAT32") throw new Error("Position encoding is not per-entity local Float32.");
      if (!(meta.geospatial.float32_error_bound_m < 0.001)) throw new Error("Per-entity Float32 precision bound exceeds 1 mm.");
      if (meta.exported_geometry.float32_collapsed_triangles !== 0) throw new Error("One or more source triangles collapsed during Float32 encoding.");

      const posPath = path.resolve(meta.exported_geometry.buffers.positions.path);
      const normPath = path.resolve(meta.exported_geometry.buffers.normals.path);
      const itemsPath = path.resolve(meta.exported_geometry.items_path);
      const positions = typedFloat32(posPath);
      const normals = typedFloat32(normPath);
      if (positions.length === 0 || positions.length % 9 !== 0) throw new Error("Position buffer is not a non-empty triangle list.");
      if (normals.length !== positions.length) throw new Error("Normal and position buffer lengths differ.");
      finiteArray(positions, "positions");
      finiteArray(normals, "normals");
      if (sha256File(posPath) !== meta.exported_geometry.buffers.positions.sha256) throw new Error("Position buffer SHA-256 mismatch.");
      if (sha256File(normPath) !== meta.exported_geometry.buffers.normals.sha256) throw new Error("Normal buffer SHA-256 mismatch.");
      if (sha256File(itemsPath) !== meta.exported_geometry.items_sha256) throw new Error("MESH item map SHA-256 mismatch.");

      const items = JSON.parse(fs.readFileSync(itemsPath, "utf8"));
      if (items.length !== meta.source_mesh.mesh_entity_count || items.length !== entry.mesh_entity_count) {
        throw new Error("Per-entity inventory does not include every original MESH entity.");
      }
      if (entry.mesh_entity_count !== entry.dxf_mesh_entity_count) throw new Error("Source MESH entity count does not match normalized DXF scan.");
      if (meta.source_mesh.source_face_count !== entry.source_face_count) throw new Error("Source face count does not match exporter report.");
      if (meta.source_mesh.face_size_histogram["3"] !== meta.source_mesh.source_face_count) {
        throw new Error("Source MESH contains non-triangle faces outside the validated triangle-only export path.");
      }
      if (meta.exported_geometry.invalid_entities !== 0 || meta.exported_geometry.degenerate_triangles !== 0 ||
          meta.exported_geometry.nonplanar_faces !== 0 || meta.exported_geometry.fan_fallback_faces !== 0 ||
          meta.exported_geometry.untriangulable_faces !== 0) {
        throw new Error("Source geometry contains unresolved export exceptions.");
      }
      const zeroAreaDetails = meta.exported_geometry.degenerate_face_details || [];
      if (zeroAreaDetails.length !== meta.exported_geometry.degenerate_faces) throw new Error("Zero-area source-face diagnostic inventory is incomplete.");
      if (zeroAreaDetails.some(x => x.reason !== "ZERO_AREA_SOURCE_FACE" || x.max_area2_m2 > 1e-10)) {
        throw new Error("At least one omitted source face is not proven zero-area.");
      }
      if (meta.source_mesh.source_face_count !== meta.exported_geometry.triangle_count + meta.exported_geometry.degenerate_faces) {
        throw new Error("Source face count does not reconcile to emitted triangles plus zero-area faces.");
      }
      if (Object.entries(meta.source_mesh.subdivision_levels_histogram).some(([level, count]) => level !== "0" && count > 0)) {
        throw new Error("MESH subdivision levels require exact subdivision-surface evaluation.");
      }

      const sceneOrigin = meta.geospatial.scene_origin_float64;
      const activeItems = items.filter(x => Number.isInteger(x.vertex_count) && x.vertex_count > 0);
      let expectedStart = 0;
      let itemFaces = 0;
      let itemTriangles = 0;
      let itemDegenerate = 0;
      let totalTriangleCount = 0;
      let minTriangleArea2 = Infinity;
      let maxTriangleArea2 = 0;
      let minNormalLength = Infinity;
      let maxNormalLength = 0;
      let minNormalAlignment = Infinity;
      const expectedSceneBounds = new THREE.Box3().makeEmpty();
      let expectedLocalBounds = null;

      for (const item of items) {
        if (!Number.isInteger(item.start_vertex) || !Number.isInteger(item.vertex_count) || item.vertex_count < 0) {
          throw new Error("Invalid per-entity buffer range.");
        }
        if (item.start_vertex !== expectedStart) throw new Error("Per-entity vertex ranges are not contiguous.");
        if (item.vertex_count % 3 !== 0 || item.vertex_count !== item.triangle_count * 3) {
          throw new Error("Per-entity buffer range is not a whole number of triangles.");
        }
        if (item.triangle_count + item.degenerate_count !== item.face_count) {
          throw new Error("Source face accounting does not reconcile for MESH entity " + item.handle);
        }
        if (item.float32_collapsed_triangle_count !== 0) throw new Error("A source entity contains Float32-collapsed triangles.");
        const origin = item.entity_origin_float64;
        const translation = item.entity_origin_relative_to_scene_origin;
        if (!Array.isArray(origin) || !Array.isArray(translation) || origin.length !== 3 || translation.length !== 3) {
          throw new Error("Missing per-entity floating-origin transform.");
        }
        for (let axis = 0; axis < 3; axis++) {
          assertClose(origin[axis] - sceneOrigin[axis], translation[axis], 1e-8, "Entity translation " + item.handle);
        }
        expectedStart += item.vertex_count;
        itemFaces += item.face_count;
        itemTriangles += item.triangle_count;
        itemDegenerate += item.degenerate_count;
      }
      if (expectedStart !== positions.length / 3) throw new Error("Per-entity ranges do not cover the position buffer.");
      if (itemFaces !== meta.source_mesh.source_face_count) throw new Error("Per-entity source face count does not match source MESH inventory.");
      if (itemTriangles !== meta.exported_geometry.triangle_count || itemTriangles !== positions.length / 9) {
        throw new Error("Per-entity triangle count does not match packed geometry.");
      }
      if (itemDegenerate !== meta.exported_geometry.degenerate_faces) throw new Error("Per-entity zero-area source face count does not reconcile.");

      material = new THREE.MeshStandardMaterial({ side: THREE.DoubleSide, roughness: 1, metalness: 0 });
      batchedMesh = new THREE.BatchedMesh(
        activeItems.length,
        positions.length / 3,
        Math.max(0, positions.length / 3 * 2),
        material
      );
      const matrix = new THREE.Matrix4();

      for (const item of activeItems) {
        const first = item.start_vertex * 3;
        const count = item.vertex_count * 3;
        const positionSlice = positions.subarray(first, first + count);
        const normalSlice = normals.subarray(first, first + count);
        const geometry = new THREE.BufferGeometry();
        geometry.setAttribute("position", new THREE.BufferAttribute(positionSlice, 3));
        geometry.setAttribute("normal", new THREE.BufferAttribute(normalSlice, 3));
        geometry.computeBoundingBox();
        geometry.computeBoundingSphere();

        const entityMin = item.entity_local_bounds.min;
        const entityMax = item.entity_local_bounds.max;
        const localMin = geometry.boundingBox.min.toArray();
        const localMax = geometry.boundingBox.max.toArray();
        const boundsTolerance = 0.002;
        for (let axis = 0; axis < 3; axis++) {
          if (localMin[axis] < entityMin[axis] - boundsTolerance || localMax[axis] > entityMax[axis] + boundsTolerance) {
            throw new Error("Entity geometry exceeds original local bounds for " + item.handle);
          }
        }

        for (let i = 0; i < positionSlice.length; i += 9) {
          const abx = positionSlice[i + 3] - positionSlice[i];
          const aby = positionSlice[i + 4] - positionSlice[i + 1];
          const abz = positionSlice[i + 5] - positionSlice[i + 2];
          const acx = positionSlice[i + 6] - positionSlice[i];
          const acy = positionSlice[i + 7] - positionSlice[i + 1];
          const acz = positionSlice[i + 8] - positionSlice[i + 2];
          const cx = aby * acz - abz * acy;
          const cy = abz * acx - abx * acz;
          const cz = abx * acy - aby * acx;
          const area2 = Math.hypot(cx, cy, cz);
          if (!(area2 > 1e-10)) throw new Error("Batched entity contains a zero-area Float32 triangle: " + item.handle);
          const nx = normalSlice[i], ny = normalSlice[i + 1], nz = normalSlice[i + 2];
          const alignment = (cx * nx + cy * ny + cz * nz) / area2;
          if (alignment < 0.999) throw new Error("Float32 face normal does not align with stored triangle winding: " + item.handle);
          if (Math.abs(normalSlice[i + 3] - nx) > 1e-6 || Math.abs(normalSlice[i + 4] - ny) > 1e-6 || Math.abs(normalSlice[i + 5] - nz) > 1e-6 ||
              Math.abs(normalSlice[i + 6] - nx) > 1e-6 || Math.abs(normalSlice[i + 7] - ny) > 1e-6 || Math.abs(normalSlice[i + 8] - nz) > 1e-6) {
            throw new Error("Flat-shaded normals differ between vertices of one triangle: " + item.handle);
          }
          minTriangleArea2 = Math.min(minTriangleArea2, area2);
          maxTriangleArea2 = Math.max(maxTriangleArea2, area2);
          minNormalAlignment = Math.min(minNormalAlignment, alignment);
          totalTriangleCount++;
        }
        for (let i = 0; i < normalSlice.length; i += 3) {
          const n = Math.hypot(normalSlice[i], normalSlice[i + 1], normalSlice[i + 2]);
          minNormalLength = Math.min(minNormalLength, n);
          maxNormalLength = Math.max(maxNormalLength, n);
        }
        const geometryId = batchedMesh.addGeometry(geometry);
        const instanceId = batchedMesh.addInstance(geometryId);
        matrix.makeTranslation(translation[0], translation[1], translation[2]);
        batchedMesh.setMatrixAt(instanceId, matrix);

        const transformedBounds = geometry.boundingBox.clone().applyMatrix4(matrix);
        if (expectedLocalBounds === null) expectedLocalBounds = transformedBounds.clone();
        else unionBox(expectedLocalBounds, transformedBounds);
        geometry.dispose();
      }

      if (minNormalLength < 0.999 || maxNormalLength > 1.001) throw new Error("Stored flat-shaded normals are not unit length within tolerance.");
      batchedMesh.computeBoundingBox();
      batchedMesh.computeBoundingSphere();
      if (!batchedMesh.isBatchedMesh) throw new Error("Three.js object is not a BatchedMesh.");
      if (batchedMesh.instanceCount !== activeItems.length) throw new Error("BatchedMesh instance count does not match source entity count.");
      if (batchedMesh.geometry.getIndex() !== null) throw new Error("Expected non-indexed BatchedMesh geometry.");
      if (batchedMesh.geometry.getAttribute("position").count !== positions.length / 3) throw new Error("BatchedMesh position count mismatch.");
      if (batchedMesh.geometry.getAttribute("normal").count !== normals.length / 3) throw new Error("BatchedMesh normal count mismatch.");
      if (!batchedMesh.boundingBox || !batchedMesh.boundingSphere) throw new Error("BatchedMesh bounds were not computed.");

      for (let axis = 0; axis < 3; axis++) {
        assertClose(batchedMesh.boundingBox.min.toArray()[axis], expectedLocalBounds.min.toArray()[axis], 0.001, "BatchedMesh minimum bound");
        assertClose(batchedMesh.boundingBox.max.toArray()[axis], expectedLocalBounds.max.toArray()[axis], 0.001, "BatchedMesh maximum bound");
      }
      const sourceBounds = meta.geospatial.world_bounds;
      for (let axis = 0; axis < 3; axis++) {
        const sourceMinLocal = sourceBounds.min[axis] - sceneOrigin[axis];
        const sourceMaxLocal = sourceBounds.max[axis] - sceneOrigin[axis];
        if (batchedMesh.boundingBox.min.toArray()[axis] < sourceMinLocal - 0.002 ||
            batchedMesh.boundingBox.max.toArray()[axis] > sourceMaxLocal + 0.002) {
          throw new Error("BatchedMesh bounds exceed original source WCS bounds.");
        }
      }

      result.status = "THREEJS_BATCHEDMESH_VALID";
      result.mesh_entity_count = meta.source_mesh.mesh_entity_count;
      result.batched_instance_count = batchedMesh.instanceCount;
      result.vertex_count = positions.length / 3;
      result.triangle_count = totalTriangleCount;
      result.source_face_count = meta.source_mesh.source_face_count;
      result.zero_area_source_faces_omitted = meta.exported_geometry.degenerate_faces;
      result.float32_collapsed_triangles = meta.exported_geometry.float32_collapsed_triangles;
      result.position_sha256 = sha256File(posPath);
      result.normal_sha256 = sha256File(normPath);
      result.items_sha256 = sha256File(itemsPath);
      result.min_triangle_area2_m2 = minTriangleArea2;
      result.max_triangle_area2_m2 = maxTriangleArea2;
      result.min_normal_length = minNormalLength;
      result.max_normal_length = maxNormalLength;
      result.min_normal_alignment = minNormalAlignment;
      result.scene_origin_float64 = sceneOrigin;
      result.scene_local_bounds = {
        min: batchedMesh.boundingBox.min.toArray(),
        max: batchedMesh.boundingBox.max.toArray(),
        sphere_center: batchedMesh.boundingSphere.center.toArray(),
        sphere_radius: batchedMesh.boundingSphere.radius,
      };
      result.float32_error_bound_m = meta.geospatial.float32_error_bound_m;
      result.material_side = "DoubleSide";
      entry.threejs_validation = result;
      entry.status = meta.exported_geometry.degenerate_faces > 0
        ? "THREEJS_BATCHEDMESH_READY_WITH_ZERO_AREA_FACES_OMITTED"
        : "THREEJS_BATCHEDMESH_READY";
    } catch (error) {
      result.status = "FAILED";
      result.error = String(error && error.stack || error);
      entry.threejs_validation = result;
      entry.status = "THREEJS_BATCHEDMESH_VALIDATION_FAILED";
    } finally {
      if (batchedMesh) {
        batchedMesh.dispose();
      }
      if (material) material.dispose();
    }
    validation.buildings.push(result);
  }

  const readyBuildings = (report.building_meshes || []).filter(x =>
    ["THREEJS_BATCHEDMESH_READY", "THREEJS_BATCHEDMESH_READY_WITH_ZERO_AREA_FACES_OMITTED"].includes(x.status)
  ).length;
  const zeroAreaFacesOmitted = (report.building_meshes || []).reduce((n, x) =>
    n + (x.threejs_validation?.zero_area_source_faces_omitted || 0), 0
  );
  const collapsedTriangles = (report.building_meshes || []).reduce((n, x) =>
    n + (x.threejs_validation?.float32_collapsed_triangles || 0), 0
  );
  const readyLines = (report.topography_lines || []).filter(x => x.status === "THREEJS_LINES_READY").length;
  const bufferCount = (report.building_meshes || []).reduce((n, x) => n + Object.keys(x.buffers || {}).length, 0)
    + (report.topography_lines || []).reduce((n, x) => n + Object.keys(x.geometry?.buffers || {}).length, 0);

  report.summary = {
    building_packages_expected: 4,
    building_packages_threejs_batchedmesh_ready: readyBuildings,
    building_mesh_entities_batched: validation.buildings.reduce((n, x) => n + (x.batched_instance_count || 0), 0),
    zero_area_source_faces_omitted: zeroAreaFacesOmitted,
    float32_collapsed_triangles: collapsedTriangles,
    topography_dgn_expected: 10,
    topography_dgn_threejs_lines_ready: readyLines,
    total_buffers_written: bufferCount,
    three_revision: THREE.REVISION,
    runtime_import: "NOT_PERFORMED",
  };
  report.status = readyBuildings === 4 && readyLines === 10 && collapsedTriangles === 0 ? "COMPLETE" : "PARTIAL";
  validation.summary = report.summary;
  validation.status = report.status;
  fs.writeFileSync(REPORT_PATH, JSON.stringify(report, null, 2) + "\n");
  fs.writeFileSync(path.join(REPORT_DIR, "F21_THREEJS_BATCHEDMESH_VALIDATION.json"), JSON.stringify(validation, null, 2) + "\n");
  fs.writeFileSync(
    path.join(REPORT_DIR, "F21_THREEJS_GEOMETRY_REPORT.sha256"),
    crypto.createHash("sha256").update(fs.readFileSync(REPORT_PATH)).digest("hex") + "  F21_THREEJS_GEOMETRY_REPORT.json\n"
  );
  console.log(JSON.stringify(report.summary, null, 2));
  console.log("STATUS:", report.status);
  if (report.status !== "COMPLETE") process.exit(2);
}
main();
