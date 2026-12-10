const API_BASE = "";

const btnAuto = document.getElementById("btnAuto");
const btnManual = document.getElementById("btnManual");
const manualControls = document.getElementById("manualControls");
const pwmSlider = document.getElementById("pwmSlider");
const sliderLabel = document.getElementById("sliderLabel");
const btnApplyManual = document.getElementById("btnApplyManual");
const solarSlider = document.getElementById("solarSlider");
const solarLabel = document.getElementById("solarLabel");
const cvForm = document.getElementById("cvForm");
const historyChart = document.getElementById("historyChart");

const chatToggle = document.getElementById("chatToggle");
const chatClose = document.getElementById("chatClose");
const chatPanel = document.getElementById("chatPanel");
const chatMessages = document.getElementById("chatMessages");
const chatSuggestions = document.getElementById("chatSuggestions");
const chatForm = document.getElementById("chatForm");
const chatInput = document.getElementById("chatInput");
const locateBtn = document.getElementById("locateBtn");

let currentMode = "AUTO";
let chatOpened = false;

let farmMap = null;
let backendLocation = null;
let backendMarker = null;
let backendCircle = null;
let liveMarker = null;
let liveCircle = null;
let geoWatchId = null;
let geoStarted = false;

let lastWeatherFetch = 0;
let lastWeatherCoords = null;
let weatherUsedLive = false;
const WEATHER_COOLDOWN_MS = 10 * 60 * 1000;

function isNum(value) {
  return typeof value === "number" && Number.isFinite(value);
}

function pctText(value) {
  return isNum(value) ? `${value}%` : "--%";
}

