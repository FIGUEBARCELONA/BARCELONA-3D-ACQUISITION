import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import "./style.css";

const byId = (id) => document.getElementById(id);
const viewport = byId("viewport");
const loadingPanel = byId("loading-panel");
const loadingMessage = byId("loading-message");
const progressBar = byId("progress-bar");
const progressValue = byId("progress-value");
const runtimeState = byId("runtime-state");
const layerControls = byId("layer-controls");
const fitButton = byId("fit-button");
const resetButton = byId("reset-button");
const assetBase = new URL("./", window.location.href);

const scene = new THREE.Scene();
scene.background = new THREE.Color(0x131c25);
const camera = new THREE.PerspectiveCamera(48, 1, 0.1, 50000);
camera.up.set(0, 1, 0);
const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: false, powerPreference: "high-performance" });
renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5));
renderer.outputColorSpace = THREE.SRGBColorSpace;
renderer.toneMapping = THREE.ACESFilmicToneMapping;
renderer.toneMappingExposure = 1.15;
renderer.setClearColor(0x131c25, 1);
viewport.prepend(renderer.domElement);

const controls = new OrbitControls(camera, renderer.domElement);
controls.enableDamping = true;
controls.dampingFactor = 0.065;
controls.screenSpacePanning = true;
controls.minDistance = 1;
controls.maxPolarAngle = Math.PI * 0.49;

const worldGroup = new THREE.Group();
worldGroup.name = "Barcelona F21 WCS scene";
worldGroup.rotation.x = -Math.PI / 2;
scene.add(worldGroup);
scene.add(new THREE.HemisphereLight(0xeaf3f7, 0x737d85, 2.05));
const keyLight = new THREE.DirectionalLight(0xfff8ef, 2.35);
keyLight.position.set(-900, 1800, 1200);
scene.add(keyLight);
const fillLight = new THREE.DirectionalLight(0xc7dce8, 0.9);
fillLight.position.set(1200, 700, -1000);
scene.add(fillLight);

let sceneOrigin = [0, 0, 0];
let animationStarted = false;

