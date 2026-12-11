const fs = require("node:fs");
const { chromium } = require("playwright");
const { PNG } = require("pngjs");

function pixelDifference(pathA, pathB) {
  const a = PNG.sync.read(fs.readFileSync(pathA));
  const b = PNG.sync.read(fs.readFileSync(pathB));
  if (a.width !== b.width || a.height !== b.height) {
    throw new Error("Visual comparison screenshots have different dimensions.");
  }
  let different = 0;
  for (let i = 0; i < a.data.length; i += 4) {
    const delta = Math.abs(a.data[i] - b.data[i]) +
      Math.abs(a.data[i + 1] - b.data[i + 1]) +
      Math.abs(a.data[i + 2] - b.data[i + 2]);
    if (delta > 24) different++;
  }
  return different;
}

(async () => {
  const browser = await chromium.launch({
    headless: true,
    args: [
      "--no-sandbox",
      "--disable-dev-shm-usage",
      "--enable-webgl",
      "--ignore-gpu-blocklist",
      "--use-gl=angle",
      "--use-angle=swiftshader",
      "--enable-unsafe-swiftshader"
    ]
  });
  const page = await browser.newPage({
    viewport: { width: 1280, height: 900 },
    deviceScaleFactor: 1
  });
  const errors = [];
  let surfaceSourceReport = null;
  page.on("pageerror", error => errors.push(String(error)));
  page.on("console", message => {
    if (message.type() === "error") errors.push(message.text());
    if (message.type() === "info" && message.text().startsWith("F21_SURFACE_SOURCES_READY ")) {
      try {
        surfaceSourceReport = JSON.parse(message.text().slice("F21_SURFACE_SOURCES_READY ".length));
      } catch (error) {
        errors.push("Invalid structured full-scene surface report: " + String(error));
      }
    }
  });

  try {
    await page.goto("http://127.0.0.1:8765/?qa=1", {
      waitUntil: "domcontentloaded",
      timeout: 60000
    });
    await page.waitForFunction(() => {
      const state = document.querySelector("#runtime-state")?.textContent?.trim();
      return state === "VALIDAT" || state === "ERROR";
    }, { timeout: 600000 });

    const result = await page.evaluate(() => {
      const value = selector => document.querySelector(selector)?.textContent?.trim() || null;
      const rows = [...document.querySelectorAll("#layer-controls .layer-control")];
      const has = (row, label) => row.textContent.includes(label);
      const buildingRows = rows.filter(row => has(row, "Edificació ·"));
      const topo3dRows = rows.filter(row => has(row, "Topografia 3D ·"));
      const plan2dRows = rows.filter(row => has(row, "Planimetria 2D ·"));
      const terrainRows = rows.filter(row => has(row, "Terreny LiDAR complet + ortofoto ICGC"));
      const pointRows = rows.filter(row => has(row, "Núvol de punts LiDAR complet (mostra 1%)"));
      const canvas = document.querySelector("#viewport canvas");
      let webgl = false;
      if (canvas) {
        try {
          webgl = !!(canvas.getContext("webgl2") || canvas.getContext("webgl"));
        } catch {}
      }
      return {
        runtime_state: value("#runtime-state"),
        scene_status: value("#scene-status"),
        packages: value("#stat-tiles"),
        mesh_entities: value("#stat-entities"),
        triangles: value("#stat-triangles"),
        line_segments: value("#stat-lines"),
        layer_controls: rows.length,
        building_layers: buildingRows.length,
        topography_layers: topo3dRows.length + plan2dRows.length,
        elevated_topography_layers: topo3dRows.length,
        planimetric_2d_layers: plan2dRows.length,
        terrain_layers: terrainRows.length,
        terrain_checked: terrainRows.filter(row => row.querySelector("input")?.checked).length,
        lidar_point_layers: pointRows.length,
        lidar_points_checked: pointRows.filter(row => row.querySelector("input")?.checked).length,
        canvas_width: canvas?.width || 0,
        canvas_height: canvas?.height || 0,
        webgl_context: webgl
      };
    });

    if (result.runtime_state !== "VALIDAT") {
      throw new Error("Runtime did not reach VALIDAT: " + JSON.stringify(result));
    }
    if (result.scene_status !== "GEOMETRIA ORIGINAL CARREGADA" ||
        String(result.packages).replace(/\D/g, "") !== "4" ||
        String(result.mesh_entities).replace(/\D/g, "") !== "54411" ||
        String(result.triangles).replace(/\D/g, "") !== "1843328" ||
        String(result.line_segments).replace(/\D/g, "") !== "2820592" ||
        result.layer_controls !== 16 ||
        result.building_layers !== 4 ||
        result.topography_layers !== 10 ||
        result.elevated_topography_layers !== 4 ||
        result.planimetric_2d_layers !== 6 ||
        result.terrain_layers !== 1 ||
        result.terrain_checked !== 1 ||
        result.lidar_point_layers !== 1 ||
        result.lidar_points_checked !== 0 ||
        !result.webgl_context ||
        result.canvas_width <= 0 || result.canvas_height <= 0) {
      throw new Error("Municipal geometry, layers or WebGL runtime checks failed: " + JSON.stringify(result));
    }

    if (!surfaceSourceReport ||
        surfaceSourceReport.terrainTileCount !== 12 ||
        surfaceSourceReport.terrainVertices < 500000 ||
        surfaceSourceReport.terrainTriangles < 500000 ||
        surfaceSourceReport.lidarSamplePoints < 1000000 ||
        surfaceSourceReport.orthophotoCrs !== "EPSG:25831" ||
        surfaceSourceReport.orthophotoTextureDimensions?.width !== 6821 ||
        surfaceSourceReport.orthophotoTextureDimensions?.height !== 5577 ||
        surfaceSourceReport.orthophotoUvBounds?.min?.some(value => value < -0.002) ||
        surfaceSourceReport.orthophotoUvBounds?.max?.some(value => value > 1.002) ||
        surfaceSourceReport.terrainSupportedAreaM2 < 1000000) {
      throw new Error("Full-scene terrain/orthophoto source checks failed: " + JSON.stringify(surfaceSourceReport));
    }

    await page.waitForTimeout(1200);
    await page.screenshot({
      path: "/tmp/F21_FULL_SCENE_VISUAL_VERIFICATION.png",
      fullPage: false,
      timeout: 90000,
      animations: "disabled",
      caret: "hide"
    });

    const terrainRow = page.locator("#layer-controls .layer-control").filter({
      hasText: "Terreny LiDAR complet + ortofoto ICGC"
    });
    const terrainInput = terrainRow.locator("input[type=checkbox]");
    await terrainInput.uncheck();
    await page.waitForTimeout(700);
    await page.screenshot({
      path: "/tmp/F21_FULL_SCENE_TERRAIN_HIDDEN.png",
      fullPage: false,
      timeout: 90000,
      animations: "disabled",
      caret: "hide"
    });
    const terrainDiffPixels = pixelDifference(
      "/tmp/F21_FULL_SCENE_VISUAL_VERIFICATION.png",
      "/tmp/F21_FULL_SCENE_TERRAIN_HIDDEN.png"
    );
    await terrainInput.check();
    await page.waitForTimeout(700);

    const buildingRows = page.locator("#layer-controls .layer-control").filter({ hasText: "Edificació ·" });
    const elevatedRows = page.locator("#layer-controls .layer-control").filter({ hasText: "Topografia 3D ·" });
    for (let i = 0; i < await buildingRows.count(); i++) {
      await buildingRows.nth(i).locator("input[type=checkbox]").uncheck();
    }
    for (let i = 0; i < await elevatedRows.count(); i++) {
      await elevatedRows.nth(i).locator("input[type=checkbox]").uncheck();
    }
    await page.waitForTimeout(700);
    await page.screenshot({
      path: "/tmp/F21_FULL_SCENE_TERRAIN_ONLY.png",
      fullPage: false,
      timeout: 90000,
      animations: "disabled",
      caret: "hide"
    });

    // Restore the four building and four elevated topography layers before
    // testing the complete ten-layer topography set.
    for (let i = 0; i < await buildingRows.count(); i++) {
      await buildingRows.nth(i).locator("input[type=checkbox]").check();
    }
    for (let i = 0; i < await elevatedRows.count(); i++) {
      await elevatedRows.nth(i).locator("input[type=checkbox]").check();
    }

    const planRows = page.locator("#layer-controls .layer-control").filter({ hasText: "Planimetria 2D ·" });
    const toggleResults = [];
    for (let i = 0; i < await planRows.count(); i++) {
      const input = planRows.nth(i).locator("input[type=checkbox]");
      await input.check();
      const checked = await input.isChecked();
      await input.uncheck();
      const unchecked = !(await input.isChecked());
      toggleResults.push({ layer_index: i + 1, check_works: checked, uncheck_works: unchecked });
    }
    for (let i = 0; i < await planRows.count(); i++) {
      await planRows.nth(i).locator("input[type=checkbox]").check();
    }
    const allTenState = await page.evaluate(() => {
      const rows = [...document.querySelectorAll("#layer-controls .layer-control")];
      const topo = rows.filter(row =>
        row.textContent.includes("Topografia 3D ·") ||
        row.textContent.includes("Planimetria 2D ·")
      );
      return {
        topography_controls: topo.length,
        topography_checked: topo.filter(row => row.querySelector("input")?.checked).length,
        planimetric_2d_checked: topo.filter(row =>
          row.textContent.includes("Planimetria 2D ·") && row.querySelector("input")?.checked
        ).length
      };
    });
    await page.waitForTimeout(500);

    // Switch to the six planimetric layers only after proving all ten
    // topography layers can be enabled simultaneously.
    for (let i = 0; i < await buildingRows.count(); i++) {
      await buildingRows.nth(i).locator("input[type=checkbox]").uncheck();
    }
    for (let i = 0; i < await elevatedRows.count(); i++) {
      await elevatedRows.nth(i).locator("input[type=checkbox]").uncheck();
    }
    const planimetricOnlyState = await page.evaluate(() => {
      const rows = [...document.querySelectorAll("#layer-controls .layer-control")];
      const checked = row => !!row.querySelector("input")?.checked;
      return {
        building_checked: rows.filter(row => row.textContent.includes("Edificació ·") && checked(row)).length,
        elevated_3d_checked: rows.filter(row => row.textContent.includes("Topografia 3D ·") && checked(row)).length,
        planimetric_2d_checked: rows.filter(row => row.textContent.includes("Planimetria 2D ·") && checked(row)).length
      };
    });
    await page.waitForTimeout(700);
    await page.screenshot({
      path: "/tmp/F21_FULL_SCENE_PLANIMETRIC_2D_ONLY.png",
      fullPage: false,
      timeout: 90000,
      animations: "disabled",
      caret: "hide"
    });
    const visualDiffPixels = pixelDifference(
      "/tmp/F21_FULL_SCENE_VISUAL_VERIFICATION.png",
      "/tmp/F21_FULL_SCENE_PLANIMETRIC_2D_ONLY.png"
    );

    const pointRow = page.locator("#layer-controls .layer-control").filter({
      hasText: "Núvol de punts LiDAR complet (mostra 1%)"
    });
    const pointInput = pointRow.locator("input[type=checkbox]");
    await pointInput.check();
    await page.waitForTimeout(500);
    const pointsChecked = await pointInput.isChecked();
    await pointInput.uncheck();

    const sceneAreaM2 =
      (surfaceSourceReport.sceneBounds.xmax - surfaceSourceReport.sceneBounds.xmin) *
      (surfaceSourceReport.sceneBounds.ymax - surfaceSourceReport.sceneBounds.ymin);
    const supportedTriangleAreaRatio =
      surfaceSourceReport.terrainSupportedAreaM2 / sceneAreaM2;
    const report = {
      result,
      surfaceSourceReport,
      supportedTriangleAreaRatio,
      terrainCoverageComplete: supportedTriangleAreaRatio >= 0.95,
      toggleResults,
      allTenState,
      planimetricOnlyState,
      terrainDiffPixels,
      visualDiffPixels,
      pointCloudToggleWorks: pointsChecked,
      browser: await browser.version(),
      console_errors: errors
    };
    fs.writeFileSync("/tmp/F21_FULL_SCENE_VISUAL_VERIFICATION.json", JSON.stringify(report, null, 2) + "\n");
    console.log("F21_FULL_SCENE_VISUAL_ACCEPTANCE_RESULT", JSON.stringify(report, null, 2));

    if (toggleResults.length !== 6 ||
        toggleResults.some(item => !item.check_works || !item.uncheck_works) ||
        allTenState.topography_controls !== 10 ||
        allTenState.topography_checked !== 10 ||
        allTenState.planimetric_2d_checked !== 6 ||
        planimetricOnlyState.building_checked !== 0 ||
        planimetricOnlyState.elevated_3d_checked !== 0 ||
        planimetricOnlyState.planimetric_2d_checked !== 6 ||
        terrainDiffPixels < 10000 ||
        visualDiffPixels < 10000 ||
        !pointsChecked ||
        errors.length !== 0) {
      throw new Error("Full-scene Chromium visual acceptance criteria not met.");
    }
  } finally {
    await browser.close();
  }
})().catch(error => {
  console.error(error);
  process.exit(1);
});