async function fetchSystemState() {
  try {
    const res = await fetch(`${API_BASE}/api/state?t=${Date.now()}`, { cache: "no-store" });
    const data = await res.json();

    const hasTelemetry = !!data.has_telemetry;

    // Device connectivity badge
    const deviceBadge = document.getElementById("deviceBadge");
    if (!hasTelemetry) {
      deviceBadge.textContent = "Device: waiting";
      deviceBadge.className = "badge badge-neutral";
    } else {
      const age = isNum(data.last_telemetry_epoch)
        ? Math.max(0, Math.round(Date.now() / 1000 - data.last_telemetry_epoch))
        : null;
      if (age !== null && age > 20) {
        deviceBadge.textContent = `Device: stale (${age}s)`;
        deviceBadge.className = "badge badge-manual";
      } else {
        deviceBadge.textContent = "Device: live";
        deviceBadge.className = "badge badge-ok";
      }
    }

    // Telemetry (ESP32 only; "--" until the first packet arrives)
    document.getElementById("soilVal").textContent = pctText(data.soil_moisture);
    document.getElementById("targetMoistureVal").textContent = pctText(data.target_moisture);
    document.getElementById("tempVal").textContent = isNum(data.temperature)
      ? `${data.temperature} °C` : "-- °C";
    document.getElementById("humVal").textContent = pctText(data.humidity);
    document.getElementById("syncTime").textContent = hasTelemetry && data.last_updated
      ? `Last sync: ${data.last_updated}`
      : "Waiting for ESP32 telemetry...";

    const mainTank = isNum(data.main_tank_level) ? data.main_tank_level : 0;
    document.getElementById("mainTankVal").textContent = pctText(data.main_tank_level);
    document.getElementById("mainTankFill").style.height = `${mainTank}%`;

    const ghTank = isNum(data.gh_tank_level) ? data.gh_tank_level : 0;
    document.getElementById("ghTankVal").textContent = pctText(data.gh_tank_level);
    document.getElementById("ghTankFill").style.height = `${ghTank}%`;

    const hasPwm = isNum(data.pump_pwm);
    const pwmPct = hasPwm ? Math.round((data.pump_pwm / 255) * 100) : 0;
    document.getElementById("pwmPctVal").textContent = hasPwm ? `${pwmPct}%` : "--%";
    document.getElementById("pwmRawVal").textContent = hasPwm ? data.pump_pwm : "--";
    document.getElementById("pwmBar").style.width = `${pwmPct}%`;

    // Battery status (from ESP32 telemetry)
    const hasBattery = isNum(data.battery_percent);
    const batteryPctEl = document.getElementById("batteryPct");
    const batteryFillEl = document.getElementById("batteryFill");
    if (hasBattery) {
      const bat = Math.max(0, Math.min(100, data.battery_percent));
      batteryPctEl.textContent = `${Math.round(bat)}%`;
      batteryFillEl.style.width = `${bat}%`;
      batteryFillEl.style.background =
        bat >= 60 ? "var(--primary)" : bat >= 30 ? "var(--warning)" : "var(--danger)";
      document.getElementById("batteryState").textContent =
        bat >= 60 ? "Healthy" : bat >= 30 ? "Low" : "Critical";
    } else {
      batteryPctEl.textContent = "--%";
      batteryFillEl.style.width = "0%";
      batteryFillEl.style.background = "var(--primary)";
      document.getElementById("batteryState").textContent = "Waiting for ESP32";
    }
    document.getElementById("batteryVoltage").textContent =
      isNum(data.battery_voltage) ? `${data.battery_voltage.toFixed(2)} V` : "-- V";

    const lockoutBadge = document.getElementById("lockoutBadge");
    if (!hasTelemetry) {
      lockoutBadge.textContent = "Safety: --";
      lockoutBadge.className = "badge badge-neutral";
    } else if (data.safety_lockout) {
      lockoutBadge.textContent = "SAFETY LOCKOUT ACTIVE";
      lockoutBadge.className = "badge badge-danger";
    } else {
      lockoutBadge.textContent = "Safety: OK";
      lockoutBadge.className = "badge badge-ok";
    }

    currentMode = data.mode;
    const modeBadge = document.getElementById("modeBadge");
    if (currentMode === "AUTO") {
      modeBadge.textContent = "Mode: AUTO (RL)";
      modeBadge.className = "badge badge-auto";
      btnAuto.classList.add("active");
      btnManual.classList.remove("active");
      manualControls.classList.add("disabled-panel");
    } else {
      modeBadge.textContent = "Mode: MANUAL";
      modeBadge.className = "badge badge-manual";
      btnManual.classList.add("active");
      btnAuto.classList.remove("active");
      manualControls.classList.remove("disabled-panel");
    }

    document.getElementById("stressVal").textContent = isNum(data.crop_stress_index)
      ? Number(data.crop_stress_index).toFixed(2) : "--";
    document.getElementById("healthLabel").textContent =
      data.crop_health_label || "No analysis yet";

    if (isNum(data.solar_irradiance)) {
      solarSlider.value = Math.round(data.solar_irradiance);
      solarLabel.textContent = Math.round(data.solar_irradiance);
    }

    drawHistory(data.history || []);
    if (data.location) initFarmMap(data.location);
  } catch (err) {
    console.error("Failed to fetch state:", err);
  }
}

function initFarmMap(location) {
  const el = document.getElementById("farmMap");
  if (!el || !location || !window.L) return;

  backendLocation = {
    name: location.name || "Farm location",
    lat: Number(location.lat),
    lon: Number(location.lon),
    radius_m: Number(location.radius_m) || 750,
  };
  if (Number.isNaN(backendLocation.lat) || Number.isNaN(backendLocation.lon)) return;

  if (!farmMap) {
    farmMap = L.map(el, { scrollWheelZoom: false, zoomControl: true }).setView(
      [backendLocation.lat, backendLocation.lon],
      13
    );
    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
      maxZoom: 19,
      attribution: "&copy; OpenStreetMap contributors",
    }).addTo(farmMap);

    backendMarker = L.circleMarker([backendLocation.lat, backendLocation.lon], {
      radius: 7,
      color: "#3b82f6",
      fillColor: "#3b82f6",
      fillOpacity: 0.9,
      weight: 2,
    })
      .addTo(farmMap)
      .bindPopup(backendLocation.name);

    backendCircle = L.circle([backendLocation.lat, backendLocation.lon], {
      radius: backendLocation.radius_m,
      color: "#3b82f6",
      fillColor: "#3b82f6",
      fillOpacity: 0.08,
      weight: 1,
    }).addTo(farmMap);

    setTimeout(() => farmMap.invalidateSize(), 250);
    window.addEventListener("resize", () => farmMap && farmMap.invalidateSize());
  }

  if (!weatherUsedLive) {
    fetchWeather(
      backendLocation.lat,
      backendLocation.lon,
      `${backendLocation.name} (farm reference)`
    );
  }

  if (!geoStarted) {
    geoStarted = true;
    startLiveLocation();
  }
}

