const map = L.map("map", { preferCanvas: true, zoomControl: true }).setView(
  [20, 0],
  2,
);
L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 19,
  attribution:
    '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
}).addTo(map);

const elements = {
  bucketName: document.querySelector("#bucket-name"),
  level: document.querySelector("#level-select"),
  fit: document.querySelector("#fit-button"),
  source: document.querySelector("#source-badge"),
  mode: document.querySelector("#mode-badge"),
  status: document.querySelector("#status"),
  levelSummaryTitle: document.querySelector("#level-summary-title"),
  levelSummaryList: document.querySelector("#level-summary-list"),
  details: document.querySelector("#details"),
  detailsTitle: document.querySelector("#details-title"),
  detailsList: document.querySelector("#details-list"),
  tilePreview: document.querySelector("#tile-preview"),
  tileImage: document.querySelector("#tile-image"),
  tileImageStatus: document.querySelector("#tile-image-status"),
  closeDetails: document.querySelector("#close-details"),
  gcsLink: document.querySelector("#gcs-link"),
};

const state = {
  metadata: null,
  level: null,
  extent: null,
  keep: null,
  retainedTiles: null,
  details: null,
  selectedTile: null,
  selectedTileBaseStyle: null,
  requestId: 0,
  timer: null,
};

const detailStyle = {
  bubblingMouseEvents: false,
  color: "#0d5c4c",
  fillColor: "#157f68",
  fillOpacity: 0.16,
  opacity: 1,
  weight: 1,
};

const selectedTileStyle = {
  color: "#17211b",
  fillColor: "#e7a43b",
  fillOpacity: 0.33,
  opacity: 1,
  weight: 3,
};

const extentStyle = {
  fillColor: "#e7a43b",
  fillOpacity: 0.33,
  opacity: 0.9,
};

const cleanupCandidateStyle = {
  bubblingMouseEvents: false,
  color: "#9f3028",
  fillColor: "#d95b4f",
  fillOpacity: 0.28,
  opacity: 1,
  weight: 1,
};

const cleanupExtentStyle = {
  color: "#9f3028",
  fillColor: "#d95b4f",
  fillOpacity: 0.3,
  opacity: 0.9,
  weight: 2,
};

const keepExtentStyle = {
  color: "#0d5c4c",
  fillColor: "#35a37f",
  fillOpacity: 0.14,
  opacity: 1,
  weight: 3,
};

const retainedTileStyle = {
  bubblingMouseEvents: false,
  color: "#0d5c4c",
  fillColor: "#35a37f",
  fillOpacity: 0.18,
  opacity: 1,
  weight: 1,
};

function cleanupMode() {
  return state.metadata?.mode === "cleanup";
}

function activeDetailStyle() {
  return cleanupMode() ? cleanupCandidateStyle : detailStyle;
}

function setStatus(message, isError = false) {
  elements.status.textContent = message;
  elements.status.dataset.error = String(isError);
}

function selectedLevelMetadata() {
  return state.metadata.levels.find((item) => item.level === state.level);
}

function detailThreshold() {
  return Math.max(0, state.level - 3);
}

function clearLayer(layer) {
  if (layer) map.removeLayer(layer);
}

async function fetchJson(url) {
  const response = await fetch(url);
  const payload = await response.json();
  if (!response.ok)
    throw new Error(payload.error || `Request failed (${response.status})`);
  return payload;
}

async function loadMetadata() {
  try {
    state.metadata = await fetchJson("/api/metadata");
    document.body.dataset.mode = state.metadata.mode;
    elements.source.textContent =
      state.metadata.mode === "cleanup" ? "Cleanup plan" : "Inventory";
    elements.bucketName.textContent = state.metadata.summary.bucket;
    elements.bucketName.title = state.metadata.summary.bucket;
    for (const level of state.metadata.levels) {
      const option = document.createElement("option");
      option.value = String(level.level);
      option.textContent = `${level.level}  ·  ${level.tile_count.toLocaleString()} tiles`;
      elements.level.append(option);
    }
    state.level = state.metadata.levels.at(-1).level;
    elements.level.value = String(state.level);
    elements.level.disabled = false;
    await selectLevel(true);
  } catch (error) {
    setStatus(error.message, true);
    elements.mode.textContent = "Error";
  }
}

