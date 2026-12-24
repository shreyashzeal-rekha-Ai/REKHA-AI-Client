"use strict";

const DEFAULT_FEATURES = [
  "intrusion",
  "crowd",
  "footfall",
  "fire_smoke",
  "tampering",
  "loitering",
];

const state = {
  status: null,
  cameras: [],
  selectedCamera: null,
  features: new Set(["intrusion", "tampering"]),
  allFeatures: [...DEFAULT_FEATURES],
  featuresSource: "fallback",
  zones: [],
  extraZonesProps: {},
  draftPoints: [],
  bgImage: null,
  waitingForStream: false,
  autoSnapTimer: null,
};

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function showBanner(id, message, level = "info") {
  const node = document.getElementById(id);
  if (!message) {
    node.classList.add("hidden");
    return;
  }
  node.className = `banner ${level}`;
  node.textContent = message;
}

function setActiveTab(tabName) {
  document.querySelectorAll(".tab").forEach((btn) => {
    const active = btn.dataset.tab === tabName;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  document.getElementById("tab-alerts").classList.toggle("active", tabName === "alerts");
  document.getElementById("tab-zones").classList.toggle("active", tabName === "zones");
  if (tabName === "zones") {
    drawCanvas();
  }
}

async function fetchStatus() {
  const resp = await fetch("/api/ui/status");
  state.status = await resp.json();
  const badges = document.getElementById("status-badges");
  badges.replaceChildren();

  badges.appendChild(el("span", "badge ok", `Tenant: ${state.status.expected_tenant_id}`));
  badges.appendChild(
    el(
      "span",
      `badge ${state.status.bucket_configured ? "ok" : "warn"}`,
      state.status.bucket_configured ? "S3 Bucket: Ready" : "S3 Bucket: Unset"
    )
  );
  const srcLabel = state.status.discovery ? state.status.discovery.source : "none";
  badges.appendChild(
    el(
      "span",
      `badge ${state.status.camera_api_configured ? "ok" : "warn"}`,
      state.status.camera_api_configured
        ? `Server Cameras: Ready (${srcLabel})`
        : "Server Cameras: Unset"
    )
  );
  if (state.status.token_warning) {
    showBanner("token-warning-banner", state.status.token_warning, "warn");
  } else {
    showBanner("token-warning-banner", "", "info");
  }
  renderDiscoverySummary();
}

async function loadFeatures() {
  try {
    const resp = await fetch("/api/ui/features");
    if (!resp.ok) return;
    const data = await resp.json();
    if (Array.isArray(data.features) && data.features.length) {
      const merged = [...data.features];
      state.features.forEach((f) => {
        if (!merged.includes(f)) merged.push(f);
      });
      state.allFeatures = merged;
      state.featuresSource = data.source || "server";
      renderFeatures();
    }
  } catch (_err) {
    // keep fallback features
  }
}

function renderDiscoverySummary() {
  const node = document.getElementById("discovery-status");
  if (!node || !state.status) return;
  const d = state.status.discovery || {};
  if (!state.status.server_api_configured) {
    node.textContent = "Set SERVER_API_URL in .env to enable automatic route discovery.";
    return;
  }
  const parts = [`source=${d.source || "none"}`];
  if (d.cameras_path) parts.push(`list=${d.cameras_path}`);
  if (d.camera_update_path_template) {
    parts.push(`save=${d.camera_update_method || "PATCH"} ${d.camera_update_path_template}`);
  }
  if (d.snapshot_path_template) parts.push(`snap=${d.snapshot_path_template}`);
  if (d.features_path) parts.push(`features=${d.features_path}`);
  parts.push(d.stream_url_template ? "stream=hls/whep" : "stream=snapshot-poll");
  node.textContent = `Routes: ${parts.join(" · ")}`;
}

async function discoverServerRoutes() {
  showBanner("zones-feedback", "Discovering routes from RekhaAIServer...", "info");
  const resp = await fetch("/api/ui/server/discover", { method: "POST" });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    showBanner("zones-feedback", data.detail || "Route discovery failed.", "error");
    return;
  }
  await fetchStatus();
  await Promise.all([loadFeatures(), loadCameras()]);
  const d = data.discovery || {};
  if (d.cameras_path || d.camera_update_path_template || d.snapshot_path_template) {
    showBanner("zones-feedback", `Discovered routes via ${d.source}.`, "ok");
  } else {
    const checked = (d.checked || []).join(", ") || "none";
    showBanner("zones-feedback", `No matching routes found (checked: ${checked}). ${d.error || ""}`.trim(), "warn");
  }
}

async function loadAlerts() {
  const camFilter = document.getElementById("alert-cam-filter").value.trim();
  const params = new URLSearchParams();
  if (camFilter) params.set("cam_id", camFilter);

  const grid = document.getElementById("alerts-grid");
  grid.replaceChildren();

  let data;
  try {
    const resp = await fetch(`/api/ui/alerts?${params.toString()}`);
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({ detail: resp.statusText }));
      showBanner("alerts-banner", err.detail || "Failed to load alerts", "error");
      return;
    }
    data = await resp.json();
  } catch (err) {
    showBanner("alerts-banner", `Network error: ${err.message}`, "error");
    return;
  }

  if (!data.alerts.length) {
    const msg = state.status && state.status.bucket_configured
      ? "No processed alerts yet. Click 'Poll Bucket Now' to check for new .json commit markers."
      : "No alerts yet. Set BUCKET_NAME (read-only S3/MinIO/GCS creds) or USE_SERVER_API_SHORTCUT=true in .env.";
    showBanner("alerts-banner", msg, "info");
    return;
  }

  showBanner("alerts-banner", `Showing ${data.count} alert(s) from ${data.source}.`, "ok");

  data.alerts.forEach((record) => {
    const alert = record.alert || record;
    const media = record.media_urls || {};
    const card = el("article", "alert-card");

    const snapUrl = media.snapshot_url || alert.snapshot_url || null;
    if (snapUrl) {
      const img = el("img", "alert-thumb");
      img.src = snapUrl;
      img.alt = alert.alert_id || "Alert snapshot";
      card.appendChild(img);
    } else {
      card.appendChild(el("div", "alert-thumb placeholder", "No snapshot attached"));
    }

    const body = el("div", "alert-body");
    body.appendChild(
      el("div", "alert-title", `${alert.cam_id || "camera"} — ${alert.event_type || alert.feature || alert.alert_id || "alert"}`)
    );
    body.appendChild(el("div", "alert-meta", `ID: ${alert.alert_id || "n/a"}`));
    if (alert.timestamp || alert.created_at) {
      body.appendChild(el("div", "alert-meta", `Time: ${alert.timestamp || alert.created_at}`));
    }
    card.appendChild(body);
    card.addEventListener("click", () => openAlertModal(record));
    grid.appendChild(card);
  });
}