function startLiveLocation() {
  const label = document.getElementById("farmLocationLabel");
  if (!navigator.geolocation) {
    showBackendLocationLabel("Browser geolocation is not supported.");
    return;
  }

  if (geoWatchId !== null) navigator.geolocation.clearWatch(geoWatchId);

  geoWatchId = navigator.geolocation.watchPosition(
    onLivePosition,
    onLivePositionError,
    { enableHighAccuracy: true, maximumAge: 5000, timeout: 15000 }
  );
}

function onLivePosition(position) {
  if (!farmMap) return;
  const { latitude: lat, longitude: lon, accuracy } = position.coords;
  const label = document.getElementById("farmLocationLabel");

  if (!liveMarker) {
    liveMarker = L.circleMarker([lat, lon], {
      radius: 9,
      color: "#10b981",
      fillColor: "#10b981",
      fillOpacity: 1,
      weight: 3,
    })
      .addTo(farmMap)
      .bindPopup("Your live location");
    liveCircle = L.circle([lat, lon], {
      radius: Math.max(accuracy || 0, 5),
      color: "#10b981",
      fillColor: "#10b981",
      fillOpacity: 0.15,
      weight: 1,
    }).addTo(farmMap);
    farmMap.setView([lat, lon], 16);
  } else {
    liveMarker.setLatLng([lat, lon]);
    liveCircle.setLatLng([lat, lon]).setRadius(Math.max(accuracy || 0, 5));
  }

  const time = new Date(position.timestamp).toLocaleTimeString();
  label.textContent =
    `Live location: ${lat.toFixed(5)}, ${lon.toFixed(5)} ` +
    `(±${Math.round(accuracy || 0)} m) — updated ${time}`;

  fetchWeather(lat, lon, "Your live location", !weatherUsedLive);
  weatherUsedLive = true;
}

function onLivePositionError(error) {
  let reason = "Location unavailable.";
  if (error.code === error.PERMISSION_DENIED) {
    reason = "Location permission denied. Allow location access to see your live position.";
  } else if (error.code === error.POSITION_UNAVAILABLE) {
    reason = "Live location unavailable on this device.";
  } else if (error.code === error.TIMEOUT) {
    reason = "Location request timed out.";
  }
  showBackendLocationLabel(reason);
}

function showBackendLocationLabel(reason) {
  const label = document.getElementById("farmLocationLabel");
  if (!backendLocation) {
    label.textContent = reason;
    return;
  }
  label.textContent =
    `${reason} Showing farm reference: ${backendLocation.name} ` +
    `(${backendLocation.lat.toFixed(4)}, ${backendLocation.lon.toFixed(4)}).`;
  if (farmMap) {
    farmMap.setView([backendLocation.lat, backendLocation.lon], 14);
    if (backendMarker) backendMarker.openPopup();
  }
}

