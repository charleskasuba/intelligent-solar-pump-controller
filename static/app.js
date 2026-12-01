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

let currentMode = "AUTO";
let farmMap = null;
let chatOpened = false;

async function fetchSystemState() {
  try {
    const res = await fetch(`${API_BASE}/api/state`);
    const data = await res.json();

    document.getElementById("soilVal").textContent = `${data.soil_moisture}%`;
    document.getElementById("targetMoistureVal").textContent = `${data.target_moisture}%`;
    document.getElementById("tempVal").textContent = `${data.temperature} °C`;
    document.getElementById("humVal").textContent = `${data.humidity}%`;
    document.getElementById("syncTime").textContent = `Last sync: ${data.last_updated}`;

    document.getElementById("mainTankVal").textContent = `${data.main_tank_level}%`;
    document.getElementById("mainTankFill").style.height = `${data.main_tank_level}%`;

    document.getElementById("ghTankVal").textContent = `${data.gh_tank_level}%`;
    document.getElementById("ghTankFill").style.height = `${data.gh_tank_level}%`;

    const pwmPct = Math.round((data.pump_pwm / 255) * 100);
    document.getElementById("pwmPctVal").textContent = `${pwmPct}%`;
    document.getElementById("pwmRawVal").textContent = data.pump_pwm;
    document.getElementById("pwmBar").style.width = `${pwmPct}%`;

    const lockoutBadge = document.getElementById("lockoutBadge");
    if (data.safety_lockout) {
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

    document.getElementById("stressVal").textContent = Number(data.crop_stress_index).toFixed(2);
    document.getElementById("healthLabel").textContent = data.crop_health_label;

    if (data.solar_irradiance != null) {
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
  const label = document.getElementById("farmLocationLabel");
  if (!el || !location) return;

  const lat = Number(location.lat);
  const lon = Number(location.lon);
  const name = location.name || "Farm location";
  label.textContent = `${name} — ${lat.toFixed(4)}, ${lon.toFixed(4)}`;

  if (farmMap || !window.L || Number.isNaN(lat) || Number.isNaN(lon)) return;

  farmMap = L.map(el, { scrollWheelZoom: false }).setView([lat, lon], 13);
  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution: "&copy; OpenStreetMap contributors",
  }).addTo(farmMap);

  L.marker([lat, lon]).addTo(farmMap).bindPopup(name).openPopup();
  L.circle([lat, lon], {
    radius: Number(location.radius_m) || 750,
    color: "#10b981",
    fillColor: "#10b981",
    fillOpacity: 0.12,
    weight: 2,
  }).addTo(farmMap);

  setTimeout(() => farmMap.invalidateSize(), 250);
  window.addEventListener("resize", () => farmMap && farmMap.invalidateSize());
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
fetchSystemState();
loadChatSuggestions();