function openAlertModal(record) {
  const alert = record.alert || record;
  const media = record.media_urls || {};
  document.getElementById("modal-title").textContent =
    `${alert.cam_id || "camera"} — ${alert.alert_id || "Alert Detail"}`;
  const body = document.getElementById("modal-body");
  body.replaceChildren();

  const snapUrl = media.snapshot_url || alert.snapshot_url;
  if (snapUrl) {
    const img = el("img");
    img.src = snapUrl;
    img.alt = "Alert snapshot";
    body.appendChild(img);
  }
  const clipUrl = media.clip_url || alert.clip_url;
  if (clipUrl) {
    const video = el("video");
    video.src = clipUrl;
    video.controls = true;
    body.appendChild(video);
  }
  body.appendChild(el("pre", "", JSON.stringify(record, null, 2)));
  document.getElementById("alert-modal").classList.remove("hidden");
}

async function pollBucketNow() {
  showBanner("alerts-banner", "Polling bucket for new .json commit markers...", "info");
  const resp = await fetch("/api/ui/alerts/poll", { method: "POST" });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    showBanner("alerts-banner", data.detail || "Bucket poll failed", "error");
    return;
  }
  showBanner("alerts-banner", `Poll complete: ${data.processed} new alert(s) processed.`, "ok");
  await loadAlerts();
}