const WEATHER_CODES = {
  0: "Clear sky",
  1: "Mainly clear",
  2: "Partly cloudy",
  3: "Overcast",
  45: "Fog",
  48: "Freezing fog",
  51: "Light drizzle",
  53: "Drizzle",
  55: "Heavy drizzle",
  56: "Freezing drizzle",
  57: "Heavy freezing drizzle",
  61: "Light rain",
  63: "Rain",
  65: "Heavy rain",
  66: "Freezing rain",
  67: "Heavy freezing rain",
  71: "Light snow",
  73: "Snow",
  75: "Heavy snow",
  77: "Snow grains",
  80: "Light showers",
  81: "Showers",
  82: "Violent showers",
  85: "Snow showers",
  86: "Heavy snow showers",
  95: "Thunderstorm",
  96: "Thunderstorm with hail",
  99: "Severe thunderstorm",
};

function weatherLabel(code) {
  return WEATHER_CODES[code] || "Unknown conditions";
}

function shouldFetchWeather(lat, lon) {
  const now = Date.now();
  if (!lastWeatherCoords) return true;
  const moved =
    Math.abs(lat - lastWeatherCoords.lat) > 0.01 ||
    Math.abs(lon - lastWeatherCoords.lon) > 0.01;
  if (moved) return true;
  return now - lastWeatherFetch > WEATHER_COOLDOWN_MS;
}

async function fetchWeather(lat, lon, label, force = false) {
  if (!isNum(lat) || !isNum(lon)) return;
  if (!force && !shouldFetchWeather(lat, lon)) return;

  lastWeatherFetch = Date.now();
  lastWeatherCoords = { lat, lon, label };

  try {
    const url =
      "https://api.open-meteo.com/v1/forecast" +
      `?latitude=${lat}&longitude=${lon}` +
      "&current=temperature_2m,relative_humidity_2m,precipitation,weather_code,wind_speed_10m" +
      "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max" +
      "&timezone=auto&forecast_days=3";
    const res = await fetch(url);
    if (!res.ok) throw new Error(`Weather HTTP ${res.status}`);
    renderWeather(await res.json(), label);
  } catch (err) {
    console.error("Weather fetch failed:", err);
    document.getElementById("wxCondition").textContent = "Weather unavailable";
    document.getElementById("wxUpdated").textContent = "Updated: --";
  }
}

function renderWeather(data, label) {
  const current = data.current || {};
  const daily = data.daily || {};

  document.getElementById("wxTemp").textContent =
    isNum(current.temperature_2m) ? `${Math.round(current.temperature_2m)}°C` : "--°C";
  document.getElementById("wxCondition").textContent = weatherLabel(current.weather_code);
  document.getElementById("wxLocation").textContent = label || "Current location";
  document.getElementById("wxHumidity").textContent =
    isNum(current.relative_humidity_2m) ? `${current.relative_humidity_2m}%` : "--%";
  document.getElementById("wxWind").textContent =
    isNum(current.wind_speed_10m) ? `${Math.round(current.wind_speed_10m)} km/h` : "-- km/h";
  document.getElementById("wxRain").textContent =
    isNum(current.precipitation) ? `${current.precipitation} mm` : "-- mm";

  const chance = Array.isArray(daily.precipitation_probability_max)
    ? daily.precipitation_probability_max[0]
    : null;
  document.getElementById("wxRainChance").textContent =
    isNum(chance) ? `${chance}%` : "--%";

  const forecastEl = document.getElementById("wxForecast");
  forecastEl.innerHTML = "";
  if (Array.isArray(daily.time)) {
    daily.time.forEach((iso, i) => {
      const item = document.createElement("div");
      item.className = "wx-day";

      const name = document.createElement("span");
      name.className = "wx-day-name";
      const date = new Date(`${iso}T00:00:00`);
      name.textContent = i === 0
        ? "Today"
        : date.toLocaleDateString(undefined, { weekday: "short" });

      const cond = document.createElement("span");
      cond.className = "wx-day-cond";
      cond.textContent = weatherLabel((daily.weather_code || [])[i]);

      const temp = document.createElement("span");
      temp.className = "wx-day-temp";
      const tmin = (daily.temperature_2m_min || [])[i];
      const tmax = (daily.temperature_2m_max || [])[i];
      temp.textContent = isNum(tmin) && isNum(tmax)
        ? `${Math.round(tmin)}° / ${Math.round(tmax)}°`
        : "--";

      item.append(name, cond, temp);
      forecastEl.appendChild(item);
    });
  }

  document.getElementById("wxUpdated").textContent =
    `Updated: ${new Date().toLocaleTimeString()}`;
}

