# Barcelona 3D — F21 Pilot Viewer

This is a local, self-contained Three.js viewer for the validated F21 structural-geometry pilot.

## Runtime

- Three.js: **0.182.0**
- Rendering: WebGL, **THREE.BatchedMesh**
- Horizontal CRS: **EPSG:25831** (ETRS89 / UTM zone 31N)
- Units: metres
- Source coordinates are retained in WCS order. The scene root applies the CAD-to-Three.js axis rotation.
- Each original MESH entity has its own Float64 WCS origin. Regular vertices are stored as local Float32 data and placed through BatchedMesh instance transforms. Triangles that remain too thin for reliable Float32 orientation are rebased into their own orthonormal triangle frame and included in the same BatchedMesh. Source triangles are not silently dropped by this precision fallback.

## Data loaded

- Four original municipal 3D DWG packages: Barri 01, 08, 09 and 10.
- Ten original DGN linework layers: four with real elevation values and six planimetric 1:1000 sheets.
- The source mesh entity map and geometry metadata are included with the data artifact.
- The six 2D 1:1000 DGN sheets are loaded as separate, togglable planimetric layers at their source Z=0 and are hidden by default. They are not represented as elevated geometry and are not synthetically draped. Draping is deferred until a verified terrain surface is available.

## Run locally

The runtime build is self-contained. No CDN or online API is required after the artifact has been downloaded.

Run a local HTTP server from the dist directory with:

    python -m http.server 8000 --directory dist

Then open http://localhost:8000.

## Controls

- Left drag: orbit.
- Mouse wheel: zoom.
- Shift + drag: pan.
- Layer checkboxes: toggle each of the four original DWG packages and ten DGN layers. Four DGN layers contain source elevations; six 2D planimetric layers remain at source Z=0 and are hidden by default.
- Enquadrar: frame the loaded pilot.

## Explicit scope limit

This is a structural-geometry pilot, not the finished photorealistic Barcelona/AMB clone. It does not claim to contain the LiDAR point cloud, terrain mesh, local orthophoto COGs, photogrammetric façade textures, roads, street furniture, vehicles or the complete metropolitan area. Those original sources must be recovered, checked for coordinate/datum compatibility and integrated before the pilot can be treated as a faithful surface-level replica.

No invented buildings, textures, materials or terrain are added to fill missing data.


## LiDAR terrain and orthophoto integration

The runtime build imports the verified ICGC LiDAR pilot artifact and the official ICGC Ortofoto Local WMS mosaic. The terrain is a Delaunay TIN derived only from original LAS class-2 ground returns (679,942 unique XY vertices and 775,355 triangles). Triangles crossing gaps greater than 2.5 m are omitted; no synthetic terrain fill is generated. A deterministic 5% sample of original LiDAR returns (1,112,431 points) is available as a separate optional layer. The original 10 cm/pixel orthophoto mosaic and georeferenced GeoTIFF remain preserved in the acquisition artifact; the runtime uses a downsampled 20 cm/pixel JPEG texture for browser/GPU efficiency, draped through UV coordinates derived from the exact EPSG:25831 source bounds. The source vertical datum is not explicitly encoded in the LAZ headers; original Z values are preserved without vertical transformation. The six 2D DGN planimetric layers remain at source Z=0 and are not draped until an authoritative terrain surface covers their full extents.