function setProgress(percent, message) {
  const value = Math.max(0, Math.min(100, Math.round(percent)));
  progressBar.style.width = value + "%";
  progressValue.textContent = value + "%";
  loadingMessage.textContent = message;
}
function setRuntimeState(value) {
  runtimeState.textContent = value;
}
function assetUrl(path) {
  const normalized = String(path || "").replace(/\\/g, "/");
  const marker = "data/F21_THREEJS_GEOMETRY/";
  const index = normalized.lastIndexOf(marker);
  if (index < 0) throw new Error("Ruta de recurs fora del paquet F21: " + path);
  return new URL(normalized.slice(index), assetBase).href;
}
async function fetchJson(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error("No s'ha pogut llegir " + url + " (" + response.status + ")");
  return response.json();
}
async function fetchBuffer(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error("No s'ha pogut descarregar " + url + " (" + response.status + ")");
  return response.arrayBuffer();
}
function unionBounds(boundsList) {
  const min = [Infinity, Infinity, Infinity];
  const max = [-Infinity, -Infinity, -Infinity];
  for (const bounds of boundsList) {
    for (let axis = 0; axis < 3; axis++) {
      min[axis] = Math.min(min[axis], bounds.min[axis]);
      max[axis] = Math.max(max[axis], bounds.max[axis]);
    }
  }
  return { min, max };
}
function formatNumber(value) {
  return new Intl.NumberFormat("ca-ES").format(value);
}
function shortLineName(line) {
  const p = String(line.geometry?.buffers?.segments?.path || "").replace(/\\/g, "/");
  const match = p.match(/topography_lines\/([^/]+)\/segments\.f32$/);
  if (!match) return "Topografia 3D";
  return match[1].replace(/^current_/, "").replace(/^0+/, "").replace(/_/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase());
}
function addLayerControl(label, object, countText, checked = true) {
  const wrapper = document.createElement("label");
  wrapper.className = "layer-control";
  const checkbox = document.createElement("input");
  checkbox.type = "checkbox";
  checkbox.checked = checked;
  object.visible = checked;
  checkbox.addEventListener("change", () => { object.visible = checkbox.checked; });
  const title = document.createElement("span");
  title.textContent = label;
  const count = document.createElement("span");
  count.className = "layer-count";
  count.textContent = countText;
  wrapper.append(checkbox, title, count);
  layerControls.append(wrapper);
}
async function loadBuilding(entry, material) {
  const [positionsBuffer, normalsBuffer, precisionPositionsBuffer, precisionNormalsBuffer, items, precisionItems] = await Promise.all([
    fetchBuffer(assetUrl(entry.buffers.positions.path)),
    fetchBuffer(assetUrl(entry.buffers.normals.path)),
    fetchBuffer(assetUrl(entry.buffers.precision_positions.path)),
    fetchBuffer(assetUrl(entry.buffers.precision_normals.path)),
    fetchJson(assetUrl(entry.items_path)),
    fetchJson(assetUrl(entry.precision_items_path)),
  ]);
  const positions = new Float32Array(positionsBuffer);
  const normals = new Float32Array(normalsBuffer);
  const precisionPositions = new Float32Array(precisionPositionsBuffer);
  const precisionNormals = new Float32Array(precisionNormalsBuffer);
  if (positions.length !== normals.length || precisionPositions.length !== precisionNormals.length
    || positions.length % 9 !== 0 || precisionPositions.length % 9 !== 0) {
    throw new Error("Buffers MESH invàlids al paquet " + entry.barrio);
  }
  const activeItems = items.filter((item) => item.vertex_count > 0);
  const tileOrigin = entry.origin_float64;
  if (!Array.isArray(tileOrigin) || tileOrigin.length !== 3) throw new Error("Falta l'origen WCS del paquet " + entry.barrio);
  const totalVertices = positions.length / 3 + precisionPositions.length / 3;
  const batched = new THREE.BatchedMesh(
    activeItems.length + precisionItems.length,
    totalVertices,
    totalVertices * 2,
    material
  );
  batched.name = "Edificació municipal · Barri " + entry.barrio;
  batched.sortObjects = false;
  batched.perObjectFrustumCulled = true;
  const matrix = new THREE.Matrix4();
  let instanceCount = 0;

  for (const item of items) {
    if (!item.vertex_count) continue;
    if (!Array.isArray(item.origin_float64) || item.origin_float64.length !== 3) {
      throw new Error("Falta l'origen WCS de l'entitat " + item.handle);
    }
    const start = item.start_vertex * 3;
    const end = (item.start_vertex + item.vertex_count) * 3;
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute("position", new THREE.BufferAttribute(positions.subarray(start, end), 3));
    geometry.setAttribute("normal", new THREE.BufferAttribute(normals.subarray(start, end), 3));
    geometry.computeBoundingBox();
    geometry.computeBoundingSphere();
    const geometryId = batched.addGeometry(geometry);
    const instanceId = batched.addInstance(geometryId);
    matrix.makeTranslation(
      item.origin_float64[0] - tileOrigin[0],
      item.origin_float64[1] - tileOrigin[1],
      item.origin_float64[2] - tileOrigin[2]
    );
    batched.setMatrixAt(instanceId, matrix);
    geometry.dispose();
    instanceCount++;
  }

  for (const precisionItem of precisionItems) {
    const start = precisionItem.start_vertex * 3;
    const end = (precisionItem.start_vertex + precisionItem.vertex_count) * 3;
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute("position", new THREE.BufferAttribute(precisionPositions.subarray(start, end), 3));
    geometry.setAttribute("normal", new THREE.BufferAttribute(precisionNormals.subarray(start, end), 3));
    geometry.computeBoundingBox();
    geometry.computeBoundingSphere();
    const geometryId = batched.addGeometry(geometry);
    const instanceId = batched.addInstance(geometryId);
    const basis = precisionItem.basis_columns_float64;
    const xAxis = new THREE.Vector3(basis[0], basis[1], basis[2]);
    const yAxis = new THREE.Vector3(basis[3], basis[4], basis[5]);
    const zAxis = new THREE.Vector3(basis[6], basis[7], basis[8]);
    matrix.makeBasis(xAxis, yAxis, zAxis);
    matrix.setPosition(
      precisionItem.origin_float64[0] - tileOrigin[0],
      precisionItem.origin_float64[1] - tileOrigin[1],
      precisionItem.origin_float64[2] - tileOrigin[2]
    );
    batched.setMatrixAt(instanceId, matrix);
    geometry.dispose();
    instanceCount++;
  }

  batched.position.set(tileOrigin[0] - sceneOrigin[0], tileOrigin[1] - sceneOrigin[1], tileOrigin[2] - sceneOrigin[2]);
  batched.computeBoundingBox();
  batched.computeBoundingSphere();
  if (batched.instanceCount !== instanceCount) throw new Error("BatchedMesh ha perdut entitats del paquet " + entry.barrio);
  worldGroup.add(batched);
  return {
    object: batched,
    entities: items.length,
    triangles: positions.length / 9 + precisionPositions.length / 9,
    precisionTriangles: precisionItems.length,
  };
}
async function loadTopographyLine(line, material) {
  const [segmentsBuffer, colorsBuffer] = await Promise.all([
    fetchBuffer(assetUrl(line.geometry.buffers.segments.path)),
    fetchBuffer(assetUrl(line.geometry.buffers.colors.path)),
  ]);
  const segments = new Float32Array(segmentsBuffer);
  const colors = new Uint8Array(colorsBuffer);
  if (segments.length === 0 || segments.length % 6 !== 0 || colors.length !== segments.length) {
    throw new Error("Buffers DGN de línies invàlids: " + shortLineName(line));
  }
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute("position", new THREE.BufferAttribute(segments, 3));
  geometry.setAttribute("color", new THREE.BufferAttribute(colors, 3, true));
  const object = new THREE.LineSegments(geometry, material);
  object.name = shortLineName(line);
  const origin = line.geometry.geospatial_bounds.origin;
  object.position.set(origin[0] - sceneOrigin[0], origin[1] - sceneOrigin[1], origin[2] - sceneOrigin[2]);
  worldGroup.add(object);
  return { object, segments: line.geometry.line_segment_count };
}
async function loadLidarAndOrthophoto() {
  const base = new URL("data/F21_LIDAR_PILOT/", assetBase);
  const imageryBase = new URL("imagery/", assetBase);
  const manifest = await fetchJson(new URL("F21_LIDAR_PILOT_MANIFEST.json", base).href);
  const orthoManifest = await fetchJson(new URL("F21_ORTHOPHOTO_PILOT_MANIFEST.json", imageryBase).href);
  if (manifest.status !== "COMPLETE" || orthoManifest.status !== "COMPLETE") {
    throw new Error("Les manifestos originals de LiDAR i ortofoto no estan complets.");
  }
  if (manifest.source_crs !== "EPSG:25831" || orthoManifest.crs !== "EPSG:25831") {
    throw new Error("El CRS de LiDAR i ortofoto no coincideix amb EPSG:25831.");
  }
  const sourceOrigin = manifest.viewer_scene_origin_wcs;
  if (!Array.isArray(sourceOrigin) || sourceOrigin.some((v, i) => Math.abs(v - sceneOrigin[i]) > 0.02)) {
    throw new Error("L'origen local del LiDAR no coincideix amb la geometria municipal.");
  }
  const [positionsBuffer, indicesBuffer, sampleBuffer, rgbBuffer] = await Promise.all([
    fetchBuffer(new URL("terrain_positions.f32", base).href),
    fetchBuffer(new URL("terrain_indices.u32", base).href),
    fetchBuffer(new URL("lidar_sample_positions.f32", base).href),
    fetchBuffer(new URL("lidar_sample_rgb.u8", base).href),
  ]);
  const positions = new Float32Array(positionsBuffer);
  const indices = new Uint32Array(indicesBuffer);
  if (positions.length % 3 !== 0 || indices.length % 3 !== 0 ||
      positions.length / 3 !== manifest.ground_vertex_count_unique_xy ||
      indices.length / 3 !== manifest.terrain.triangle_count) {
    throw new Error("Els buffers TIN no coincideixen amb els recomptes del manifest LiDAR.");
  }
  const bounds = manifest.pilot_bbox_epsg25831;
  const orthoBounds = orthoManifest.mosaic_bbox_snapped_0_1m;
  const uv = new Float32Array(positions.length / 3 * 2);
  for (let i = 0; i < positions.length; i += 3) {
    const east = positions[i] + sceneOrigin[0];
    const north = positions[i + 1] + sceneOrigin[1];
    const u = (east - orthoBounds.xmin) / (orthoBounds.xmax - orthoBounds.xmin);
    const v = (north - orthoBounds.ymin) / (orthoBounds.ymax - orthoBounds.ymin);
    uv[(i / 3) * 2] = u;
    uv[(i / 3) * 2 + 1] = v;
  }
  let uvMinU = Infinity, uvMinV = Infinity, uvMaxU = -Infinity, uvMaxV = -Infinity;
  for (let i = 0; i < uv.length; i += 2) {
    uvMinU = Math.min(uvMinU, uv[i]);
    uvMinV = Math.min(uvMinV, uv[i + 1]);
    uvMaxU = Math.max(uvMaxU, uv[i]);
    uvMaxV = Math.max(uvMaxV, uv[i + 1]);
  }
  if (uvMinU < -0.002 || uvMinV < -0.002 || uvMaxU > 1.002 || uvMaxV > 1.002) {
    throw new Error("Les coordenades UV del TIN queden fora de l'ortofoto ICGC.");
  }
  const imageAspect = (orthoBounds.xmax - orthoBounds.xmin) / (orthoBounds.ymax - orthoBounds.ymin);
  const expectedAspect = (orthoManifest.mosaic_dimensions_pixels.width / orthoManifest.mosaic_dimensions_pixels.height);
  if (Math.abs(imageAspect - expectedAspect) > 0.002) {
    throw new Error("La proporció de píxel de l'ortofoto no concorda amb el bbox georeferenciat.");
  }
  const imageUrl = new URL("orthophoto_pilot_20cm_preview.jpg", imageryBase).href;
  const texture = await new THREE.TextureLoader().loadAsync(imageUrl);
  texture.colorSpace = THREE.SRGBColorSpace;
  texture.anisotropy = Math.min(renderer.capabilities.getMaxAnisotropy(), 8);
  texture.generateMipmaps = true;
  texture.minFilter = THREE.LinearMipmapLinearFilter;
  texture.magFilter = THREE.LinearFilter;
  const terrainGeometry = new THREE.BufferGeometry();
  terrainGeometry.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  terrainGeometry.setAttribute("uv", new THREE.BufferAttribute(uv, 2));
  terrainGeometry.setIndex(new THREE.BufferAttribute(indices, 1));
  terrainGeometry.computeVertexNormals();
  terrainGeometry.computeBoundingBox();
  terrainGeometry.computeBoundingSphere();
  const terrainMaterial = new THREE.MeshBasicMaterial({
    map: texture,
    side: THREE.DoubleSide,
    toneMapped: false
  });
  const terrain = new THREE.Mesh(terrainGeometry, terrainMaterial);
  terrain.name = "Terreny TIN derivat de retorns LiDAR classificats com a terreny";
  terrain.frustumCulled = true;
  worldGroup.add(terrain);
  addLayerControl(
    "Terreny LiDAR + ortofoto ICGC",
    terrain,
    formatNumber(indices.length / 3) + " tri. · textura 20 cm",
    true
  );

  const samplePositions = new Float32Array(sampleBuffer);
  const sampleColors = new Uint8Array(rgbBuffer);
  if (samplePositions.length % 3 !== 0 || sampleColors.length !== samplePositions.length) {
    throw new Error("El núvol mostral LiDAR té buffers de posició/RGB inconsistents.");
  }
  const pointGeometry = new THREE.BufferGeometry();
  pointGeometry.setAttribute("position", new THREE.BufferAttribute(samplePositions, 3));
  pointGeometry.setAttribute("color", new THREE.BufferAttribute(sampleColors, 3, true));
  pointGeometry.computeBoundingSphere();
  const pointMaterial = new THREE.PointsMaterial({
    size: 1.15,
    sizeAttenuation: true,
    vertexColors: true,
    transparent: true,
    opacity: 0.92,
    depthWrite: false
  });
  const pointCloud = new THREE.Points(pointGeometry, pointMaterial);
  pointCloud.name = "Mostra determinista del núvol LiDAR original";
  worldGroup.add(pointCloud);
  addLayerControl(
    "Núvol de punts LiDAR (mostra 5%)",
    pointCloud,
    formatNumber(samplePositions.length / 3) + " punts",
    false
  );
  if (new URLSearchParams(window.location.search).has("qa")) {
    window.__F21_FIT_TERRAIN__ = () => fitCamera(terrain);
    window.__F21_FIT_SCENE__ = () => fitCamera(worldGroup);
  }
  return {
    terrainVertices: positions.length / 3,
    terrainTriangles: indices.length / 3,
    lidarSamplePoints: samplePositions.length / 3,
    orthophotoPreviewPixelSizeM: 0.2,
    orthophotoTextureDimensions: { width: texture.image.width, height: texture.image.height },
    orthophotoUvBounds: { min: [uvMinU, uvMinV], max: [uvMaxU, uvMaxV] },
    orthophotoGeoreferencedBounds: orthoBounds,
    orthophotoCrs: orthoManifest.crs
  };
}

