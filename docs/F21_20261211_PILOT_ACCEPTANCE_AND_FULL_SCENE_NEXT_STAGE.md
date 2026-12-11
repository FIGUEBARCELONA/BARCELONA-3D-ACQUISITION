# F21 — checkpoint d'execució i següent etapa

Data del checkpoint: 2026-12-11  
Branca de treball: `work/f21-pilot-source-recovery-20261211`  
Motor de visualització: Three.js `0.182.0`

## 1. Pilot integrat: acceptació executada

Execució GitHub Actions `48805381181`, resultat `success`.

El runtime empaquetat s'ha construït i s'ha obert en Chromium amb:
- 4 paquets d'edificació municipal originals.
- 54.411 entitats de malla.
- 1.843.328 triangles d'edificació.
- 2.820.592 segments lineals DGN.
- 10 capes topogràfiques DGN: 4 capes 3D i 6 capes planimètriques 2D.
- 1 capa de terreny TIN derivat de LiDAR.
- 1 capa opcional de mostra de punts LiDAR.
- 16 controls de visibilitat.
- WebGL actiu, canvas 1278 × 1006 i zero errors de consola.
- Verificació funcional d'activació/desactivació de les sis capes planimètriques i comparació visual entre configuracions.

Artifacts de l'execució:
- Runtime: artifact ID `16534709536`, 320.885.070 bytes.
- Evidència visual: artifact ID `16534779515`, 2.950.719 bytes.

## 2. Dades LiDAR i ortofoto del pilot

Manifest LiDAR: `F21_LIDAR_PILOT_MANIFEST.json`.
- Quatre LAZ originals ICGC, LAS 1.4, point format 8, EPSG:25831, descodificats íntegrament.
- 22.236.633 punts dins del bbox del pilot.
- 679.944 retorns de classe 2 (terreny).
- 679.942 vèrtexs XY únics.
- 775.355 triangles TIN; triangles amb arestes superiors a 2,5 m descartats, sense ompliment sintètic.
- 1.112.431 punts a la mostra visual determinista del 5%.
- El datum vertical no està declarat explícitament a les capçaleres LAZ; s'han conservat els valors Z originals sense transformació vertical.

Ortofoto del pilot:
- Servei oficial ICGC Ortofoto Local WMS.
- Mosaic RGB de 8.885 × 10.685 píxels a 10 cm/píxel, 30 fragments.
- GeoTIFF georeferenciat EPSG:25831, amb overviews.
- Derivat de visualització JPEG de 4.573 × 5.500 píxels, aproximadament 19,4 cm/píxel.
- El runtime conserva el mosaic d'adquisició separat i utilitza el derivat de visualització.

## 3. QA reforçat en curs

Després de l'acceptació inicial s'ha afegit una validació explícita de:
- Recompte exacte de vèrtexs TIN, triangles i punts LiDAR.
- CRS de l'ortofoto.
- Dimensions reals de la textura carregada.
- Proporció entre el bbox georeferenciat i les dimensions de píxel.
- Límits UV del TIN respecte de la textura.
- Informe estructurat de les fonts de superfície llegit per la prova Chromium.

La revisió corresponent és la run `48816155966`. En el moment d'aquest checkpoint, la fase Chromium encara està en execució; no s'ha de donar aquesta segona acceptació per acabada fins que la run conclogui en verd.

## 4. Ortofoto de l'escena completa ja adquirida

Run `48810246565`: `success`.
- 42 fragments WMS ICGC.
- EPSG:25831.
- Mosaic de 13.642 × 11.153 píxels a 25 cm/píxel.
- Bbox: E 428282,75–431693,25; N 4580195,50–4582983,75.
- Artifact d'adquisició complet: `16537146129`, 1.144.060.601 bytes.
- Derivat de runtime a 50 cm/píxel: artifact `16537177746`, 25.480.789 bytes.

La textura d'escena completa no substitueix la textura de 10 cm del pilot: són resolucions i cobertures diferents. S'han de mantenir totes dues, amb selecció segons l'extensió i el nivell de detall.

## 5. Cobertura LiDAR de tota l'escena: adquisició en curs

Run `48815077971`.
- Quatre cel·les originals prèviament verificades.
- L'índex oficial ICGC i els límits dels quatre barris han determinat una cobertura necessària de 12 cel·les d'1 km.
- Vuit cel·les addicionals estan en descàrrega.
- Després de la descàrrega cal descodificar les dotze LAZ, comprovar EPSG:25831, recompte complet de punts, classificacions, límits i SHA-256, i publicar el manifest de cobertura.
- Fins que aquesta run no acabi, no es pot afirmar que el LiDAR cobreixi tota l'escena.

## 6. Custòdia CartoBCN i tractament de fonts

Artifact `16496082124`: 20/20 fitxers originals descarregats, zero descàrregues fallides:
- 4 DWG municipals 3D.
- 4 DGN de topografia municipal 1:1000.
- 6 DGN de fulls topogràfics.
- 6 DWG corresponents als mateixos fulls.

Els quatre DGN de topografia 1:1000 van donar error en un lector de validació CFB/DIFAT concret. Això no s'ha de confondre amb un fitxer declarat corrupte: el pipeline geomètric independent va llegir els quatre com a DGN V8, va inventariar les entitats i va exportar les quatre capes com a `THREEJS_LINES_READY`. Els sis DGN de fulls van superar la lectura del primer lector.

Els quatre paquets d'edificació del report Three.js mantenen el SHA-256 dels DWG originals com a traçabilitat de font i tenen la conversió/validació MESH documentada. No es pot equiparar una validació de contenidor DGN/CFB amb la conversió geomètrica d'un DWG.

## 7. Seqüència immediata

1. Tancar la run de QA reforçat `48816155966` i revisar el seu informe JSON i les captures.
2. Tancar la descàrrega i validació de les vuit cel·les LAZ addicionals de la run `48815077971`.
3. Construir el TIN de cobertura completa a partir de retorns de terreny originals, sense interpolar ni omplir buits sense suport.
4. Retallar/UV-map la textura ICGC de 25 cm a l'extensió exacta del terreny complet i mantenir la textura pilot de 10 cm com a nivell de detall local.
5. Carregar el terreny complet i l'ortofoto completa en la mateixa escena Three.js que els quatre paquets DWG i les deu capes DGN.
6. Verificar registre espacial, cobertura, cost de memòria/GPU, visibilitat per capes i captures Chromium abans de declarar acceptació.

## 8. Criteris de no-regressió

- No modificar `main` ni el runtime canònic sense una autorització i una integració separades.
- No substituir originals per previews.
- No presentar el pilot de LiDAR com a cobertura completa.
- No omplir buits de TIN amb geometria sintètica.
- No afirmar datum vertical quan les capçaleres font no l'identifiquen.
- No donar per acceptada la superposició espacial només perquè WebGL carregui: cal validar bbox, CRS, UV i inspecció visual.