function addChatMessage(text, role) {
  const bubble = document.createElement("div");
  bubble.className = `msg ${role}`;
  bubble.textContent = text;
  chatMessages.appendChild(bubble);
  chatMessages.scrollTop = chatMessages.scrollHeight;
  return bubble;
}

function renderChatSuggestions(suggestions) {
  chatSuggestions.innerHTML = "";
  (suggestions || []).forEach((question) => {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chat-chip";
    chip.textContent = question;
    chip.addEventListener("click", () => sendChat(question));
    chatSuggestions.appendChild(chip);
  });
}

async function sendChat(message) {
  const text = (message || "").trim();
  if (!text) return;

  addChatMessage(text, "user");
  chatInput.value = "";

  const pending = addChatMessage("Thinking...", "bot");

  try {
    const res = await fetch(`${API_BASE}/api/chat`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: text }),
    });
    const data = await res.json();
    pending.textContent = data.reply;
    chatMessages.scrollTop = chatMessages.scrollHeight;
    if (data.suggestions) renderChatSuggestions(data.suggestions);
  } catch (err) {
    pending.textContent = "Sorry, I could not reach the assistant. Is the backend running?";
    console.error("Chat failed:", err);
  }
}

function openChat() {
  chatPanel.classList.remove("hidden");
  if (!chatOpened) {
    chatOpened = true;
    addChatMessage(
      "Hello! I am the Solar Pump Assistant. Ask me a programmed question about the pump, tanks, solar power, crops, SMS commands or the farm location.",
      "bot"
    );
  }
  chatInput.focus();
}

function closeChat() {
  chatPanel.classList.add("hidden");
}

const wxRefresh = document.getElementById("wxRefresh");
if (wxRefresh) {
  wxRefresh.addEventListener("click", () => {
    if (lastWeatherCoords) {
      fetchWeather(lastWeatherCoords.lat, lastWeatherCoords.lon, lastWeatherCoords.label, true);
    } else {
      document.getElementById("wxCondition").textContent = "Waiting for location...";
    }
  });
}

if (locateBtn) {
  locateBtn.addEventListener("click", () => {
    const label = document.getElementById("farmLocationLabel");
    if (!navigator.geolocation) {
      label.textContent = "Browser geolocation is not supported.";
      return;
    }
    label.textContent = "Requesting your live location...";
    if (liveMarker && farmMap) {
      farmMap.setView(liveMarker.getLatLng(), 16);
      liveMarker.openPopup();
    }
    startLiveLocation();
  });
}

chatToggle.addEventListener("click", () => {
  if (chatPanel.classList.contains("hidden")) openChat();
  else closeChat();
});
chatClose.addEventListener("click", closeChat);
chatForm.addEventListener("submit", (e) => {
  e.preventDefault();
  sendChat(chatInput.value);
});