async function selectLevel(fit) {
  state.level = Number(elements.level.value);
  renderLevelSummary();
  state.requestId += 1;
  clearSelection();
  clearLayer(state.extent);
  clearLayer(state.keep);
  clearLayer(state.retainedTiles);
  clearLayer(state.details);
  state.extent = null;
  state.keep = null;
  state.retainedTiles = null;
  state.details = null;
  closeDetails();
  const metadata = selectedLevelMetadata();
  setStatus(`${metadata.tile_count.toLocaleString()} tiles`);

  if (cleanupMode()) {
    try {
      const [keepGeojson, candidateGeojson] = await Promise.all([
        fetchJson("/api/cleanup/keep-extent"),
        fetchJson("/api/cleanup/candidate-extent"),
      ]);
      state.keep = L.geoJSON(keepGeojson, { style: keepExtentStyle }).addTo(map);
      state.extent = L.geoJSON(candidateGeojson, {
        style: cleanupExtentStyle,
      }).addTo(map);
      if (fit) {
        const bounds = state.keep.getBounds().extend(state.extent.getBounds());
        if (bounds.isValid()) map.fitBounds(bounds, { padding: [30, 30] });
      }
    } catch (error) {
      setStatus(error.message, true);
    }
    refreshLayers();
    return;
  }

  if (metadata.has_extent) {
    try {
      const geojson = await fetchJson(`/api/levels/${state.level}/extent`);
      state.extent = L.geoJSON(geojson, { style: extentStyle });
      if (fit && state.extent.getBounds().isValid())
        map.fitBounds(state.extent.getBounds(), { padding: [30, 30] });
    } catch (error) {
      setStatus(error.message, true);
    }
  } else if (fit && metadata.bounds) {
    const southwest = L.CRS.EPSG3857.unproject(
      L.point(metadata.bounds[0], metadata.bounds[1]),
    );
    const northeast = L.CRS.EPSG3857.unproject(
      L.point(metadata.bounds[2], metadata.bounds[3]),
    );
    map.fitBounds(L.latLngBounds(southwest, northeast), { padding: [30, 30] });
  }
  refreshLayers();
}

function renderLevelSummary() {
  const summary = cleanupMode()
    ? {
        ...state.metadata.summary.summary,
        boundary_rule: state.metadata.summary.boundary_rule,
        plan_id: state.metadata.summary.plan_id,
      }
    : state.metadata.summary?.levels_summary?.find(
        (item) => item.level === state.level,
      );
  const values = summary || selectedLevelMetadata();
  elements.levelSummaryTitle.textContent = `Level ${state.level}`;
  elements.levelSummaryList.replaceChildren();

  for (const [key, value] of Object.entries(values)) {
    const term = document.createElement("dt");
    term.textContent = key.replace(/_bytes$/, "").replaceAll("_", " ");
    const detail = document.createElement("dd");
    detail.textContent = formatSummaryValue(key, value);
    elements.levelSummaryList.append(term, detail);
  }
}

function formatSummaryValue(key, value) {
  if (value === null || value === undefined) return "Not available";
  if (key.endsWith("size_bytes") && typeof value === "number") return formatSize(value);
  if (typeof value === "number") return value.toLocaleString();
  if (key.includes("date")) {
    const date = new Date(value);
    if (!Number.isNaN(date.valueOf())) return date.toLocaleString();
  }
  return String(value);
}