async function loadCameras() {
  const list = document.getElementById("camera-list");
  list.replaceChildren();

  let data;
  try {
    const resp = await fetch("/api/ui/cameras");
    data = await resp.json();
    if (!resp.ok) {
      list.appendChild(el("p", "hint", data.detail || "Failed to load cameras"));
      return;
    }
  } catch (err) {
    list.appendChild(el("p", "hint", `Error: ${err.message}`));
    return;
  }

  state.cameras = data.cameras || [];
  if (!data.configured) {
    list.appendChild(
      el(
        "p",
        "hint",
        "Server camera route not configured yet. Enter a Camera ID below and upload a local snapshot to design zones offline."
      )
    );
    return;
  }
  if (!state.cameras.length) {
    list.appendChild(el("p", "hint", "No cameras returned by RekhaAIServer."));
    return;
  }

  state.cameras.forEach((cam) => {
    const sameSelected =
      state.selectedCamera &&
      state.selectedCamera.cam_id === cam.cam_id &&
      (state.selectedCamera.device_id || "") === (cam.device_id || "");
    const btn = el("button", `cam-item ${sameSelected ? "active" : ""}`);
    btn.appendChild(el("strong", "", cam.cam_id));
    const devPart = cam.device_id ? `${cam.device_id} · ` : "";
    btn.appendChild(
      el("span", "cam-item-sub", `${devPart}${cam.mode || "relay"} · ${cam.fps_target || 5} fps · v${cam.config_version || 1}`)
    );
    btn.addEventListener("click", () => selectCamera(cam));
    list.appendChild(btn);
  });
}

function selectCamera(cam) {
  state.selectedCamera = cam;
  document.getElementById("cam-id-input").value = cam.cam_id || "";
  document.getElementById("cam-device-id-input").value = cam.device_id || "";
  document.getElementById("cam-mode-select").value = cam.mode || "relay";
  document.getElementById("cam-fps-input").value = Math.max(1, Math.min(30, cam.fps_target || 5));
  document.getElementById("cam-active-check").checked = cam.active !== false;

  const feats = Array.isArray(cam.enabled_features) ? cam.enabled_features : [];
  feats.forEach((f) => {
    if (!state.allFeatures.includes(f)) state.allFeatures.push(f);
  });
  state.features = new Set(feats);
  renderFeatures();

  const rawZonesObj = cam.zones_json && typeof cam.zones_json === "object" ? cam.zones_json : {};
  const extras = {};
  Object.keys(rawZonesObj).forEach((k) => {
    if (k !== "zones") extras[k] = rawZonesObj[k];
  });
  state.extraZonesProps = extras;
  state.zones = Array.isArray(rawZonesObj.zones) ? rawZonesObj.zones.map((item) => ({ ...item })) : [];
  state.draftPoints = [];
  state.waitingForStream = false;
  renderZonesList();
  drawCanvas();
  syncJsonOutput();

  const streamRow = document.getElementById("stream-url-row");
  if (cam.preview_stream_url) {
    streamRow.classList.remove("hidden");
    streamRow.textContent = `Server/MediaMTX stream URL: ${cam.preview_stream_url}`;
  } else {
    streamRow.classList.remove("hidden");
    streamRow.textContent = "Preview mode: snapshot polling (no stream_url_template advertised yet).";
  }

  loadCameras();
  if (state.status && state.status.snapshot_proxy_configured) {
    fetchServerSnapshot();
  }
}

function renderFeatures() {
  const box = document.getElementById("features-box");
  box.replaceChildren();
  state.allFeatures.forEach((feat) => {
    const label = el("label", "feature-chip");
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = state.features.has(feat);
    cb.addEventListener("change", () => {
      if (cb.checked) state.features.add(feat);
      else state.features.delete(feat);
      syncJsonOutput();
    });
    label.appendChild(cb);
    label.appendChild(el("span", "", feat));
    box.appendChild(label);
  });

  const zoneSelect = document.getElementById("zone-type-select");
  if (zoneSelect) {
    const previous = zoneSelect.value || "intrusion";
    const options = state.allFeatures.length
      ? state.allFeatures
      : ["intrusion", "loitering", "crowd", "footfall", "fire_smoke"];
    zoneSelect.replaceChildren();
    options.forEach((feat) => {
      const opt = el("option", "", feat);
      opt.value = feat;
      zoneSelect.appendChild(opt);
    });
    zoneSelect.value = options.includes(previous) ? previous : options[0];
  }
}