async function loadFullSceneLidarAndOrthophoto() {
  const base = new URL("data/F21_LIDAR_FULL_SCENE/", assetBase);
  const imageryBase = new URL("imagery/", assetBase);
  const manifest = await fetchJson(new URL("F21_LIDAR_FULL_SCENE_MANIFEST.json", base).href);
  const orthoManifest = await fetchJson(new URL("F21_ORTHOPHOTO_FULL_SCENE_MANIFEST.json", imageryBase).href);
  if (manifest.status !== "COMPLETE" || manifest.complete !== true || orthoManifest.status !== "COMPLETE") {
    throw new Error("Els manifests de LiDAR i ortofoto de tota l'escena no estan complets.");
  }
  if (manifest.crs !== "EPSG:25831" || orthoManifest.crs !== "EPSG:25831") {
    throw new Error("El CRS de la superfície i de l'ortofoto no és EPSG:25831.");
  }
  const sourceOrigin = manifest.scene_origin_wcs;
  if (!Array.isArray(sourceOrigin) || sourceOrigin.length !== 3 ||
      sourceOrigin.some((v, i) => Math.abs(v - sceneOrigin[i]) > 0.02)) {
    throw new Error("L'origen WCS del terreny complet no coincideix amb la geometria municipal.");
  }
  const meshTiles = manifest.terrain?.mesh_tiles || [];
  if (meshTiles.length !== 12 || manifest.terrain.mesh_partition_count !== 12) {
    throw new Error("El TIN de tota l'escena no conté les dotze particions territorials esperades.");
  }
  const orthoBounds = orthoManifest.mosaic_bbox_snapped_0_25m;
  const orthoDimensions = orthoManifest.runtime_preview_dimensions_pixels;
  if (!orthoBounds || !orthoDimensions ||
      !Number.isFinite(orthoBounds.xmin) || !Number.isFinite(orthoBounds.ymin) ||
      !Number.isFinite(orthoBounds.xmax) || !Number.isFinite(orthoBounds.ymax)) {
    throw new Error("Falten els límits georeferenciats de l'ortofoto completa.");
  }
  const imageAspect = (orthoBounds.xmax - orthoBounds.xmin) / (orthoBounds.ymax - orthoBounds.ymin);
  const pixelAspect = orthoDimensions.width / orthoDimensions.height;
  if (Math.abs(imageAspect - pixelAspect) > 0.002) {
    throw new Error("La proporció de píxel de l'ortofoto completa no concorda amb el bbox georeferenciat.");
  }
  const textureUrl = new URL(manifest.orthophoto.runtime_preview_file, imageryBase).href;
  const texture = await new THREE.TextureLoader().loadAsync(textureUrl);
  if (texture.image.width !== orthoDimensions.width || texture.image.height !== orthoDimensions.height) {
    throw new Error("Les dimensions reals de la textura no coincideixen amb el manifest ICGC.");
  }
  if (renderer.capabilities.maxTextureSize < Math.max(texture.image.width, texture.image.height)) {
    throw new Error("La textura completa supera la mida màxima de textura del dispositiu WebGL.");
  }
  texture.colorSpace = THREE.SRGBColorSpace;
  texture.anisotropy = Math.min(renderer.capabilities.getMaxAnisotropy(), 8);
  texture.generateMipmaps = true;
  texture.minFilter = THREE.LinearMipmapLinearFilter;
  texture.magFilter = THREE.LinearFilter;

  const terrainGroup = new THREE.Group();
  terrainGroup.name = "Terreny TIN complet derivat de les dotze cel·les LiDAR ICGC";
  worldGroup.add(terrainGroup);
  const terrainMaterial = new THREE.MeshBasicMaterial({
    map: texture,
    side: THREE.DoubleSide,
    toneMapped: false
  });
  let totalVertices = 0;
  let totalTriangles = 0;
  let uvMinU = Infinity, uvMinV = Infinity, uvMaxU = -Infinity, uvMaxV = -Infinity;

  for (const tile of meshTiles) {
    const [positionsBuffer, indicesBuffer] = await Promise.all([
      fetchBuffer(new URL(tile.positions_file, base).href),
      fetchBuffer(new URL(tile.indices_file, base).href)
    ]);
    const positions = new Float32Array(positionsBuffer);
    const indices = new Uint32Array(indicesBuffer);
    if (positions.length % 3 !== 0 || indices.length % 3 !== 0 ||
        positions.length / 3 !== tile.vertex_count ||
        indices.length / 3 !== tile.triangle_count ||
        indices.length === 0) {
      throw new Error("Buffers de terreny invàlids a la partició " + tile.id);
    }
    const uv = new Float32Array((positions.length / 3) * 2);
    for (let i = 0; i < positions.length; i += 3) {
      const east = positions[i] + sceneOrigin[0];
      const north = positions[i + 1] + sceneOrigin[1];
      const u = (east - orthoBounds.xmin) / (orthoBounds.xmax - orthoBounds.xmin);
      const v = (north - orthoBounds.ymin) / (orthoBounds.ymax - orthoBounds.ymin);
      const uvIndex = (i / 3) * 2;
      uv[uvIndex] = u;
      uv[uvIndex + 1] = v;
      uvMinU = Math.min(uvMinU, u);
      uvMinV = Math.min(uvMinV, v);
      uvMaxU = Math.max(uvMaxU, u);
      uvMaxV = Math.max(uvMaxV, v);
    }
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute("position", new THREE.BufferAttribute(positions, 3));
    geometry.setAttribute("uv", new THREE.BufferAttribute(uv, 2));
    geometry.setIndex(new THREE.BufferAttribute(indices, 1));
    geometry.computeBoundingBox();
    geometry.computeBoundingSphere();
    const mesh = new THREE.Mesh(geometry, terrainMaterial);
    mesh.name = "Terreny LiDAR " + tile.id;
    mesh.frustumCulled = true;
    terrainGroup.add(mesh);
    totalVertices += positions.length / 3;
    totalTriangles += indices.length / 3;
  }

  if (uvMinU < -0.002 || uvMinV < -0.002 || uvMaxU > 1.002 || uvMaxV > 1.002) {
    throw new Error("Les coordenades UV del TIN complet queden fora de l'ortofoto ICGC.");
  }
  if (totalVertices !== manifest.terrain.mesh_vertex_count_with_partition_duplicates ||
      totalTriangles !== manifest.terrain.triangle_count) {
    throw new Error("Els recomptes reals dels buffers TIN no coincideixen amb el manifest complet.");
  }
  addLayerControl(
    "Terreny LiDAR complet + ortofoto ICGC",
    terrainGroup,
    formatNumber(totalTriangles) + " tri. · textura 50 cm",
    true
  );

  const [sampleBuffer, rgbBuffer, classBuffer] = await Promise.all([
    fetchBuffer(new URL(manifest.point_cloud_sample.positions_file, base).href),
    fetchBuffer(new URL(manifest.point_cloud_sample.rgb_file, base).href),
    fetchBuffer(new URL(manifest.point_cloud_sample.classification_file, base).href)
  ]);
  const samplePositions = new Float32Array(sampleBuffer);
  const sampleColors = new Uint8Array(rgbBuffer);
  const sampleClasses = new Uint8Array(classBuffer);
  if (samplePositions.length % 3 !== 0 ||
      sampleColors.length !== samplePositions.length ||
      sampleClasses.length !== samplePositions.length / 3 ||
      samplePositions.length / 3 !== manifest.point_cloud_sample.point_count) {
    throw new Error("Els buffers de la mostra LiDAR completa tenen recomptes inconsistents.");
  }
  const pointGeometry = new THREE.BufferGeometry();
  pointGeometry.setAttribute("position", new THREE.BufferAttribute(samplePositions, 3));
  pointGeometry.setAttribute("color", new THREE.BufferAttribute(sampleColors, 3, true));
  pointGeometry.computeBoundingSphere();
  const pointMaterial = new THREE.PointsMaterial({
    size: 1.1,
    sizeAttenuation: true,
    vertexColors: true,
    transparent: true,
    opacity: 0.92,
    depthWrite: false
  });
  const pointCloud = new THREE.Points(pointGeometry, pointMaterial);
  pointCloud.name = "Mostra determinista de l'1% del núvol LiDAR original de tota l'escena";
  worldGroup.add(pointCloud);
  addLayerControl(
    "Núvol de punts LiDAR complet (mostra 1%)",
    pointCloud,
    formatNumber(samplePositions.length / 3) + " punts",
    false
  );

  if (new URLSearchParams(window.location.search).has("qa")) {
    window.__F21_FIT_TERRAIN__ = () => fitCamera(terrainGroup);
    window.__F21_FIT_SCENE__ = () => fitCamera(worldGroup);
  }
  return {
    terrainVertices: totalVertices,
    terrainTriangles: totalTriangles,
    terrainTileCount: meshTiles.length,
    selectedGroundVertices: manifest.terrain.selected_ground_vertices,
    lidarSamplePoints: samplePositions.length / 3,
    lidarSampleFraction: manifest.point_cloud_sample.fraction,
    orthophotoTextureDimensions: { width: texture.image.width, height: texture.image.height },
    orthophotoUvBounds: { min: [uvMinU, uvMinV], max: [uvMaxU, uvMaxV] },
    orthophotoGeoreferencedBounds: orthoBounds,
    orthophotoCrs: orthoManifest.crs,
    sceneBounds: manifest.geometry_scene_bounds_epsg25831,
    terrainSupportedAreaM2: manifest.terrain.supported_triangle_area_m2
  };
}

