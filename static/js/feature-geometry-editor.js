(function () {
  const MODES = {
    ROI: "roi",
    PYRAMID: "pyramid",
    POLYGON: "polygon",
    ELLIPSE: "ellipse",
    ADD: "add",
    SUBTRACT: "subtract",
    MOVE: "move",
    PAN: "pan",
  };

  const GRID_MIN = 3;
  const GRID_MAX = 256;
  const DEFAULT_GRID = 8;
  const AUTO_FOCUS_MARGIN = 0.15;
  const POLYGON_CLOSE_RADIUS_PX = 12;
  const POLYGON_INSERT_RADIUS_PX = 10;
  const ELLIPSE_SEGMENTS = 24;
  const BOX_HANDLE_RADIUS_PX = 10;
  const SHOW_GRID = false;
  const BRUSH_MASK_GRID = 192;
  const BRUSH_DIAMETER_MIN = 6;
  const BRUSH_DIAMETER_MAX = 200;
  const FILL_ALPHA_MIN_PCT = 5;
  const FILL_ALPHA_MAX_PCT = 100;
  const BOX_ACTIONS_REVEAL_DELAY_MS = 200;

  const state = {
    viewerRoot: null,
    main: null,
    mainImg: null,
    canvas: null,
    ctx: null,
    contexts: new Map(),
    activeContextKey: null,
    activeFeatureId: null,
    // Preserve the viewer's documented left-drag gesture until the grader
    // explicitly selects an annotation tool.
    mode: document.getElementById("grading-workbench") ? MODES.PAN : MODES.ROI,
    tempPan: false,
    drawing: null,
    pointDrag: null,
    painting: null,
    overlayVisible: true,
    rafId: null,
    observersReady: false,
    quickBindingsDone: false,
    refreshQueued: false,
    featuresObservers: [],
    imageMutationObserver: null,
    imageResizeObserver: null,
    boxActionsEl: null,
    selectedBoxRef: null,
    mainPointerDown: false,
    hoverInfo: null,
    cursorCanvasPoint: null,
    brushDiameterPx: 24,
    fillOpacity: 0.35,
    brushCursorPoint: null,
    pendingCreateType: null,
    lastCreateType: null,
    boxActionsRevealAtMs: 0,
  };

  function clamp(v, min, max) {
    return Math.max(min, Math.min(max, v));
  }

  function toInt(v, fallback) {
    const n = Number(v);
    if (Number.isNaN(n)) return fallback;
    return Math.trunc(n);
  }

  function sanitizeBrushDiameter(value) {
    const n = toInt(value, 24);
    return clamp(n, BRUSH_DIAMETER_MIN, BRUSH_DIAMETER_MAX);
  }

  function setBrushDiameterPx(value) {
    state.brushDiameterPx = sanitizeBrushDiameter(value);
    state.contexts.forEach((c) => {
      if (c.brushDiameterEl) c.brushDiameterEl.value = String(state.brushDiameterPx);
      if (c.brushDiameterValueEl) c.brushDiameterValueEl.textContent = `${state.brushDiameterPx}px`;
    });
  }

  function sanitizeFillOpacityPct(value) {
    const n = toInt(value, 35);
    return clamp(n, FILL_ALPHA_MIN_PCT, FILL_ALPHA_MAX_PCT);
  }

  function setFillOpacityPct(value) {
    const pct = sanitizeFillOpacityPct(value);
    state.fillOpacity = pct / 100;
    state.contexts.forEach((c) => {
      if (c.fillOpacityEl) c.fillOpacityEl.value = String(pct);
      if (c.fillOpacityValueEl) c.fillOpacityValueEl.textContent = `${pct}%`;
    });
    redraw();
  }

  function clonePayload(payload) {
    return safeParse(JSON.stringify(payload || createEmptyPayload(DEFAULT_GRID))) || createEmptyPayload(DEFAULT_GRID);
  }

  function payloadSignature(payload) {
    try {
      return JSON.stringify(payload || {});
    } catch (_) {
      return "";
    }
  }

  function applyHistorySnapshot(ctx, snapshot) {
    if (!ctx || !snapshot) return;
    ctx._suspendHistory = true;
    ctx.payload = clonePayload(snapshot);
    const maxAnn = (ctx.payload.items || []).reduce((mx, it) => Math.max(mx, toInt(it?._annId, 0)), 0);
    ctx.nextAnnotationId = Math.max(1, maxAnn + 1);
    ctx._historyLastSnapshot = clonePayload(ctx.payload);
    ctx._historyLastSig = payloadSignature(ctx.payload);
    ctx._suspendHistory = false;
    clearSelectedBox();
    syncFeatureSelection(ctx);
    updatePanelFeatureOptions(ctx);
    updateAnnotationOptions(ctx);
    refreshAnnotationButtons(ctx);
    refreshFeatureDependentButtons(ctx);
    syncField(ctx);
    redraw();
  }

  function undoLastChange(ctx) {
    if (!ctx || !Array.isArray(ctx.undoStack) || !ctx.undoStack.length) return;
    const snapshot = ctx.undoStack.pop();
    applyHistorySnapshot(ctx, snapshot);
  }

  function notifyUser(message, level = "warning") {
    if (window.flashToast) {
      window.flashToast(message, level);
      return;
    }
    const el = document.createElement("div");
    el.className = `alert alert-${level} position-fixed top-0 start-50 translate-middle-x mt-3 shadow`;
    el.style.zIndex = "1090";
    el.setAttribute("role", "alert");
    el.textContent = message;
    document.body.appendChild(el);
    setTimeout(() => el.remove(), 4000);
  }

  // Single-instance classes allow one annotation; explain instead of silently reusing it.
  function blockedBySingleInstance(ctx) {
    if (!ctx || state.activeFeatureId == null) return false;
    const projectClass = projectClassForFeature(ctx, state.activeFeatureId);
    if (!projectClass || projectClass.multiple_instances !== false) return false;
    const existing = getItemsForFeature(ctx, state.activeFeatureId)[0];
    if (!existing || (!existing.roi && !(existing.polygon || []).length && !(existing.mask?.cells || []).length)) {
      return false;
    }
    notifyUser(
      `Class "${projectClass.key}" allows only one annotation. Edit or delete the existing one, or ask an admin to enable "Multiple instances" for this class.`
    );
    return true;
  }

  function armCreateMode(type, mode) {
    const ctx = activeContext();
    if (blockedBySingleInstance(ctx)) return false;
    if (ctx) ctx.editingAnnotationId = null;
    state.pendingCreateType = type;
    state.mode = mode;
    clearSelectedBox();
    setCanvasPointerMode();
    refreshToolbarStates();
    return true;
  }

  function safeParse(raw) {
    if (!raw || typeof raw !== "string") return null;
    try {
      return JSON.parse(raw);
    } catch (_) {
      return null;
    }
  }

  function ensureStyle() {
    if (document.getElementById("feature-geometry-editor-style")) return;
    const style = document.createElement("style");
    style.id = "feature-geometry-editor-style";
    style.textContent = `
      .fgx-overlay-canvas { position:absolute; left:0; top:0; z-index:15; cursor:crosshair; }
      .fgx-panel { display:flex; flex-wrap:wrap; gap:.4rem; align-items:center; }
      .fgx-group { display:flex; flex-wrap:wrap; gap:.35rem; align-items:center; }
      .fgx-slider-row { display:flex; flex-wrap:nowrap; gap:.35rem; align-items:center; min-width:0; }
      .fgx-slider-row .form-range { min-width:0; }
      .fgx-tools-row--brush { flex: 1 0 100%; }
      .fgx-tool-category { align-items:center; border:1px solid var(--bs-border-color); border-radius:.375rem; padding:.35rem; }
      .fgx-tool-category .fgx-block-label { flex:1 0 100%; }
      @media (min-width: 992px) {
        .fgx-panel .fgx-slider-row { flex: 1 0 100%; }
      }
      .fgx-toolbar .btn { min-width:2.4rem; }
      .fgx-feature-row { display:flex; gap:.35rem; align-items:center; }
      .fgx-color-dot { width:.75rem; height:.75rem; border-radius:999px; display:inline-block; border:1px solid rgba(0,0,0,.2); }
      .fgx-grid-row { display:flex; gap:.35rem; align-items:center; }
      .fgx-feature-row select, .fgx-grid-row select { width:auto; min-width:10rem; }
      .fgx-annotation-list { width:100%; max-height:12rem; overflow-y:auto; }
      .fgx-annotation-list .list-group-item { display:flex; align-items:center; gap:.4rem; padding:.35rem .55rem; font-size:.875rem; }
      .fgx-annotation-list .list-group-item.active { font-weight:600; }
      .fgx-toolbar .btn.active { font-weight:600; }
      .fgx-block-label { font-size:.73rem; color:var(--bs-secondary-color); text-transform:uppercase; letter-spacing:.03em; white-space:nowrap; }
      .fgx-ann-actions { display:flex; flex-wrap:nowrap; gap:.25rem; }
      .fgx-ann-actions .btn { width:2rem; min-width:2rem; padding:.2rem .25rem; display:inline-flex; align-items:center; justify-content:center; }
      .fgx-box-actions .btn { width:1.85rem; min-width:1.85rem; padding:.18rem .2rem; display:inline-flex; align-items:center; justify-content:center; }
      .fgx-box-actions .btn { background: #f3f4f6; }
      [data-bs-theme="dark"] .fgx-box-actions .btn { background: rgba(148, 163, 184, 0.2); }
      .imggr-viewer-root.fgx-geometry-active .imggr-main-img { transition: none !important; }
      .imggr-loupe .fgx-loupe-overlay { position:absolute; inset:0; width:100%; height:100%; pointer-events:none; border-radius:inherit; }
    `;
    document.head.appendChild(style);
  }

  function getImageMetrics() {
    if (!state.main || !state.mainImg) return null;
    const mainRect = state.main.getBoundingClientRect();
    const imgRect = state.mainImg.getBoundingClientRect();
    const canvasRect = state.canvas ? state.canvas.getBoundingClientRect() : imgRect;
    const naturalWidth = state.mainImg.naturalWidth || 0;
    const naturalHeight = state.mainImg.naturalHeight || 0;
    if (!mainRect.width || !mainRect.height || !imgRect.width || !imgRect.height || !naturalWidth || !naturalHeight) {
      return null;
    }
    // object-fit: contain can letterbox inside the <img> element box.
    // Use the real rendered image rect for all coordinate projections.
    const imgAspect = naturalWidth / naturalHeight;
    const boxAspect = imgRect.width / imgRect.height;
    let drawWidth = imgRect.width;
    let drawHeight = imgRect.height;
    let drawLeft = imgRect.left;
    let drawTop = imgRect.top;
    if (boxAspect > imgAspect) {
      drawHeight = imgRect.height;
      drawWidth = drawHeight * imgAspect;
      drawLeft = imgRect.left + ((imgRect.width - drawWidth) / 2);
    } else if (boxAspect < imgAspect) {
      drawWidth = imgRect.width;
      drawHeight = drawWidth / imgAspect;
      drawTop = imgRect.top + ((imgRect.height - drawHeight) / 2);
    }
    const drawRect = {
      left: drawLeft,
      top: drawTop,
      width: drawWidth,
      height: drawHeight,
    };
    return { mainRect, canvasRect, imgRect, drawRect, naturalWidth, naturalHeight };
  }

  function clientToPixel(clientX, clientY) {
    const m = getImageMetrics();
    if (!m) return null;
    const x = ((clientX - m.drawRect.left) / m.drawRect.width) * m.naturalWidth;
    const y = ((clientY - m.drawRect.top) / m.drawRect.height) * m.naturalHeight;
    return [clamp(x, 0, m.naturalWidth), clamp(y, 0, m.naturalHeight)];
  }

  function pixelToCanvas(point) {
    const m = getImageMetrics();
    if (!m || !point) return null;
    const x = (point[0] / m.naturalWidth) * m.drawRect.width;
    const y = (point[1] / m.naturalHeight) * m.drawRect.height;
    return [x, y];
  }

  function canvasToPixel(canvasX, canvasY) {
    const m = getImageMetrics();
    if (!m) return null;
    const x = (canvasX / m.drawRect.width) * m.naturalWidth;
    const y = (canvasY / m.drawRect.height) * m.naturalHeight;
    return [clamp(x, 0, m.naturalWidth), clamp(y, 0, m.naturalHeight)];
  }

  function normPoint(point) {
    const m = getImageMetrics();
    if (!m) return [0, 0];
    return [
      clamp(point[0] / m.naturalWidth, 0, 1),
      clamp(point[1] / m.naturalHeight, 0, 1),
    ];
  }

  function isContextVisible(ctx) {
    if (!ctx || !ctx.sectionEl) return false;
    if (ctx.sectionEl.style.display === "none") return false;
    const panel = ctx.sectionEl.closest(".linked-grading-panel");
    if (!panel) return true;
    if (panel.matches("[data-fgw-panel]")) {
      return panel.classList.contains("is-active");
    }
    const item = panel.closest(".carousel-item");
    return !item || item.classList.contains("active");
  }

  function getSelectedFeatureIds(ctx) {
    if (!ctx || !ctx.featuresContainerEl) return [];
    const workbenchPanel = ctx.sectionEl?.closest("#grading-workbench [data-task-uuid]");
    if (workbenchPanel && !workbenchPanel.querySelector("[data-grade-option]:checked")) return [];
    const boxes = ctx.featuresContainerEl.querySelectorAll('input[type="checkbox"]:checked');
    const ids = [];
    boxes.forEach((b) => {
      const n = Number(b.value);
      if (!Number.isNaN(n)) ids.push(n);
    });
    const policy = ctx.annotationContext;
    if (policy?.enabled && Array.isArray(policy.project_classes)) {
      policy.project_classes.forEach((projectClass) => {
        const id = Number(projectClass?.id);
        const usedBySavedAnnotation = (ctx.payload?.items || []).some(
          (item) => item.class_source === "project_class" && item.project_class_id === id
        );
        if ((projectClass?.active !== false || usedBySavedAnnotation) && Number.isInteger(id) && id > 0) ids.push(-id);
      });
    }
    return ids;
  }

  function getFeatureLabel(ctx, featureId) {
    if (featureId < 0) {
      const projectClass = (ctx?.annotationContext?.project_classes || []).find(
        (item) => Number(item.id) === -featureId
      );
      return projectClass?.key || `Project class ${-featureId}`;
    }
    if (!ctx || !ctx.featuresContainerEl) return `Feature ${featureId}`;
    const box = ctx.featuresContainerEl.querySelector(`input[type="checkbox"][value="${featureId}"]`);
    if (!box) return `Feature ${featureId}`;
    const label = ctx.featuresContainerEl.querySelector(`label[for="${box.id}"]`);
    return label ? label.textContent.trim() : `Feature ${featureId}`;
  }

  function projectClassForFeature(ctx, featureId) {
    if (!ctx || featureId >= 0) return null;
    return (ctx.annotationContext?.project_classes || []).find(
      (item) => Number(item.id) === -featureId
    ) || null;
  }

  function toolsForLocalization(localization, enabledTools) {
    const tools = Array.isArray(enabledTools) ? enabledTools : [];
    if (localization === "none") return [];
    if (localization === "box") return tools.filter((tool) => tool === "box");
    if (localization === "segmentation") {
      return tools.filter((tool) => ["rect", "polygon", "brush_mask", "ellipse", "pyramid"].includes(tool));
    }
    return tools;
  }

  function allowedToolsForFeature(ctx, featureId) {
    const policy = ctx?.annotationContext;
    if (!policy?.enabled || ctx?.historicalProjectClass) return [];
    const projectClass = projectClassForFeature(ctx, featureId);
    const localization = projectClass
      ? projectClass.localization
      : policy.default_feature_policy?.localization;
    return toolsForLocalization(localization, policy.enabled_tools);
  }

  function createEmptyPayload(grid) {
    return {
      version: 1,
      grid: { rows: grid, cols: grid },
      selected_class_id: null,
      items: [],
    };
  }

  function sanitizeGrid(value) {
    const parsed = toInt(value, DEFAULT_GRID);
    return clamp(parsed, GRID_MIN, GRID_MAX);
  }

  function sanitizePayload(raw, fallbackGrid) {
    const grid = sanitizeGrid(raw?.grid?.rows ?? raw?.grid?.cols ?? fallbackGrid ?? DEFAULT_GRID);
    const payload = createEmptyPayload(grid);
    if (Number.isInteger(raw?.selected_class_id) && raw.selected_class_id !== 0) {
      payload.selected_class_id = raw.selected_class_id;
    }

    if (!raw || typeof raw !== "object" || !Array.isArray(raw.items)) return payload;

    raw.items.forEach((item) => {
      if (!item || typeof item !== "object") return;
      const isProjectClass = item.class_source === "project_class";
      const featureId = isProjectClass
        ? -Number(item.project_class_id)
        : Number(item.feature_id);
      if (Number.isNaN(featureId)) return;

      const roiPixel = Array.isArray(item?.roi?.pixel) ? item.roi.pixel : null;
      const polygonPixel = Array.isArray(item?.polygon?.pixel) ? item.polygon.pixel : null;
      const maskRows = sanitizeGrid(item?.mask?.rows ?? grid);
      const maskCols = sanitizeGrid(item?.mask?.cols ?? grid);
      const cellsRaw = Array.isArray(item?.mask?.cells) ? item.mask.cells : [];

      const clean = {
        feature_id: featureId,
        feature_label: typeof item.feature_label === "string" ? item.feature_label : null,
        class_source: isProjectClass ? "project_class" : "grading_feature",
        project_class_id: isProjectClass ? Number(item.project_class_id) : null,
        project_class_key: isProjectClass ? String(item.project_class_key || "") : null,
        _geometryType: (() => {
          const gt = typeof item.geometry_type === "string" ? item.geometry_type.toLowerCase() : "";
          if (["box", "rect", "ellipse", "polygon", "pyramid", "region"].includes(gt)) return gt;
          return "box";
        })(),
        _locked: true,
        _ellipseRotation: (() => {
          const deg = Number(item?.ellipse?.rotation_deg);
          if (Number.isFinite(deg)) return (deg * Math.PI) / 180;
          return 0;
        })(),
        roi: normalizeRoi(roiPixel),
        polygon: normalizePolygon(polygonPixel),
        mask: {
          rows: maskRows,
          cols: maskCols,
          cells: normalizeCells(cellsRaw, maskRows, maskCols),
        },
      };

      // Normalize brush-like legacy payloads: if it is a full-image box carrying mask cells,
      // treat it as brush region so box move/resize paths do not clear mask cells.
      if (
        clean._geometryType === "box"
        && clean.roi
        && clean.roi[0][0] === 0
        && clean.roi[0][1] === 0
        && Array.isArray(clean.mask?.cells)
        && clean.mask.cells.length > 0
      ) {
        clean._geometryType = "region";
      }

      payload.items.push(clean);
    });

    return payload;
  }

  function normalizeRoi(roiPixel) {
    if (!Array.isArray(roiPixel) || roiPixel.length !== 2) return null;
    const p1 = asPoint(roiPixel[0]);
    const p2 = asPoint(roiPixel[1]);
    if (!p1 || !p2) return null;
    return reorderRoi([p1, p2]);
  }

  function normalizePolygon(points) {
    if (!Array.isArray(points)) return [];
    const out = [];
    points.forEach((p) => {
      const pt = asPoint(p);
      if (pt) out.push(pt);
    });
    return out;
  }

  function normalizeCells(cells, rows, cols) {
    const set = new Set();
    const out = [];
    cells.forEach((c) => {
      if (!Array.isArray(c) || c.length !== 2) return;
      const r = toInt(c[0], -1);
      const cl = toInt(c[1], -1);
      if (r < 0 || cl < 0 || r >= rows || cl >= cols) return;
      const k = `${r}:${cl}`;
      if (set.has(k)) return;
      set.add(k);
      out.push([r, cl]);
    });
    return out;
  }

  function asPoint(v) {
    if (!Array.isArray(v) || v.length !== 2) return null;
    const x = Number(v[0]);
    const y = Number(v[1]);
    if (Number.isNaN(x) || Number.isNaN(y)) return null;
    return [x, y];
  }

  function reorderRoi(roi) {
    const x1 = Math.min(roi[0][0], roi[1][0]);
    const x2 = Math.max(roi[0][0], roi[1][0]);
    const y1 = Math.min(roi[0][1], roi[1][1]);
    const y2 = Math.max(roi[0][1], roi[1][1]);
    return [[x1, y1], [x2, y2]];
  }

  function isBoxItem(item) {
    return !item?._geometryType || ["box", "rect"].includes(item._geometryType);
  }

  function isEllipseItem(item) {
    return item?._geometryType === "ellipse";
  }

  function clearBoxResidualGeometry(item) {
    if (!item || !isBoxItem(item)) return;
    item.polygon = [];
    ensureMask(item, sanitizeGrid(item.mask?.rows ?? DEFAULT_GRID));
    if (!item.roi) {
      item.mask.cells = [];
      return;
    }
    const roi = reorderRoi(item.roi);
    const w = roi[1][0] - roi[0][0];
    const h = roi[1][1] - roi[0][1];
    if (w < 1 || h < 1) {
      item.mask.cells = [];
      return;
    }
    const rows = sanitizeGrid(item.mask?.rows ?? DEFAULT_GRID);
    const cols = sanitizeGrid(item.mask?.cols ?? DEFAULT_GRID);
    const cells = [];
    for (let r = 0; r < rows; r += 1) {
      for (let c = 0; c < cols; c += 1) {
        cells.push([r, c]);
      }
    }
    item.mask.cells = cells;
  }

  function clampPointToImage(point) {
    const m = getImageMetrics();
    if (!m || !point) return point;
    return [
      clamp(point[0], 0, m.naturalWidth),
      clamp(point[1], 0, m.naturalHeight),
    ];
  }

  function clampRoiToImage(roi) {
    if (!roi) return roi;
    const p1 = clampPointToImage(roi[0]);
    const p2 = clampPointToImage(roi[1]);
    return reorderRoi([p1, p2]);
  }

  function clampPolygonToImage(points) {
    if (!Array.isArray(points)) return [];
    return points.map((p) => clampPointToImage(p));
  }

  function isCompleteItem(item) {
    if (!item) return false;
    if (item._geometryType === "none") return true;
    if (!item.roi) return false;
    return true;
  }

  function ensureRoiContainsPolygon(roi, polygon) {
    if (!roi) return roi;
    if (!Array.isArray(polygon) || polygon.length < 3) return clampRoiToImage(roi);
    const base = reorderRoi(clampRoiToImage(roi));
    const b = bboxFromPolygon(polygon);
    if (!b) return base;
    return clampRoiToImage([
      [Math.min(base[0][0], b[0][0]), Math.min(base[0][1], b[0][1])],
      [Math.max(base[1][0], b[1][0]), Math.max(base[1][1], b[1][1])],
    ]);
  }

  function buildSerializablePayload(ctx) {
    const selectedIds = new Set(getSelectedFeatureIds(ctx));
    const grid = sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID);

    const items = (ctx.payload.items || [])
      .filter((it) => selectedIds.has(it.feature_id) && isCompleteItem(it))
      .map((item) => {
        const projectClass = projectClassForFeature(ctx, item.feature_id);
        if (item._geometryType === "none" && projectClass) {
          return {
            class_source: "project_class",
            project_class_id: Number(projectClass.id),
            project_class_key: projectClass.key,
            feature_label: projectClass.key,
            geometry_type: "none",
          };
        }
        let roi = clampRoiToImage(item.roi);
        const ellipseRotation = Number.isFinite(item._ellipseRotation) ? item._ellipseRotation : 0;
        const polygonRaw = isBoxItem(item)
          ? [
              [roi[0][0], roi[0][1]],
              [roi[1][0], roi[0][1]],
              [roi[1][0], roi[1][1]],
              [roi[0][0], roi[1][1]],
            ]
          : (Array.isArray(item.polygon) && item.polygon.length >= 3
            ? item.polygon
            : [
                [roi[0][0], roi[0][1]],
                [roi[1][0], roi[0][1]],
                [roi[1][0], roi[1][1]],
              [roi[0][0], roi[1][1]],
            ]);
        const polygon = polygonRaw.map((p) => [Number(p[0]), Number(p[1])]);
        roi = ensureRoiContainsPolygon(roi, polygon);
        const rows = sanitizeGrid(item.mask.rows ?? grid);
        const cols = sanitizeGrid(item.mask.cols ?? grid);
        const cells = normalizeCells(item.mask.cells || [], rows, cols);
        const serialized = {
          class_source: projectClass ? "project_class" : "grading_feature",
          feature_label: item.feature_label || getFeatureLabel(ctx, item.feature_id),
          geometry_type: item._geometryType || "box",
          roi: {
            type: "box",
            pixel: roi,
            norm: [normPoint(roi[0]), normPoint(roi[1])],
          },
          polygon: {
            pixel: polygon,
            norm: polygon.map(normPoint),
          },
          mask: {
            rows,
            cols,
            cells,
          },
          dicom: {
            tracking_id: projectClass
              ? `project-class-${projectClass.id}`
              : `feature-${item.feature_id}`,
          },
          ellipse: isEllipseItem(item)
            ? {
                rotation_deg: Number(((ellipseRotation * 180) / Math.PI).toFixed(3)),
              }
            : undefined,
        };
        if (projectClass) {
          serialized.project_class_id = Number(projectClass.id);
          serialized.project_class_key = projectClass.key;
        } else {
          serialized.feature_id = item.feature_id;
        }
        return serialized;
      });

    const selectedClassId = ctx === activeContext() ? state.activeFeatureId : ctx.activeFeatureId;
    if (!items.length && selectedClassId == null) {
      return "";
    }

    return JSON.stringify({
      version: 1,
      policy_revision: Number(ctx.annotationContext?.revision || 0),
      grid: { rows: grid, cols: grid },
      selected_class_id: selectedClassId,
      items,
    });
  }

  function ensureItemIdentity(ctx, item) {
    if (!item) return;
    if (typeof item._annId !== "number") {
      item._annId = ctx.nextAnnotationId;
      ctx.nextAnnotationId += 1;
      return;
    }
    if (item._annId >= ctx.nextAnnotationId) {
      ctx.nextAnnotationId = item._annId + 1;
    }
  }

  function getItemsForFeature(ctx, featureId) {
    const out = (ctx.payload.items || []).filter((it) => it.feature_id === featureId);
    out.forEach((it) => ensureItemIdentity(ctx, it));
    return out.sort((a, b) => (a._annId || 0) - (b._annId || 0));
  }

  function createAnnotationItem(ctx, featureId) {
    const projectClass = projectClassForFeature(ctx, featureId);
    if (projectClass && projectClass.multiple_instances === false) {
      const existing = getItemsForFeature(ctx, featureId)[0];
      if (existing) return existing;
    }
    const item = {
      _annId: ctx.nextAnnotationId,
      feature_id: featureId,
      feature_label: getFeatureLabel(ctx, featureId),
      class_source: projectClass ? "project_class" : "grading_feature",
      project_class_id: projectClass ? Number(projectClass.id) : null,
      project_class_key: projectClass ? projectClass.key : null,
      _geometryType: "box",
      _ellipseRotation: 0,
      _locked: false,
      roi: null,
      polygon: [],
      mask: {
        rows: sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID),
        cols: sanitizeGrid(ctx.payload?.grid?.cols ?? DEFAULT_GRID),
        cells: [],
      },
    };
    ctx.nextAnnotationId += 1;
    ctx.payload.items.push(item);
    ctx.activeAnnotationByFeature[featureId] = item._annId;
    ctx.selectedExistingAnnotationId = item._annId;
    return item;
  }

  function getActiveAnnotationItem(ctx, createIfMissing = false) {
    if (!createIfMissing && ctx?.editingAnnotationId != null) {
      const editing = (ctx.payload.items || []).find((item) => item._annId === ctx.editingAnnotationId);
      if (editing) return editing;
      ctx.editingAnnotationId = null;
    }
    const featureId = state.activeFeatureId;
    if (featureId == null) return null;
    const items = getItemsForFeature(ctx, featureId);
    if (!items.length) {
      return createIfMissing ? createAnnotationItem(ctx, featureId) : null;
    }
    const selectedAnnId = ctx.activeAnnotationByFeature[featureId];
    const selected = items.find((it) => it._annId === selectedAnnId);
    if (selected) {
      selected.feature_label = getFeatureLabel(ctx, featureId);
      return selected;
    }
    ctx.activeAnnotationByFeature[featureId] = items[0]._annId;
    items[0].feature_label = getFeatureLabel(ctx, featureId);
    return items[0];
  }

  function removeAnnotationItem(ctx, item) {
    if (!item) return;
    if (isSelectedBox(ctx, item)) {
      clearSelectedBox();
    }
    const featureId = item.feature_id;
    ctx.payload.items = (ctx.payload.items || []).filter((it) => it !== item);
    if (ctx.selectedExistingAnnotationId === item._annId) ctx.selectedExistingAnnotationId = null;
    if (ctx.editingAnnotationId === item._annId) ctx.editingAnnotationId = null;
    const remaining = getItemsForFeature(ctx, featureId);
    if (!remaining.length) {
      delete ctx.activeAnnotationByFeature[featureId];
      return;
    }
    ctx.activeAnnotationByFeature[featureId] = remaining[0]._annId;
  }

  function setStatus(ctx, text) {
    return;
  }

  function enterPolygonEditMode(ctx) {
    state.mode = MODES.POLYGON;
    setCanvasPointerMode();
    refreshToolbarStates();
    const item = ctx ? getActiveAnnotationItem(ctx, false) : null;
    if (item && item._geometryType === "polygon" && item._locked !== false) {
      item._locked = false;
      syncField(ctx);
    }
  }

  function clearSelectedBox() {
    state.selectedBoxRef = null;
  }

  function clearHoverInfo() {
    state.hoverInfo = null;
  }

  function setSelectedBox(ctx, annOrItem) {
    if (!ctx || annOrItem == null) {
      clearSelectedBox();
      return;
    }
    const annId = typeof annOrItem === "number" ? annOrItem : Number(annOrItem?._annId);
    if (Number.isNaN(annId)) {
      clearSelectedBox();
      return;
    }
    state.selectedBoxRef = { ctxKey: ctx.key, annId };
  }

  function isSelectedBox(ctx, item) {
    if (!ctx || !item || !state.selectedBoxRef) return false;
    return state.selectedBoxRef.ctxKey === ctx.key && state.selectedBoxRef.annId === item._annId;
  }

  function getSelectedBoxItem(ctx) {
    if (!ctx || !state.selectedBoxRef) return null;
    if (state.selectedBoxRef.ctxKey !== ctx.key) return null;
    const annId = state.selectedBoxRef.annId;
    return (ctx.payload.items || []).find((it) => it && it._annId === annId) || null;
  }

  let confirmModalEl = null;

  function confirmDeleteModal(message, { title = "Confirm delete", confirmLabel = "Delete" } = {}) {
    const Modal = window.bootstrap?.Modal;
    if (!Modal) return Promise.resolve(window.confirm(message));
    if (!confirmModalEl) {
      confirmModalEl = document.createElement("div");
      confirmModalEl.className = "modal fade";
      confirmModalEl.tabIndex = -1;
      confirmModalEl.setAttribute("aria-hidden", "true");
      confirmModalEl.dataset.fgxConfirmModal = "";
      confirmModalEl.innerHTML = `
        <div class="modal-dialog modal-dialog-centered modal-sm">
          <div class="modal-content">
            <div class="modal-header py-2">
              <h6 class="modal-title" data-fgx-confirm-title></h6>
              <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Close"></button>
            </div>
            <div class="modal-body" data-fgx-confirm-message></div>
            <div class="modal-footer py-2">
              <button type="button" class="btn btn-sm btn-secondary" data-bs-dismiss="modal">Cancel</button>
              <button type="button" class="btn btn-sm btn-danger" data-fgx-confirm-ok></button>
            </div>
          </div>
        </div>`;
    }
    // Mount inside the native fullscreen element (if any) so the modal stays visible.
    const host = document.fullscreenElement || document.webkitFullscreenElement || document.body;
    if (confirmModalEl.parentElement !== host) host.appendChild(confirmModalEl);
    confirmModalEl.querySelector("[data-fgx-confirm-title]").textContent = title;
    confirmModalEl.querySelector("[data-fgx-confirm-message]").textContent = message;
    const okBtn = confirmModalEl.querySelector("[data-fgx-confirm-ok]");
    okBtn.textContent = confirmLabel;
    const modal = Modal.getOrCreateInstance(confirmModalEl);
    return new Promise((resolve) => {
      let confirmed = false;
      const onOk = () => { confirmed = true; modal.hide(); };
      const onShown = () => okBtn.focus();
      const onHidden = () => {
        okBtn.removeEventListener("click", onOk);
        confirmModalEl.removeEventListener("shown.bs.modal", onShown);
        resolve(confirmed);
      };
      okBtn.addEventListener("click", onOk);
      confirmModalEl.addEventListener("shown.bs.modal", onShown);
      confirmModalEl.addEventListener("hidden.bs.modal", onHidden, { once: true });
      modal.show();
    });
  }

  function activeContext() {
    if (!state.activeContextKey) return null;
    return state.contexts.get(state.activeContextKey) || null;
  }

  function effectiveMode() {
    return state.tempPan ? MODES.PAN : state.mode;
  }

  function setCanvasPointerMode() {
    if (!state.canvas) return;
    if (
      activeContext()?.annotationContext?.enabled !== true
      || state.activeFeatureId == null
      || !getSelectedFeatureIds(activeContext()).includes(state.activeFeatureId)
      || activeContext()?.historicalProjectClass
    ) {
      state.canvas.style.pointerEvents = "none";
      state.canvas.style.cursor = "default";
      return;
    }
    const mode = effectiveMode();
    state.canvas.style.pointerEvents = mode === MODES.PAN ? "none" : "auto";
    state.canvas.style.cursor = mode === MODES.MOVE ? "move" : (mode === MODES.PAN ? "default" : "crosshair");
  }

  function ensureBoxActions() {
    if (state.boxActionsEl || !state.main) return;
    const wrap = document.createElement("div");
    wrap.className = "fgx-box-actions position-absolute gap-1";
    wrap.style.zIndex = "30";
    wrap.style.display = "none";
    wrap.innerHTML = `
      <button type="button" class="btn btn-outline-secondary btn-sm" data-fgx-box-lock title="Lock ROI" aria-label="Lock ROI">
        <i class="fa-solid fa-lock"></i>
      </button>
      <button type="button" class="btn btn-outline-primary btn-sm" data-fgx-box-dup title="Duplicate" aria-label="Duplicate">
        <i class="fa-solid fa-copy"></i>
      </button>
      <button type="button" class="btn btn-outline-warning btn-sm" data-fgx-box-convert-poly title="Convert to polygon" aria-label="Convert to polygon">
        <i class="fa-solid fa-draw-polygon"></i>
      </button>
      <button type="button" class="btn btn-outline-info btn-sm" data-fgx-box-edit-points title="Edit points" aria-label="Edit points">
        <i class="fa-solid fa-pen-to-square"></i>
      </button>
      <button type="button" class="btn btn-outline-danger btn-sm" data-fgx-box-del title="Delete" aria-label="Delete">
        <i class="fa-solid fa-trash"></i>
      </button>
    `;
    state.main.appendChild(wrap);
    state.boxActionsEl = wrap;

    wrap.querySelector("[data-fgx-box-lock]")?.addEventListener("click", () => {
      const ctx = activeContext();
      const item = ctx ? (getSelectedBoxItem(ctx) || getActiveAnnotationItem(ctx, false)) : null;
      if (!ctx || !item || !item.roi) return;
      setPanLock(false);
      ctx.activeAnnotationByFeature[item.feature_id] = item._annId;
      setSelectedBox(ctx, item);
      item._locked = !item._locked;
      if (item._locked && state.drawing && state.drawing.itemAnnId === item._annId) {
        state.drawing = null;
      }
      if (item._locked) {
        state.mode = MODES.MOVE;
        setCanvasPointerMode();
        refreshToolbarStates();
      } else if (!item._locked) {
        // Unlock implies editable: polygon should return to point edit mode.
        state.mode = item?._geometryType === "polygon" ? MODES.POLYGON : MODES.MOVE;
        setCanvasPointerMode();
        refreshToolbarStates();
      }
      syncField(ctx);
      redraw();
    });

    wrap.querySelector("[data-fgx-box-dup]")?.addEventListener("click", () => {
      const ctx = activeContext();
      const item = ctx ? (getSelectedBoxItem(ctx) || getActiveAnnotationItem(ctx, false)) : null;
      if (!ctx || !item || !item.roi || state.activeFeatureId == null) return;
      const projectClass = projectClassForFeature(ctx, state.activeFeatureId);
      if (projectClass && projectClass.multiple_instances === false) return;
      const src = reorderRoi(item.roi);
      const dx = Math.max(10, (src[1][0] - src[0][0]) * 0.08);
      const dy = Math.max(10, (src[1][1] - src[0][1]) * 0.08);
      const dup = createAnnotationItem(ctx, state.activeFeatureId);
      dup.roi = [
        [src[0][0] + dx, src[0][1] + dy],
        [src[1][0] + dx, src[1][1] + dy],
      ];
      dup._geometryType = item._geometryType || "box";
      dup._ellipseRotation = Number(item._ellipseRotation) || 0;
      if (isEllipseItem(dup)) {
        dup.polygon = polygonFromEllipse(dup.roi, dup._ellipseRotation);
        ensureMask(dup, sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID));
        refillMaskFromPolygon(dup);
      } else if (!isBoxItem(dup) && Array.isArray(item.polygon) && item.polygon.length) {
        dup.polygon = item.polygon.map((p) => [p[0] + dx, p[1] + dy]);
        ensureMask(dup, sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID));
        refillMaskFromPolygon(dup);
      }
      dup._locked = false;
      setSelectedBox(ctx, dup);
      updateAnnotationOptions(ctx);
      refreshAnnotationButtons(ctx);
      state.mode = MODES.MOVE;
      setCanvasPointerMode();
      refreshToolbarStates();
      syncField(ctx);
      redraw();
    });

    wrap.querySelector("[data-fgx-box-del]")?.addEventListener("click", async () => {
      const ctx = activeContext();
      const item = ctx ? (getSelectedBoxItem(ctx) || getActiveAnnotationItem(ctx, false)) : null;
      if (!ctx || !item) return;
      if (!(await confirmDeleteModal("Delete the selected box?", { title: "Delete box" }))) return;
      removeAnnotationItem(ctx, item);
      clearSelectedBox();
      updateAnnotationOptions(ctx);
      refreshAnnotationButtons(ctx);
      syncField(ctx);
      redraw();
    });

    wrap.querySelector("[data-fgx-box-convert-poly]")?.addEventListener("click", () => {
      const ctx = activeContext();
      const item = ctx ? (getSelectedBoxItem(ctx) || getActiveAnnotationItem(ctx, false)) : null;
      if (!ctx || !item || !item.roi) return;
      const prevType = item._geometryType || "box";
      const canConvert = ["ellipse", "box", "rect", "pyramid"].includes(prevType);
      if (!canConvert) return;
      if (!allowedToolsForFeature(ctx, item.feature_id).includes("polygon")) return;
      item._geometryType = "polygon";
      if (prevType === "ellipse") {
        item.polygon = polygonFromEllipse(item.roi, Number(item._ellipseRotation) || 0, 48);
      } else if (prevType === "pyramid" && Array.isArray(item.polygon) && item.polygon.length >= 3) {
        item.polygon = item.polygon.map((p) => [p[0], p[1]]);
      } else if (prevType === "pyramid") {
        item.polygon = polygonFromPyramid(item.roi);
      } else {
        item.polygon = polygonFromBox(item.roi);
      }
      ensureMask(item, sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID));
      refillMaskFromPolygon(item);
      item._locked = false;
      enterPolygonEditMode(ctx);
      syncField(ctx);
      redraw();
    });

    wrap.querySelector("[data-fgx-box-edit-points]")?.addEventListener("click", () => {
      const ctx = activeContext();
      const item = ctx ? (getSelectedBoxItem(ctx) || getActiveAnnotationItem(ctx, false)) : null;
      if (!ctx || !item || item._geometryType !== "polygon") return;
      ctx.activeAnnotationByFeature[item.feature_id] = item._annId;
      setSelectedBox(ctx, item);
      enterPolygonEditMode(ctx);
      redraw();
    });

  }

  function positionBoxActions() {
    if (!state.boxActionsEl || !state.main) return;
    const ctx = activeContext();
    const item = ctx ? getActiveAnnotationItem(ctx, false) : null;
    const selectedFeatures = ctx ? getSelectedFeatureIds(ctx) : [];
    if (
      !ctx ||
      !item ||
      !item.roi ||
      !isSelectedBox(ctx, item) ||
      item._hidden ||
      !state.overlayVisible ||
      !selectedFeatures.includes(item.feature_id)
    ) {
      state.boxActionsEl.style.display = "none";
      return;
    }
    if (Date.now() < (state.boxActionsRevealAtMs || 0)) {
      state.boxActionsEl.style.display = "none";
      return;
    }
    if (state.drawing && state.drawing.kind === "roi") {
      state.boxActionsEl.style.display = "none";
      return;
    }
    const lockBtn = state.boxActionsEl.querySelector("[data-fgx-box-lock]");
    if (lockBtn) {
      const locked = item._locked !== false;
      lockBtn.classList.toggle("btn-outline-secondary", !locked);
      lockBtn.classList.toggle("btn-outline-success", locked);
      lockBtn.title = locked ? "Unlock ROI" : "Lock ROI";
      lockBtn.setAttribute("aria-label", locked ? "Unlock ROI" : "Lock ROI");
      lockBtn.innerHTML = locked
        ? '<i class="fa-solid fa-lock"></i>'
        : '<i class="fa-solid fa-lock-open"></i>';
    }
    const convertBtn = state.boxActionsEl.querySelector("[data-fgx-box-convert-poly]");
    if (convertBtn) {
      const show = (
        isEllipseItem(item) || isBoxItem(item) || item._geometryType === "pyramid"
      ) && allowedToolsForFeature(ctx, item.feature_id).includes("polygon");
      convertBtn.style.display = show ? "inline-flex" : "none";
      convertBtn.disabled = !show;
    }
    const duplicateBtn = state.boxActionsEl.querySelector("[data-fgx-box-dup]");
    const projectClass = projectClassForFeature(ctx, item.feature_id);
    if (duplicateBtn) {
      duplicateBtn.disabled = projectClass?.multiple_instances === false;
    }
    const editPointsBtn = state.boxActionsEl.querySelector("[data-fgx-box-edit-points]");
    if (editPointsBtn) {
      const show = item._geometryType === "polygon";
      editPointsBtn.style.display = show ? "inline-flex" : "none";
      editPointsBtn.disabled = !show;
    }
    const roi = clampRoiToImage(item.roi);
    const boxW = Math.abs(roi[1][0] - roi[0][0]);
    const boxH = Math.abs(roi[1][1] - roi[0][1]);
    if (boxW < 4 || boxH < 4) {
      state.boxActionsEl.style.display = "none";
      return;
    }
    const m = getImageMetrics();
    if (!m) {
      state.boxActionsEl.style.display = "none";
      return;
    }
    if (isBrushLikeAnnotation(item)) {
      // Brush annotations: keep toolbar fixed at bottom-center of viewport.
      const bottomY = Math.max(8, m.mainRect.height - 12);
      state.boxActionsEl.style.left = "50%";
      state.boxActionsEl.style.top = `${bottomY}px`;
      state.boxActionsEl.style.transform = "translateX(-50%)";
    } else {
      // ROI annotations: anchor toolbar near the selected ROI.
      const p1 = pixelToCanvas(roi[0]);
      const p2 = pixelToCanvas(roi[1]);
      if (!p1 || !p2) {
        state.boxActionsEl.style.display = "none";
        return;
      }
      const x = (Math.min(p1[0], p2[0]) + Math.max(p1[0], p2[0])) / 2;
      const y = Math.max(p1[1], p2[1]) + 8;
      const offsetX = m.drawRect.left - m.mainRect.left;
      const offsetY = m.drawRect.top - m.mainRect.top;
      state.boxActionsEl.style.left = `${x + offsetX}px`;
      state.boxActionsEl.style.top = `${y + offsetY}px`;
      state.boxActionsEl.style.transform = "translateX(-50%)";
    }
    state.boxActionsEl.style.display = "flex";
  }

  function hideBoxActions() {
    if (state.boxActionsEl) {
      state.boxActionsEl.style.display = "none";
    }
  }

  function deferBoxActionsReveal(delayMs = BOX_ACTIONS_REVEAL_DELAY_MS) {
    state.boxActionsRevealAtMs = Date.now() + Math.max(0, Number(delayMs) || 0);
  }

  function setPanLock(flag) {
    if (!state.viewerRoot) return;
    state.viewerRoot.dataset.imggrPanLocked = flag ? "true" : "false";
    try {
      state.viewerRoot.__imggrState?.refreshLockState?.();
    } catch (_) {}
    updateQuickLockUi();
  }

  function updateQuickLockUi() {
    const quickLockBtn = document.querySelector("[data-fgx-quick-lock]");
    const locked = state.viewerRoot?.dataset?.imggrPanLocked === "true";
    if (quickLockBtn) {
      quickLockBtn.classList.toggle("active", !!locked);
      quickLockBtn.title = locked ? "Unlock image position" : "Lock image position";
      quickLockBtn.setAttribute("aria-label", locked ? "Unlock image position" : "Lock image position");
      quickLockBtn.innerHTML = locked
        ? '<i class="fa-solid fa-lock"></i><span class="visually-hidden">Unlock</span>'
        : '<i class="fa-solid fa-lock-open"></i><span class="visually-hidden">Lock</span>';
    }
  }

  function pickActiveContext() {
    let chosen = null;
    state.contexts.forEach((ctx) => {
      if (!chosen && isContextVisible(ctx)) {
        chosen = ctx.key;
      }
    });
    if (chosen !== state.activeContextKey) {
      const previous = state.contexts.get(state.activeContextKey);
      if (previous) previous.activeFeatureId = state.activeFeatureId;
      state.activeFeatureId = state.contexts.get(chosen)?.activeFeatureId ?? null;
      state.drawing = null;
      state.pointDrag = null;
      state.painting = null;
      state.pendingCreateType = null;
      state.brushCursorPoint = null;
      state.cursorCanvasPoint = null;
    }
    state.activeContextKey = chosen;
    if (!chosen || (state.selectedBoxRef && state.selectedBoxRef.ctxKey !== chosen)) {
      clearSelectedBox();
    }
    return chosen;
  }

  function syncFeatureSelection(ctx) {
    if (!ctx) return;
    const selected = getSelectedFeatureIds(ctx);
    if (!selected.includes(state.activeFeatureId)) {
      state.activeFeatureId = null;
      state.mode = MODES.PAN;
    }
    ctx.activeFeatureId = state.activeFeatureId;
  }

  function updatePanelFeatureOptions(ctx) {
    if (!ctx || !ctx.featureSelectEl || !ctx.annotationListEl) return;
    const selected = getSelectedFeatureIds(ctx);
    const previous = state.activeFeatureId;
    ctx.featureSelectEl.replaceChildren();
    const prompt = document.createElement("option");
    prompt.value = "";
    prompt.textContent = "Select a class";
    ctx.featureSelectEl.appendChild(prompt);

    const gradingFeatureGroup = document.createElement("optgroup");
    gradingFeatureGroup.label = "Selected grading features";
    const projectClassGroup = document.createElement("optgroup");
    projectClassGroup.label = "Project classes";
    selected.forEach((featureId) => {
      const option = document.createElement("option");
      option.value = String(featureId);
      option.textContent = getFeatureLabel(ctx, featureId);
      option.dataset.classSource = featureId < 0 ? "project_class" : "grading_feature";
      (featureId < 0 ? projectClassGroup : gradingFeatureGroup).appendChild(option);
    });
    if (gradingFeatureGroup.children.length) ctx.featureSelectEl.appendChild(gradingFeatureGroup);
    if (projectClassGroup.children.length) ctx.featureSelectEl.appendChild(projectClassGroup);

    if (!selected.length) {
      state.activeFeatureId = null;
      ctx.activeFeatureId = null;
      ctx.featureSelectEl.disabled = true;
      ctx.featureSelectEl.value = "";
      updateAnnotationOptions(ctx);
      refreshAnnotationButtons(ctx);
      refreshFeatureDependentButtons(ctx);
      return;
    }

    ctx.featureSelectEl.disabled = false;
    const next = selected.includes(previous) ? previous : null;
    state.activeFeatureId = next;
    ctx.activeFeatureId = next;
    ctx.featureSelectEl.value = next == null ? "" : String(next);
    if (next != null) {
      updateFeatureColorChip(ctx, next);
      updateAnnotationOptions(ctx);
    } else {
      updateAnnotationOptions(ctx);
      refreshAnnotationButtons(ctx);
    }
    refreshFeatureDependentButtons(ctx);
  }

  function updateAnnotationOptions(ctx) {
    if (!ctx || !ctx.annotationListEl) return;
    const items = Array.isArray(ctx.payload?.items) ? ctx.payload.items : [];
    ctx.annotationListEl.innerHTML = "";

    items.forEach((item) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "list-group-item list-group-item-action";
      button.dataset.fgxAnnotationId = String(item._annId);
      button.setAttribute("role", "option");
      button.textContent = annotationDisplayText(ctx, item);
      ctx.annotationListEl.appendChild(button);
    });

    if (!items.length) {
      if (ctx.removeAnnotationBtn) ctx.removeAnnotationBtn.disabled = true;
      clearSelectedBox();
      return;
    }

    if (ctx.removeAnnotationBtn) ctx.removeAnnotationBtn.disabled = false;
    const current = items.find((it) => it._annId === ctx.selectedExistingAnnotationId) || null;
    ctx.annotationListEl.querySelectorAll("[data-fgx-annotation-id]").forEach((button) => {
      const selected = current != null && Number(button.dataset.fgxAnnotationId) === current._annId;
      button.classList.toggle("active", selected);
      button.setAttribute("aria-selected", selected ? "true" : "false");
    });
    refreshAnnotationButtons(ctx);
  }

  function annotationDisplayText(ctx, item) {
    const annotations = getItemsForFeature(ctx, item.feature_id);
    const index = annotations.findIndex((candidate) => candidate._annId === item._annId);
    const number = index >= 0 ? index + 1 : item._annId;
    const featureName = item.feature_label || getFeatureLabel(ctx, item.feature_id) || `Feature ${item.feature_id}`;
    return `${featureName} • Ann ${number}`;
  }

  function refreshAnnotationButtons(ctx) {
    const item = getSelectedExistingAnnotation(ctx);
    const policyEnabled = ctx?.annotationContext?.enabled === true && !ctx?.historicalProjectClass;
    if (!item) {
      if (ctx.viewAnnotationBtn) ctx.viewAnnotationBtn.disabled = true;
      if (ctx.editAnnotationBtn) ctx.editAnnotationBtn.disabled = true;
      if (ctx.removeAnnotationBtn) ctx.removeAnnotationBtn.disabled = true;
      if (ctx.clearAllAnnotationsBtn) ctx.clearAllAnnotationsBtn.disabled = true;
      return;
    }
    if (ctx.viewAnnotationBtn) {
      ctx.viewAnnotationBtn.disabled = false;
      if (item._hidden) {
        ctx.viewAnnotationBtn.innerHTML = '<i class="fa-solid fa-eye-slash"></i>';
        ctx.viewAnnotationBtn.title = "Show annotation";
        ctx.viewAnnotationBtn.setAttribute("aria-label", "Show annotation");
      } else {
        ctx.viewAnnotationBtn.innerHTML = '<i class="fa-solid fa-eye"></i>';
        ctx.viewAnnotationBtn.title = "Hide annotation";
        ctx.viewAnnotationBtn.setAttribute("aria-label", "Hide annotation");
      }
    }
    if (ctx.editAnnotationBtn) {
      ctx.editAnnotationBtn.disabled = !policyEnabled || item._geometryType === "none";
      ctx.editAnnotationBtn.classList.toggle("active", policyEnabled && item._geometryType !== "none");
    }
    if (ctx.removeAnnotationBtn) {
      ctx.removeAnnotationBtn.disabled = !policyEnabled;
    }
    if (ctx.clearAllAnnotationsBtn) ctx.clearAllAnnotationsBtn.disabled = !policyEnabled;
  }

  function getSelectedExistingAnnotation(ctx) {
    if (!ctx || ctx.selectedExistingAnnotationId == null) return null;
    return (ctx.payload?.items || []).find((item) => item._annId === ctx.selectedExistingAnnotationId) || null;
  }

  function refreshFeatureDependentButtons(ctx) {
    if (!ctx || !ctx.panelTopEl) return;
    const hasFeature = state.activeFeatureId != null;
    const allowed = new Set(hasFeature ? allowedToolsForFeature(ctx, state.activeFeatureId) : []);
    const toolSelectors = [
      ["[data-fgx-add-box]", "box"],
      ["[data-fgx-add-rect]", "rect"],
      ["[data-fgx-add-ellipse]", "ellipse"],
      ["[data-fgx-add-pyramid]", "pyramid"],
      ["[data-fgx-add-freeform]", "polygon"],
      ['[data-fgx-mode="add"]', "brush_mask"],
      ['[data-fgx-mode="subtract"]', "brush_mask"],
    ];
    toolSelectors.forEach(([selector, tool]) => {
      const button = ctx.panelTopEl.querySelector(selector);
      if (!button) return;
      const permitted = allowed.has(tool);
      button.disabled = !permitted;
      button.classList.toggle("d-none", !permitted);
    });
    ctx.panelTopEl.querySelectorAll("[data-fgx-tool-category]").forEach((category) => {
      const hasVisibleTool = Array.from(category.querySelectorAll("button")).some(
        (button) => !button.classList.contains("d-none")
      );
      category.classList.toggle("d-none", !hasVisibleTool);
    });
    const brushPermitted = allowed.has("brush_mask");
    const segmentationPermitted = ["rect", "ellipse", "pyramid", "polygon", "brush_mask"].some((tool) => allowed.has(tool));
    ctx.panelTopEl.querySelector("[data-fgx-brush-settings]")?.classList.toggle("d-none", !brushPermitted);
    ctx.panelTopEl.querySelector("[data-fgx-opacity-settings]")?.classList.toggle("d-none", !segmentationPermitted);
    if (ctx.brushDiameterEl) ctx.brushDiameterEl.disabled = !allowed.has("brush_mask");
    if (ctx.fillOpacityEl) ctx.fillOpacityEl.disabled = !segmentationPermitted;
    const assertButton = ctx.panelTopEl.querySelector("[data-fgx-assert-class]");
    const projectClass = hasFeature ? projectClassForFeature(ctx, state.activeFeatureId) : null;
    if (assertButton) {
      const assertionPermitted = projectClass?.localization === "none" && ctx.annotationContext?.enabled;
      assertButton.disabled = !assertionPermitted;
      assertButton.classList.toggle("d-none", !assertionPermitted);
    }
    const moveButton = ctx.panelTopEl.querySelector('[data-fgx-mode="move"]');
    if (moveButton) moveButton.disabled = !hasFeature;
    const undoBtn = ctx.panelTopEl.querySelector("[data-fgx-undo]");
    if (undoBtn) undoBtn.disabled = !hasFeature || !ctx.undoStack?.length;
  }

  function updateFeatureColorChip(ctx, featureId) {
    if (!ctx || !ctx.colorChipEl) return;
    if (!window.FeatureGeometryColors || typeof window.FeatureGeometryColors.colorForFeature !== "function") return;
    ctx.colorChipEl.style.backgroundColor = window.FeatureGeometryColors.colorForFeature(featureId);
  }

  function resolveContextDiseaseName(ctx) {
    if (!ctx) return "";
    const linkedPanel = ctx.sectionEl?.closest(".linked-grading-panel");
    const linkedHeading = linkedPanel?.querySelector("h6");
    const linkedName = linkedHeading?.textContent?.trim();
    if (linkedName) return linkedName;

    const mainDisease = document.querySelector('form[data-grading-form="true"] label.form-label strong');
    return mainDisease?.textContent?.trim() || "";
  }

  function refreshDiseaseLabel(ctx) {
    if (!ctx?.diseaseLabelEl) return;
    ctx.diseaseLabelEl.textContent = resolveContextDiseaseName(ctx) || "—";
  }

  function resolveSidebarHost(ctx) {
    if (!ctx) return null;
    // Linked grading: mount controls inside this context's own panel. A panel
    // without a host (an encounter-level target has no image) gets no
    // controls at all - falling through would mount them into another
    // target's sidebar.
    const panelRoot = ctx.sectionEl?.closest(".linked-grading-panel");
    if (panelRoot) {
      return panelRoot.querySelector("[data-geometry-sidebar-host]");
    }
    // Single grading: mount within current viewer root when present.
    const viewerHost = state.viewerRoot?.querySelector("[data-geometry-sidebar-host]");
    if (viewerHost) return viewerHost;
    // Final fallback.
    return document.querySelector("[data-geometry-sidebar-host]");
  }

  function ensurePanel(ctx) {
    if (ctx.panelTopEl && ctx.panelBottomEl) return;
    const sidebarHost = resolveSidebarHost(ctx);
    if (!sidebarHost) return;
    const placeholder = sidebarHost.querySelector("[data-annotation-placeholder]");
    if (placeholder) placeholder.classList.add("d-none");

    const panel = document.createElement("div");
    panel.className = "fgx-panel";
    panel.dataset.geometryContextKey = ctx.key;
    panel.innerHTML = `
      <div class="alert alert-secondary py-2 px-3 mb-0 w-100 d-none" data-fgx-policy-status></div>
      <div class="fgx-group fgx-feature-row">
        <span class="fw-semibold">Annotations</span>
      </div>

      <div class="fgx-group fgx-feature-row">
        <span class="fgx-block-label mb-0">Annotation class</span>
        <span class="fgx-color-dot" data-fgx-color></span>
        <select class="form-select form-select-sm" data-fgx-feature></select>
      </div>

      <div class="fgx-group fgx-ann-actions" aria-label="Annotation actions">
        <button type="button" class="btn btn-primary btn-sm" data-fgx-ann-view title="Hide annotation" aria-label="Hide annotation">
          <i class="fa-solid fa-eye"></i>
        </button>
        <button type="button" class="btn btn-warning btn-sm" data-fgx-ann-edit title="Edit selected annotation" aria-label="Edit selected annotation">
          <i class="fa-solid fa-pencil"></i>
        </button>
        <button type="button" class="btn btn-danger btn-sm" data-fgx-ann-remove title="Delete selected annotation" aria-label="Delete selected annotation">
          <i class="fa-solid fa-eraser"></i>
        </button>
        <button type="button" class="btn btn-outline-danger btn-sm" data-fgx-ann-clear-all title="Delete all annotations for selected feature" aria-label="Delete all annotations for selected feature">
          <i class="fa-solid fa-trash-can"></i>
        </button>
      </div>

      <div class="fgx-group fgx-tools-row">
        <button type="button" class="btn btn-outline-secondary btn-sm" data-fgx-mode="move" title="Pointer / Select">
          <i class="fa-solid fa-arrow-pointer"></i>
        </button>
        <button type="button" class="btn btn-outline-secondary btn-sm" data-fgx-assert-class title="Add image-level class assertion" aria-label="Add image-level class assertion">
          <i class="fa-solid fa-check"></i>
        </button>
        <button type="button" class="btn btn-outline-secondary btn-sm" data-fgx-undo title="Undo last change">
          <i class="fa-solid fa-rotate-left"></i>
        </button>
      </div>
      <div class="fgx-group fgx-tool-category" data-fgx-tool-category="bounding-box">
        <span class="fgx-block-label">Bounding box</span>
        <button type="button" class="btn btn-outline-secondary btn-sm" data-fgx-add-box title="Add bounding box (outline only)" aria-label="Add bounding box">
          <i class="fa-solid fa-square"></i><span class="ms-1">Box</span>
        </button>
      </div>
      <div class="fgx-group fgx-tool-category" data-fgx-tool-category="segmentation">
        <span class="fgx-block-label">Segmentation</span>
        <button type="button" class="btn btn-outline-secondary btn-sm" data-fgx-add-rect title="Add filled rectangular segmentation, not a bounding box" aria-label="Add rectangular segmentation">
          <i class="fa-regular fa-square"></i><span class="ms-1">Rect</span>
        </button>
        <button type="button" class="btn btn-outline-secondary btn-sm" data-fgx-add-ellipse title="Add elliptical segmentation" aria-label="Add elliptical segmentation">
          <i class="fa-solid fa-circle"></i><span class="ms-1">Ellipse</span>
        </button>
        <button type="button" class="btn btn-outline-secondary btn-sm" data-fgx-add-pyramid title="Add pyramid segmentation" aria-label="Add pyramid segmentation">
          <i class="fa-solid fa-caret-up"></i><span class="ms-1">Pyramid</span>
        </button>
        <button type="button" class="btn btn-outline-secondary btn-sm" data-fgx-add-freeform title="Add freeform polygon segmentation" aria-label="Add freeform polygon segmentation">
          <i class="fa-solid fa-draw-polygon"></i><span class="ms-1">Freeform</span>
        </button>
        <button type="button" class="btn btn-outline-secondary btn-sm" data-fgx-mode="add" title="Paint segmentation (+)">
          <i class="fa-solid fa-paintbrush"></i>
          <span class="ms-1">Brush +</span>
        </button>
        <button type="button" class="btn btn-outline-secondary btn-sm" data-fgx-mode="subtract" title="Erase segmentation (-)">
          <i class="fa-solid fa-eraser"></i>
          <span class="ms-1">Brush −</span>
        </button>
      </div>

      <div class="fgx-group fgx-slider-row" data-fgx-brush-settings>
        <label class="fgx-block-label mb-0 ms-1 d-inline-flex align-items-center gap-1" for="fgx-brush-diam-${ctx.key.replace(/[^a-zA-Z0-9_-]/g, "_")}">
          <i class="fa-solid fa-ruler-horizontal"></i>
        </label>
        <input
          id="fgx-brush-diam-${ctx.key.replace(/[^a-zA-Z0-9_-]/g, "_")}"
          type="range"
          class="form-range"
          data-fgx-brush-diameter
          min="${BRUSH_DIAMETER_MIN}"
          max="${BRUSH_DIAMETER_MAX}"
          step="2"
          value="${state.brushDiameterPx}"
          style="width:8rem;"
        />
        <span class="fgx-block-label mb-0" data-fgx-brush-diameter-value>${state.brushDiameterPx}px</span>
      </div>

      <div class="fgx-group fgx-slider-row" data-fgx-opacity-settings>
        <label class="fgx-block-label mb-0 d-inline-flex align-items-center gap-1" for="fgx-fill-alpha-${ctx.key.replace(/[^a-zA-Z0-9_-]/g, "_")}">
          <i class="fa-solid fa-droplet"></i>
        </label>
        <input
          id="fgx-fill-alpha-${ctx.key.replace(/[^a-zA-Z0-9_-]/g, "_")}"
          type="range"
          class="form-range"
          data-fgx-fill-opacity
          min="${FILL_ALPHA_MIN_PCT}"
          max="${FILL_ALPHA_MAX_PCT}"
          step="5"
          value="${Math.round(state.fillOpacity * 100)}"
          style="width:8rem;"
        />
        <span class="fgx-block-label mb-0" data-fgx-fill-opacity-value>${Math.round(state.fillOpacity * 100)}%</span>
      </div>
      <div class="fgx-group w-100 d-block">
        <span class="fgx-block-label d-block mb-1">Annotations and segmentations</span>
        <div class="list-group fgx-annotation-list" data-fgx-annotation-list role="listbox" aria-label="Annotations and segmentations"></div>
      </div>
    `;
    sidebarHost.appendChild(panel);
    panel.style.display = "none";

    ctx.panelTopEl = panel;
    ctx.panelBottomEl = panel;
    ctx.diseaseLabelEl = panel.querySelector("[data-fgx-disease-label]");
    ctx.policyStatusEl = panel.querySelector("[data-fgx-policy-status]");
    if (!ctx.annotationContext?.enabled && ctx.policyStatusEl) {
      ctx.policyStatusEl.textContent = "Annotations are disabled for this project.";
      ctx.policyStatusEl.classList.remove("d-none");
    } else if (ctx.historicalProjectClass && ctx.policyStatusEl) {
      ctx.policyStatusEl.textContent = "Historical inactive annotation classes are preserved read-only for this grade.";
      ctx.policyStatusEl.classList.remove("d-none");
    }
    ctx.featureSelectEl = panel.querySelector("[data-fgx-feature]");
    ctx.annotationListEl = panel.querySelector("[data-fgx-annotation-list]");
    ctx.addAnnotationBtn = null;
    ctx.viewAnnotationBtn = panel.querySelector("[data-fgx-ann-view]");
    ctx.editAnnotationBtn = panel.querySelector("[data-fgx-ann-edit]");
    ctx.removeAnnotationBtn = panel.querySelector("[data-fgx-ann-remove]");
    ctx.clearAllAnnotationsBtn = panel.querySelector("[data-fgx-ann-clear-all]");
    ctx.lockBtn = null;
    ctx.colorChipEl = panel.querySelector("[data-fgx-color]");
    ctx.gridInputEl = null;
    ctx.gridLabelEl = null;
    ctx.statusEl = null;
    ctx.toggleOverlayBtn = null;
    ctx.saveBtn = null;
    ctx.saveAddBtn = null;
    ctx.addPointBtn = null;
    ctx.subPointBtn = null;
    ctx.clearBtn = null;
    ctx.brushDiameterEl = panel.querySelector("[data-fgx-brush-diameter]");
    ctx.brushDiameterValueEl = panel.querySelector("[data-fgx-brush-diameter-value]");
    ctx.fillOpacityEl = panel.querySelector("[data-fgx-fill-opacity]");
    ctx.fillOpacityValueEl = panel.querySelector("[data-fgx-fill-opacity-value]");

    if (!state.quickBindingsDone) {
      const quickPanBtn = document.querySelector("[data-fgx-quick-pan]");
      const quickLockBtn = document.querySelector("[data-fgx-quick-lock]");
      if (quickPanBtn) {
        quickPanBtn.addEventListener("click", () => {
          state.mode = MODES.PAN;
          setCanvasPointerMode();
          refreshToolbarStates();
        });
      }
      if (quickLockBtn) {
        quickLockBtn.addEventListener("click", () => {
          const nowLocked = state.viewerRoot?.dataset?.imggrPanLocked === "true";
          setPanLock(!nowLocked);
          updateQuickLockUi();
        });
      }
      state.quickBindingsDone = true;
    }

    ctx.featureSelectEl.addEventListener("change", () => {
      const id = ctx.featureSelectEl.value ? Number(ctx.featureSelectEl.value) : null;
      if (id != null && Number.isNaN(id)) return;
      state.activeFeatureId = id;
      ctx.activeFeatureId = id;
      if (id == null) state.mode = MODES.PAN;
      clearSelectedBox();
      if (id != null) {
        updateFeatureColorChip(ctx, id);
        updateAnnotationOptions(ctx);
      } else {
        updateAnnotationOptions(ctx);
        refreshAnnotationButtons(ctx);
      }
      refreshFeatureDependentButtons(ctx);
      setCanvasPointerMode();
      syncField(ctx);
      redraw();
    });

    ctx.annotationListEl.addEventListener("click", (event) => {
      const row = event.target.closest("[data-fgx-annotation-id]");
      if (!row) return;
      const annId = Number(row.dataset.fgxAnnotationId);
      if (Number.isNaN(annId)) return;
      const item = (ctx.payload?.items || []).find((candidate) => candidate._annId === annId);
      if (!item) return;
      ctx.selectedExistingAnnotationId = annId;
      ctx.activeAnnotationByFeature[item.feature_id] = annId;
      setSelectedBox(ctx, annId);
      updateAnnotationOptions(ctx);
      refreshAnnotationButtons(ctx);
      redraw();
    });

    ctx.viewAnnotationBtn.addEventListener("click", () => {
      const item = getSelectedExistingAnnotation(ctx);
      if (!item) return;
      item._hidden = !item._hidden;
      updateAnnotationOptions(ctx);
      refreshAnnotationButtons(ctx);
      redraw();
    });

    ctx.editAnnotationBtn.addEventListener("click", () => {
      const item = getSelectedExistingAnnotation(ctx);
      if (!item) return;
      ctx.activeAnnotationByFeature[item.feature_id] = item._annId;
      ctx.editingAnnotationId = item._annId;
      setSelectedBox(ctx, item);
      state.mode = MODES.MOVE;
      setCanvasPointerMode();
      refreshToolbarStates();
      refreshAnnotationButtons(ctx);
      redraw();
    });

    ctx.removeAnnotationBtn.addEventListener("click", async () => {
      const item = getSelectedExistingAnnotation(ctx);
      if (!item) return;
      if (!(await confirmDeleteModal("Delete the selected annotation?", { title: "Delete annotation" }))) return;
      removeAnnotationItem(ctx, item);
      clearSelectedBox();
      updateAnnotationOptions(ctx);
      refreshAnnotationButtons(ctx);
      syncField(ctx);
      redraw();
    });

    ctx.clearAllAnnotationsBtn?.addEventListener("click", async () => {
      if (state.activeFeatureId == null) return;
      const featureId = state.activeFeatureId;
      if (!(await confirmDeleteModal("Delete all annotations for this feature?", { title: "Clear annotations", confirmLabel: "Delete all" }))) return;
      if (state.activeFeatureId !== featureId) return;
      const removedIds = new Set(
        (ctx.payload.items || [])
          .filter((item) => item.feature_id === state.activeFeatureId)
          .map((item) => item._annId)
      );
      ctx.payload.items = (ctx.payload.items || []).filter((it) => it.feature_id !== state.activeFeatureId);
      if (removedIds.has(ctx.selectedExistingAnnotationId)) ctx.selectedExistingAnnotationId = null;
      if (removedIds.has(ctx.editingAnnotationId)) ctx.editingAnnotationId = null;
      delete ctx.activeAnnotationByFeature[state.activeFeatureId];
      clearSelectedBox();
      updateAnnotationOptions(ctx);
      refreshAnnotationButtons(ctx);
      syncField(ctx);
      redraw();
    });

    panel.querySelector("[data-fgx-add-box]")?.addEventListener("click", () => {
      if (state.activeFeatureId == null) return;
      if (!armCreateMode("box", MODES.ROI)) return;
      setStatus(ctx, "Bounding box mode: draw outline ROI.");
      redraw();
    });

    panel.querySelector("[data-fgx-assert-class]")?.addEventListener("click", () => {
      if (state.activeFeatureId == null) return;
      const projectClass = projectClassForFeature(ctx, state.activeFeatureId);
      if (!projectClass || projectClass.localization !== "none") return;
      const item = createAnnotationItem(ctx, state.activeFeatureId);
      item._geometryType = "none";
      updateAnnotationOptions(ctx);
      refreshAnnotationButtons(ctx);
      syncField(ctx);
      redraw();
    });

    panel.querySelector("[data-fgx-add-rect]")?.addEventListener("click", () => {
      if (state.activeFeatureId == null) return;
      if (!armCreateMode("rect", MODES.ROI)) return;
      setStatus(ctx, "Rectangular segmentation mode.");
      redraw();
    });

    panel.querySelector("[data-fgx-add-ellipse]")?.addEventListener("click", () => {
      if (state.activeFeatureId == null) return;
      if (!armCreateMode("ellipse", MODES.ELLIPSE)) return;
      redraw();
    });

    panel.querySelector("[data-fgx-add-pyramid]")?.addEventListener("click", () => {
      if (state.activeFeatureId == null) return;
      if (!armCreateMode("pyramid", MODES.PYRAMID)) return;
      redraw();
    });

    panel.querySelector("[data-fgx-add-freeform]")?.addEventListener("click", () => {
      if (state.activeFeatureId == null) return;
      if (!armCreateMode("polygon", MODES.POLYGON)) return;
      setStatus(ctx, "Freeform segmentation mode: click to add points; click the first point or press Enter to complete.");
      redraw();
    });

    panel.querySelector('[data-fgx-mode="add"]')?.addEventListener("click", () => {
      state.mode = MODES.ADD;
      setCanvasPointerMode();
      refreshToolbarStates();
      setStatus(ctx, "Paint mode: filled region add.");
    });

    panel.querySelector('[data-fgx-mode="subtract"]')?.addEventListener("click", () => {
      state.mode = MODES.SUBTRACT;
      setCanvasPointerMode();
      refreshToolbarStates();
      setStatus(ctx, "Paint mode: filled region erase.");
    });

    panel.querySelector('[data-fgx-mode="move"]')?.addEventListener("click", () => {
      state.pendingCreateType = null;
      state.mode = MODES.MOVE;
      setCanvasPointerMode();
      refreshToolbarStates();
      redraw();
    });

    panel.querySelector("[data-fgx-undo]")?.addEventListener("click", () => {
      undoLastChange(ctx);
    });

    if (ctx.brushDiameterEl) {
      ctx.brushDiameterEl.value = String(state.brushDiameterPx);
      const onBrushDiameterChange = () => {
        state.brushDiameterPx = sanitizeBrushDiameter(ctx.brushDiameterEl.value);
        ctx.brushDiameterEl.value = String(state.brushDiameterPx);
        if (ctx.brushDiameterValueEl) ctx.brushDiameterValueEl.textContent = `${state.brushDiameterPx}px`;
      };
      ctx.brushDiameterEl.addEventListener("input", onBrushDiameterChange);
      ctx.brushDiameterEl.addEventListener("change", onBrushDiameterChange);
      if (ctx.brushDiameterValueEl) ctx.brushDiameterValueEl.textContent = `${state.brushDiameterPx}px`;
    }
    if (ctx.fillOpacityEl) {
      const onFillOpacityChange = () => {
        setFillOpacityPct(ctx.fillOpacityEl.value);
      };
      ctx.fillOpacityEl.addEventListener("input", onFillOpacityChange);
      ctx.fillOpacityEl.addEventListener("change", onFillOpacityChange);
      const pct = Math.round(state.fillOpacity * 100);
      ctx.fillOpacityEl.value = String(pct);
      if (ctx.fillOpacityValueEl) ctx.fillOpacityValueEl.textContent = `${pct}%`;
    }

    refreshDiseaseLabel(ctx);

    refreshAnnotationButtons(ctx);
    refreshFeatureDependentButtons(ctx);
  }

  function refreshToolbarStates() {
    const ctx = activeContext();
    if (!ctx || !ctx.panelBottomEl) return;
    ctx.panelBottomEl.querySelectorAll("[data-fgx-mode]").forEach((btn) => {
      const active = btn.dataset.fgxMode === state.mode;
      btn.classList.toggle("active", active);
      btn.classList.toggle("btn-primary", active);
      btn.classList.toggle("btn-outline-secondary", !active);
    });
    const quickPanBtn = document.querySelector("[data-fgx-quick-pan]");
    if (quickPanBtn) {
      quickPanBtn.classList.toggle("active", state.mode === MODES.PAN);
    }
    const quickLockBtn = document.querySelector("[data-fgx-quick-lock]");
    if (quickLockBtn) updateQuickLockUi();
  }

  function updateGridLabel(ctx) {
    if (!ctx || !ctx.gridInputEl) return;
    const s = sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID);
    if (ctx.gridInputEl) ctx.gridInputEl.value = String(s);
  }

  function applyGridSize(ctx, size) {
    const grid = sanitizeGrid(size);
    if (!ctx.payload.grid) {
      ctx.payload.grid = { rows: grid, cols: grid };
    }
    const oldRows = sanitizeGrid(ctx.payload.grid.rows || grid);
    const oldCols = sanitizeGrid(ctx.payload.grid.cols || grid);
    ctx.payload.grid.rows = grid;
    ctx.payload.grid.cols = grid;

    (ctx.payload.items || []).forEach((item) => {
      const currentRows = sanitizeGrid(item.mask?.rows ?? oldRows);
      const currentCols = sanitizeGrid(item.mask?.cols ?? oldCols);
      item.mask = item.mask || { rows: grid, cols: grid, cells: [] };
      item.mask.cells = remapCells(item.mask.cells || [], currentRows, currentCols, grid, grid);
      item.mask.rows = grid;
      item.mask.cols = grid;
    });
  }

  function remapCells(cells, fromRows, fromCols, toRows, toCols) {
    const seen = new Set();
    const out = [];
    cells.forEach((c) => {
      if (!Array.isArray(c) || c.length !== 2) return;
      const r = toInt(c[0], -1);
      const cl = toInt(c[1], -1);
      if (r < 0 || cl < 0 || r >= fromRows || cl >= fromCols) return;
      const y = (r + 0.5) / fromRows;
      const x = (cl + 0.5) / fromCols;
      const nr = clamp(Math.floor(y * toRows), 0, toRows - 1);
      const nc = clamp(Math.floor(x * toCols), 0, toCols - 1);
      const key = `${nr}:${nc}`;
      if (seen.has(key)) return;
      seen.add(key);
      out.push([nr, nc]);
    });
    return out;
  }

  function syncField(ctx) {
    if (!ctx || !ctx.hiddenField) return;
    if (!ctx._suspendHistory) {
      const sig = payloadSignature(ctx.payload);
      if (ctx._historyLastSig == null) {
        ctx._historyLastSig = sig;
        ctx._historyLastSnapshot = clonePayload(ctx.payload);
      } else if (sig !== ctx._historyLastSig) {
        ctx.undoStack = Array.isArray(ctx.undoStack) ? ctx.undoStack : [];
        if (ctx._historyLastSnapshot) {
          ctx.undoStack.push(clonePayload(ctx._historyLastSnapshot));
          if (ctx.undoStack.length > 100) ctx.undoStack.shift();
        }
        ctx._historyLastSig = sig;
        ctx._historyLastSnapshot = clonePayload(ctx.payload);
      }
      refreshFeatureDependentButtons(ctx);
    }
    ctx.hiddenField.value = buildSerializablePayload(ctx);
    try {
      ctx.hiddenField.dispatchEvent(new Event("change", { bubbles: true }));
      ctx.hiddenField.dispatchEvent(new Event("input", { bubbles: true }));
    } catch (_) {}
  }

  function ensureMask(item, grid) {
    if (!item.mask) {
      item.mask = { rows: grid, cols: grid, cells: [] };
    }
    item.mask.rows = sanitizeGrid(item.mask.rows ?? grid);
    item.mask.cols = sanitizeGrid(item.mask.cols ?? grid);
    if (!Array.isArray(item.mask.cells)) item.mask.cells = [];
  }

  function findNearestPolygonPoint(item, point) {
    if (!item || !Array.isArray(item.polygon) || !item.polygon.length) return -1;
    const pCanvas = pixelToCanvas(point);
    if (!pCanvas) return -1;
    let nearest = -1;
    let best = Number.POSITIVE_INFINITY;
    item.polygon.forEach((p, idx) => {
      const c = pixelToCanvas(p);
      if (!c) return;
      const dx = c[0] - pCanvas[0];
      const dy = c[1] - pCanvas[1];
      const d = Math.sqrt(dx * dx + dy * dy);
      if (d < best) {
        best = d;
        nearest = idx;
      }
    });
    return best <= POLYGON_CLOSE_RADIUS_PX ? nearest : -1;
  }

  function distancePointToSegmentCanvas(pointCanvas, aCanvas, bCanvas) {
    const abx = bCanvas[0] - aCanvas[0];
    const aby = bCanvas[1] - aCanvas[1];
    const apx = pointCanvas[0] - aCanvas[0];
    const apy = pointCanvas[1] - aCanvas[1];
    const abLenSq = (abx * abx) + (aby * aby);
    if (abLenSq <= 1e-6) {
      const dx = pointCanvas[0] - aCanvas[0];
      const dy = pointCanvas[1] - aCanvas[1];
      return Math.sqrt((dx * dx) + (dy * dy));
    }
    const t = clamp(((apx * abx) + (apy * aby)) / abLenSq, 0, 1);
    const projX = aCanvas[0] + (t * abx);
    const projY = aCanvas[1] + (t * aby);
    const dx = pointCanvas[0] - projX;
    const dy = pointCanvas[1] - projY;
    return Math.sqrt((dx * dx) + (dy * dy));
  }

  function findPolygonInsertionIndex(item, point) {
    if (!item || !Array.isArray(item.polygon) || item.polygon.length < 2) return -1;
    const pointCanvas = pixelToCanvas(point);
    if (!pointCanvas) return -1;

    const pointsCanvas = item.polygon.map((p) => pixelToCanvas(p));
    if (pointsCanvas.some((p) => !p)) return -1;

    let bestDist = Number.POSITIVE_INFINITY;
    let bestInsertIndex = -1;

    for (let i = 0; i < pointsCanvas.length; i += 1) {
      const j = (i + 1) % pointsCanvas.length;
      const dist = distancePointToSegmentCanvas(pointCanvas, pointsCanvas[i], pointsCanvas[j]);
      if (dist < bestDist) {
        bestDist = dist;
        bestInsertIndex = j === 0 ? 0 : (i + 1);
      }
    }

    return bestDist <= POLYGON_INSERT_RADIUS_PX ? bestInsertIndex : -1;
  }

  function pointInRoi(point, roi) {
    if (!point || !roi) return false;
    const box = reorderRoi(roi);
    return point[0] >= box[0][0] && point[0] <= box[1][0] && point[1] >= box[0][1] && point[1] <= box[1][1];
  }

  function getRoiResizeHandle(point, roi) {
    if (!point || !roi) return -1;
    const box = reorderRoi(roi);
    const corners = [
      [box[0][0], box[0][1]], // top-left
      [box[1][0], box[0][1]], // top-right
      [box[1][0], box[1][1]], // bottom-right
      [box[0][0], box[1][1]], // bottom-left
    ];
    const pCanvas = pixelToCanvas(point);
    if (!pCanvas) return -1;
    for (let i = 0; i < corners.length; i += 1) {
      const c = pixelToCanvas(corners[i]);
      if (!c) continue;
      const dx = c[0] - pCanvas[0];
      const dy = c[1] - pCanvas[1];
      if (Math.sqrt(dx * dx + dy * dy) <= BOX_HANDLE_RADIUS_PX) {
        return i;
      }
    }
    return -1;
  }

  function resizeRoiByHandle(roi, handle, point) {
    if (!roi || !point || handle < 0 || handle > 3) return roi;
    const m = getImageMetrics();
    if (!m) return roi;
    const box = reorderRoi(roi);
    const px = clamp(point[0], 0, m.naturalWidth);
    const py = clamp(point[1], 0, m.naturalHeight);
    let anchor = [box[1][0], box[1][1]];
    if (handle === 1) anchor = [box[0][0], box[1][1]];
    if (handle === 2) anchor = [box[0][0], box[0][1]];
    if (handle === 3) anchor = [box[1][0], box[0][1]];
    return reorderRoi([[px, py], anchor]);
  }

  function remapPolygonBetweenRois(polygon, fromRoi, toRoi) {
    if (!Array.isArray(polygon) || !polygon.length || !fromRoi || !toRoi) return polygon || [];
    const src = reorderRoi(fromRoi);
    const dst = reorderRoi(toRoi);
    const srcW = Math.max(1e-6, src[1][0] - src[0][0]);
    const srcH = Math.max(1e-6, src[1][1] - src[0][1]);
    const dstW = Math.max(1e-6, dst[1][0] - dst[0][0]);
    const dstH = Math.max(1e-6, dst[1][1] - dst[0][1]);
    return polygon.map((p) => {
      const nx = (p[0] - src[0][0]) / srcW;
      const ny = (p[1] - src[0][1]) / srcH;
      return clampPointToImage([
        dst[0][0] + nx * dstW,
        dst[0][1] + ny * dstH,
      ]);
    });
  }

  function remapPolygonBetweenRotatedRois(polygon, fromRoi, toRoi, rotationRad = 0) {
    if (!Array.isArray(polygon) || !polygon.length || !fromRoi || !toRoi) return polygon || [];
    const src = reorderRoi(fromRoi);
    const dst = reorderRoi(toRoi);
    const srcCx = (src[0][0] + src[1][0]) / 2;
    const srcCy = (src[0][1] + src[1][1]) / 2;
    const dstCx = (dst[0][0] + dst[1][0]) / 2;
    const dstCy = (dst[0][1] + dst[1][1]) / 2;
    const srcRx = Math.max(1e-6, (src[1][0] - src[0][0]) / 2);
    const srcRy = Math.max(1e-6, (src[1][1] - src[0][1]) / 2);
    const dstRx = Math.max(1e-6, (dst[1][0] - dst[0][0]) / 2);
    const dstRy = Math.max(1e-6, (dst[1][1] - dst[0][1]) / 2);
    return polygon.map((p) => {
      const dx = p[0] - srcCx;
      const dy = p[1] - srcCy;
      const local = rotateOffset(dx, dy, -rotationRad);
      const nx = local[0] / srcRx;
      const ny = local[1] / srcRy;
      const dstLocal = [nx * dstRx, ny * dstRy];
      const world = rotateOffset(dstLocal[0], dstLocal[1], rotationRad);
      return clampPointToImage([dstCx + world[0], dstCy + world[1]]);
    });
  }

  function pointInRotatedRoi(point, roi, rotationRad = 0) {
    if (!point || !roi) return false;
    const box = reorderRoi(roi);
    const cx = (box[0][0] + box[1][0]) / 2;
    const cy = (box[0][1] + box[1][1]) / 2;
    const rx = Math.max(1e-6, (box[1][0] - box[0][0]) / 2);
    const ry = Math.max(1e-6, (box[1][1] - box[0][1]) / 2);
    const local = rotateOffset(point[0] - cx, point[1] - cy, -rotationRad);
    return Math.abs(local[0]) <= rx && Math.abs(local[1]) <= ry;
  }

  function findBoxHit(ctx, point, preferredAnnId = null) {
    if (!ctx || !point) return null;
    const selectedIds = new Set(getSelectedFeatureIds(ctx));
    const items = (ctx.payload.items || []).filter((it) => (
      it && it.roi && it._geometryType !== "region" && !it._hidden && selectedIds.has(it.feature_id)
    ));
    if (preferredAnnId != null) {
      const preferred = items.find((it) => it._annId === preferredAnnId);
      if (preferred) {
        if (preferred._geometryType === "pyramid") {
          const pCanvas = pixelToCanvas(point);
          const rot = pyramidRotateHandleCanvasPoints(preferred);
          if (pCanvas && rot) {
            const dx = rot.handle[0] - pCanvas[0];
            const dy = rot.handle[1] - pCanvas[1];
            if (Math.sqrt(dx * dx + dy * dy) <= 12) return { item: preferred, action: "rotate-pyramid" };
          }
        }
        if (isEllipseItem(preferred)) {
          const pCanvas = pixelToCanvas(point);
          const rotH = ellipseRotateHandleCanvasPoint(preferred.roi, Number(preferred._ellipseRotation) || 0);
          if (pCanvas && rotH) {
            const dx = rotH[0] - pCanvas[0];
            const dy = rotH[1] - pCanvas[1];
            if (Math.sqrt(dx * dx + dy * dy) <= 12) return { item: preferred, action: "rotate" };
          }
        }
        const handle = (isEllipseItem(preferred) || preferred._geometryType === "pyramid")
          ? getEllipseResizeHandle(point, preferred)
          : getRoiResizeHandle(point, preferred.roi);
        if (handle >= 0) return { item: preferred, action: "resize", handle };
        if (preferred._geometryType === "pyramid") {
          if (pointInRotatedRoi(point, preferred.roi, pyramidGridRotation(preferred))) return { item: preferred, action: "move" };
        } else if (pointInRoi(point, preferred.roi)) {
          return { item: preferred, action: "move" };
        }
      }
    }
    for (let i = items.length - 1; i >= 0; i -= 1) {
      const item = items[i];
      if (preferredAnnId != null && item._annId === preferredAnnId) continue;
      if (item._geometryType === "pyramid") {
        const pCanvas = pixelToCanvas(point);
        const rot = pyramidRotateHandleCanvasPoints(item);
        if (pCanvas && rot) {
          const dx = rot.handle[0] - pCanvas[0];
          const dy = rot.handle[1] - pCanvas[1];
          if (Math.sqrt(dx * dx + dy * dy) <= 12) return { item, action: "rotate-pyramid" };
        }
      }
      if (isEllipseItem(item)) {
        const pCanvas = pixelToCanvas(point);
        const rotH = ellipseRotateHandleCanvasPoint(item.roi, Number(item._ellipseRotation) || 0);
        if (pCanvas && rotH) {
          const dx = rotH[0] - pCanvas[0];
          const dy = rotH[1] - pCanvas[1];
          if (Math.sqrt(dx * dx + dy * dy) <= 12) return { item, action: "rotate" };
        }
      }
      const handle = (isEllipseItem(item) || item._geometryType === "pyramid")
        ? getEllipseResizeHandle(point, item)
        : getRoiResizeHandle(point, item.roi);
      if (handle >= 0) return { item, action: "resize", handle };
      if (item._geometryType === "pyramid") {
        if (pointInRotatedRoi(point, item.roi, pyramidGridRotation(item))) return { item, action: "move" };
      } else if (pointInRoi(point, item.roi)) {
        return { item, action: "move" };
      }
    }
    return null;
  }

  function isBrushLikeAnnotation(item) {
    if (!item) return false;
    if (item._geometryType === "region") return true;
    if (item._geometryType !== "box") return false;
    const m = getImageMetrics();
    if (!m || !item.roi || !Array.isArray(item.mask?.cells) || !item.mask.cells.length) return false;
    const roi = reorderRoi(item.roi);
    const tol = 2;
    return (
      Math.abs(roi[0][0]) <= tol
      && Math.abs(roi[0][1]) <= tol
      && Math.abs(roi[1][0] - m.naturalWidth) <= tol
      && Math.abs(roi[1][1] - m.naturalHeight) <= tol
    );
  }

  function findRegionHit(ctx, point, preferredAnnId = null) {
    if (!ctx || !point) return null;
    const selectedIds = new Set(getSelectedFeatureIds(ctx));
    const items = (ctx.payload.items || []).filter((it) => (
      it && it.roi && isBrushLikeAnnotation(it) && !it._hidden && selectedIds.has(it.feature_id)
    ));

    const hasPaintAtPoint = (item) => {
      const cell = cellForPoint(item, point);
      if (!cell || !item?.mask || !Array.isArray(item.mask.cells)) return false;
      const key = `${cell[0]}:${cell[1]}`;
      return item.mask.cells.some((c) => `${c[0]}:${c[1]}` === key);
    };

    if (preferredAnnId != null) {
      const preferred = items.find((it) => it._annId === preferredAnnId);
      if (preferred && hasPaintAtPoint(preferred)) return { item: preferred };
    }

    for (let i = items.length - 1; i >= 0; i -= 1) {
      const item = items[i];
      if (preferredAnnId != null && item._annId === preferredAnnId) continue;
      if (hasPaintAtPoint(item)) return { item };
    }

    return null;
  }

  function buildHoverInfo(ctx, item) {
    if (!ctx || !item) return null;
    return {
      ctxKey: ctx.key,
      annId: item._annId,
      text: annotationDisplayText(ctx, item),
      roi: item.roi,
    };
  }

  function updateHoverInfoFromPoint(ctx, point) {
    if (!ctx || !point) {
      clearHoverInfo();
      return;
    }
    const preferredAnnId = getSelectedBoxItem(ctx)?._annId ?? null;
    const hit = findBoxHit(ctx, point, preferredAnnId) || findRegionHit(ctx, point, preferredAnnId);
    if (!hit) {
      clearHoverInfo();
      return;
    }
    state.hoverInfo = buildHoverInfo(ctx, hit.item);
  }

  function selectItemInUi(ctx, item) {
    if (!ctx || !item) return;
    state.activeFeatureId = item.feature_id;
    ctx.activeAnnotationByFeature[item.feature_id] = item._annId;
    if (ctx.featureSelectEl) {
      ctx.featureSelectEl.value = String(item.feature_id);
    }
    updateFeatureColorChip(ctx, item.feature_id);
    updateAnnotationOptions(ctx);
    setSelectedBox(ctx, item);
  }

  function cellForPoint(item, point) {
    if (!item || !item.roi || !pointInRoi(point, item.roi)) return null;
    const roi = clampRoiToImage(item.roi);
    const rows = sanitizeGrid(item.mask?.rows ?? DEFAULT_GRID);
    const cols = sanitizeGrid(item.mask?.cols ?? DEFAULT_GRID);
    const roiW = Math.max(1e-6, roi[1][0] - roi[0][0]);
    const roiH = Math.max(1e-6, roi[1][1] - roi[0][1]);
    const relX = (point[0] - roi[0][0]) / roiW;
    const relY = (point[1] - roi[0][1]) / roiH;
    const c = clamp(Math.floor(relX * cols), 0, cols - 1);
    const r = clamp(Math.floor(relY * rows), 0, rows - 1);
    return [r, c];
  }

  function setCell(item, cell, add) {
    if (!item || !cell) return;
    ensureMask(item, sanitizeGrid(item.mask?.rows ?? DEFAULT_GRID));
    const key = `${cell[0]}:${cell[1]}`;
    const found = item.mask.cells.findIndex((c) => `${c[0]}:${c[1]}` === key);
    if (add && found < 0) item.mask.cells.push([cell[0], cell[1]]);
    if (!add && found >= 0) item.mask.cells.splice(found, 1);
  }

  function ensureBrushAnnotationItem(ctx, item, allowCreate = true) {
    if (!ctx) return null;
    const m = getImageMetrics();
    if (!m) return item || null;
    let target = item;
    const isFullImageRoi = (it) => {
      if (!it?.roi) return false;
      const roi = reorderRoi(it.roi);
      const tol = 2;
      return (
        Math.abs(roi[0][0]) <= tol
        && Math.abs(roi[0][1]) <= tol
        && Math.abs(roi[1][0] - m.naturalWidth) <= tol
        && Math.abs(roi[1][1] - m.naturalHeight) <= tol
      );
    };

    const isBrushLike = (it) => (
      !!it
      && it.feature_id === state.activeFeatureId
      && (
        it._geometryType === "region"
        || (
          it._geometryType === "box"
          && isFullImageRoi(it)
          && Array.isArray(it.mask?.cells)
          && it.mask.cells.length > 0
        )
      )
    );

    if (!isBrushLike(target)) {
      if (!target) {
        const existing = (ctx.payload.items || []).find((it) => isBrushLike(it) && !it._hidden);
        if (existing) {
          target = existing;
        } else if (allowCreate) {
          target = createAnnotationItem(ctx, state.activeFeatureId);
        } else {
          return null;
        }
      } else if (allowCreate) {
        target = createAnnotationItem(ctx, state.activeFeatureId);
      } else {
        // In erase mode, never silently retarget another annotation.
        return null;
      }
      setSelectedBox(ctx, target);
      updateAnnotationOptions(ctx);
      refreshAnnotationButtons(ctx);
    }
    target._geometryType = "region";
    target._locked = false;
    target.roi = [[0, 0], [m.naturalWidth, m.naturalHeight]];
    target.polygon = [];
    const prevRows = sanitizeGrid(target.mask?.rows ?? ctx.payload?.grid?.rows ?? DEFAULT_GRID);
    const prevCols = sanitizeGrid(target.mask?.cols ?? ctx.payload?.grid?.cols ?? DEFAULT_GRID);
    const fineGrid = clamp(BRUSH_MASK_GRID, GRID_MIN, 256);
    ensureMask(target, fineGrid);
    target.mask.cells = remapCells(target.mask.cells || [], prevRows, prevCols, fineGrid, fineGrid);
    target.mask.rows = fineGrid;
    target.mask.cols = fineGrid;
    return target;
  }

  function applyBrushCells(item, centerCell, add, centerPoint = null) {
    if (!item || !centerCell || !item.roi) return;
    ensureMask(item, sanitizeGrid(item.mask?.rows ?? DEFAULT_GRID));
    const rows = sanitizeGrid(item.mask.rows ?? DEFAULT_GRID);
    const cols = sanitizeGrid(item.mask.cols ?? DEFAULT_GRID);
    const roi = clampRoiToImage(item.roi);
    const roiW = Math.max(1e-6, roi[1][0] - roi[0][0]);
    const roiH = Math.max(1e-6, roi[1][1] - roi[0][1]);
    const cellW = roiW / cols;
    const cellH = roiH / rows;
    const radiusPx = sanitizeBrushDiameter(state.brushDiameterPx) / 2;
    const cellRadR = Math.max(1, Math.ceil(radiusPx / cellH));
    const cellRadC = Math.max(1, Math.ceil(radiusPx / cellW));
    const cx = centerPoint ? centerPoint[0] : (roi[0][0] + (centerCell[1] + 0.5) * cellW);
    const cy = centerPoint ? centerPoint[1] : (roi[0][1] + (centerCell[0] + 0.5) * cellH);
    for (let dr = -cellRadR; dr <= cellRadR; dr += 1) {
      for (let dc = -cellRadC; dc <= cellRadC; dc += 1) {
        const rr = centerCell[0] + dr;
        const cc = centerCell[1] + dc;
        if (rr < 0 || cc < 0 || rr >= rows || cc >= cols) continue;
        const px = roi[0][0] + (cc + 0.5) * cellW;
        const py = roi[0][1] + (rr + 0.5) * cellH;
        const dx = px - cx;
        const dy = py - cy;
        if ((dx * dx + dy * dy) <= (radiusPx * radiusPx)) {
          setCell(item, [rr, cc], add);
        }
      }
    }
  }

  function isPenEraserEvent(event) {
    if (!event || event.pointerType !== "pen") return false;
    const button = toInt(event.button, -1);
    const buttons = toInt(event.buttons, 0);
    return button === 5 || (buttons & 32) === 32;
  }

  function resolveBrushAddMode(mode, event) {
    const baseAdd = mode === MODES.ADD;
    if (!baseAdd) return false;
    if (event?.altKey) return false; // Option/Alt temporarily switches add brush to eraser.
    if (isPenEraserEvent(event)) return false;
    return true;
  }

  function polygonFromEllipse(roi, rotationRad = 0, segments = ELLIPSE_SEGMENTS) {
    const box = reorderRoi(roi);
    const cx = (box[0][0] + box[1][0]) / 2;
    const cy = (box[0][1] + box[1][1]) / 2;
    const rx = Math.max(1, (box[1][0] - box[0][0]) / 2);
    const ry = Math.max(1, (box[1][1] - box[0][1]) / 2);
    const cosR = Math.cos(rotationRad);
    const sinR = Math.sin(rotationRad);
    const safeSegments = Math.max(8, toInt(segments, ELLIPSE_SEGMENTS));
    const pts = [];
    for (let i = 0; i < safeSegments; i += 1) {
      const t = (Math.PI * 2 * i) / safeSegments;
      const ex = rx * Math.cos(t);
      const ey = ry * Math.sin(t);
      const x = cx + (ex * cosR - ey * sinR);
      const y = cy + (ex * sinR + ey * cosR);
      pts.push([x, y]);
    }
    return pts;
  }

  function polygonFromBox(roi) {
    const box = reorderRoi(roi);
    return [
      [box[0][0], box[0][1]],
      [box[1][0], box[0][1]],
      [box[1][0], box[1][1]],
      [box[0][0], box[1][1]],
    ];
  }

  function polygonFromPyramid(roi) {
    const box = reorderRoi(roi);
    const midX = (box[0][0] + box[1][0]) / 2;
    return [
      [midX, box[0][1]],
      [box[1][0], box[1][1]],
      [box[0][0], box[1][1]],
    ];
  }

  function rotatePointAround(point, center, angleRad) {
    const dx = point[0] - center[0];
    const dy = point[1] - center[1];
    const cosA = Math.cos(angleRad);
    const sinA = Math.sin(angleRad);
    return [
      center[0] + (dx * cosA - dy * sinA),
      center[1] + (dx * sinA + dy * cosA),
    ];
  }

  function rotateOffset(dx, dy, angleRad) {
    const cosA = Math.cos(angleRad);
    const sinA = Math.sin(angleRad);
    return [
      (dx * cosA - dy * sinA),
      (dx * sinA + dy * cosA),
    ];
  }

  function rotatePolygonAround(polygon, center, angleRad) {
    if (!Array.isArray(polygon) || !polygon.length) return polygon || [];
    return polygon.map((p) => clampPointToImage(rotatePointAround(p, center, angleRad)));
  }

  function polygonCentroid(points) {
    if (!Array.isArray(points) || !points.length) return null;
    let sx = 0;
    let sy = 0;
    points.forEach((p) => {
      sx += p[0];
      sy += p[1];
    });
    return [sx / points.length, sy / points.length];
  }

  function pyramidApexIndex(points) {
    if (!Array.isArray(points) || points.length < 3) return -1;
    // Pyramid polygons are created as [apex, baseRight, baseLeft] and preserve point order.
    return 0;
  }

  function pyramidRotateHandleCanvasPoints(item) {
    if (!item || item._geometryType !== "pyramid" || !Array.isArray(item.polygon) || item.polygon.length < 3) return null;
    const apexIdx = pyramidApexIndex(item.polygon);
    if (apexIdx < 0) return null;
    const centroidPx = polygonCentroid(item.polygon);
    if (!centroidPx) return null;
    const apexPx = item.polygon[apexIdx];
    const apex = pixelToCanvas(apexPx);
    const center = pixelToCanvas(centroidPx);
    if (!apex || !center) return null;
    const vx = apex[0] - center[0];
    const vy = apex[1] - center[1];
    const len = Math.hypot(vx, vy) || 1;
    const ux = vx / len;
    const uy = vy / len;
    return {
      apex,
      handle: [apex[0] + ux * 18, apex[1] + uy * 18],
    };
  }

  function pyramidGridRotation(item) {
    if (!item || !item.roi || !Array.isArray(item.polygon) || item.polygon.length < 3) return 0;
    const explicit = Number(item._ellipseRotation);
    if (Number.isFinite(explicit)) return explicit;
    const apexIdx = pyramidApexIndex(item.polygon);
    if (apexIdx < 0) return 0;
    const box = reorderRoi(item.roi);
    const cx = (box[0][0] + box[1][0]) / 2;
    const cy = (box[0][1] + box[1][1]) / 2;
    const apex = item.polygon[apexIdx];
    const angle = Math.atan2(apex[1] - cy, apex[0] - cx);
    return angle + (Math.PI / 2);
  }

  function flipPolygonInRoi(item, axis) {
    if (!item || !item.roi || !Array.isArray(item.polygon) || item.polygon.length < 3) return false;
    const box = reorderRoi(item.roi);
    const cx = (box[0][0] + box[1][0]) / 2;
    const cy = (box[0][1] + box[1][1]) / 2;
    item.polygon = item.polygon.map((p) => {
      const x = axis === "h" ? (2 * cx - p[0]) : p[0];
      const y = axis === "v" ? (2 * cy - p[1]) : p[1];
      return clampPointToImage([x, y]);
    });
    refillMaskFromPolygon(item);
    return true;
  }

  function ellipseResizeHandlePixelPoints(roi, rotationRad = 0) {
    const box = reorderRoi(roi);
    const cx = (box[0][0] + box[1][0]) / 2;
    const cy = (box[0][1] + box[1][1]) / 2;
    const rx = Math.max(1, (box[1][0] - box[0][0]) / 2);
    const ry = Math.max(1, (box[1][1] - box[0][1]) / 2);
    const cosR = Math.cos(rotationRad);
    const sinR = Math.sin(rotationRad);
    const localCorners = [
      [-rx, -ry],
      [rx, -ry],
      [rx, ry],
      [-rx, ry],
    ];
    return localCorners.map(([lx, ly]) => ([
      cx + (lx * cosR - ly * sinR),
      cy + (lx * sinR + ly * cosR),
    ]));
  }

  function ellipseRotateHandleCanvasPoint(roi, rotationRad = 0) {
    const box = reorderRoi(roi);
    const cxPx = (box[0][0] + box[1][0]) / 2;
    const cyPx = (box[0][1] + box[1][1]) / 2;
    const ry = Math.max(1, (box[1][1] - box[0][1]) / 2);
    const center = pixelToCanvas([cxPx, cyPx]);
    if (!center) return null;
    const ux = Math.sin(rotationRad);
    const uy = -Math.cos(rotationRad);
    const edge = pixelToCanvas([cxPx + ux * ry, cyPx + uy * ry]);
    if (!edge) return null;
    const edgeDx = edge[0] - center[0];
    const edgeDy = edge[1] - center[1];
    const edgeLen = Math.hypot(edgeDx, edgeDy) || 1;
    const nx = edgeDx / edgeLen;
    const ny = edgeDy / edgeLen;
    return [edge[0] + nx * 18, edge[1] + ny * 18];
  }

  function getEllipseResizeHandle(point, item) {
    if (!point || !item?.roi) return -1;
    const pCanvas = pixelToCanvas(point);
    if (!pCanvas) return -1;
    const corners = ellipseResizeHandlePixelPoints(item.roi, Number(item._ellipseRotation) || 0);
    for (let i = 0; i < corners.length; i += 1) {
      const c = pixelToCanvas(corners[i]);
      if (!c) continue;
      const dx = c[0] - pCanvas[0];
      const dy = c[1] - pCanvas[1];
      if (Math.sqrt(dx * dx + dy * dy) <= BOX_HANDLE_RADIUS_PX) return i;
    }
    return -1;
  }

  function resizeEllipseByHandle(item, handle, point) {
    if (!item?.roi || !point || handle < 0 || handle > 3) return item?.roi || null;
    const m = getImageMetrics();
    if (!m) return item.roi;
    const box = reorderRoi(item.roi);
    const cx = (box[0][0] + box[1][0]) / 2;
    const cy = (box[0][1] + box[1][1]) / 2;
    const rx = Math.max(1, (box[1][0] - box[0][0]) / 2);
    const ry = Math.max(1, (box[1][1] - box[0][1]) / 2);
    const rotation = Number(item._ellipseRotation) || 0;
    const cosR = Math.cos(rotation);
    const sinR = Math.sin(rotation);
    const invRotate = (x, y) => {
      const dx = x - cx;
      const dy = y - cy;
      return [dx * cosR + dy * sinR, -dx * sinR + dy * cosR];
    };
    const rotate = (lx, ly) => [cx + (lx * cosR - ly * sinR), cy + (lx * sinR + ly * cosR)];
    const clamped = [clamp(point[0], 0, m.naturalWidth), clamp(point[1], 0, m.naturalHeight)];
    const localPoint = invRotate(clamped[0], clamped[1]);
    const localCorners = [[-rx, -ry], [rx, -ry], [rx, ry], [-rx, ry]];
    const anchor = localCorners[(handle + 2) % 4];
    const nextCenterLocal = [(localPoint[0] + anchor[0]) / 2, (localPoint[1] + anchor[1]) / 2];
    const nextRx = Math.max(1, Math.abs(localPoint[0] - anchor[0]) / 2);
    const nextRy = Math.max(1, Math.abs(localPoint[1] - anchor[1]) / 2);
    const centerWorld = rotate(nextCenterLocal[0], nextCenterLocal[1]);
    return reorderRoi([
      [centerWorld[0] - nextRx, centerWorld[1] - nextRy],
      [centerWorld[0] + nextRx, centerWorld[1] + nextRy],
    ]);
  }

  function pointInPolygon(point, polygon) {
    let inside = false;
    for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i++) {
      const xi = polygon[i][0];
      const yi = polygon[i][1];
      const xj = polygon[j][0];
      const yj = polygon[j][1];
      const intersect = ((yi > point[1]) !== (yj > point[1]))
        && (point[0] < ((xj - xi) * (point[1] - yi)) / (yj - yi + 1e-12) + xi);
      if (intersect) inside = !inside;
    }
    return inside;
  }

  function refillMaskFromPolygon(item) {
    if (!item || !item.roi || !Array.isArray(item.polygon) || item.polygon.length < 3) return;
    if (isEllipseItem(item)) {
      ensureMask(item, sanitizeGrid(item.mask?.rows ?? DEFAULT_GRID));
      const rows = item.mask.rows;
      const cols = item.mask.cols;
      const cells = [];
      for (let r = 0; r < rows; r += 1) {
        for (let c = 0; c < cols; c += 1) {
          const nx = ((c + 0.5) / cols) * 2 - 1;
          const ny = ((r + 0.5) / rows) * 2 - 1;
          if ((nx * nx) + (ny * ny) <= 1) cells.push([r, c]);
        }
      }
      item.mask.cells = cells;
      return;
    }
    if (item._geometryType === "pyramid") {
      ensureMask(item, sanitizeGrid(item.mask?.rows ?? DEFAULT_GRID));
      const rows = item.mask.rows;
      const cols = item.mask.cols;
      const roi = clampRoiToImage(item.roi);
      const cx = (roi[0][0] + roi[1][0]) / 2;
      const cy = (roi[0][1] + roi[1][1]) / 2;
      const rx = Math.max(1e-6, (roi[1][0] - roi[0][0]) / 2);
      const ry = Math.max(1e-6, (roi[1][1] - roi[0][1]) / 2);
      const rot = pyramidGridRotation(item);
      const cells = [];
      for (let r = 0; r < rows; r += 1) {
        for (let c = 0; c < cols; c += 1) {
          const lx = -rx + ((c + 0.5) / cols) * (2 * rx);
          const ly = -ry + ((r + 0.5) / rows) * (2 * ry);
          const off = rotateOffset(lx, ly, rot);
          const wx = cx + off[0];
          const wy = cy + off[1];
          if (pointInPolygon([wx, wy], item.polygon)) cells.push([r, c]);
        }
      }
      item.mask.cells = cells;
      return;
    }
    if (item._geometryType === "polygon") {
      const b = bboxFromPolygon(item.polygon);
      if (b) {
        item.roi = clampRoiToImage(b);
      }
    }
    ensureMask(item, sanitizeGrid(item.mask?.rows ?? DEFAULT_GRID));
    const rows = item.mask.rows;
    const cols = item.mask.cols;
    const roi = clampRoiToImage(item.roi);
    const cells = [];
    for (let r = 0; r < rows; r += 1) {
      for (let c = 0; c < cols; c += 1) {
        const x = roi[0][0] + ((c + 0.5) / cols) * (roi[1][0] - roi[0][0]);
        const y = roi[0][1] + ((r + 0.5) / rows) * (roi[1][1] - roi[0][1]);
        if (pointInPolygon([x, y], item.polygon)) {
          cells.push([r, c]);
        }
      }
    }
    item.mask.cells = cells;
  }

  function enforceGeometryType(item, nextType) {
    if (!item) return;
    const current = item._geometryType || null;
    if (current === nextType) return;
    item._geometryType = nextType;
    if (nextType === "region") {
      item.polygon = [];
    } else if (nextType === "polygon" || nextType === "ellipse") {
      item.mask = item.mask || { rows: DEFAULT_GRID, cols: DEFAULT_GRID, cells: [] };
      item.mask.cells = [];
    }
  }

  function itemBounds(item) {
    const pts = [];
    if (item?.roi) {
      pts.push(item.roi[0], item.roi[1]);
    }
    if (Array.isArray(item?.polygon)) {
      item.polygon.forEach((p) => pts.push(p));
    }
    if (!pts.length) return null;
    let minX = Number.POSITIVE_INFINITY;
    let minY = Number.POSITIVE_INFINITY;
    let maxX = Number.NEGATIVE_INFINITY;
    let maxY = Number.NEGATIVE_INFINITY;
    pts.forEach((p) => {
      minX = Math.min(minX, p[0]);
      minY = Math.min(minY, p[1]);
      maxX = Math.max(maxX, p[0]);
      maxY = Math.max(maxY, p[1]);
    });
    return { minX, minY, maxX, maxY };
  }

  function moveItemByDelta(item, dx, dy) {
    const m = getImageMetrics();
    if (!m || !item) return;
    const b = itemBounds(item);
    if (!b) return;
    const adjustedDx = clamp(dx, -b.minX, m.naturalWidth - b.maxX);
    const adjustedDy = clamp(dy, -b.minY, m.naturalHeight - b.maxY);
    if (item.roi) {
      item.roi = [
        [item.roi[0][0] + adjustedDx, item.roi[0][1] + adjustedDy],
        [item.roi[1][0] + adjustedDx, item.roi[1][1] + adjustedDy],
      ];
    }
    if (isBoxItem(item)) {
      clearBoxResidualGeometry(item);
      return;
    }
    if (Array.isArray(item.polygon) && item.polygon.length) {
      item.polygon = item.polygon.map((p) => [p[0] + adjustedDx, p[1] + adjustedDy]);
    }
  }

  function isSecondaryTouch(event) {
    // A second finger hands the gesture to the viewer (pan / pinch); the editor
    // neither starts nor extends a stroke while it is down.
    if (!event || event.pointerType !== "touch") return false;
    if (event.isPrimary === false) return true;
    return state.viewerRoot?.dataset?.imggrMultiTouch === "true";
  }

  function handlePointerDown(event) {
    const ctx = activeContext();
    if (!ctx || state.activeFeatureId == null) return;
    if (isSecondaryTouch(event)) return;
    const mode = effectiveMode();

    const point = clientToPixel(event.clientX, event.clientY);
    if (!point) return;
    state.cursorCanvasPoint = pixelToCanvas(point);
    state.brushCursorPoint = (mode === MODES.ADD || mode === MODES.SUBTRACT) ? point : null;

    let item = (mode === MODES.ADD || mode === MODES.SUBTRACT)
      ? getActiveAnnotationItem(ctx, false)
      : (getSelectedBoxItem(ctx) || getActiveAnnotationItem(ctx, false));
    if (mode === MODES.ADD || mode === MODES.SUBTRACT) {
      setSelectedBox(ctx, item || null);
    }
    const grid = sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID);
    if (item) ensureMask(item, grid);
    // After the first shape the pending type is consumed. Drawing again on empty space in a
    // draw mode must start a NEW annotation, not overwrite the selected one.
    let pendingType = state.pendingCreateType;
    if (
      !pendingType && item && item.roi
      && (mode === MODES.ROI || mode === MODES.ELLIPSE || mode === MODES.PYRAMID)
      && !findBoxHit(ctx, point) && !findRegionHit(ctx, point)
    ) {
      if (blockedBySingleInstance(ctx)) return;
      pendingType = mode === MODES.ELLIPSE ? "ellipse"
        : mode === MODES.PYRAMID ? "pyramid"
        : (state.lastCreateType === "rect" ? "rect" : "box");
    }
    const pendingByMode = (
      (mode === MODES.ROI && (pendingType === "box" || pendingType === "rect"))
      || (mode === MODES.ELLIPSE && pendingType === "ellipse")
      || (mode === MODES.PYRAMID && pendingType === "pyramid")
      || (mode === MODES.POLYGON && pendingType === "polygon")
    );
    let createdPendingItem = false;
    if (pendingByMode && state.activeFeatureId != null) {
      item = createAnnotationItem(ctx, state.activeFeatureId);
      item._geometryType = pendingType;
      item._ellipseRotation = 0;
      ensureMask(item, grid);
      if (pendingType === "polygon") {
        item.roi = null;
        item.polygon = [];
        item.mask.cells = [];
        item._locked = false;
      }
      setSelectedBox(ctx, item);
      updateAnnotationOptions(ctx);
      refreshAnnotationButtons(ctx);
      state.lastCreateType = pendingType;
      state.pendingCreateType = null;
      createdPendingItem = true;
    }

    const hit = (createdPendingItem || mode === MODES.POLYGON || mode === MODES.ADD || mode === MODES.SUBTRACT)
      ? null
      : (findBoxHit(ctx, point) || findRegionHit(ctx, point));
    if (hit) {
      item = hit.item;
      selectItemInUi(ctx, item);
      if (isBrushLikeAnnotation(item)) {
        setSelectedBox(ctx, item);
        event.preventDefault();
        event.stopPropagation();
        redraw();
        return;
      }
      const locked = item._locked !== false;
      if (locked) {
        state.drawing = null;
        event.preventDefault();
        event.stopPropagation();
        redraw();
        return;
      }
      if (hit.action === "rotate-pyramid") {
        const box = reorderRoi(item.roi);
        const cx = (box[0][0] + box[1][0]) / 2;
        const cy = (box[0][1] + box[1][1]) / 2;
        const startAngle = Math.atan2(point[1] - cy, point[0] - cx);
        const initialRotation = pyramidGridRotation(item);
        state.drawing = {
          kind: "rotate-pyramid",
          itemAnnId: item._annId,
          center: [cx, cy],
          startAngle,
          initialRotation,
          initialPolygon: (item.polygon || []).map((p) => [p[0], p[1]]),
        };
      } else if (hit.action === "rotate") {
        const box = reorderRoi(item.roi);
        const cx = (box[0][0] + box[1][0]) / 2;
        const cy = (box[0][1] + box[1][1]) / 2;
        const startAngle = Math.atan2(point[1] - cy, point[0] - cx);
        state.drawing = {
          kind: "rotate",
          itemAnnId: item._annId,
          center: [cx, cy],
          startAngle,
          initialRotation: Number(item._ellipseRotation) || 0,
        };
      } else if (hit.action === "resize" && hit.handle >= 0) {
        state.drawing = { kind: "resize", handle: hit.handle, itemAnnId: item._annId };
      } else {
        state.drawing = { kind: "move", start: point, last: point, itemAnnId: item._annId };
      }
      event.preventDefault();
      event.stopPropagation();
      redraw();
      return;
    }

    if (mode === MODES.PAN) {
      state.pendingCreateType = null;
      clearSelectedBox();
      redraw();
      return;
    }

    if (mode === MODES.MOVE) {
      state.pendingCreateType = null;
      clearSelectedBox();
      redraw();
      return;
    }

    if (!item) {
      setStatus(ctx, "Choose an Add annotation tool before drawing on the image.");
      return;
    }

    if (mode === MODES.ROI) {
      setSelectedBox(ctx, item);
      state.drawing = { kind: "roi", start: point, current: point };
      item.roi = [point, point];
      clearBoxResidualGeometry(item);
      item.mask.rows = grid;
      item.mask.cols = grid;
      item.mask.cells = [];
      item.polygon = [];
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (mode === MODES.ELLIPSE) {
      enforceGeometryType(item, "ellipse");
      state.drawing = { kind: "ellipse", start: point, current: point };
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (mode === MODES.PYRAMID) {
      enforceGeometryType(item, "pyramid");
      setSelectedBox(ctx, item);
      state.drawing = { kind: "pyramid", start: point, current: point, itemAnnId: item._annId };
      item.roi = [point, point];
      item.mask.rows = grid;
      item.mask.cols = grid;
      item.mask.cells = [];
      item.polygon = [];
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (mode === MODES.POLYGON) {
      enforceGeometryType(item, "polygon");
      if (item._locked !== false) {
        setSelectedBox(ctx, item);
        event.preventDefault();
        event.stopPropagation();
        redraw();
        return;
      }
      if (item.polygon.length) {
        const nearest = findNearestPolygonPoint(item, point);
        if (nearest >= 0) {
          if ((event.altKey || event.ctrlKey || event.metaKey) && item.polygon.length > 3) {
            item.polygon.splice(nearest, 1);
            refillMaskFromPolygon(item);
            syncField(ctx);
            redraw();
            setStatus(ctx, "Polygon point deleted.");
            event.preventDefault();
            event.stopPropagation();
            return;
          }
          state.pointDrag = { index: nearest };
          event.preventDefault();
          event.stopPropagation();
          return;
        }
      }

      if (item.polygon.length >= 3) {
        const insertIndex = findPolygonInsertionIndex(item, point);
        if (insertIndex >= 0) {
          item.polygon.splice(insertIndex, 0, clampPointToImage(point));
          refillMaskFromPolygon(item);
          syncField(ctx);
          redraw();
          setStatus(ctx, "Polygon point inserted.");
          event.preventDefault();
          event.stopPropagation();
          return;
        }
      }

      if (item.polygon.length >= 3 && pointInPolygon(point, item.polygon)) {
        setSelectedBox(ctx, item);
        state.drawing = { kind: "move", start: point, last: point, itemAnnId: item._annId };
        event.preventDefault();
        event.stopPropagation();
        redraw();
        return;
      }

      if (item._geometryType !== "polygon" && item.roi && !pointInRoi(point, item.roi)) {
        setStatus(ctx, "Polygon points must stay inside ROI.");
        return;
      }

      if (item._geometryType !== "polygon" && !item.roi) {
        setStatus(ctx, "Draw ROI first (U), or use Ellipse (J).");
        return;
      }

      if (item.polygon.length >= 3) {
        const first = item.polygon[0];
        const p1 = pixelToCanvas(first);
        const p2 = pixelToCanvas(point);
        if (p1 && p2) {
          const dx = p1[0] - p2[0];
          const dy = p1[1] - p2[1];
          if (Math.sqrt(dx * dx + dy * dy) <= POLYGON_CLOSE_RADIUS_PX) {
            refillMaskFromPolygon(item);
            syncField(ctx);
            redraw();
            setStatus(ctx, "Polygon complete.");
            event.preventDefault();
            event.stopPropagation();
            return;
          }
        }
      }

      item.polygon.push(point);
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (mode === MODES.ADD || mode === MODES.SUBTRACT) {
      const allowCreate = mode === MODES.ADD;
      item = ensureBrushAnnotationItem(ctx, item, allowCreate);
      if (!item) return;
      const add = resolveBrushAddMode(mode, event);
      const cell = cellForPoint(item, point);
      if (!cell) return;
      applyBrushCells(item, cell, add, point);
      state.painting = { add, last: `${cell[0]}:${cell[1]}`, itemAnnId: item._annId };
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
    }
  }

  function handlePointerMove(event) {
    if (isSecondaryTouch(event)) return;
    const ctx = activeContext();
    if (!ctx || state.activeFeatureId == null) return;
    const mode = effectiveMode();
    const drawingItem = state.drawing?.itemAnnId != null
      ? (ctx.payload.items || []).find((it) => it._annId === state.drawing.itemAnnId) || null
      : null;
    const item = drawingItem || getActiveAnnotationItem(ctx, false);
    if (!item) return;
    const point = clientToPixel(event.clientX, event.clientY);
    if (!point) return;
    state.cursorCanvasPoint = pixelToCanvas(point);
    state.brushCursorPoint = (mode === MODES.ADD || mode === MODES.SUBTRACT) ? point : null;
    updateHoverInfoFromPoint(ctx, point);

    if (state.drawing && state.drawing.kind === "roi") {
      state.drawing.current = point;
      item.roi = reorderRoi([state.drawing.start, point]);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.drawing && state.drawing.kind === "move") {
      const dx = point[0] - state.drawing.last[0];
      const dy = point[1] - state.drawing.last[1];
      state.drawing.last = point;
      moveItemByDelta(item, dx, dy);
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.drawing && state.drawing.kind === "resize") {
      if (isEllipseItem(item)) {
        item.roi = resizeEllipseByHandle(item, state.drawing.handle, point);
        item.polygon = polygonFromEllipse(item.roi, Number(item._ellipseRotation) || 0);
        ensureMask(item, sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID));
        refillMaskFromPolygon(item);
      } else if (item._geometryType === "pyramid") {
        const prevRoi = item.roi ? reorderRoi(item.roi) : null;
        const rot = pyramidGridRotation(item);
        item._ellipseRotation = rot;
        const nextRoi = resizeEllipseByHandle(item, state.drawing.handle, point);
        item.roi = nextRoi;
        if (Array.isArray(item.polygon) && item.polygon.length >= 3 && prevRoi) {
          item.polygon = remapPolygonBetweenRotatedRois(item.polygon, prevRoi, nextRoi, rot);
          ensureMask(item, sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID));
          refillMaskFromPolygon(item);
        }
      } else {
        const prevRoi = item.roi ? reorderRoi(item.roi) : null;
        const nextRoi = resizeRoiByHandle(item.roi, state.drawing.handle, point);
        item.roi = nextRoi;
        if (item._geometryType === "pyramid" && Array.isArray(item.polygon) && item.polygon.length >= 3 && prevRoi) {
          item.polygon = remapPolygonBetweenRois(item.polygon, prevRoi, nextRoi);
          ensureMask(item, sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID));
          refillMaskFromPolygon(item);
        } else {
          clearBoxResidualGeometry(item);
        }
      }
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.drawing && state.drawing.kind === "rotate") {
      const cx = state.drawing.center[0];
      const cy = state.drawing.center[1];
      const angleNow = Math.atan2(point[1] - cy, point[0] - cx);
      const delta = angleNow - state.drawing.startAngle;
      item._ellipseRotation = state.drawing.initialRotation + delta;
      item.polygon = polygonFromEllipse(item.roi, item._ellipseRotation);
      ensureMask(item, sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID));
      refillMaskFromPolygon(item);
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.drawing && state.drawing.kind === "rotate-pyramid") {
      const cx = state.drawing.center[0];
      const cy = state.drawing.center[1];
      const angleNow = Math.atan2(point[1] - cy, point[0] - cx);
      const delta = angleNow - state.drawing.startAngle;
      const base = Array.isArray(state.drawing.initialPolygon) ? state.drawing.initialPolygon : item.polygon;
      item._ellipseRotation = (Number(state.drawing.initialRotation) || 0) + delta;
      item.polygon = rotatePolygonAround(base, [cx, cy], delta);
      ensureMask(item, sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID));
      refillMaskFromPolygon(item);
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.drawing && state.drawing.kind === "ellipse") {
      state.drawing.current = point;
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.drawing && state.drawing.kind === "pyramid") {
      state.drawing.current = point;
      item.roi = reorderRoi([state.drawing.start, point]);
      item.polygon = polygonFromPyramid(item.roi);
      ensureMask(item, sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID));
      refillMaskFromPolygon(item);
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.pointDrag) {
      item.polygon[state.pointDrag.index] = clampPointToImage(point);
      refillMaskFromPolygon(item);
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.painting) {
      const paintItem = (ctx.payload.items || []).find((it) => it && it._annId === state.painting.itemAnnId) || item;
      if (!paintItem) return;
      const cell = cellForPoint(paintItem, point);
      if (!cell) return;
      const key = `${cell[0]}:${cell[1]}`;
      if (key === state.painting.last) return;
      state.painting.last = key;
      applyBrushCells(paintItem, cell, state.painting.add, point);
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
    }
  }

  function handlePointerUp(event) {
    const ctx = activeContext();
    if (!ctx || state.activeFeatureId == null) return;
    const mode = effectiveMode();
    const upPoint = clientToPixel(event.clientX, event.clientY);
    state.cursorCanvasPoint = upPoint ? pixelToCanvas(upPoint) : state.cursorCanvasPoint;
    if (event?.type === "pointerleave") {
      state.cursorCanvasPoint = null;
      clearHoverInfo();
    }
    state.brushCursorPoint = (mode === MODES.ADD || mode === MODES.SUBTRACT) ? upPoint : null;
    const drawingItem = state.drawing?.itemAnnId != null
      ? (ctx.payload.items || []).find((it) => it._annId === state.drawing.itemAnnId) || null
      : null;
    const item = drawingItem || getActiveAnnotationItem(ctx, false);
    if (!item) return;

    if (state.drawing && state.drawing.kind === "roi") {
      clearBoxResidualGeometry(item);
      state.drawing = null;
      deferBoxActionsReveal();
      state.mode = MODES.MOVE;
      setCanvasPointerMode();
      refreshToolbarStates();
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.drawing && state.drawing.kind === "move") {
      state.drawing = null;
      deferBoxActionsReveal();
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.drawing && state.drawing.kind === "resize") {
      state.drawing = null;
      deferBoxActionsReveal();
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.drawing && state.drawing.kind === "rotate") {
      state.drawing = null;
      deferBoxActionsReveal();
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.drawing && state.drawing.kind === "rotate-pyramid") {
      state.drawing = null;
      deferBoxActionsReveal();
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.drawing && state.drawing.kind === "ellipse") {
      const p = clientToPixel(event.clientX, event.clientY);
      const end = p || state.drawing.current;
      const roi = reorderRoi([state.drawing.start, end]);
      item.roi = roi;
      item._ellipseRotation = Number(item._ellipseRotation) || 0;
      item.polygon = polygonFromEllipse(roi, item._ellipseRotation);
      ensureMask(item, sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID));
      refillMaskFromPolygon(item);
      state.drawing = null;
      deferBoxActionsReveal();
      state.mode = MODES.MOVE;
      setCanvasPointerMode();
      refreshToolbarStates();
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.drawing && state.drawing.kind === "pyramid") {
      const p = clientToPixel(event.clientX, event.clientY);
      const end = p || state.drawing.current;
      const roi = reorderRoi([state.drawing.start, end]);
      item.roi = roi;
      item.polygon = polygonFromPyramid(roi);
      ensureMask(item, sanitizeGrid(ctx.payload?.grid?.rows ?? DEFAULT_GRID));
      refillMaskFromPolygon(item);
      state.drawing = null;
      deferBoxActionsReveal();
      state.mode = MODES.MOVE;
      setCanvasPointerMode();
      refreshToolbarStates();
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.pointDrag) {
      state.pointDrag = null;
      deferBoxActionsReveal();
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
      return;
    }

    if (state.painting) {
      state.painting = null;
      deferBoxActionsReveal();
      syncField(ctx);
      redraw();
      event.preventDefault();
      event.stopPropagation();
    }
  }

  function handleMainClickForSelection(event) {
    if (effectiveMode() !== MODES.PAN && effectiveMode() !== MODES.MOVE) return;
    const ctx = activeContext();
    if (!ctx || state.activeFeatureId == null) return;
    const point = clientToPixel(event.clientX, event.clientY);
    if (!point) return;
    const hit = findBoxHit(ctx, point) || findRegionHit(ctx, point);
    if (!hit) {
      clearSelectedBox();
      redraw();
      return;
    }
    selectItemInUi(ctx, hit.item);
    setSelectedBox(ctx, hit.item);
    redraw();
    event.preventDefault();
    event.stopPropagation();
  }

  function handleMainPointerDown() {
    state.mainPointerDown = true;
  }

  function handleMainPointerUp(event) {
    state.mainPointerDown = false;
    if (event?.type === "pointerleave") {
      state.cursorCanvasPoint = null;
      clearHoverInfo();
      redraw();
    }
  }

  function handleMainPointerMoveForPanSync(event) {
    const ctx = activeContext();
    const point = clientToPixel(event.clientX, event.clientY);
    state.cursorCanvasPoint = point ? pixelToCanvas(point) : null;
    updateHoverInfoFromPoint(ctx, point);
    if (effectiveMode() !== MODES.PAN) {
      redraw();
      return;
    }
    if (!state.mainPointerDown) {
      redraw();
      return;
    }
    redraw();
  }

  function handleMainWheelForPanSync() {
    redraw();
  }

  function handleKeyDown(event) {
    const ctx = activeContext();
    if (!ctx) return;
    const tag = event.target?.tagName?.toLowerCase();
    if (["input", "textarea", "select"].includes(tag)) return;
    if (event.target?.closest?.(".modal")) return;

    const key = (event.key || "").toLowerCase();
    if (!key) return;

    if (key === "q") {
      state.tempPan = true;
      setCanvasPointerMode();
      setStatus(ctx, "Temporary pan mode.");
      return;
    }

    if ((key === "[" || key === "]") && (effectiveMode() === MODES.ADD || effectiveMode() === MODES.SUBTRACT)) {
      const step = event.shiftKey ? 8 : 4;
      const next = key === "]"
        ? (state.brushDiameterPx + step)
        : (state.brushDiameterPx - step);
      setBrushDiameterPx(next);
      setStatus(ctx, `Brush diameter: ${state.brushDiameterPx}px`);
      redraw();
      event.preventDefault();
      return;
    }

    const shortcutTool = {u: "box", y: "pyramid", i: "polygon", j: "ellipse", o: "brush_mask", p: "brush_mask"}[key];
    if (shortcutTool && (
      state.activeFeatureId == null
      || !allowedToolsForFeature(ctx, state.activeFeatureId).includes(shortcutTool)
    )) return;

    if (key === "u") { if (!armCreateMode("box", MODES.ROI)) { event.preventDefault(); return; } setStatus(ctx, "Bounding box mode: draw outline ROI."); event.preventDefault(); return; }
    if (key === "y") { state.mode = MODES.PYRAMID; refreshToolbarStates(); setCanvasPointerMode(); setStatus(ctx, "Pyramid mode."); event.preventDefault(); return; }
    if (key === "i") { enterPolygonEditMode(ctx); setStatus(ctx, "Polygon mode."); event.preventDefault(); return; }
    if (key === "j") { state.mode = MODES.ELLIPSE; refreshToolbarStates(); setCanvasPointerMode(); setStatus(ctx, "Ellipse mode."); event.preventDefault(); return; }
    if (key === "o") { state.mode = MODES.ADD; refreshToolbarStates(); setCanvasPointerMode(); setStatus(ctx, "Paint mode: filled region add."); event.preventDefault(); return; }
    if (key === "p") { state.mode = MODES.SUBTRACT; refreshToolbarStates(); setCanvasPointerMode(); setStatus(ctx, "Paint mode: filled region erase."); event.preventDefault(); return; }

    if (key === "escape") {
      state.drawing = null;
      state.pointDrag = null;
      state.painting = null;
      state.pendingCreateType = null;
      setStatus(ctx, "Current action cancelled.");
      redraw();
      event.preventDefault();
      return;
    }

    if ((event.metaKey || event.ctrlKey) && !event.shiftKey && key === "z") {
      undoLastChange(ctx);
      event.preventDefault();
      return;
    }

    if (key === "enter" && state.activeFeatureId != null) {
      const item = getActiveAnnotationItem(ctx, false);
      if (item && item.polygon.length >= 3) {
        refillMaskFromPolygon(item);
        syncField(ctx);
        redraw();
        setStatus(ctx, "Polygon complete.");
        event.preventDefault();
      }
      return;
    }

    if ((key === "delete" || key === "backspace") && state.activeFeatureId != null) {
      const item = getActiveAnnotationItem(ctx, false);
      if (!item || item._geometryType !== "polygon" || item._locked !== false || item.polygon.length <= 3) return;
      const cursorPoint = state.cursorCanvasPoint ? canvasToPixel(state.cursorCanvasPoint[0], state.cursorCanvasPoint[1]) : null;
      if (!cursorPoint) return;
      const nearest = findNearestPolygonPoint(item, cursorPoint);
      if (nearest < 0) return;
      item.polygon.splice(nearest, 1);
      refillMaskFromPolygon(item);
      syncField(ctx);
      redraw();
      setStatus(ctx, "Polygon point deleted.");
      event.preventDefault();
    }
  }

  function handleKeyUp(event) {
    const key = (event.key || "").toLowerCase();
    if (key === "q") {
      state.tempPan = false;
      setCanvasPointerMode();
    }
  }

  function autoFocusToItem(item) {
    const metrics = getImageMetrics();
    if (!metrics || !item) return;
    const target = item.roi ? reorderRoi(item.roi) : bboxFromPolygon(item.polygon || []);
    if (!target) return;

    const w = metrics.naturalWidth;
    const h = metrics.naturalHeight;

    let x1 = target[0][0];
    let y1 = target[0][1];
    let x2 = target[1][0];
    let y2 = target[1][1];

    const marginX = (x2 - x1) * AUTO_FOCUS_MARGIN;
    const marginY = (y2 - y1) * AUTO_FOCUS_MARGIN;

    x1 = clamp(x1 - marginX, 0, w);
    y1 = clamp(y1 - marginY, 0, h);
    x2 = clamp(x2 + marginX, 0, w);
    y2 = clamp(y2 + marginY, 0, h);

    const boxW = Math.max(1, x2 - x1);
    const boxH = Math.max(1, y2 - y1);

    const baseScale = Math.min(metrics.mainRect.width / w, metrics.mainRect.height / h);
    const neededScale = Math.min(metrics.mainRect.width / boxW, metrics.mainRect.height / boxH);
    const zoomPercent = clamp((neededScale / Math.max(baseScale, 1e-6)) * 100, 40, 500);

    const cx = (x1 + x2) / 2;
    const cy = (y1 + y2) / 2;
    const panX = ((w / 2 - cx) / w) * 100;
    const panY = ((h / 2 - cy) / h) * 100;

    const viewerState = state.viewerRoot?.__imggrState;
    if (viewerState && typeof viewerState.setZoomLevel === "function") {
      viewerState.setZoomLevel(zoomPercent);
      if (typeof viewerState.setPanPercent === "function") {
        viewerState.setPanPercent(panX, panY);
      }
    }

    redraw();
  }

  function bboxFromPolygon(points) {
    if (!Array.isArray(points) || !points.length) return null;
    let minX = Number.POSITIVE_INFINITY;
    let minY = Number.POSITIVE_INFINITY;
    let maxX = Number.NEGATIVE_INFINITY;
    let maxY = Number.NEGATIVE_INFINITY;
    points.forEach((p) => {
      minX = Math.min(minX, p[0]);
      minY = Math.min(minY, p[1]);
      maxX = Math.max(maxX, p[0]);
      maxY = Math.max(maxY, p[1]);
    });
    return [[minX, minY], [maxX, maxY]];
  }

  // Backing-store limits for the overlay canvas. Above 2x the extra device
  // pixels are invisible for 2px strokes, and the area cap keeps a zoomed-in
  // 4K image from allocating hundreds of megabytes on a phone.
  const MAX_CANVAS_SCALE = 2;
  const MAX_CANVAS_PIXELS = 4096 * 4096;

  function ensureCanvasSize() {
    if (!state.canvas || !state.main || !state.mainImg) return;
    const m = getImageMetrics();
    if (!m) return;
    // The canvas covers only the part of the drawn image that is inside the
    // viewer (the rest is clipped by .imggr-main anyway). Drawing code keeps
    // working in draw-rect coordinates: the context transform carries the
    // offset, so zooming to 400% no longer allocates a canvas the size of the
    // whole scaled image, and panning never reallocates it.
    const visLeft = Math.max(m.drawRect.left, m.mainRect.left);
    const visTop = Math.max(m.drawRect.top, m.mainRect.top);
    const visRight = Math.min(m.drawRect.left + m.drawRect.width, m.mainRect.left + m.mainRect.width);
    const visBottom = Math.min(m.drawRect.top + m.drawRect.height, m.mainRect.top + m.mainRect.height);
    const cssW = Math.max(1, visRight - visLeft);
    const cssH = Math.max(1, visBottom - visTop);
    const offsetX = visLeft - m.drawRect.left;
    const offsetY = visTop - m.drawRect.top;
    state.canvas.style.left = `${visLeft - m.mainRect.left}px`;
    state.canvas.style.top = `${visTop - m.mainRect.top}px`;
    state.canvas.style.width = `${cssW}px`;
    state.canvas.style.height = `${cssH}px`;
    let scale = Math.min(window.devicePixelRatio || 1, MAX_CANVAS_SCALE);
    if (cssW * cssH * scale * scale > MAX_CANVAS_PIXELS) {
      scale = Math.sqrt(MAX_CANVAS_PIXELS / (cssW * cssH));
    }
    const w = Math.max(1, Math.round(cssW * scale));
    const h = Math.max(1, Math.round(cssH * scale));
    if (state.canvas.width !== w || state.canvas.height !== h) {
      state.canvas.width = w;
      state.canvas.height = h;
    }
    state.ctx.setTransform(scale, 0, 0, scale, -offsetX * scale, -offsetY * scale);
  }

  function redraw() {
    if (state.rafId) return;
    state.rafId = window.requestAnimationFrame(() => {
      state.rafId = null;
      drawNow();
    });
  }

  function queueRefresh() {
    if (state.refreshQueued) return;
    state.refreshQueued = true;
    window.requestAnimationFrame(() => {
      state.refreshQueued = false;
      refreshContextsAndUi();
    });
  }

  function drawNow() {
    if (!state.ctx || !state.canvas) return;
    ensureCanvasSize();
    // Clear in device pixels: the live transform is offset to the visible area.
    state.ctx.save();
    state.ctx.setTransform(1, 0, 0, 1, 0, 0);
    state.ctx.clearRect(0, 0, state.canvas.width, state.canvas.height);
    state.ctx.restore();
    hideBoxActions();
    clearLoupeOverlay();

    if (!state.overlayVisible) return;

    const activeCtx = activeContext();
    if (!activeCtx) return;

    const selectedIds = new Set(getSelectedFeatureIds(activeCtx));
    if (!selectedIds.size) return;
    const activeItem = getActiveAnnotationItem(activeCtx, false);
    const activeAnnId = activeItem ? activeItem._annId : null;

    (activeCtx.payload.items || []).forEach((item) => {
      if (!selectedIds.has(item.feature_id)) return;
      if (item._hidden) return;
      drawItem(
        item,
        activeAnnId != null && item._annId === activeAnnId,
        isSelectedBox(activeCtx, item),
      );
    });

    if (state.drawing && state.drawing.kind === "roi") {
      const roi = reorderRoi([state.drawing.start, state.drawing.current]);
      drawRoiOutline(roi, "#ffffff", true);
    }
    if (state.drawing && state.drawing.kind === "pyramid") {
      const roi = reorderRoi([state.drawing.start, state.drawing.current]);
      drawPolygon(polygonFromPyramid(roi), "#ffffff", true);
    }
    if (state.drawing && state.drawing.kind === "ellipse") {
      const roi = reorderRoi([state.drawing.start, state.drawing.current]);
      drawEllipseOutline(roi, "#ffffff", true, false, 0);
    }
    drawBrushCursor();
    drawHoverInfo(activeCtx);
    drawLoupeOverlay(activeCtx);
    positionBoxActions();
  }

  function drawBrushCursor() {
    const mode = effectiveMode();
    if (mode !== MODES.ADD && mode !== MODES.SUBTRACT) return;
    if (!state.brushCursorPoint) return;
    const c = pixelToCanvas(state.brushCursorPoint);
    if (!c) return;
    const m = getImageMetrics();
    if (!m || !m.naturalWidth) return;
    const radiusPx = sanitizeBrushDiameter(state.brushDiameterPx) / 2;
    const radiusCanvas = Math.max(2, radiusPx * (m.drawRect.width / m.naturalWidth));
    state.ctx.save();
    state.ctx.setLineDash([5, 5]);
    state.ctx.lineWidth = 1.5;
    state.ctx.strokeStyle = "rgba(248,250,252,0.95)";
    state.ctx.beginPath();
    state.ctx.arc(c[0], c[1], radiusCanvas, 0, Math.PI * 2);
    state.ctx.stroke();
    state.ctx.restore();
  }

  function getLoupeOverlayCanvas() {
    const loupe = state.viewerRoot?.querySelector(".imggr-loupe");
    if (!loupe) return null;
    let canvas = loupe.querySelector("canvas.fgx-loupe-overlay");
    if (!canvas) {
      canvas = document.createElement("canvas");
      canvas.className = "fgx-loupe-overlay";
      loupe.appendChild(canvas);
    }
    return canvas;
  }

  function clearLoupeOverlay() {
    const canvas = getLoupeOverlayCanvas();
    if (!canvas) return;
    const ctx2 = canvas.getContext("2d");
    if (!ctx2) return;
    ctx2.clearRect(0, 0, canvas.width || 0, canvas.height || 0);
  }

  function parsePxPair(raw) {
    if (!raw || typeof raw !== "string") return null;
    const parts = raw.trim().split(/\s+/);
    if (parts.length < 2) return null;
    const x = Number.parseFloat(parts[0]);
    const y = Number.parseFloat(parts[1]);
    if (!Number.isFinite(x) || !Number.isFinite(y)) return null;
    return [x, y];
  }

  function parsePercentPair(raw) {
    if (!raw || typeof raw !== "string") return null;
    const parts = raw.trim().split(/\s+/);
    if (parts.length < 2) return null;
    const x = Number.parseFloat(parts[0].replace("%", ""));
    const y = Number.parseFloat(parts[1].replace("%", ""));
    if (!Number.isFinite(x) || !Number.isFinite(y)) return null;
    return [x, y];
  }

  function parseNumericPair(raw) {
    if (!raw || typeof raw !== "string") return null;
    const parts = raw.trim().split(/\s+/);
    if (parts.length < 2) return null;
    const x = Number.parseFloat(parts[0]);
    const y = Number.parseFloat(parts[1]);
    if (!Number.isFinite(x) || !Number.isFinite(y)) return null;
    return [x, y];
  }

  function drawLoupeOverlay(activeCtx) {
    const loupe = state.viewerRoot?.querySelector(".imggr-loupe");
    if (!loupe) return;
    const canvas = getLoupeOverlayCanvas();
    if (!canvas) return;
    const ctx2 = canvas.getContext("2d");
    if (!ctx2) return;

    const lw = Math.max(1, loupe.clientWidth);
    const lh = Math.max(1, loupe.clientHeight);
    const dpr = window.devicePixelRatio || 1;
    const cw = Math.max(1, Math.round(lw * dpr));
    const ch = Math.max(1, Math.round(lh * dpr));
    if (canvas.width !== cw || canvas.height !== ch) {
      canvas.width = cw;
      canvas.height = ch;
    }
    ctx2.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx2.clearRect(0, 0, lw, lh);

    if (!loupe.classList.contains("is-active")) return;
    if (!activeCtx) return;

    const m = getImageMetrics();
    if (!m || !m.drawRect.width || !m.drawRect.height) return;

    const selectedIds = new Set(getSelectedFeatureIds(activeCtx));
    if (!selectedIds.size) return;
    const activeItem = getActiveAnnotationItem(activeCtx, false);
    const activeAnnId = activeItem ? activeItem._annId : null;

    const dsZoom = Number.parseFloat(loupe.dataset.imgZoom || "");
    const dsX = Number.parseFloat(loupe.dataset.imgX || "");
    const dsY = Number.parseFloat(loupe.dataset.imgY || "");
    const dsW = Number.parseFloat(loupe.dataset.imgW || "");
    const dsH = Number.parseFloat(loupe.dataset.imgH || "");

    let zoom = Number.isFinite(dsZoom) ? dsZoom : 1;
    let centerX = Number.isFinite(dsX) ? dsX : (m.drawRect.width / 2);
    let centerY = Number.isFinite(dsY) ? dsY : (m.drawRect.height / 2);

    // Fallback when loupe mapping dataset is not available yet.
    if (!Number.isFinite(dsZoom) || !Number.isFinite(dsX) || !Number.isFinite(dsY)) {
      const bgSizeRaw = loupe.style.backgroundSize || window.getComputedStyle(loupe).backgroundSize;
      const bgPosRaw = loupe.style.backgroundPosition || window.getComputedStyle(loupe).backgroundPosition;
      const bgSize = parsePxPair(bgSizeRaw);
      const bgPosPct = parsePercentPair(bgPosRaw);
      const bgPosPx = parseNumericPair(bgPosRaw);
      if (bgSize && bgSize[0] > 0) zoom = bgSize[0] / m.drawRect.width;
      if (bgPosPct) {
        centerX = (bgPosPct[0] / 100) * (Number.isFinite(dsW) ? dsW : m.drawRect.width);
        centerY = (bgPosPct[1] / 100) * (Number.isFinite(dsH) ? dsH : m.drawRect.height);
      } else if (bgPosPx) {
        centerX = ((lw / 2) - bgPosPx[0]) / Math.max(zoom, 1e-6);
        centerY = ((lh / 2) - bgPosPx[1]) / Math.max(zoom, 1e-6);
      }
    }
    function project(point) {
      const c = pixelToCanvas(point);
      if (!c) return null;
      return [
        (lw / 2) + ((c[0] - centerX) * zoom),
        (lh / 2) + ((c[1] - centerY) * zoom),
      ];
    }

    (activeCtx.payload.items || []).forEach((item) => {
      if (!item || !item.roi || item._hidden) return;
      if (!selectedIds.has(item.feature_id)) return;
      const roi = clampRoiToImage(item.roi);
      const p1 = project(roi[0]);
      const p2 = project(roi[1]);
      if (!p1 || !p2) return;
      const x = Math.min(p1[0], p2[0]);
      const y = Math.min(p1[1], p2[1]);
      const w = Math.abs(p2[0] - p1[0]);
      const h = Math.abs(p2[1] - p1[1]);
      if (w < 1 || h < 1) return;
      const color = (window.FeatureGeometryColors && window.FeatureGeometryColors.colorForFeature)
        ? window.FeatureGeometryColors.colorForFeature(item.feature_id)
        : "#ff6b6b";
      const active = activeAnnId != null && activeAnnId === item._annId;
      ctx2.save();
      ctx2.strokeStyle = color;
      ctx2.lineWidth = active ? 2 : 1.5;
      ctx2.setLineDash(active ? [] : [4, 3]);
      ctx2.strokeRect(x, y, w, h);
      ctx2.restore();
    });
  }

  function drawHoverInfo(ctx) {
    if (!ctx) return;
    if (state.drawing) return;

    let info = null;
    if (state.hoverInfo && state.hoverInfo.ctxKey === ctx.key) {
      info = state.hoverInfo;
    } else {
      const selected = getSelectedBoxItem(ctx);
      if (selected) info = buildHoverInfo(ctx, selected);
    }
    if (!info) return;

    const roi = info.roi ? clampRoiToImage(info.roi) : null;
    if (!roi) return;
    const p1 = pixelToCanvas(roi[0]);
    const p2 = pixelToCanvas(roi[1]);
    if (!p1 || !p2) return;

    const text = info.text || "";
    if (!text) return;
    const anchor = state.cursorCanvasPoint;
    if (!anchor || !Array.isArray(anchor) || anchor.length !== 2) return;
    const x = anchor[0];
    const y = anchor[1] - 10;

    state.ctx.save();
    state.ctx.font = "600 12px system-ui, -apple-system, Segoe UI, Roboto, sans-serif";
    const padX = 8;
    const textW = Math.ceil(state.ctx.measureText(text).width);
    const w = textW + padX * 2;
    const h = 22;
    const canvasW = state.canvas?.clientWidth || 0;
    const canvasH = state.canvas?.clientHeight || 0;
    const rawBx = x - w / 2;
    const rawBy = y - h;
    const bx = clamp(rawBx, 2, Math.max(2, canvasW - w - 2));
    const by = clamp(rawBy, 2, Math.max(2, canvasH - h - 2));

    state.ctx.fillStyle = "rgba(15, 23, 42, 0.88)";
    state.ctx.strokeStyle = "rgba(148, 163, 184, 0.8)";
    state.ctx.lineWidth = 1;
    if (typeof state.ctx.roundRect === "function") {
      state.ctx.beginPath();
      state.ctx.roundRect(bx, by, w, h, 7);
      state.ctx.fill();
      state.ctx.stroke();
    } else {
      state.ctx.fillRect(bx, by, w, h);
      state.ctx.strokeRect(bx, by, w, h);
    }

    state.ctx.fillStyle = "#f8fafc";
    state.ctx.textBaseline = "middle";
    state.ctx.fillText(text, bx + padX, by + h / 2 + 0.5);
    state.ctx.restore();
  }

  function drawItem(item, active, selected) {
    const color = (window.FeatureGeometryColors && window.FeatureGeometryColors.colorForFeature)
      ? window.FeatureGeometryColors.colorForFeature(item.feature_id)
      : "#ff6b6b";
    const brushMode = effectiveMode() === MODES.ADD || effectiveMode() === MODES.SUBTRACT;
    const fillActiveAlpha = clamp(Number(state.fillOpacity) || 0.35, 0.05, 1);
    const fillInactiveAlpha = clamp(fillActiveAlpha * 0.57, 0.03, fillActiveAlpha);

    if (item.roi && isEllipseItem(item)) {
      const roi = clampRoiToImage(item.roi);
      const rotation = Number(item._ellipseRotation) || 0;
      drawEllipseGridAndCells(
        roi, item.mask, color, active ? 0.28 : 0.16, active ? fillActiveAlpha : fillInactiveAlpha, rotation, SHOW_GRID && !brushMode,
      );
      drawEllipseOutline(roi, color, active, selected, rotation);
      return;
    }

    if (item.roi) {
      const roi = clampRoiToImage(item.roi);
      const showRoiOutline = item._geometryType !== "region"
        && (isBoxItem(item) || (selected && item._geometryType !== "polygon"));
      if (showRoiOutline) {
        if (item._geometryType === "pyramid") {
          drawRotatedRoiOutline(roi, color, active, selected, pyramidGridRotation(item));
        } else {
          drawRoiOutline(roi, color, active, selected);
        }
      }
      if (item._geometryType === "pyramid" && Array.isArray(item.polygon) && item.polygon.length >= 3) {
        drawPyramidGridAndCells(
          roi,
          clampPolygonToImage(item.polygon),
          item.mask,
          color,
          active ? 0.28 : 0.16,
          active ? fillActiveAlpha : fillInactiveAlpha,
          pyramidGridRotation(item),
          SHOW_GRID && !brushMode,
        );
      } else if (!isBoxItem(item) && Array.isArray(item.polygon) && item.polygon.length >= 3) {
        drawPolygonGridAndCells(
          roi,
          clampPolygonToImage(item.polygon),
          item.mask,
          color,
          active ? 0.28 : 0.16,
          active ? fillActiveAlpha : fillInactiveAlpha,
          SHOW_GRID && !brushMode,
        );
      } else if (item._geometryType === "region") {
        // Brush regions use full-image ROI; avoid drawing ROI/grid frame around the entire image.
        drawCells(roi, item.mask, color, active ? fillActiveAlpha : fillInactiveAlpha);
      } else {
        if (SHOW_GRID && !brushMode) {
          drawGrid(roi, item.mask?.rows ?? DEFAULT_GRID, item.mask?.cols ?? DEFAULT_GRID, color, active ? 0.28 : 0.16);
        }
        drawCells(roi, item.mask, color, active ? fillActiveAlpha : fillInactiveAlpha);
      }
    }

    if (item._geometryType !== "region" && !isBoxItem(item) && Array.isArray(item.polygon) && item.polygon.length > 0) {
      drawPolygon(clampPolygonToImage(item.polygon), color, active);
      if (selected && item._geometryType === "pyramid") {
        drawPyramidRotateHandle(item, color);
      }
    }
  }

  function drawRoiOutline(roi, color, active, selected = false) {
    const p1 = pixelToCanvas(roi[0]);
    const p2 = pixelToCanvas(roi[1]);
    if (!p1 || !p2) return;
    const x = Math.min(p1[0], p2[0]);
    const y = Math.min(p1[1], p2[1]);
    const w = Math.abs(p2[0] - p1[0]);
    const h = Math.abs(p2[1] - p1[1]);
    state.ctx.save();
    state.ctx.strokeStyle = color;
    state.ctx.lineWidth = active ? 2.5 : 1.5;
    state.ctx.setLineDash(active ? [] : [4, 3]);
    state.ctx.strokeRect(x, y, w, h);
    if (selected) {
      const size = 8;
      const half = size / 2;
      const corners = [
        [x, y],
        [x + w, y],
        [x + w, y + h],
        [x, y + h],
      ];
      state.ctx.setLineDash([]);
      state.ctx.lineWidth = 1.5;
      corners.forEach((c) => {
        state.ctx.fillStyle = "#f8fafc";
        state.ctx.strokeStyle = color;
        state.ctx.fillRect(c[0] - half, c[1] - half, size, size);
        state.ctx.strokeRect(c[0] - half, c[1] - half, size, size);
      });
    }
    state.ctx.restore();
  }

  function drawRotatedRoiOutline(roi, color, active, selected = false, rotation = 0) {
    const corners = ellipseResizeHandlePixelPoints(roi, rotation);
    if (!corners.length) return;
    const first = pixelToCanvas(corners[0]);
    if (!first) return;

    state.ctx.save();
    state.ctx.strokeStyle = color;
    state.ctx.lineWidth = active ? 2.5 : 1.5;
    state.ctx.setLineDash(active ? [] : [4, 3]);
    state.ctx.beginPath();
    state.ctx.moveTo(first[0], first[1]);
    for (let i = 1; i < corners.length; i += 1) {
      const c = pixelToCanvas(corners[i]);
      if (!c) continue;
      state.ctx.lineTo(c[0], c[1]);
    }
    state.ctx.closePath();
    state.ctx.stroke();

    if (selected) {
      const size = 8;
      const half = size / 2;
      state.ctx.setLineDash([]);
      state.ctx.lineWidth = 1.5;
      corners.forEach((corner) => {
        const c = pixelToCanvas(corner);
        if (!c) return;
        state.ctx.fillStyle = "#f8fafc";
        state.ctx.strokeStyle = color;
        state.ctx.fillRect(c[0] - half, c[1] - half, size, size);
        state.ctx.strokeRect(c[0] - half, c[1] - half, size, size);
      });
    }
    state.ctx.restore();
  }

  function drawEllipseOutline(roi, color, active, selected = false, rotation = 0) {
    const p1 = pixelToCanvas(roi[0]);
    const p2 = pixelToCanvas(roi[1]);
    if (!p1 || !p2) return;
    const x = Math.min(p1[0], p2[0]);
    const y = Math.min(p1[1], p2[1]);
    const w = Math.abs(p2[0] - p1[0]);
    const h = Math.abs(p2[1] - p1[1]);
    const cx = x + w / 2;
    const cy = y + h / 2;
    const rx = Math.max(1, w / 2);
    const ry = Math.max(1, h / 2);

    state.ctx.save();
    state.ctx.strokeStyle = color;
    state.ctx.lineWidth = active ? 2.5 : 1.5;
    state.ctx.setLineDash(active ? [] : [4, 3]);
    state.ctx.beginPath();
    state.ctx.ellipse(cx, cy, rx, ry, rotation, 0, Math.PI * 2);
    state.ctx.stroke();

    if (selected) {
      const size = 8;
      const half = size / 2;
      const corners = ellipseResizeHandlePixelPoints(roi, rotation);
      state.ctx.setLineDash([]);
      state.ctx.lineWidth = 1.5;
      corners.forEach((corner) => {
        const c = pixelToCanvas(corner);
        if (!c) return;
        state.ctx.fillStyle = "#f8fafc";
        state.ctx.strokeStyle = color;
        state.ctx.fillRect(c[0] - half, c[1] - half, size, size);
        state.ctx.strokeRect(c[0] - half, c[1] - half, size, size);
      });

      const handle = ellipseRotateHandleCanvasPoint(roi, rotation);
      if (handle) {
        const topUx = Math.sin(rotation);
        const topUy = -Math.cos(rotation);
        const topPointPx = [
          ((roi[0][0] + roi[1][0]) / 2) + topUx * (Math.max(1, (Math.abs(roi[1][1] - roi[0][1]) / 2))),
          ((roi[0][1] + roi[1][1]) / 2) + topUy * (Math.max(1, (Math.abs(roi[1][1] - roi[0][1]) / 2))),
        ];
        const topPoint = pixelToCanvas(topPointPx);
        if (topPoint) {
          state.ctx.beginPath();
          state.ctx.moveTo(topPoint[0], topPoint[1]);
          state.ctx.lineTo(handle[0], handle[1]);
          state.ctx.stroke();
        }
        state.ctx.beginPath();
        state.ctx.fillStyle = "#f8fafc";
        state.ctx.arc(handle[0], handle[1], 5, 0, Math.PI * 2);
        state.ctx.fill();
        state.ctx.stroke();
      }
    }
    state.ctx.restore();
  }

  function drawPyramidRotateHandle(item, color) {
    const rot = pyramidRotateHandleCanvasPoints(item);
    if (!rot) return;
    state.ctx.save();
    state.ctx.setLineDash([]);
    state.ctx.lineWidth = 1.5;
    state.ctx.strokeStyle = color;
    state.ctx.beginPath();
    state.ctx.moveTo(rot.apex[0], rot.apex[1]);
    state.ctx.lineTo(rot.handle[0], rot.handle[1]);
    state.ctx.stroke();
    state.ctx.beginPath();
    state.ctx.fillStyle = "#f8fafc";
    state.ctx.arc(rot.handle[0], rot.handle[1], 5, 0, Math.PI * 2);
    state.ctx.fill();
    state.ctx.stroke();
    state.ctx.restore();
  }

  function drawEllipseGridAndCells(roi, mask, color, gridAlpha, cellAlpha, rotation = 0, showGrid = true) {
    const p1 = pixelToCanvas(roi[0]);
    const p2 = pixelToCanvas(roi[1]);
    if (!p1 || !p2) return;
    const x = Math.min(p1[0], p2[0]);
    const y = Math.min(p1[1], p2[1]);
    const w = Math.abs(p2[0] - p1[0]);
    const h = Math.abs(p2[1] - p1[1]);
    const rx = Math.max(1, w / 2);
    const ry = Math.max(1, h / 2);
    const cx = x + rx;
    const cy = y + ry;
    state.ctx.save();
    state.ctx.translate(cx, cy);
    state.ctx.rotate(rotation);
    state.ctx.beginPath();
    state.ctx.ellipse(0, 0, rx, ry, 0, 0, Math.PI * 2);
    state.ctx.clip();
    // Ellipse marks represent full-area findings, so render a smooth fill without internal grid/cells.
    state.ctx.globalAlpha = cellAlpha;
    state.ctx.fillStyle = color;
    state.ctx.fillRect(-rx, -ry, 2 * rx, 2 * ry);

    state.ctx.restore();
  }

  function drawPolygonGridAndCells(roi, polygon, mask, color, gridAlpha, cellAlpha, showGrid = true) {
    if (!Array.isArray(polygon) || polygon.length < 3) {
      drawGrid(roi, mask?.rows ?? DEFAULT_GRID, mask?.cols ?? DEFAULT_GRID, color, gridAlpha);
      drawCells(roi, mask, color, cellAlpha);
      return;
    }
    const box = reorderRoi(roi);
    const p1 = pixelToCanvas(box[0]);
    const p2 = pixelToCanvas(box[1]);
    if (!p1 || !p2) return;
    const x1 = Math.min(p1[0], p2[0]);
    const y1 = Math.min(p1[1], p2[1]);
    const x2 = Math.max(p1[0], p2[0]);
    const y2 = Math.max(p1[1], p2[1]);
    const first = pixelToCanvas(polygon[0]);
    if (!first) return;

    state.ctx.save();
    state.ctx.beginPath();
    state.ctx.moveTo(first[0], first[1]);
    for (let i = 1; i < polygon.length; i += 1) {
      const p = pixelToCanvas(polygon[i]);
      if (!p) continue;
      state.ctx.lineTo(p[0], p[1]);
    }
    state.ctx.closePath();
    state.ctx.clip();

    // Polygon marks represent full-area findings, so render a smooth fill without internal grid/cells.
    state.ctx.globalAlpha = cellAlpha;
    state.ctx.fillStyle = color;
    state.ctx.fillRect(x1, y1, Math.max(0, x2 - x1), Math.max(0, y2 - y1));

    state.ctx.restore();
  }

  function drawPyramidGridAndCells(roi, polygon, mask, color, gridAlpha, cellAlpha, rotation = 0, showGrid = true) {
    if (!Array.isArray(polygon) || polygon.length < 3) {
      drawGrid(roi, mask?.rows ?? DEFAULT_GRID, mask?.cols ?? DEFAULT_GRID, color, gridAlpha);
      drawCells(roi, mask, color, cellAlpha);
      return;
    }
    const box = reorderRoi(roi);
    const c1 = pixelToCanvas(box[0]);
    const c2 = pixelToCanvas(box[1]);
    if (!c1 || !c2) return;
    const cx = (c1[0] + c2[0]) / 2;
    const cy = (c1[1] + c2[1]) / 2;
    const rx = Math.max(1, Math.abs(c2[0] - c1[0]) / 2);
    const ry = Math.max(1, Math.abs(c2[1] - c1[1]) / 2);
    state.ctx.save();
    state.ctx.translate(cx, cy);
    state.ctx.rotate(rotation);

    // Clip by pyramid polygon expressed in local (unrotated) coordinates.
    const firstCanvas = pixelToCanvas(polygon[0]);
    if (!firstCanvas) {
      state.ctx.restore();
      return;
    }
    const dx0 = firstCanvas[0] - cx;
    const dy0 = firstCanvas[1] - cy;
    const local0 = rotateOffset(dx0, dy0, -rotation);
    state.ctx.beginPath();
    state.ctx.moveTo(local0[0], local0[1]);
    for (let i = 1; i < polygon.length; i += 1) {
      const p = pixelToCanvas(polygon[i]);
      if (!p) continue;
      const dx = p[0] - cx;
      const dy = p[1] - cy;
      const local = rotateOffset(dx, dy, -rotation);
      state.ctx.lineTo(local[0], local[1]);
    }
    state.ctx.closePath();
    state.ctx.clip();

    // Pyramid/cone marks represent full-area findings, so render a smooth fill without internal grid/cells.
    state.ctx.globalAlpha = cellAlpha;
    state.ctx.fillStyle = color;
    state.ctx.fillRect(-rx, -ry, 2 * rx, 2 * ry);

    state.ctx.restore();
  }

  function drawGrid(roi, rows, cols, color, alpha) {
    const box = reorderRoi(roi);
    const p1 = pixelToCanvas(box[0]);
    const p2 = pixelToCanvas(box[1]);
    if (!p1 || !p2) return;
    const x1 = Math.min(p1[0], p2[0]);
    const y1 = Math.min(p1[1], p2[1]);
    const x2 = Math.max(p1[0], p2[0]);
    const y2 = Math.max(p1[1], p2[1]);

    state.ctx.save();
    // Clip grid lines to ROI bounds so they never bleed outside when viewport resizes.
    state.ctx.beginPath();
    state.ctx.rect(x1, y1, Math.max(0, x2 - x1), Math.max(0, y2 - y1));
    state.ctx.clip();
    state.ctx.strokeStyle = color;
    state.ctx.globalAlpha = alpha;
    state.ctx.lineWidth = 1;

    for (let r = 1; r < rows; r += 1) {
      const y = y1 + (r / rows) * (y2 - y1);
      state.ctx.beginPath();
      state.ctx.moveTo(x1, y);
      state.ctx.lineTo(x2, y);
      state.ctx.stroke();
    }

    for (let c = 1; c < cols; c += 1) {
      const x = x1 + (c / cols) * (x2 - x1);
      state.ctx.beginPath();
      state.ctx.moveTo(x, y1);
      state.ctx.lineTo(x, y2);
      state.ctx.stroke();
    }

    state.ctx.restore();
  }

  function drawCells(roi, mask, color, alpha) {
    if (!mask || !Array.isArray(mask.cells)) return;
    const rows = sanitizeGrid(mask.rows ?? DEFAULT_GRID);
    const cols = sanitizeGrid(mask.cols ?? DEFAULT_GRID);
    const box = reorderRoi(roi);
    const p1 = pixelToCanvas(box[0]);
    const p2 = pixelToCanvas(box[1]);
    if (!p1 || !p2) return;
    const x1 = Math.min(p1[0], p2[0]);
    const y1 = Math.min(p1[1], p2[1]);
    const x2 = Math.max(p1[0], p2[0]);
    const y2 = Math.max(p1[1], p2[1]);
    const cellW = (x2 - x1) / cols;
    const cellH = (y2 - y1) / rows;

    state.ctx.save();
    // Clip cell fills to ROI bounds to avoid spill outside image during responsive resizes.
    state.ctx.beginPath();
    state.ctx.rect(x1, y1, Math.max(0, x2 - x1), Math.max(0, y2 - y1));
    state.ctx.clip();
    state.ctx.fillStyle = color;
    state.ctx.globalAlpha = alpha;
    mask.cells.forEach((cell) => {
      const r = toInt(cell[0], -1);
      const c = toInt(cell[1], -1);
      if (r < 0 || c < 0 || r >= rows || c >= cols) return;
      state.ctx.fillRect(x1 + c * cellW, y1 + r * cellH, cellW, cellH);
    });
    state.ctx.restore();
  }

  function drawPolygon(points, color, active) {
    if (!Array.isArray(points) || !points.length) return;
    const first = pixelToCanvas(points[0]);
    if (!first) return;

    state.ctx.save();
    state.ctx.strokeStyle = color;
    state.ctx.fillStyle = color;
    state.ctx.globalAlpha = active ? 0.95 : 0.75;
    state.ctx.lineWidth = active ? 2 : 1.5;

    state.ctx.beginPath();
    state.ctx.moveTo(first[0], first[1]);
    for (let i = 1; i < points.length; i += 1) {
      const p = pixelToCanvas(points[i]);
      if (!p) continue;
      state.ctx.lineTo(p[0], p[1]);
    }
    if (points.length >= 3) {
      state.ctx.closePath();
    }
    state.ctx.stroke();

    if (active) {
      points.forEach((pt) => {
        const p = pixelToCanvas(pt);
        if (!p) return;
        state.ctx.beginPath();
        state.ctx.arc(p[0], p[1], 3, 0, Math.PI * 2);
        state.ctx.fill();
      });
    }

    state.ctx.restore();
  }

  function wireContext(sectionEl, featuresContainerEl, hiddenField, key, initialPayloadRaw, annotationContext) {
    const initial = sanitizePayload(initialPayloadRaw, DEFAULT_GRID);
    const historicalProjectClass = (initial.items || []).some((item) => {
      if (item.class_source !== "project_class") return false;
      const projectClass = (annotationContext?.project_classes || []).find(
        (candidate) => Number(candidate.id) === Number(item.project_class_id)
      );
      return !projectClass || projectClass.active === false;
    });
    let nextAnnotationId = 1;
    (initial.items || []).forEach((item) => {
      item._annId = nextAnnotationId;
      nextAnnotationId += 1;
    });
    const ctx = {
      key,
      annotationContext: annotationContext || {},
      historicalProjectClass,
      sectionEl,
      featuresContainerEl,
      hiddenField,
      payload: initial,
      activeFeatureId: (
        initial.selected_class_id
        ?? initial.items[0]?.feature_id
        ?? Number(featuresContainerEl.querySelector('input[type="checkbox"]:checked')?.value || 0)
      ) || null,
      panelTopEl: null,
      panelBottomEl: null,
      featureSelectEl: null,
      annotationListEl: null,
      selectedExistingAnnotationId: initial.items[0]?._annId ?? null,
      editingAnnotationId: null,
      addAnnotationBtn: null,
      removeAnnotationBtn: null,
      colorChipEl: null,
      gridInputEl: null,
      gridLabelEl: null,
      brushDiameterEl: null,
      brushDiameterValueEl: null,
      fillOpacityEl: null,
      fillOpacityValueEl: null,
      statusEl: null,
      toggleOverlayBtn: null,
      activeAnnotationByFeature: {},
      nextAnnotationId,
      undoStack: [],
      _historyLastSig: null,
      _historyLastSnapshot: clonePayload(initial),
      _suspendHistory: false,
      viewerRoot: null,
      main: null,
      mainImg: null,
      canvas: null,
      canvasContext: null,
      imageMutationObserver: null,
      imageResizeObserver: null,
    };

    hiddenField.disabled = annotationContext?.enabled !== true || historicalProjectClass;

    ensurePanel(ctx);
    updateGridLabel(ctx);
    state.contexts.set(key, ctx);

    if (!hiddenField.value) {
      syncField(ctx);
    } else {
      ctx._historyLastSig = payloadSignature(ctx.payload);
      ctx._historyLastSnapshot = clonePayload(ctx.payload);
    }
  }

  function discoverContexts() {
    // Prevent stacked duplicate tool panels when the viewer is re-initialized.
    document.querySelectorAll(".fgx-panel[data-geometry-context-key]").forEach((el) => {
      try { el.remove(); } catch (_) {}
    });

    state.contexts.clear();

    const form = document.querySelector('form[data-grading-form="true"]');
    if (!form) return;

    const linkedFields = form.querySelectorAll('input[type="hidden"][data-feature-geometry-field]');
    if (linkedFields.length) {
      const seenTaskUuids = new Set();
      linkedFields.forEach((hiddenField) => {
        const taskUuid = hiddenField.getAttribute("data-feature-geometry-field");
        if (!taskUuid) return;
        if (seenTaskUuids.has(taskUuid)) return;
        seenTaskUuids.add(taskUuid);

        const panel = document.querySelector(`.linked-grading-panel[data-task-uuid="${taskUuid}"]`);
        const sectionEl = panel ? panel.querySelector("[data-features-section]") : null;
        const containerEl = panel ? panel.querySelector("[data-features-container]") : null;
        if (!sectionEl || !containerEl) return;

        const fromField = safeParse(hiddenField.value);
        const fromWindow = window.linkedGradingData?.[taskUuid]?.existingFeatureGeometry || null;
        const annotationContext = window.linkedGradingData?.[taskUuid]?.annotationContext || {};
        wireContext(sectionEl, containerEl, hiddenField, `linked:${taskUuid}`, fromField || fromWindow, annotationContext);
      });
      return;
    }

    const sectionEl = document.getElementById("features-section");
    const containerEl = document.getElementById("features-container");
    const hiddenField = form.querySelector('input[type="hidden"][name="feature_geometry_json"]');
    if (!sectionEl || !containerEl || !hiddenField) return;

    const fromField = safeParse(hiddenField.value);
    const fromWindow = window.existingFeatureGeometry || null;
    const taskUuid = form.querySelector('input[name="task_uuid"]')?.value || window.taskId || "task";
    wireContext(sectionEl, containerEl, hiddenField, `single:${taskUuid}`, fromField || fromWindow, window.annotationContext || {});
  }

  function refreshContextsAndUi() {
    if (!state.contexts.size) return;

    pickActiveContext();
    const ctx = activeContext();
    if (!ctx) {
      state.contexts.forEach((c) => {
        if (c.panelTopEl) c.panelTopEl.style.display = "none";
        if (c.panelBottomEl) c.panelBottomEl.style.display = "none";
      });
      redraw();
      return;
    }

    activateContextViewer(ctx);

    syncFeatureSelection(ctx);
    updatePanelFeatureOptions(ctx);
    updateGridLabel(ctx);
    refreshDiseaseLabel(ctx);
    if (ctx.brushDiameterEl) {
      ctx.brushDiameterEl.value = String(sanitizeBrushDiameter(state.brushDiameterPx));
    }
    if (ctx.brushDiameterValueEl) {
      ctx.brushDiameterValueEl.textContent = `${sanitizeBrushDiameter(state.brushDiameterPx)}px`;
    }
    if (ctx.fillOpacityEl) {
      ctx.fillOpacityEl.value = String(sanitizeFillOpacityPct(Math.round(state.fillOpacity * 100)));
    }
    if (ctx.fillOpacityValueEl) {
      ctx.fillOpacityValueEl.textContent = `${sanitizeFillOpacityPct(Math.round(state.fillOpacity * 100))}%`;
    }
    refreshFeatureDependentButtons(ctx);
    refreshToolbarStates();
    setCanvasPointerMode();

    state.contexts.forEach((c) => {
      if (c.panelTopEl) c.panelTopEl.style.display = c.key === ctx.key ? "flex" : "none";
      if (c.panelBottomEl) c.panelBottomEl.style.display = c.key === ctx.key ? "flex" : "none";
    });

    redraw();
  }

  function activateContextViewer(ctx) {
    if (!ctx || !ctx.viewerRoot || !ctx.main || !ctx.mainImg || !ctx.canvas) return false;
    state.contexts.forEach((candidate) => {
      if (candidate.canvas) {
        candidate.canvas.style.display = candidate === ctx ? "block" : "none";
      }
    });
    state.viewerRoot = ctx.viewerRoot;
    state.main = ctx.main;
    state.mainImg = ctx.mainImg;
    state.canvas = ctx.canvas;
    state.ctx = ctx.canvasContext;
    state.viewerRoot.classList.add("fgx-geometry-active");
    if (state.boxActionsEl && state.boxActionsEl.parentElement !== state.main) {
      state.boxActionsEl.style.display = "none";
      state.main.appendChild(state.boxActionsEl);
    }
    ensureBoxActions();
    setCanvasPointerMode();
    return true;
  }

  function createCanvasOverlayForContext(ctx) {
    const panel = ctx.sectionEl?.closest(".linked-grading-panel");
    // The standard linked grader has one image viewer shared by all disease
    // panels, while the EncounterSet workbench nests a viewer in each panel.
    // Support both layouts instead of aborting linked-editor initialization.
    const viewerRoot = panel?.querySelector(".imggr-viewer-root")
      || document.querySelector(".imggr-viewer-root");
    const main = viewerRoot?.querySelector(".imggr-main");
    const img = main?.querySelector(".imggr-main-img");
    if (!viewerRoot || !main || !img) return false;

    const canvas = document.createElement("canvas");
    canvas.className = "fgx-overlay-canvas";
    canvas.setAttribute("aria-hidden", "true");
    canvas.style.display = "none";
    main.appendChild(canvas);
    ctx.viewerRoot = viewerRoot;
    ctx.main = main;
    ctx.mainImg = img;
    ctx.canvas = canvas;
    ctx.canvasContext = canvas.getContext("2d");

    const withContext = (handler) => (event) => {
      activateContextViewer(ctx);
      handler(event);
    };
    canvas.addEventListener("pointerdown", withContext(handlePointerDown));
    canvas.addEventListener("pointermove", withContext(handlePointerMove));
    canvas.addEventListener("pointerup", withContext(handlePointerUp));
    canvas.addEventListener("pointercancel", withContext(handlePointerUp));
    canvas.addEventListener("pointerleave", withContext(handlePointerUp));
    main.addEventListener("click", withContext(handleMainClickForSelection));
    main.addEventListener("pointerdown", withContext(handleMainPointerDown));
    main.addEventListener("pointerup", withContext(handleMainPointerUp));
    main.addEventListener("pointercancel", withContext(handleMainPointerUp));
    main.addEventListener("pointerleave", withContext(handleMainPointerUp));
    main.addEventListener("pointermove", withContext(handleMainPointerMoveForPanSync));
    main.addEventListener("wheel", withContext(handleMainWheelForPanSync), { passive: true });

    try {
      ctx.imageMutationObserver = new MutationObserver((records) => {
        if (Array.isArray(records) && records.some((r) => r.attributeName === "src")) {
          clearSelectedBox();
          state.drawing = null;
          state.pointDrag = null;
          state.painting = null;
          hideBoxActions();
        }
        if (activeContext() === ctx) redraw();
      });
      ctx.imageMutationObserver.observe(img, {
        attributes: true,
        attributeFilter: ["style", "class", "src"],
      });
    } catch (_) {}

    if (typeof ResizeObserver !== "undefined") {
      try {
        ctx.imageResizeObserver = new ResizeObserver(() => {
          if (activeContext() === ctx) redraw();
        });
        ctx.imageResizeObserver.observe(main);
        ctx.imageResizeObserver.observe(img);
      } catch (_) {}
    }

    return true;
  }

  function createCanvasOverlays() {
    let created = false;
    state.contexts.forEach((ctx) => {
      created = createCanvasOverlayForContext(ctx) || created;
    });
    const ctx = activeContext();
    if (ctx) activateContextViewer(ctx);
    window.addEventListener("keydown", handleKeyDown, { capture: true });
    window.addEventListener("keyup", handleKeyUp, { capture: true });
    window.addEventListener("resize", redraw);
    return created;
  }

  function setupObservers() {
    if (state.observersReady) return;
    const form = document.querySelector('form[data-grading-form="true"]');

    document.addEventListener("change", (event) => {
      const t = event.target;
      if (!t) return;
      if (t.matches('input[type="checkbox"][name^="selected_features"]')) {
        const ctx = activeContext();
        if (ctx) {
          if (t.checked) {
            const nextId = Number(t.value);
            if (!Number.isNaN(nextId)) {
              state.activeFeatureId = nextId;
              ctx.activeFeatureId = nextId;
              clearSelectedBox();
            }
          } else {
            const removedId = Number(t.value);
            ctx.payload.items = (ctx.payload.items || []).filter((item) => item.feature_id !== removedId);
            delete ctx.activeAnnotationByFeature[removedId];
            if (state.activeFeatureId === removedId) {
              state.activeFeatureId = null;
              ctx.activeFeatureId = null;
              state.mode = MODES.PAN;
              clearSelectedBox();
            }
          }
          syncField(ctx);
        }
        queueRefresh();
        return;
      }
      if (t.matches('input[type="radio"][name="label_id"], input[type="radio"][name^="label_id_"]')) {
        window.setTimeout(queueRefresh, 0);
      }
    });

    document.addEventListener("click", (event) => {
      if (event.target?.matches("[data-clear-selection], #clear-impression")) {
        const ctx = activeContext();
        if (ctx) {
          ctx.payload.items = [];
          ctx.activeFeatureId = null;
          state.activeFeatureId = null;
          syncField(ctx);
        }
        window.setTimeout(queueRefresh, 0);
      }
    });

    document.addEventListener("fgw:panel-changed", queueRefresh);
    document.addEventListener("fgw:features-changed", queueRefresh);
    document.addEventListener("gwb:grade-changed", (event) => {
      const ctx = state.contexts.get(`linked:${event.detail?.taskUuid}`);
      if (!ctx) return;
      ctx.payload.items = [];
      ctx.payload.selected_class_id = null;
      ctx.activeFeatureId = null;
      ctx.activeAnnotationByFeature = {};
      ctx.undoStack = [];
      if (activeContext() === ctx) {
        state.activeFeatureId = null;
        state.mode = MODES.PAN;
        setCanvasPointerMode();
      }
      clearSelectedBox();
      syncField(ctx);
      queueRefresh();
    });

    document.querySelectorAll("#linked-grading-carousel, #workbench-panels").forEach((carousel) => {
      carousel.addEventListener("slid.bs.carousel", queueRefresh);
    });

    if (form) {
      form.addEventListener("submit", () => {
        state.contexts.forEach((ctx) => {
          syncField(ctx);
        });
      }, { capture: true });
    }

    state.featuresObservers.forEach((obs) => {
      try { obs.disconnect(); } catch (_) {}
    });
    state.featuresObservers = [];
    state.contexts.forEach((ctx) => {
      if (!ctx.featuresContainerEl && !ctx.sectionEl) return;
      try {
        const obs = new MutationObserver(() => {
          queueRefresh();
        });
        if (ctx.featuresContainerEl) {
          obs.observe(ctx.featuresContainerEl, {
            childList: true,
            subtree: true,
            attributes: true,
            attributeFilter: ["checked", "value", "disabled", "style", "class"],
          });
        }
        if (ctx.sectionEl) {
          obs.observe(ctx.sectionEl, {
            attributes: true,
            attributeFilter: ["style", "class"],
          });
        }
        state.featuresObservers.push(obs);
      } catch (_) {}
    });

    state.observersReady = true;
  }

  function init() {
    ensureStyle();
    discoverContexts();
    if (!state.contexts.size) return;
    pickActiveContext();
    if (!createCanvasOverlays()) return;
    setupObservers();
    queueRefresh();
    redraw();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