function renderZonesList() {
  const container = document.getElementById("zones-list");
  container.replaceChildren();
  state.zones.forEach((zone, idx) => {
    const pill = el("div", "zone-pill");
    pill.appendChild(el("span", "", `${zone.name} (${zone.type}, ${zone.points.length} pts)`));
    const del = el("button", "", "×");
    del.title = "Delete zone";
    del.addEventListener("click", () => {
      state.zones.splice(idx, 1);
      renderZonesList();
      drawCanvas();
      syncJsonOutput();
    });
    pill.appendChild(del);
    container.appendChild(pill);
  });
}

function buildPayload() {
  return {
    enabled_features: Array.from(state.features),
    zones_json: {
      ...state.extraZonesProps,
      zones: state.zones,
    },
    mode: document.getElementById("cam-mode-select").value,
    fps_target: Math.max(1, Math.min(30, Number(document.getElementById("cam-fps-input").value) || 5)),
    active: document.getElementById("cam-active-check").checked,
  };
}

function syncJsonOutput() {
  document.getElementById("config-json-output").value = JSON.stringify(buildPayload(), null, 2);
}

function drawCanvas() {
  const canvas = document.getElementById("zone-canvas");
  const ctx = canvas.getContext("2d");
  const w = canvas.width;
  const h = canvas.height;
  ctx.clearRect(0, 0, w, h);

  if (state.bgImage) {
    ctx.drawImage(state.bgImage, 0, 0, w, h);
  } else {
    ctx.fillStyle = "#0b0e14";
    ctx.fillRect(0, 0, w, h);
    ctx.strokeStyle = "#1f2636";
    ctx.lineWidth = 1;
    for (let x = 0; x < w; x += 60) {
      ctx.beginPath();
      ctx.moveTo(x, 0);
      ctx.lineTo(x, h);
      ctx.stroke();
    }
    for (let y = 0; y < h; y += 60) {
      ctx.beginPath();
      ctx.moveTo(0, y);
      ctx.lineTo(w, y);
      ctx.stroke();
    }
    ctx.fillStyle = "#7a859e";
    ctx.font = "15px sans-serif";
    const placeholderText = state.waitingForStream
      ? "Waiting for stream… (camera is offline or still connecting)"
      : "Load a local snapshot or click 'Fetch Server Snapshot' to preview the camera frame.";
    ctx.fillText(placeholderText, 24, h / 2);
  }

  // Existing saved polygons
  state.zones.forEach((zone) => {
    if (!zone.points || zone.points.length < 3) return;
    ctx.beginPath();
    zone.points.forEach((p, idx) => {
      const x = p.x * w;
      const y = p.y * h;
      if (idx === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.closePath();
    ctx.fillStyle = "rgba(76, 141, 255, 0.24)";
    ctx.strokeStyle = "#649dff";
    ctx.lineWidth = 2;
    ctx.fill();
    ctx.stroke();

    ctx.fillStyle = "#fff";
    ctx.font = "bold 13px sans-serif";
    ctx.fillText(`${zone.name} [${zone.type}]`, zone.points[0].x * w + 6, zone.points[0].y * h + 18);
  });

  // In-progress draft polygon
  if (state.draftPoints.length > 0) {
    ctx.beginPath();
    state.draftPoints.forEach((p, idx) => {
      const x = p.x * w;
      const y = p.y * h;
      if (idx === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = "#f1c40f";
    ctx.lineWidth = 2;
    ctx.stroke();
    state.draftPoints.forEach((p) => {
      ctx.beginPath();
      ctx.arc(p.x * w, p.y * h, 4.5, 0, Math.PI * 2);
      ctx.fillStyle = "#f1c40f";
      ctx.fill();
    });
  }
}

function finishDraftZone() {
  if (state.draftPoints.length < 3) {
    showBanner("zones-feedback", "Add at least 3 points before finishing a zone polygon.", "warn");
    return;
  }
  const idx = state.zones.length + 1;
  const name = document.getElementById("zone-name-input").value.trim() || `zone_${idx}`;
  const type = document.getElementById("zone-type-select").value;
  state.zones.push({
    id: `zone_${Date.now()}`,
    name,
    type,
    points: state.draftPoints.map((p) => ({
      x: Number(p.x.toFixed(4)),
      y: Number(p.y.toFixed(4)),
    })),
  });
  state.draftPoints = [];
  document.getElementById("zone-name-input").value = "";
  showBanner("zones-feedback", `Added zone '${name}'.`, "ok");
  renderZonesList();
  drawCanvas();
  syncJsonOutput();
}

async function fetchServerSnapshot() {
  const camId = document.getElementById("cam-id-input").value.trim();
  if (!camId) {
    showBanner("zones-feedback", "Select a camera or enter a Camera ID first.", "warn");
    return "fatal";
  }
  const deviceId = document.getElementById("cam-device-id-input").value.trim();
  const streamPath = state.selectedCamera ? (state.selectedCamera.stream_path || "") : "";
  const params = new URLSearchParams({ stream_path: streamPath, _: String(Date.now()) });
  if (deviceId) params.set("device_id", deviceId);
  const url = `/api/ui/cameras/${encodeURIComponent(camId)}/snapshot?${params.toString()}`;
  const resp = await fetch(url);
  if (resp.status === 503) {
    const err = await resp.json().catch(() => ({}));
    if (err.status === "waiting_for_stream") {
      state.waitingForStream = true;
      drawCanvas();
      showBanner(
        "zones-feedback",
        `Waiting for stream for ${camId} (camera offline or connecting).`,
        "info"
      );
      return "waiting";
    }
    showBanner("zones-feedback", err.detail || "Snapshot route not configured.", "warn");
    return "fatal";
  }
  if (!resp.ok) {
    const err = await resp.json().catch(() => ({ detail: resp.statusText }));
    showBanner("zones-feedback", err.detail || "Unable to fetch snapshot from server.", "warn");
    return "fatal";
  }
  state.waitingForStream = false;
  const snapSource = resp.headers.get("X-Snapshot-Source");
  const blob = await resp.blob();
  const objUrl = URL.createObjectURL(blob);
  const img = new Image();
  img.onload = () => {
    state.bgImage = img;
    drawCanvas();
    URL.revokeObjectURL(objUrl);
    const srcNote = snapSource ? ` (source: ${snapSource})` : "";
    showBanner("zones-feedback", `Loaded server snapshot for ${camId}${srcNote}.`, "ok");
  };
  img.src = objUrl;
  return "ok";
}

function stopAutoSnapshot() {
  if (state.autoSnapTimer) {
    clearInterval(state.autoSnapTimer);
    state.autoSnapTimer = null;
  }
  document.getElementById("btn-toggle-autosnap").textContent = "Auto Snapshot: Off";
}

async function toggleAutoSnapshot() {
  if (state.autoSnapTimer) {
    stopAutoSnapshot();
    return;
  }
  const result = await fetchServerSnapshot();
  if (result === "fatal") return;
  let inFlight = false;
  document.getElementById("btn-toggle-autosnap").textContent = "Auto Snapshot: On (2s)";
  state.autoSnapTimer = setInterval(async () => {
    if (inFlight) return;
    inFlight = true;
    try {
      const res = await fetchServerSnapshot();
      if (res === "fatal") stopAutoSnapshot();
    } finally {
      inFlight = false;
    }
  }, 2000);
}

async function saveToServer() {
  const camId = document.getElementById("cam-id-input").value.trim();
  if (!camId) {
    showBanner("zones-feedback", "Enter a Camera ID before saving.", "warn");
    return;
  }
  let payload;
  try {
    payload = JSON.parse(document.getElementById("config-json-output").value);
  } catch (err) {
    showBanner("zones-feedback", `Invalid JSON: ${err.message}`, "error");
    return;
  }
  // Never send null values for optional fields (server returns 422)
  const cleaned = {};
  Object.keys(payload).forEach((k) => {
    if (payload[k] !== null && payload[k] !== undefined) cleaned[k] = payload[k];
  });
  if (!Object.keys(cleaned).length) {
    showBanner("zones-feedback", "Config payload cannot be empty (server returns 422).", "warn");
    return;
  }
  const deviceId = document.getElementById("cam-device-id-input").value.trim();
  const streamPath = state.selectedCamera ? (state.selectedCamera.stream_path || "") : "";
  const params = new URLSearchParams({ stream_path: streamPath });
  if (deviceId) params.set("device_id", deviceId);
  const resp = await fetch(
    `/api/ui/cameras/${encodeURIComponent(camId)}/config?${params.toString()}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(cleaned),
    }
  );
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    showBanner("zones-feedback", data.detail || "Failed to save config to RekhaAIServer.", "warn");
    return;
  }
  showBanner("zones-feedback", `Saved config for ${camId} to RekhaAIServer. Edge will pick it up on next heartbeat.`, "ok");
}

function wireEvents() {
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => setActiveTab(btn.dataset.tab));
  });
  document.getElementById("btn-refresh-alerts").addEventListener("click", loadAlerts);
  document.getElementById("btn-poll-s3").addEventListener("click", pollBucketNow);
  document.getElementById("alert-cam-filter").addEventListener("change", loadAlerts);
  document.getElementById("btn-close-modal").addEventListener("click", () => {
    document.getElementById("alert-modal").classList.add("hidden");
  });

  document.getElementById("btn-discover-routes").addEventListener("click", discoverServerRoutes);
  document.getElementById("btn-reload-cameras").addEventListener("click", loadCameras);
  document.getElementById("cam-mode-select").addEventListener("change", syncJsonOutput);
  document.getElementById("cam-fps-input").addEventListener("change", syncJsonOutput);
  document.getElementById("cam-active-check").addEventListener("change", syncJsonOutput);

  document.getElementById("btn-add-feature").addEventListener("click", () => {
    const input = document.getElementById("custom-feature-input");
    const tag = input.value.trim().toLowerCase().replace(/\s+/g, "_");
    if (!tag) return;
    if (!state.allFeatures.includes(tag)) state.allFeatures.push(tag);
    state.features.add(tag);
    input.value = "";
    renderFeatures();
    syncJsonOutput();
  });

  document.getElementById("snapshot-file-input").addEventListener("change", (ev) => {
    const file = ev.target.files && ev.target.files[0];
    if (!file) return;
    const objUrl = URL.createObjectURL(file);
    const img = new Image();
    img.onload = () => {
      state.bgImage = img;
      drawCanvas();
      URL.revokeObjectURL(objUrl);
      showBanner("zones-feedback", `Loaded local snapshot '${file.name}'.`, "ok");
    };
    img.src = objUrl;
  });

  document.getElementById("btn-fetch-snapshot").addEventListener("click", fetchServerSnapshot);
  document.getElementById("btn-toggle-autosnap").addEventListener("click", toggleAutoSnapshot);

  const canvas = document.getElementById("zone-canvas");
  canvas.addEventListener("click", (ev) => {
    if (ev.detail > 1) return;
    const rect = canvas.getBoundingClientRect();
    const x = (ev.clientX - rect.left) / rect.width;
    const y = (ev.clientY - rect.top) / rect.height;
    state.draftPoints.push({ x: Math.max(0, Math.min(1, x)), y: Math.max(0, Math.min(1, y)) });
    drawCanvas();
  });
  canvas.addEventListener("dblclick", finishDraftZone);

  document.getElementById("btn-close-zone").addEventListener("click", finishDraftZone);
  document.getElementById("btn-undo-point").addEventListener("click", () => {
    state.draftPoints.pop();
    drawCanvas();
  });
  document.getElementById("btn-clear-zones").addEventListener("click", () => {
    state.zones = [];
    state.draftPoints = [];
    renderZonesList();
    drawCanvas();
    syncJsonOutput();
  });

  document.getElementById("btn-copy-json").addEventListener("click", async () => {
    const text = document.getElementById("config-json-output").value;
    await navigator.clipboard.writeText(text);
    showBanner("zones-feedback", "Copied config JSON to clipboard.", "ok");
  });
  document.getElementById("btn-download-json").addEventListener("click", () => {
    const camId = document.getElementById("cam-id-input").value.trim() || "camera";
    const blob = new Blob([document.getElementById("config-json-output").value], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `${camId}_zones_features.json`;
    a.click();
    URL.revokeObjectURL(a.href);
  });
  document.getElementById("btn-save-server").addEventListener("click", saveToServer);
}

async function init() {
  wireEvents();
  renderFeatures();
  renderZonesList();
  drawCanvas();
  syncJsonOutput();
  await fetchStatus();
  await Promise.all([loadAlerts(), loadFeatures(), loadCameras()]);
}

init();