async function sendControlCommand(payload) {
  try {
    await fetch(`${API_BASE}/api/control`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  } catch (err) {
    console.error("Failed to send control command:", err);
  }
  fetchSystemState();
}

function drawHistory(history) {
  const canvas = historyChart;
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  const dpr = window.devicePixelRatio || 1;
  const rect = canvas.getBoundingClientRect();
  const w = rect.width || canvas.width;
  const h = 220;

  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
  }
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);

  const pad = { top: 12, right: 12, bottom: 22, left: 34 };
  const plotW = w - pad.left - pad.right;
  const plotH = h - pad.top - pad.bottom;

  ctx.strokeStyle = "#334155";
  ctx.lineWidth = 1;
  ctx.fillStyle = "#64748b";
  ctx.font = "10px Segoe UI, sans-serif";
  for (let i = 0; i <= 4; i++) {
    const y = pad.top + (plotH * i) / 4;
    ctx.beginPath();
    ctx.moveTo(pad.left, y);
    ctx.lineTo(pad.left + plotW, y);
    ctx.stroke();
    ctx.fillText(String(100 - i * 25), 6, y + 3);
  }

  if (!history || history.length < 2) return;

  const series = [
    { key: "soil", color: "#10b981" },
    { key: "pwm", color: "#3b82f6" },
    { key: "temp", color: "#f59e0b" },
  ];

  const step = plotW / (history.length - 1);

  series.forEach((s) => {
    ctx.beginPath();
    history.forEach((pt, i) => {
      const raw = Number(pt[s.key]) || 0;
      const val = Math.max(0, Math.min(100, raw));
      const x = pad.left + step * i;
      const y = pad.top + plotH - (val / 100) * plotH;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.strokeStyle = s.color;
    ctx.lineWidth = 2;
    ctx.stroke();
  });
}

btnAuto.addEventListener("click", () => {
  sendControlCommand({ mode: "AUTO" });
});

btnManual.addEventListener("click", () => {
  sendControlCommand({ mode: "MANUAL", manual_pwm: parseInt(pwmSlider.value, 10) });
});

pwmSlider.addEventListener("input", () => {
  const pct = Math.round((pwmSlider.value / 255) * 100);
  sliderLabel.textContent = `${pct}%`;
});

btnApplyManual.addEventListener("click", () => {
  sendControlCommand({ mode: "MANUAL", manual_pwm: parseInt(pwmSlider.value, 10) });
});

solarSlider.addEventListener("input", () => {
  solarLabel.textContent = solarSlider.value;
});

solarSlider.addEventListener("change", () => {
  sendControlCommand({ mode: currentMode, solar_irradiance: parseFloat(solarSlider.value) });
});

cvForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const fileInput = document.getElementById("cropImageInput");
  if (!fileInput.files.length) return;

  const formData = new FormData();
  formData.append("file", fileInput.files[0]);

  try {
    const res = await fetch(`${API_BASE}/api/analyze-crop`, {
      method: "POST",
      body: formData,
    });
    const result = await res.json();
    document.getElementById("stressVal").textContent = Number(result.crop_stress_index).toFixed(2);
    document.getElementById("healthLabel").textContent = result.crop_health_label;
  } catch (err) {
    console.error("Crop analysis failed:", err);
  }
  fetchSystemState();
});

async function fetchInsights() {
  try {
    const [analyticsRes, recsRes] = await Promise.all([
      fetch(`${API_BASE}/api/analytics`),
      fetch(`${API_BASE}/api/recommendations`),
    ]);
    renderAnalytics(await analyticsRes.json());
    const recData = await recsRes.json();
    renderRecommendations(recData.recommendations || []);
  } catch (err) {
    console.error("Failed to fetch insights:", err);
  }
}

function renderAnalytics(a) {
  const set = (id, value) => {
    const el = document.getElementById(id);
    if (el) el.textContent = value;
  };
  set("effScore", isNum(a.efficiency_score) ? a.efficiency_score : "--");
  set("runtimeVal", isNum(a.pump_runtime_pct) ? `${a.pump_runtime_pct}%` : "--%");
  set("avgSoil", isNum(a.avg_soil) ? `${a.avg_soil}%` : "--%");
  set("soilTrend", a.soil_trend || "waiting");
  set("waterSave", isNum(a.water_saving_pct) ? `${a.water_saving_pct}%` : "--%");
  set("avgTank", isNum(a.avg_main_tank) ? `${a.avg_main_tank}%` : "--%");
  set("minTank", isNum(a.min_main_tank) ? `${a.min_main_tank}%` : "--%");
  set("telemetryAge", a.telemetry_age_s == null ? "awaiting" : `${a.telemetry_age_s}s`);

  const effEl = document.getElementById("effScore");
  if (effEl) {
    if (!isNum(a.efficiency_score)) {
      effEl.style.color = "var(--muted)";
    } else {
      effEl.style.color =
        a.efficiency_score >= 75 ? "var(--primary)"
          : a.efficiency_score >= 50 ? "var(--warning)"
            : "var(--danger)";
    }
  }
}

