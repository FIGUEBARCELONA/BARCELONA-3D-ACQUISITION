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
function finiteTriplet(value, label) {
  if (!Array.isArray(value) || value.length !== 3 || value.some(x => !Number.isFinite(x))) {
    throw new Error(label + " must contain three finite numbers.");
  }
}
function boundsWithin(actualMin, actualMax, expected, tolerance, label) {
  finiteTriplet(expected.min, label + ".min");
  finiteTriplet(expected.max, label + ".max");
  const ok = actualMin.every((v, i) => v >= expected.min[i] - tolerance && v <= expected.max[i] + tolerance)
    && actualMax.every((v, i) => v >= expected.min[i] - tolerance && v <= expected.max[i] + tolerance);
  if (!ok) throw new Error(label + " does not contain exported entity geometry.");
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
    let batched = null;
    let material = null;
    try {
      const acceptedSourceStatuses = [
        "MESH_BUFFERS_PREPARED",
        "MESH_BUFFERS_PREPARED_WITH_ZERO_AREA_FACES_OMITTED",
      ];
      if (!acceptedSourceStatuses.includes(entry.status)) {
        throw new Error("Source MESH export is not ready: " + entry.status);
      }

      const metaPath = path.resolve(entry.meta_path);
      const meta = JSON.parse(fs.readFileSync(metaPath, "utf8"));
      if (!entry.mesh_count_matches_dxf_scan) throw new Error("ezdxf MESH count does not match normalized DXF entity scan.");
      if (meta.source_mesh.mesh_entity_count !== entry.mesh_entity_count || entry.mesh_entity_count !== entry.dxf_mesh_entity_count) {
        throw new Error("MESH entity inventory does not reconcile with the source DXF scan.");
      }
      if (meta.source.declared_crs !== "EPSG:25831" || meta.source.units !== "metre") {
        throw new Error("Source CRS or units metadata is not the expected verified value.");
      }
      if (meta.geospatial.local_coordinate_mode !== "PER_MESH_ENTITY_ORIGIN_WITH_PER_TRIANGLE_BASIS_EXCEPTIONS") {
        throw new Error("Geometry is not encoded with the validated local precision strategy.");
      }
      if (!(meta.geospatial.float32_error_bound_m < 0.001)) {
        throw new Error("Maximum Float32 local-coordinate error bound exceeds 1 mm.");
      }

      const posPath = path.resolve(meta.exported_geometry.buffers.positions.path);
      const normPath = path.resolve(meta.exported_geometry.buffers.normals.path);
      const precisionPosPath = path.resolve(meta.exported_geometry.buffers.precision_positions.path);
      const precisionNormPath = path.resolve(meta.exported_geometry.buffers.precision_normals.path);
      const itemsPath = path.resolve(meta.exported_geometry.items_path);
      const precisionItemsPath = path.resolve(meta.exported_geometry.precision_items_path);

      const positions = typedFloat32(posPath);
      const normals = typedFloat32(normPath);
      const precisionPositions = typedFloat32(precisionPosPath);
      const precisionNormals = typedFloat32(precisionNormPath);
      if (positions.length % 9 !== 0 || precisionPositions.length % 9 !== 0) {
        throw new Error("Regular or precision position buffer is not a triangle list.");
      }
      if (normals.length !== positions.length || precisionNormals.length !== precisionPositions.length) {
        throw new Error("A normal buffer length does not match its position buffer.");
      }
      finiteArray(positions, "regular positions");
      finiteArray(normals, "regular normals");
      finiteArray(precisionPositions, "precision positions");
      finiteArray(precisionNormals, "precision normals");

      for (const [file, expected, label] of [
        [posPath, meta.exported_geometry.buffers.positions.sha256, "regular positions"],
        [normPath, meta.exported_geometry.buffers.normals.sha256, "regular normals"],
        [precisionPosPath, meta.exported_geometry.buffers.precision_positions.sha256, "precision positions"],
        [precisionNormPath, meta.exported_geometry.buffers.precision_normals.sha256, "precision normals"],
        [itemsPath, meta.exported_geometry.items_sha256, "MESH item map"],
        [precisionItemsPath, meta.exported_geometry.precision_items_sha256, "precision triangle map"],
      ]) {
        if (sha256File(file) !== expected) throw new Error(label + " SHA-256 mismatch.");
      }

      const items = JSON.parse(fs.readFileSync(itemsPath, "utf8"));
      const precisionItems = JSON.parse(fs.readFileSync(precisionItemsPath, "utf8"));
      if (items.length !== meta.source_mesh.mesh_entity_count) {
        throw new Error("Per-entity inventory does not include every original MESH entity.");
      }
      if (precisionItems.length !== meta.exported_geometry.precision_triangle_count) {
        throw new Error("Precision triangle map count does not match export metadata.");
      }

      const tileOrigin = meta.geospatial.origin_float64;
      finiteTriplet(tileOrigin, "scene origin");
      const sourceBounds = meta.geospatial.world_bounds;
      finiteTriplet(sourceBounds.min, "source bounds min");
      finiteTriplet(sourceBounds.max, "source bounds max");

      const activeItems = items.filter(x => Number.isInteger(x.vertex_count) && x.vertex_count > 0);
      const totalVertexCount = positions.length / 3 + precisionPositions.length / 3;
      const totalTriangleCount = positions.length / 9 + precisionPositions.length / 9;
      if (totalVertexCount === 0 || totalTriangleCount === 0) throw new Error("No Three.js triangles were exported.");

      material = new THREE.MeshStandardMaterial({ color: 0xb8b8b8, roughness: 0.92, metalness: 0.0, side: THREE.DoubleSide });
      batched = new THREE.BatchedMesh(
        activeItems.length + precisionItems.length,
        totalVertexCount,
        totalVertexCount * 2,
        material
      );
      batched.sortObjects = false;
      batched.perObjectFrustumCulled = true;

      let expectedStart = 0;
      let expectedPrecisionStart = 0;
      let itemFaces = 0;
      let itemTriangles = 0;
      let itemRegularTriangles = 0;
      let itemPrecisionTriangles = 0;
      let itemDegenerate = 0;
      let minTriangleArea2 = Infinity;
      let maxTriangleArea2 = 0;
      let minNormalLength = Infinity;
      let maxNormalLength = 0;
      let maxEntityError = 0;
      const itemByIndex = new Map();
      const precisionCountByEntity = new Map();
      const matrix = new THREE.Matrix4();

      for (const item of items) {
        if (!Number.isInteger(item.start_vertex) || !Number.isInteger(item.vertex_count) || item.vertex_count < 0
          || !Number.isInteger(item.precision_start_vertex) || !Number.isInteger(item.precision_vertex_count) || item.precision_vertex_count < 0) {
          throw new Error("Invalid regular or precision MESH entity buffer range.");
        }
        if (item.start_vertex !== expectedStart) throw new Error("Regular MESH entity vertex ranges are not contiguous.");
        if (item.precision_start_vertex !== expectedPrecisionStart) throw new Error("Precision MESH entity vertex ranges are not contiguous.");
        if (item.vertex_count !== item.regular_triangle_count * 3
          || item.precision_vertex_count !== item.precision_triangle_count * 3
          || item.triangle_count !== item.regular_triangle_count + item.precision_triangle_count) {
          throw new Error("Regular/precision triangle counts do not reconcile for MESH entity " + item.handle);
        }
        if (item.triangle_count + item.degenerate_count !== item.face_count) {
          throw new Error("Source face accounting does not reconcile for MESH entity " + item.handle);
        }
        finiteTriplet(item.origin_float64, "entity origin " + item.handle);
        finiteTriplet(item.source_world_bounds?.min, "entity source bounds min " + item.handle);
        finiteTriplet(item.source_world_bounds?.max, "entity source bounds max " + item.handle);
        if (!(item.float32_error_bound_m >= 0 && item.float32_error_bound_m < 0.001)
          || !(item.precision_float32_error_bound_m >= 0 && item.precision_float32_error_bound_m < 0.001)) {
          throw new Error("Per-entity Float32 error bound exceeds 1 mm for MESH entity " + item.handle);
        }
        maxEntityError = Math.max(maxEntityError, item.float32_error_bound_m, item.precision_float32_error_bound_m);
        itemByIndex.set(item.source_entity_index, item);
        precisionCountByEntity.set(item.source_entity_index, 0);

        const start = item.start_vertex * 3;
        const end = (item.start_vertex + item.vertex_count) * 3;
        if (item.vertex_count > 0) {
          const entityPositions = positions.subarray(start, end);
          const entityNormals = normals.subarray(start, end);
          const geometry = new THREE.BufferGeometry();
          geometry.setAttribute("position", new THREE.BufferAttribute(entityPositions, 3));
          geometry.setAttribute("normal", new THREE.BufferAttribute(entityNormals, 3));
          geometry.computeBoundingBox();
          geometry.computeBoundingSphere();

          const localMin = geometry.boundingBox.min.toArray();
          const localMax = geometry.boundingBox.max.toArray();
          const entityWorldMin = localMin.map((v, i) => v + item.origin_float64[i]);
          const entityWorldMax = localMax.map((v, i) => v + item.origin_float64[i]);
          boundsWithin(entityWorldMin, entityWorldMax, item.source_world_bounds, 0.002, "MESH entity " + item.handle);

          for (let i = 0; i < entityPositions.length; i += 9) {
            const abx = entityPositions[i + 3] - entityPositions[i];
            const aby = entityPositions[i + 4] - entityPositions[i + 1];
            const abz = entityPositions[i + 5] - entityPositions[i + 2];
            const acx = entityPositions[i + 6] - entityPositions[i];
            const acy = entityPositions[i + 7] - entityPositions[i + 1];
            const acz = entityPositions[i + 8] - entityPositions[i + 2];
            const cx = aby * acz - abz * acy;
            const cy = abz * acx - abx * acz;
            const cz = abx * acy - aby * acx;
            const area2 = Math.hypot(cx, cy, cz);
            if (!(area2 > 1e-10)) throw new Error("Regular Float32 conversion collapsed a triangle in MESH entity " + item.handle);
            const nx = entityNormals[i], ny = entityNormals[i + 1], nz = entityNormals[i + 2];
            const alignment = (cx * nx + cy * ny + cz * nz) / area2;
            if (alignment < 0.999) throw new Error("Regular face normal orientation mismatch in MESH entity " + item.handle);
            if (Math.abs(entityNormals[i + 3] - nx) > 1e-6 || Math.abs(entityNormals[i + 4] - ny) > 1e-6 || Math.abs(entityNormals[i + 5] - nz) > 1e-6
              || Math.abs(entityNormals[i + 6] - nx) > 1e-6 || Math.abs(entityNormals[i + 7] - ny) > 1e-6 || Math.abs(entityNormals[i + 8] - nz) > 1e-6) {
              throw new Error("Flat-shaded regular triangle normals differ between vertices in MESH entity " + item.handle);
            }
            minTriangleArea2 = Math.min(minTriangleArea2, area2);
            maxTriangleArea2 = Math.max(maxTriangleArea2, area2);
          }
          for (let i = 0; i < entityNormals.length; i += 3) {
            const n = Math.hypot(entityNormals[i], entityNormals[i + 1], entityNormals[i + 2]);
            minNormalLength = Math.min(minNormalLength, n);
            maxNormalLength = Math.max(maxNormalLength, n);
          }
          if (minNormalLength < 0.999 || maxNormalLength > 1.001) throw new Error("Regular face normals are not unit length.");

          const geometryId = batched.addGeometry(geometry);
          const instanceId = batched.addInstance(geometryId);
          matrix.makeTranslation(
            item.origin_float64[0] - tileOrigin[0],
            item.origin_float64[1] - tileOrigin[1],
            item.origin_float64[2] - tileOrigin[2]
          );
          batched.setMatrixAt(instanceId, matrix);
          geometry.dispose();
        }
        expectedStart += item.vertex_count;
        expectedPrecisionStart += item.precision_vertex_count;
        itemFaces += item.face_count;
        itemTriangles += item.triangle_count;
        itemRegularTriangles += item.regular_triangle_count;
        itemPrecisionTriangles += item.precision_triangle_count;
        itemDegenerate += item.degenerate_count;
      }

      let expectedPrecisionItemStart = 0;
      for (const precisionItem of precisionItems) {
        if (precisionItem.start_vertex !== expectedPrecisionItemStart || precisionItem.vertex_count !== 3) {
          throw new Error("Precision triangle ranges are not contiguous or are not single triangles.");
        }
        const parent = itemByIndex.get(precisionItem.source_entity_index);
        if (!parent || precisionItem.start_vertex < parent.precision_start_vertex
          || precisionItem.start_vertex + 3 > parent.precision_start_vertex + parent.precision_vertex_count) {
          throw new Error("Precision triangle does not map to its original MESH entity.");
        }
        precisionCountByEntity.set(precisionItem.source_entity_index, (precisionCountByEntity.get(precisionItem.source_entity_index) || 0) + 1);
        finiteTriplet(precisionItem.origin_float64, "precision triangle origin");
        if (!Array.isArray(precisionItem.basis_columns_float64) || precisionItem.basis_columns_float64.length !== 9
          || precisionItem.basis_columns_float64.some(x => !Number.isFinite(x))) {
          throw new Error("Precision triangle basis must contain nine finite values.");
        }
        if (!(precisionItem.float32_error_bound_m >= 0 && precisionItem.float32_error_bound_m < 0.001)) {
          throw new Error("Precision triangle local error bound exceeds 1 mm.");
        }
        maxEntityError = Math.max(maxEntityError, precisionItem.float32_error_bound_m);

        const start = precisionItem.start_vertex * 3;
        const end = (precisionItem.start_vertex + 3) * 3;
        const localPositions = precisionPositions.subarray(start, end);
        const localNormals = precisionNormals.subarray(start, end);
        const geometry = new THREE.BufferGeometry();
        geometry.setAttribute("position", new THREE.BufferAttribute(localPositions, 3));
        geometry.setAttribute("normal", new THREE.BufferAttribute(localNormals, 3));
        geometry.computeBoundingBox();
        geometry.computeBoundingSphere();

        const abx = localPositions[3] - localPositions[0];
        const aby = localPositions[4] - localPositions[1];
        const abz = localPositions[5] - localPositions[2];
        const acx = localPositions[6] - localPositions[0];
        const acy = localPositions[7] - localPositions[1];
        const acz = localPositions[8] - localPositions[2];
        const cx = aby * acz - abz * acy;
        const cy = abz * acx - abx * acz;
        const cz = abx * acy - aby * acx;
        const area2 = Math.hypot(cx, cy, cz);
        if (!(area2 > 1e-10) || cz / area2 < 0.999) {
          throw new Error("Per-triangle local precision frame failed its Float32 area/orientation test.");
        }
        for (let i = 0; i < localNormals.length; i += 3) {
          const n = Math.hypot(localNormals[i], localNormals[i + 1], localNormals[i + 2]);
          minNormalLength = Math.min(minNormalLength, n);
          maxNormalLength = Math.max(maxNormalLength, n);
          if (Math.abs(localNormals[i]) > 1e-6 || Math.abs(localNormals[i + 1]) > 1e-6 || Math.abs(localNormals[i + 2] - 1) > 1e-6) {
            throw new Error("Precision triangle must use its local positive-Z flat normal.");
          }
        }
        minTriangleArea2 = Math.min(minTriangleArea2, area2);
        maxTriangleArea2 = Math.max(maxTriangleArea2, area2);

        const basis = precisionItem.basis_columns_float64;
        const xAxis = new THREE.Vector3(basis[0], basis[1], basis[2]);
        const yAxis = new THREE.Vector3(basis[3], basis[4], basis[5]);
        const zAxis = new THREE.Vector3(basis[6], basis[7], basis[8]);
        if (Math.abs(xAxis.length() - 1) > 1e-6 || Math.abs(yAxis.length() - 1) > 1e-6
          || Math.abs(zAxis.length() - 1) > 1e-6 || Math.abs(xAxis.dot(yAxis)) > 1e-6
          || Math.abs(xAxis.dot(zAxis)) > 1e-6 || Math.abs(yAxis.dot(zAxis)) > 1e-6
          || xAxis.clone().cross(yAxis).dot(zAxis) < 0.999) {
          throw new Error("Precision triangle basis is not a right-handed orthonormal transform.");
        }
        if (!Array.isArray(precisionItem.source_world_vertices) || precisionItem.source_world_vertices.length !== 3) {
          throw new Error("Precision triangle is missing its original WCS vertices.");
        }
        const origin = new THREE.Vector3(...precisionItem.origin_float64);
        for (let vertex = 0; vertex < 3; vertex++) {
          const local = new THREE.Vector3(localPositions[vertex * 3], localPositions[vertex * 3 + 1], localPositions[vertex * 3 + 2]);
          const reconstructed = origin.clone().addScaledVector(xAxis, local.x).addScaledVector(yAxis, local.y).addScaledVector(zAxis, local.z);
          const sourceVertex = new THREE.Vector3(...precisionItem.source_world_vertices[vertex]);
          if (reconstructed.distanceTo(sourceVertex) > 0.002) {
            throw new Error("Precision triangle local frame does not reconstruct the original WCS vertex.");
          }
          const world = reconstructed.toArray();
          for (let axis = 0; axis < 3; axis++) {
            const min = parent.source_world_bounds.min[axis];
            const max = parent.source_world_bounds.max[axis];
            if (world[axis] < min - 0.002 || world[axis] > max + 0.002) {
              throw new Error("Precision triangle escaped its original MESH entity bounds.");
            }
          }
        }

        const geometryId = batched.addGeometry(geometry);
        const instanceId = batched.addInstance(geometryId);
        matrix.makeBasis(xAxis, yAxis, zAxis);
        matrix.setPosition(
          precisionItem.origin_float64[0] - tileOrigin[0],
          precisionItem.origin_float64[1] - tileOrigin[1],
          precisionItem.origin_float64[2] - tileOrigin[2]
        );
        batched.setMatrixAt(instanceId, matrix);
        geometry.dispose();
        expectedPrecisionItemStart += 3;
      }

      if (expectedStart !== positions.length / 3) throw new Error("Regular MESH entity ranges do not cover the position buffer.");
      if (expectedPrecisionStart !== precisionPositions.length / 3 || expectedPrecisionItemStart !== precisionPositions.length / 3) {
        throw new Error("Precision MESH entity ranges do not cover the precision position buffer.");
      }
      for (const item of items) {
        if ((precisionCountByEntity.get(item.source_entity_index) || 0) !== item.precision_triangle_count) {
          throw new Error("Per-entity precision triangle count does not reconcile for MESH entity " + item.handle);
        }
      }
      if (itemFaces !== meta.source_mesh.source_face_count) throw new Error("Per-entity source face count does not match original MESH inventory.");
      if (itemTriangles !== totalTriangleCount || itemRegularTriangles !== positions.length / 9
        || itemPrecisionTriangles !== precisionPositions.length / 9 || itemTriangles !== meta.exported_geometry.triangle_count) {
        throw new Error("Per-entity regular/precision triangle counts do not match exported Three.js buffers.");
      }
      if (itemDegenerate !== meta.exported_geometry.degenerate_faces + meta.exported_geometry.degenerate_triangles) {
        throw new Error("Per-entity degenerate face count does not reconcile.");
      }
      if (itemFaces !== itemTriangles + itemDegenerate) {
        throw new Error("Original MESH faces do not reconcile to emitted regular/precision triangles plus documented zero-area omissions.");
      }
      if (meta.exported_geometry.vertex_count !== totalVertexCount) throw new Error("Total regular/precision vertex count does not match export metadata.");
      if (meta.source_mesh.face_size_histogram["3"] !== meta.source_mesh.source_face_count) {
        throw new Error("Source MESH contains non-triangle faces outside the validated triangle-only export path.");
      }
      if (meta.exported_geometry.invalid_entities !== 0 || meta.exported_geometry.degenerate_triangles !== 0
        || meta.exported_geometry.nonplanar_faces !== 0 || meta.exported_geometry.fan_fallback_faces !== 0
        || meta.exported_geometry.untriangulable_faces !== 0) {
        throw new Error("Source geometry contains unresolved export exceptions.");
      }
      const zeroAreaDetails = meta.exported_geometry.degenerate_face_details || [];
      const omittedZeroAreaCount = meta.exported_geometry.degenerate_faces + meta.exported_geometry.degenerate_triangles;
      if (zeroAreaDetails.length !== omittedZeroAreaCount) throw new Error("Zero-area source-face diagnostic inventory is incomplete.");
      if (zeroAreaDetails.some(x => !["ZERO_AREA_SOURCE_FACE", "ZERO_AREA_SOURCE_TRIANGLE", "SOURCE_FACE_HAS_FEWER_THAN_THREE_VERTICES"].includes(x.reason)
        || x.max_area2_m2 > 1e-10)) {
        throw new Error("At least one omitted source face is not proven zero-area.");
      }
      if (Object.entries(meta.source_mesh.subdivision_levels_histogram).some(([level, count]) => level !== "0" && count > 0)) {
        throw new Error("MESH subdivision levels require exact subdivision-surface evaluation.");
      }
      if (entry.status === "MESH_BUFFERS_PREPARED_WITH_ZERO_AREA_FACES_OMITTED" && zeroAreaDetails.length === 0) {
        throw new Error("Zero-area omission status has no documented omitted faces.");
      }
      if (Math.abs(maxEntityError - meta.geospatial.float32_error_bound_m) > 1e-9) {
        throw new Error("Maximum local Float32 error bound does not reconcile to metadata.");
      }

      batched.computeBoundingBox();
      batched.computeBoundingSphere();
      const expectedInstances = activeItems.length + precisionItems.length;
      if (batched.instanceCount !== expectedInstances || !batched.boundingBox || !batched.boundingSphere) {
        throw new Error("Three.js BatchedMesh did not retain all original MESH entities and precision triangles.");
      }
      const batchLocalMin = batched.boundingBox.min.toArray();
      const batchLocalMax = batched.boundingBox.max.toArray();
      const batchWorldMin = batchLocalMin.map((v, i) => v + tileOrigin[i]);
      const batchWorldMax = batchLocalMax.map((v, i) => v + tileOrigin[i]);
      boundsWithin(batchWorldMin, batchWorldMax, sourceBounds, 0.002, "Three.js BatchedMesh world bounds");

      result.status = "THREEJS_BATCHED_MESH_VALID";
      result.vertex_count = totalVertexCount;
      result.triangle_count = totalTriangleCount;
      result.regular_triangle_count = itemRegularTriangles;
      result.precision_triangle_count = itemPrecisionTriangles;
      result.mesh_entity_count = items.length;
      result.batched_mesh_instance_count = batched.instanceCount;
      result.zero_area_source_faces_omitted = omittedZeroAreaCount;
      result.zero_area_face_diagnostics = zeroAreaDetails;
      result.min_triangle_area2_m2 = minTriangleArea2;
      result.max_triangle_area2_m2 = maxTriangleArea2;
      result.min_normal_length = minNormalLength;
      result.max_normal_length = maxNormalLength;
      result.max_entity_float32_error_bound_m = maxEntityError;
      result.position_sha256 = sha256File(posPath);
      result.normal_sha256 = sha256File(normPath);
      result.precision_position_sha256 = sha256File(precisionPosPath);
      result.precision_normal_sha256 = sha256File(precisionNormPath);
      result.items_sha256 = sha256File(itemsPath);
      result.precision_items_sha256 = sha256File(precisionItemsPath);
      result.local_bounds_relative_to_tile_origin = { min: batchLocalMin, max: batchLocalMax };
      result.world_bounds = { min: batchWorldMin, max: batchWorldMax };
      result.bounding_sphere_radius = batched.boundingSphere.radius;
      result.source_mesh_entities = meta.source_mesh.mesh_entity_count;
      result.source_faces = meta.source_mesh.source_face_count;
      result.subdivision_levels_histogram = meta.source_mesh.subdivision_levels_histogram;

      entry.threejs_validation = result;
      entry.status = "THREEJS_MESH_READY";
    } catch (error) {
      result.status = "FAILED";
      result.error = String(error && error.stack || error);
      entry.threejs_validation = result;
      entry.status = "THREEJS_VALIDATION_FAILED";
    } finally {
      if (batched) {
        if (typeof batched.dispose === "function") batched.dispose();
        if (batched.geometry) batched.geometry.dispose();
      }
      if (material) material.dispose();
    }
    validation.buildings.push(result);
  }

  const readyBuildings = (report.building_meshes || []).filter(x => x.status === "THREEJS_MESH_READY").length;
  const zeroAreaFacesOmitted = (report.building_meshes || []).reduce(
    (n, x) => n + (x.threejs_validation?.zero_area_source_faces_omitted || 0), 0
  );
  const precisionTrianglesRebased = (report.building_meshes || []).reduce(
    (n, x) => n + (x.threejs_validation?.precision_triangle_count || 0), 0
  );
  const readyLines = (report.topography_lines || []).filter(x => x.status === "THREEJS_LINES_READY").length;
  const bufferCount = (report.building_meshes || []).reduce((n, x) => n + Object.keys(x.buffers || {}).length, 0)
    + (report.topography_lines || []).reduce((n, x) => n + Object.keys(x.geometry?.buffers || {}).length, 0);

  report.summary = {
    building_packages_expected: 4,
    building_packages_threejs_mesh_ready: readyBuildings,
    building_mesh_entities_batched: validation.buildings.reduce((n, x) => n + (x.mesh_entity_count || 0), 0),
    precision_triangles_rebased: precisionTrianglesRebased,
    zero_area_source_faces_omitted: zeroAreaFacesOmitted,
    topography_dgn_expected: 10,
    topography_dgn_threejs_lines_ready: readyLines,
    total_buffers_written: bufferCount,
    three_revision: THREE.REVISION,
    runtime_import: "THREEJS_BATCHED_MESH_VALIDATED",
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