function fitCamera(targetObject = worldGroup) {
  worldGroup.updateMatrixWorld(true);
  const box = new THREE.Box3().setFromObject(targetObject);
  if (box.isEmpty()) return;
  const size = box.getSize(new THREE.Vector3());
  const center = box.getCenter(new THREE.Vector3());
  const maxDimension = Math.max(size.x, size.y, size.z, 1);
  camera.near = Math.max(0.05, maxDimension / 50000);
  camera.far = maxDimension * 30;
  camera.position.set(center.x + maxDimension * 0.50, center.y + maxDimension * 0.45, center.z + maxDimension * 0.65);
  camera.updateProjectionMatrix();
  controls.target.copy(center);
  controls.update();
}
function resize() {
  const width = Math.max(1, viewport.clientWidth);
  const height = Math.max(1, viewport.clientHeight);
  camera.aspect = width / height;
  camera.updateProjectionMatrix();
  renderer.setSize(width, height, false);
}
function animate() {
  requestAnimationFrame(animate);
  controls.update();
  renderer.render(scene, camera);
}
function startAnimation() {
  if (animationStarted) return;
  animationStarted = true;
  resize();
  animate();
}

async function start() {
  try {
    setRuntimeState("CARREGANT");
    setProgress(3, "Llegint el manifest i les metadades de geometria…");
    const reportUrl = new URL("reports/F21_THREEJS_GEOMETRY/F21_THREEJS_GEOMETRY_REPORT.json", assetBase);
    const report = await fetchJson(reportUrl.href);
    if (!report.building_meshes || report.building_meshes.length !== 4) {
      throw new Error("El manifest no conté els quatre paquets municipals esperats.");
    }
    const notReady = report.building_meshes.filter((entry) =>
      entry.status !== "THREEJS_MESH_READY"
    );
    if (notReady.length) throw new Error("Hi ha paquets MESH sense validació Three.js completa.");

    const topographyLines = (report.topography_lines || []).filter((line) =>
      line.status === "THREEJS_LINES_READY" && line.geometry?.geospatial_bounds
    );
    if (topographyLines.length !== 10) {
      throw new Error("El manifest no conté les deu capes DGN originals esperades.");
    }
    const elevatedLines = topographyLines.filter((line) => {
      const bounds = line.geometry.geospatial_bounds;
      return (bounds.world_max[2] - bounds.world_min[2]) > 0.01;
    });
    const boundsList = report.building_meshes.map((entry) => entry.geospatial_bounds);
    for (const line of topographyLines) {
      boundsList.push({ min: line.geometry.geospatial_bounds.world_min, max: line.geometry.geospatial_bounds.world_max });
    }
    const worldBounds = unionBounds(boundsList);
    sceneOrigin = worldBounds.min.map((v, i) => (v + worldBounds.max[i]) / 2);
    byId("scene-caption").textContent = "BARCELONA · EPSG:25831 · ORIGEN LOCAL WCS";

    layerControls.innerHTML = "";
    const buildingMaterial = new THREE.MeshStandardMaterial({
      color: 0xd0dae0,
      roughness: 0.96,
      metalness: 0.0,
      emissive: 0x26343e,
      emissiveIntensity: 0.22,
      side: THREE.DoubleSide,
    });
    let totalEntities = 0;
    let totalTriangles = 0;
    for (let i = 0; i < report.building_meshes.length; i++) {
      const entry = report.building_meshes[i];
      setProgress(8 + (i / 4) * 58, "Carregant DWG 3D municipal · Barri " + entry.barrio + "…");
      const loaded = await loadBuilding(entry, buildingMaterial);
      totalEntities += loaded.entities;
      totalTriangles += loaded.triangles;
      addLayerControl("Edificació · Barri " + entry.barrio, loaded.object, formatNumber(loaded.triangles) + " tri. · " + formatNumber(loaded.precisionTriangles) + " rebasats");
    }

    const lineMaterial = new THREE.LineBasicMaterial({ vertexColors: true, transparent: true, opacity: 0.82, depthWrite: false });
    let totalLineSegments = 0;
    for (let i = 0; i < topographyLines.length; i++) {
      const line = topographyLines[i];
      const hasElevation = elevatedLines.includes(line);
      const layerType = hasElevation ? "Topografia 3D · " : "Planimetria 2D · ";
      setProgress(68 + (i / Math.max(1, topographyLines.length)) * 27, "Carregant DGN " + (hasElevation ? "3D" : "2D") + " · " + shortLineName(line) + "…");
      const loaded = await loadTopographyLine(line, lineMaterial);
      totalLineSegments += loaded.segments;
      addLayerControl(
        layerType + shortLineName(line),
        loaded.object,
        formatNumber(loaded.segments) + " seg.",
        hasElevation
      );
    }

    setProgress(96, "Carregant TIN LiDAR de tota l'escena i ortofotografia ICGC…");
    const surfaceSources = await loadFullSceneLidarAndOrthophoto();
    console.info("F21_SURFACE_SOURCES_READY " + JSON.stringify(surfaceSources));

    byId("stat-tiles").textContent = formatNumber(report.building_meshes.length);
    byId("stat-entities").textContent = formatNumber(totalEntities);
    byId("stat-triangles").textContent = formatNumber(totalTriangles);
    byId("stat-lines").textContent = formatNumber(totalLineSegments);
    byId("scene-status").textContent = "GEOMETRIA ORIGINAL CARREGADA";
    setRuntimeState("VALIDAT");
    setProgress(100, "Geometria municipal, terreny LiDAR i ortofotografia carregats al runtime Three.js 0.182.0.");
    loadingPanel.classList.add("hidden");
    fitButton.disabled = false;
    resetButton.disabled = false;
    fitCamera();
    startAnimation();
  } catch (error) {
    console.error(error);
    setRuntimeState("ERROR");
    byId("scene-status").textContent = "ERROR DE CÀRREGA";
    loadingMessage.textContent = String(error.message || error);
    loadingPanel.classList.remove("hidden");
    loadingPanel.classList.add("error");
  }
}

fitButton.addEventListener("click", () => fitCamera());
resetButton.addEventListener("click", () => fitCamera());
window.addEventListener("resize", resize);
resize();
start();
