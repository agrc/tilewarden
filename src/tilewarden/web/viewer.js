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
  details: null,
  selectedTile: null,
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
  clearLayer(state.details);
  state.extent = null;
  state.details = null;
  closeDetails();
  const metadata = selectedLevelMetadata();
  setStatus(`${metadata.tile_count.toLocaleString()} tiles`);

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
  const summary = state.metadata.summary?.levels_summary?.find(
    (item) => item.level === state.level,
  );
  const values = summary || selectedLevelMetadata();
  elements.levelSummaryTitle.textContent = `Level ${state.level}`;
  elements.levelSummaryList.replaceChildren();

  for (const [key, value] of Object.entries(values)) {
    const term = document.createElement("dt");
    term.textContent = key.replaceAll("_", " ");
    const detail = document.createElement("dd");
    detail.textContent = formatSummaryValue(key, value);
    elements.levelSummaryList.append(term, detail);
  }
}

function formatSummaryValue(key, value) {
  if (value === null || value === undefined) return "Not available";
  if (typeof value === "number") return value.toLocaleString();
  if (key.includes("date")) {
    const date = new Date(value);
    if (!Number.isNaN(date.valueOf())) return date.toLocaleString();
  }
  return String(value);
}

function refreshLayers() {
  if (state.level === null) return;
  window.clearTimeout(state.timer);
  if (map.getZoom() < detailThreshold()) {
    state.requestId += 1;
    clearLayer(state.details);
    state.details = null;
    if (state.extent && !map.hasLayer(state.extent)) state.extent.addTo(map);
    elements.mode.textContent = "Extent";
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
    const geojson = await fetchJson(
      `/api/levels/${state.level}/tiles?bbox=${bbox}`,
    );
    if (requestId !== state.requestId) return;
    if (geojson.truncated) {
      clearSelection();
      clearLayer(state.details);
      state.details = null;
      if (state.extent && !map.hasLayer(state.extent)) state.extent.addTo(map);
      elements.mode.textContent = "Extent";
      setStatus("More than 5,000 tiles · zoom in", true);
      return;
    }
    clearSelection();
    clearLayer(state.details);
    clearLayer(state.extent);
    state.details = L.geoJSON(geojson, {
      style: detailStyle,
      onEachFeature(feature, layer) {
        layer.on("click", () => openDetails(feature.properties, layer));
      },
    }).addTo(map);
    setStatus(`${geojson.features.length.toLocaleString()} visible tiles`);
  } catch (error) {
    if (requestId === state.requestId) setStatus(error.message, true);
  }
}

function openDetails(properties, layer) {
  clearSelection();
  state.selectedTile = layer;
  layer.setStyle(selectedTileStyle);
  layer.bringToFront();
  const fields = [
    ["Level", properties.level],
    ["Column", properties.column],
    ["Row", properties.row],
    ["Blob", properties.blob_name],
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
  state.selectedTile.setStyle(detailStyle);
  state.selectedTile = null;
}

elements.level.addEventListener("change", () => selectLevel(true));
elements.fit.addEventListener("click", () => selectLevel(true));
elements.closeDetails.addEventListener("click", closeDetails);
map.on("moveend zoomend", refreshLayers);
map.on("click", closeDetails);

loadMetadata();