function formatSize(bytes) {
  const units = ["Bytes", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB"];
  let size = bytes;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  if (unit === 0) return `${size.toLocaleString()} ${size === 1 ? "Byte" : "Bytes"}`;
  return `${size.toLocaleString(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} ${units[unit]}`;
}

function refreshLayers() {
  if (state.level === null) return;
  window.clearTimeout(state.timer);
  if (map.getZoom() < detailThreshold()) {
    state.requestId += 1;
    clearLayer(state.details);
    clearLayer(state.retainedTiles);
    state.details = null;
    state.retainedTiles = null;
    if (state.extent && !map.hasLayer(state.extent)) state.extent.addTo(map);
    if (state.keep && !map.hasLayer(state.keep)) state.keep.addTo(map);
    elements.mode.textContent = cleanupMode() ? "Review" : "Extent";
    setStatus(
      state.extent
        ? `${selectedLevelMetadata().tile_count.toLocaleString()} tiles`
        : "Extent unavailable",
      !state.extent,
    );
    return;
  }
  elements.mode.textContent = "Tiles";
  state.timer = window.setTimeout(loadVisibleTiles, 160);
}

async function loadVisibleTiles() {
  const requestId = ++state.requestId;
  const bounds = map.getBounds();
  const southwest = L.CRS.EPSG3857.project(bounds.getSouthWest());
  const northeast = L.CRS.EPSG3857.project(bounds.getNorthEast());
  const bbox = [southwest.x, southwest.y, northeast.x, northeast.y].join(",");
  setStatus("Loading visible tiles");
  try {
    const cleanupRequests = cleanupMode()
      ? Promise.all([
          fetchJson(`/api/cleanup/candidates?bbox=${bbox}`),
          state.metadata.has_retained_tiles
            ? fetchJson(`/api/cleanup/retained-tiles?bbox=${bbox}`)
            : Promise.resolve({ features: [], truncated: false }),
        ])
      : Promise.all([fetchJson(`/api/levels/${state.level}/tiles?bbox=${bbox}`), null]);
    const [geojson, retainedGeojson] = await cleanupRequests;
    if (requestId !== state.requestId) return;
    if (geojson.truncated || retainedGeojson?.truncated) {
      clearSelection();
      clearLayer(state.details);
      clearLayer(state.retainedTiles);
      state.details = null;
      state.retainedTiles = null;
      if (state.extent && !map.hasLayer(state.extent)) state.extent.addTo(map);
      if (state.keep && !map.hasLayer(state.keep)) state.keep.addTo(map);
      elements.mode.textContent = cleanupMode() ? "Review" : "Extent";
      setStatus("More than 5,000 tiles · zoom in", true);
      return;
    }
    clearSelection();
    clearLayer(state.details);
    clearLayer(state.retainedTiles);
    if (!cleanupMode()) clearLayer(state.extent);
    if (retainedGeojson) {
      state.retainedTiles = L.geoJSON(retainedGeojson, {
        style: retainedTileStyle,
        onEachFeature(feature, layer) {
          layer.on("click", () =>
            openDetails(feature.properties, layer, retainedTileStyle),
          );
        },
      }).addTo(map);
    }
    state.details = L.geoJSON(geojson, {
      style: activeDetailStyle(),
      onEachFeature(feature, layer) {
        layer.on("click", () =>
          openDetails(feature.properties, layer, activeDetailStyle()),
        );
      },
    }).addTo(map);
    const visibleTileCount =
      geojson.features.length + (retainedGeojson?.features.length || 0);
    setStatus(`${visibleTileCount.toLocaleString()} visible tiles`);
  } catch (error) {
    if (requestId === state.requestId) setStatus(error.message, true);
  }
}

function openDetails(properties, layer, baseStyle) {
  clearSelection();
  state.selectedTile = layer;
  state.selectedTileBaseStyle = baseStyle;
  layer.setStyle(selectedTileStyle);
  layer.bringToFront();
  const fields = [
    ["Level", properties.level],
    ["Column", properties.column],
    ["Row", properties.row],
    ["Blob", properties.blob_name],
    ["Generation", properties.generation || "Not available"],
    ["Size", formatSummaryValue("size_bytes", properties.size_bytes)],
    ["Created", properties.date_created || "Not available"],
    ["Modified", properties.date_last_modified || "Not available"],
    ["Bucket", properties.bucket],
    ["Prefix", properties.prefix || "(none)"],
    ["Layout", properties.layout],
  ];
  elements.detailsList.replaceChildren();
  for (const [label, value] of fields) {
    const term = document.createElement("dt");
    term.textContent = label;
    const detail = document.createElement("dd");
    detail.textContent = String(value);
    elements.detailsList.append(term, detail);
  }
  elements.detailsTitle.textContent = `${properties.level}/${properties.column}/${properties.row}`;
  loadTileImage(properties);
  elements.gcsLink.href = properties.gcs_url;
  elements.gcsLink.hidden = false;
  elements.details.dataset.open = "true";
}

function loadTileImage(properties) {
  elements.tilePreview.dataset.loaded = "false";
  elements.tileImageStatus.textContent = "Loading image";
  elements.tileImage.alt = `Tile ${properties.level}/${properties.column}/${properties.row}`;
  elements.tileImage.onload = () => {
    elements.tilePreview.dataset.loaded = "true";
  };
  elements.tileImage.onerror = () => {
    elements.tilePreview.dataset.loaded = "false";
    elements.tileImageStatus.textContent = "Image is not publicly accessible";
  };
  elements.tileImage.src = properties.image_url;
}

function closeDetails() {
  clearSelection();
  elements.tileImage.removeAttribute("src");
  elements.tileImage.onload = null;
  elements.tileImage.onerror = null;
  elements.details.dataset.open = "false";
}

function clearSelection() {
  if (!state.selectedTile) return;
  state.selectedTile.setStyle(state.selectedTileBaseStyle);
  state.selectedTile = null;
  state.selectedTileBaseStyle = null;
}

elements.level.addEventListener("change", () => selectLevel(true));
elements.fit.addEventListener("click", () => selectLevel(true));
elements.closeDetails.addEventListener("click", closeDetails);
map.on("moveend zoomend", refreshLayers);
map.on("click", closeDetails);

loadMetadata();
