# F21 — Contracte d'importació al runtime Three.js

## 1. Objectiu i límit

Aquest contracte defineix la incorporació de la geometria municipal del pilot al runtime canònic de Three.js **0.182.0**, identificat com a **v0.14.2-dev+F21**.

Aquest document no crea un motor nou, no substitueix el runtime existent i no autoritza la modificació del visor civil. El paquet d'adquisició prepara dades i transformacions; la integració final s'ha d'efectuar dins del runtime canònic quan el seu repositori i punt d'entrada siguin accessibles.

## 2. Sistema espacial comú

- CRS horitzontal: EPSG:25831.
- Unitats: metres.
- Coordenades d'origen: conservades en Float64.
- Coordenades de vèrtex locals: Float32.
- Origen comú del pilot: reports/F21_THREEJS_GEOMETRY/F21_THREEJS_GEOMETRY_REPORT.json, camp pilot_scene.origin_float64.
- Extensió geogràfica: pilot_scene.world_bounds.

El runtime ha de treballar en coordenades locals respecte de l'origen comú. No ha d'introduir directament coordenades EPSG:25831 de milions de metres en atributs position Float32.

Conversió:
- EPSG:25831 a escena: scene = world - pilot_scene.origin_float64.
- Escena a EPSG:25831: world = scene + pilot_scene.origin_float64.

## 3. Edificacions: quatre paquets MESH

Paquets:
- data/F21_THREEJS_GEOMETRY/building_3d_01/
- data/F21_THREEJS_GEOMETRY/building_3d_08/
- data/F21_THREEJS_GEOMETRY/building_3d_09/
- data/F21_THREEJS_GEOMETRY/building_3d_10/

Cada paquet conté:
- positions.f32: triangles no indexats, coordenades locals per entitat MESH.
- normals.f32: normals planes recalculades a partir dels mateixos valors Float32 emmagatzemats.
- mesh_items.json: inventari complet de les entitats MESH, intervals de buffers, identificadors DXF, capes, transformacions i límits.
- mesh_meta.json: CRS, origen del barri, origen del pilot, precisió, recompte de cares, malles i hashes.

L'exportació utilitza un origen Float64 independent per a cada entitat MESH. El seu desplaçament respecte de l'origen del barri és entity_origin_relative_to_scene_origin. El desplaçament del barri respecte de l'origen comú és barrio_scene_translation_relative_to_pilot_scene_origin.

Aquesta doble transformació és obligatòria:
1. La matriu de cada instància situa la geometria local de l'entitat dins del barri.
2. La posició del BatchedMesh situa el barri dins de l'escena comuna del pilot.

## 4. Construcció del BatchedMesh

El runtime ha de crear un THREE.BatchedMesh per paquet de barri. Cada entitat MESH amb triangles vàlids s'incorpora com una geometria única i una instància. No s'han de crear 54.000 objectes THREE.Mesh independents a l'escena.

Exemple d'adaptador d'importació:

~~~js
async function loadF21BuildingBatch(THREE, packageUrl, scene) {
  const [meta, items, positionResponse, normalResponse] = await Promise.all([
    fetch(new URL("mesh_meta.json", packageUrl)).then(r => r.json()),
    fetch(new URL("mesh_items.json", packageUrl)).then(r => r.json()),
    fetch(new URL("positions.f32", packageUrl)).then(r => r.arrayBuffer()),
    fetch(new URL("normals.f32", packageUrl)).then(r => r.arrayBuffer()),
  ]);

  const positions = new Float32Array(positionResponse);
  const normals = new Float32Array(normalResponse);
  const activeItems = items.filter(item => item.vertex_count > 0);
  const totalVertices = positions.length / 3;
  const material = new THREE.MeshStandardMaterial({
    side: THREE.DoubleSide,
    roughness: 1,
    metalness: 0,
  });

  const batch = new THREE.BatchedMesh(
    activeItems.length,
    totalVertices,
    totalVertices * 2,
    material
  );

  const matrix = new THREE.Matrix4();

  for (const item of activeItems) {
    const first = item.start_vertex * 3;
    const count = item.vertex_count * 3;
    const geometry = new THREE.BufferGeometry();

    geometry.setAttribute(
      "position",
      new THREE.BufferAttribute(positions.subarray(first, first + count), 3)
    );
    geometry.setAttribute(
      "normal",
      new THREE.BufferAttribute(normals.subarray(first, first + count), 3)
    );
    geometry.computeBoundingBox();
    geometry.computeBoundingSphere();

    const geometryId = batch.addGeometry(geometry);
    const instanceId = batch.addInstance(geometryId);

    matrix.makeTranslation(
      item.entity_origin_relative_to_scene_origin[0],
      item.entity_origin_relative_to_scene_origin[1],
      item.entity_origin_relative_to_scene_origin[2]
    );
    batch.setMatrixAt(instanceId, matrix);
    geometry.dispose();
  }

  const barrioOffset =
    meta.geospatial.barrio_scene_translation_relative_to_pilot_scene_origin;

  batch.position.set(barrioOffset[0], barrioOffset[1], barrioOffset[2]);
  batch.computeBoundingBox();
  batch.computeBoundingSphere();
  scene.add(batch);

  return { batch, material, meta, items };
}
~~~

El runtime ha de mantenir la materialització del paquet i els seus recursos durant tota la vida de l'escena. La neteja ha de disposar el BatchedMesh i el material quan es descarregui el barri.

## 5. Topografia: deu paquets DGN

Cada element de topography_lines del report correspon a un DGN i incorpora:
- geometry.buffers.segments: posicions Float32 de LineSegments.
- geometry.buffers.colors: colors per vèrtex en Uint8 normalitzat.
- geometry.geospatial_bounds.origin_relative_to_pilot_scene_origin: translació respecte de l'origen comú.
- geometry.line_segment_count, endpoint_count, local_bounds i world_min/world_max.

Construcció:
1. Crear un THREE.BufferGeometry.
2. Assignar segments.f32 a l'atribut position, amb itemSize 3.
3. Assignar colors.u8 a l'atribut color, amb itemSize 3 i normalized=true.
4. Crear THREE.LineSegments amb THREE.LineBasicMaterial({ vertexColors: true }).
5. Aplicar origin_relative_to_pilot_scene_origin a la posició de l'objecte.
6. Incorporar l'objecte a l'escena.

Els deu DGN han de continuar separats per conservar-ne l'origen, la procedència, els límits i les possibilitats de visibilitat per capa o sector.

## 6. Controls d'acceptació abans d'obrir l'escena

El runtime o el carregador ha de rebutjar el paquet si:
- Three.js no és 0.182.0.
- El CRS o les unitats no coincideixen amb EPSG:25831 i metres.
- Qualsevol SHA-256 no coincideix.
- Les longituds dels buffers no concorden amb mesh_items.json.
- Una entitat MESH no té una transformació local vàlida.
- Les coordenades locals no són finites.
- Una normal no és unitària o no coincideix amb l'orientació del triangle.
- Un triangle té àrea zero després de codificar Float32.
- Els límits transformats surten dels límits WCS originals.
- El nombre de paquets d'edificacions no és quatre o el de DGN topogràfics no és deu.

Les cares font de superfície nul·la es documenten individualment a mesh_meta.json i no es converteixen en triangles visibles. No s'accepta cap triangle vàlid perdut per precisió Float32.

## 7. Estat de la integració

Aquest contracte és la interfície de dades per al runtime Three.js canònic. La preparació i la validació de BufferGeometry, BatchedMesh i LineSegments no equivalen a una importació dins de l'aplicació final. L'estat d'aquesta última només es pot marcar com a integrat quan s'hagi localitzat el repositori runtime correcte i s'hagi verificat l'escena real amb aquests paquets.