function renderRecommendations(recs) {
  const list = document.getElementById("recommendationsList");
  if (!list) return;
  list.innerHTML = "";

  if (!recs.length) {
    const li = document.createElement("li");
    li.className = "rec-item rec-info";
    li.innerHTML = '<span class="rec-badge">INFO</span><div class="rec-body"><strong>No recommendations</strong><span>Waiting for telemetry.</span></div>';
    list.appendChild(li);
    return;
  }

  recs.forEach((rec) => {
    const li = document.createElement("li");
    li.className = `rec-item rec-${rec.severity}`;

    const badge = document.createElement("span");
    badge.className = "rec-badge";
    badge.textContent = String(rec.severity).toUpperCase();

    const body = document.createElement("div");
    body.className = "rec-body";
    const title = document.createElement("strong");
    title.textContent = rec.title;
    const detail = document.createElement("span");
    detail.textContent = rec.detail;
    body.append(title, detail);

    li.append(badge, body);
    list.appendChild(li);
  });
}

let currentEventFilter = "all";
let cachedEvents = [];

async function fetchEvents() {
  try {
    const res = await fetch(`${API_BASE}/api/events?limit=100`);
    const data = await res.json();
    cachedEvents = data.events || [];
    renderEvents();
  } catch (err) {
    console.error("Failed to fetch events:", err);
  }
}

function renderEvents() {
  const list = document.getElementById("eventLog");
  if (!list) return;

  const events =
    currentEventFilter === "all"
      ? cachedEvents
      : cachedEvents.filter((e) => e.category === currentEventFilter);

  list.innerHTML = "";

  if (!events.length) {
    const li = document.createElement("li");
    li.className = "event-item ev-info";
    const t = document.createElement("span");
    t.className = "ev-time";
    t.textContent = "--:--:--";
    const main = document.createElement("div");
    main.className = "ev-main";
    const title = document.createElement("span");
    title.className = "ev-title";
    title.textContent = "No events in this filter";
    main.appendChild(title);
    li.append(t, main);
    list.appendChild(li);
    return;
  }

  events.forEach((event) => {
    const li = document.createElement("li");
    li.className = `event-item ev-${event.severity}`;

    const time = document.createElement("span");
    time.className = "ev-time";
    time.textContent = event.time;
    time.title = event.timestamp;

    const main = document.createElement("div");
    main.className = "ev-main";
    const title = document.createElement("span");
    title.className = "ev-title";
    title.textContent = event.title;
    main.appendChild(title);
    if (event.detail) {
      const detail = document.createElement("span");
      detail.className = "ev-detail";
      detail.textContent = event.detail;
      main.appendChild(detail);
    }

    const cat = document.createElement("span");
    cat.className = "ev-cat";
    cat.textContent = event.category;

    li.append(time, main, cat);
    list.appendChild(li);
  });
}

document.querySelectorAll(".chip-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".chip-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    currentEventFilter = btn.dataset.filter;
    renderEvents();
  });
});

async function loadChatSuggestions() {
  try {
    const res = await fetch(`${API_BASE}/api/chat`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: "" }),
    });
    const data = await res.json();
    renderChatSuggestions(data.suggestions);
  } catch (err) {
    console.error("Failed to load chat suggestions:", err);
  }
}

setInterval(fetchSystemState, 2000);
setInterval(fetchInsights, 5000);
setInterval(fetchEvents, 5000);
fetchSystemState();
fetchInsights();
fetchEvents();
loadChatSuggestions();
