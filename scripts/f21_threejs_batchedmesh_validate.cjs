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
  const pilotScene = report.pilot_scene;
  if (!pilotScene || !Array.isArray(pilotScene.origin_float64) || !pilotScene.world_bounds) throw new Error("Missing shared F21 pilot scene origin and bounds.");
  const pilotOrigin = pilotScene.origin_float64;
  const validation = {
    generated_utc: new Date().toISOString(),
    three_version: "0.182.0",
    three_revision: THREE.REVISION,
    buildings: [],
    topography_lines: [],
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
      const metaPilotOrigin = meta.geospatial.pilot_scene_origin_float64;
      const barrioTranslation = meta.geospatial.barrio_scene_translation_relative_to_pilot_scene_origin;
      if (!Array.isArray(metaPilotOrigin) || !Array.isArray(barrioTranslation)) throw new Error("Missing shared pilot scene translation in building metadata.");
      for (let axis = 0; axis < 3; axis++) {
        assertClose(metaPilotOrigin[axis], pilotOrigin[axis], 1e-8, "Shared pilot origin");
        assertClose(sceneOrigin[axis] - pilotOrigin[axis], barrioTranslation[axis], 1e-8, "Barrio-to-pilot transform");
      }
      const activeItems = items.filter(x => Number.isInteger(x.vertex_count) && x.vertex_count > 0);
      if (activeItems.length !== meta.source_mesh.mesh_entity_count) throw new Error("One or more source MESH entities have no renderable triangles.");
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
        const pilotTranslation = item.entity_origin_relative_to_pilot_scene_origin;
        if (!Array.isArray(origin) || !Array.isArray(translation) || !Array.isArray(pilotTranslation) || origin.length !== 3 || translation.length !== 3 || pilotTranslation.length !== 3) {
          throw new Error("Missing per-entity floating-origin transform.");
        }
        for (let axis = 0; axis < 3; axis++) {
          assertClose(origin[axis] - sceneOrigin[axis], translation[axis], 1e-8, "Entity translation " + item.handle);
          assertClose(origin[axis] - pilotOrigin[axis], pilotTranslation[axis], 1e-8, "Entity-to-pilot translation " + item.handle);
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
      batchedMesh.position.fromArray(barrioTranslation);
      batchedMesh.updateMatrix();
      const pilotLocalBounds = batchedMesh.boundingBox.clone().applyMatrix4(batchedMesh.matrix);
      const sourceBounds = meta.geospatial.world_bounds;
      for (let axis = 0; axis < 3; axis++) {
        const sourceMinLocal = sourceBounds.min[axis] - sceneOrigin[axis];
        const sourceMaxLocal = sourceBounds.max[axis] - sceneOrigin[axis];
        if (batchedMesh.boundingBox.min.toArray()[axis] < sourceMinLocal - 0.002 ||
            batchedMesh.boundingBox.max.toArray()[axis] > sourceMaxLocal + 0.002) {
          throw new Error("BatchedMesh bounds exceed original source WCS bounds.");
        }
        const pilotSourceMin = sourceBounds.min[axis] - pilotOrigin[axis];
        const pilotSourceMax = sourceBounds.max[axis] - pilotOrigin[axis];
        if (pilotLocalBounds.min.toArray()[axis] < pilotSourceMin - 0.002 ||
            pilotLocalBounds.max.toArray()[axis] > pilotSourceMax + 0.002) {
          throw new Error("Pilot-transformed BatchedMesh bounds exceed original source WCS bounds.");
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
      result.pilot_scene_origin_float64 = pilotOrigin;
      result.barrio_translation_relative_to_pilot_scene_origin = barrioTranslation;
      result.scene_local_bounds = {
        min: batchedMesh.boundingBox.min.toArray(),
        max: batchedMesh.boundingBox.max.toArray(),
        sphere_center: batchedMesh.boundingSphere.center.toArray(),
        sphere_radius: batchedMesh.boundingSphere.radius,
      };
      result.pilot_local_bounds = { min: pilotLocalBounds.min.toArray(), max: pilotLocalBounds.max.toArray() };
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

  for (const lineEntry of report.topography_lines || []) {
    const lineResult = { label: lineEntry.label, status: "PENDING" };
    let lineGeometry = null;
    let lineMaterial = null;
    try {
      if (lineEntry.status !== "THREEJS_LINES_READY") throw new Error("Topography source package is not ready.");
      if (!lineEntry.info || lineEntry.info.warningCount !== 0 || !lineEntry.stats || Object.keys(lineEntry.stats.unknownTypes || {}).length !== 0) throw new Error("Topography DGN contains parser warnings or unknown entity types.");
      const geometryReport = lineEntry.geometry;
      const geoBounds = geometryReport.geospatial_bounds;
      if (geoBounds.max_error >= 0.001) throw new Error("Topography Float32 coordinate error bound exceeds 1 mm.");
      if (geometryReport.line_buffer_report?.truncated || geometryReport.line_buffer_report?.degenerate !== 0) throw new Error("Topography line buffer is truncated or contains degenerate segments.");
      const originRelative = geoBounds.origin_relative_to_pilot_scene_origin;
      if (!Array.isArray(originRelative) || originRelative.length !== 3) throw new Error("Missing topography origin relative to shared pilot scene.");
      for (let axis = 0; axis < 3; axis++) {
        assertClose(geoBounds.origin[axis] - pilotOrigin[axis], originRelative[axis], 1e-8, "Topography origin transform");
      }
      const segmentInfo = geometryReport.buffers.segments;
      if (path.isAbsolute(segmentInfo.path)) throw new Error("Topography segment path is not portable: " + segmentInfo.path);
      const segmentPath = path.resolve(segmentInfo.path);
      if (!fs.existsSync(segmentPath)) throw new Error("Topography segment buffer is missing: " + segmentInfo.path);
      if (sha256File(segmentPath) !== segmentInfo.sha256) throw new Error("Topography segment buffer SHA-256 mismatch.");
      const segments = typedFloat32(segmentPath);
      if (segments.length === 0 || segments.length % 6 !== 0) throw new Error("Topography segment buffer is not a valid xyz endpoint list.");
      if (segments.length !== geometryReport.endpoint_count * 3 || segments.length / 6 !== geometryReport.line_segment_count) {
        throw new Error("Topography segment counts do not reconcile with the source geometry report.");
      }
      finiteArray(segments, "topography segments");

      const geometry = new THREE.BufferGeometry();
      lineGeometry = geometry;
      geometry.setAttribute("position", new THREE.BufferAttribute(segments, 3));
      const colorInfo = geometryReport.buffers.colors;
      if (colorInfo) {
        if (path.isAbsolute(colorInfo.path)) throw new Error("Topography color path is not portable: " + colorInfo.path);
        const colorPath = path.resolve(colorInfo.path);
        if (!fs.existsSync(colorPath)) throw new Error("Topography color buffer is missing: " + colorInfo.path);
        if (sha256File(colorPath) !== colorInfo.sha256) throw new Error("Topography color buffer SHA-256 mismatch.");
        const colorBuffer = fs.readFileSync(colorPath);
        const colors = new Uint8Array(colorBuffer.buffer, colorBuffer.byteOffset, colorBuffer.byteLength);
        if (colors.length !== segments.length) throw new Error("Topography color and position component counts differ.");
        geometry.setAttribute("color", new THREE.BufferAttribute(colors, 3, true));
      }
      geometry.computeBoundingBox();
      geometry.computeBoundingSphere();
      lineMaterial = new THREE.LineBasicMaterial({ vertexColors: Boolean(colorInfo) });
      const line = new THREE.LineSegments(geometry, lineMaterial);
      if (!line.isLineSegments) throw new Error("Three.js object is not a LineSegments instance.");
      line.position.fromArray(originRelative);
      line.updateMatrix();

      const transformedBounds = geometry.boundingBox.clone().applyMatrix4(line.matrix);
      const worldMin = geoBounds.world_min;
      const worldMax = geoBounds.world_max;
      const tolerance = 0.002;
      for (let axis = 0; axis < 3; axis++) {
        const expectedMin = worldMin[axis] - pilotOrigin[axis];
        const expectedMax = worldMax[axis] - pilotOrigin[axis];
        if (transformedBounds.min.toArray()[axis] < expectedMin - tolerance ||
            transformedBounds.max.toArray()[axis] > expectedMax + tolerance) {
          throw new Error("Three.js LineSegments bounds exceed original DGN WCS bounds.");
        }
      }
      lineResult.status = "THREEJS_LINESEGMENTS_VALID";
      lineResult.object_type = line.type;
      lineResult.source_entities = lineEntry.stats.entities;
      lineResult.segment_count = geometryReport.line_segment_count;
      lineResult.endpoint_count = geometryReport.endpoint_count;
      lineResult.segment_sha256 = segmentInfo.sha256;
      lineResult.color_sha256 = colorInfo ? colorInfo.sha256 : null;
      lineResult.origin_relative_to_pilot_scene_origin = originRelative;
      lineResult.pilot_local_bounds = { min: transformedBounds.min.toArray(), max: transformedBounds.max.toArray() };
    } catch (error) {
      lineResult.status = "FAILED";
      lineResult.error = String(error && error.stack || error);
    } finally {
      if (lineGeometry) lineGeometry.dispose();
      if (lineMaterial) lineMaterial.dispose();
    }
    validation.topography_lines.push(lineResult);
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
  const readyLines = validation.topography_lines.filter(x => x.status === "THREEJS_LINESEGMENTS_VALID").length;
  const bufferCount = (report.building_meshes || []).reduce((n, x) => n + Object.keys(x.buffers || {}).length, 0)
    + (report.topography_lines || []).reduce((n, x) => n + Object.keys(x.geometry?.buffers || {}).length, 0);

  report.summary = {
    building_packages_expected: 4,
    building_packages_threejs_batchedmesh_ready: readyBuildings,
    building_mesh_entities_batched: validation.buildings.reduce((n, x) => n + (x.batched_instance_count || 0), 0),
    pilot_scene_origin_float64: pilotOrigin,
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
  validation.pilot_scene = report.pilot_scene;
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
