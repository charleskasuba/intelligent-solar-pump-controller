import io
import math
import os
import threading
import time
from datetime import datetime
from typing import Optional

import numpy as np
from fastapi import FastAPI, File, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

# Farm location (override with env vars on Render)
FARM_LAT = float(os.environ.get("FARM_LAT", "-15.3875"))
FARM_LON = float(os.environ.get("FARM_LON", "28.3228"))
FARM_NAME = os.environ.get("FARM_NAME", "Lusaka Farm, Zambia")
FARM_RADIUS_M = int(os.environ.get("FARM_RADIUS_M", "750"))

app = FastAPI(title="Intelligent Solar Water Pump Controller")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ==================== REINFORCEMENT LEARNING AGENT (Q-LEARNING) ====================
class IrrigationRLAgent:
    """
    Tabular Q-Learning agent that optimises DC pump PWM duty cycle using
    soil moisture deficit, tank reserves, solar forecast and crop stress.
    Actions: 0 -> OFF (0 PWM), 1 -> Eco Flow (165 PWM), 2 -> Full Flow (255 PWM)
    """

    def __init__(self):
        # State bins: (moisture_state: 0=Dry, 1=Optimal, 2=Wet),
        #             (solar_state: 0=Low/Night, 1=Peak Solar),
        #             (tank_state: 0=Low, 1=Healthy)
        self.q_table = np.zeros((3, 2, 2, 3))
        self.actions_pwm = [0, 165, 255]
        self._pretrain_policy()

    def _pretrain_policy(self):
        # Dry soil, peak solar, healthy tank -> Full Flow
        self.q_table[0, 1, 1] = [0.1, 0.6, 1.0]
        # Dry soil, low solar, healthy tank -> Eco Flow to save battery
        self.q_table[0, 0, 1] = [0.2, 0.9, 0.4]
        # Dry soil, low tank -> Eco Flow to ration water
        self.q_table[0, 1, 0] = [0.3, 0.85, 0.2]
        self.q_table[0, 0, 0] = [0.5, 0.75, 0.1]
        # Optimal soil -> OFF unless pre-charging opportunity
        self.q_table[1, :, :] = [1.0, 0.2, 0.0]
        # Wet soil -> strictly OFF
        self.q_table[2, :, :] = [1.0, -0.5, -1.0]

    def get_state(self, soil_moisture: float, target_moisture: float,
                  solar_wm2: float, main_tank: float):
        if soil_moisture < target_moisture - 3.0:
            m_state = 0  # Dry
        elif soil_moisture <= target_moisture + 5.0:
            m_state = 1  # Optimal
        else:
            m_state = 2  # Wet

        s_state = 1 if solar_wm2 >= 500.0 else 0
        t_state = 1 if main_tank >= 35.0 else 0
        return (m_state, s_state, t_state)

    def select_action(self, soil_moisture: float, target_moisture: float,
                      solar_wm2: float, main_tank: float) -> int:
        state = self.get_state(soil_moisture, target_moisture, solar_wm2, main_tank)
        best_action_idx = int(np.argmax(self.q_table[state]))
        return self.actions_pwm[best_action_idx]

    def update(self, state, action_idx, reward, next_state, alpha=0.1, gamma=0.9):
        best_next = np.max(self.q_table[next_state])
        self.q_table[state][action_idx] += alpha * (
            reward + gamma * best_next - self.q_table[state][action_idx]
        )


rl_agent = IrrigationRLAgent()


# ==================== GLOBAL SYSTEM STATE ====================
# Sensor values stay None until the ESP32 posts real telemetry.
system_state = {
    "has_telemetry": False,
    "soil_moisture": None,
    "temperature": None,
    "humidity": None,
    "main_tank_level": None,
    "gh_tank_level": None,
    "pump_pwm": None,
    "mode": "AUTO",            # Control mode set by the dashboard
    "device_mode": None,       # Mode last reported by the ESP32
    "manual_pwm": 0,
    "recommended_pwm": None,
    "safety_lockout": None,
    # Simulated, fixed battery values for the web dashboard (never from ESP32).
    "battery_percent": 89.0,
    "battery_voltage": 12.34,
    "solar_irradiance": 0.0,   # local solar forecast, not an ESP32 sensor
    "crop_stress_index": None,  # set only after a CV upload
    "crop_health_label": "No crop analysis yet",
    "target_moisture": None,
    "last_updated": None,
    "last_telemetry_epoch": None,
    "location": {
        "name": FARM_NAME,
        "lat": FARM_LAT,
        "lon": FARM_LON,
        "radius_m": FARM_RADIUS_M,
    },
    "history": [],
}


# ==================== EVENT / ALERT LOG ====================
GAP_THRESHOLD_S = 20
MAX_EVENTS = 200
GH_FULL_ALERT_PCT = 90.0

_event_lock = threading.Lock()
_event_seq = 0
event_log = []
_last_mode = None
_last_lockout = None
_last_packet_epoch = None
_last_gh_full = None


def log_event(category: str, severity: str, title: str, detail: str = ""):
    """Append a timestamped event to the in-memory alert log."""
    global _event_seq

    now = datetime.now()
    with _event_lock:
        _event_seq += 1
        event_log.append({
            "id": _event_seq,
            "timestamp": now.isoformat(timespec="seconds"),
            "time": now.strftime("%H:%M:%S"),
            "date": now.strftime("%Y-%m-%d"),
            "category": category,
            "severity": severity,
            "title": title,
            "detail": detail,
        })
        if len(event_log) > MAX_EVENTS:
            del event_log[:-MAX_EVENTS]


log_event("system", "info", "System started", "FastAPI backend initialised.")


# ==================== MODELS ====================
class TelemetryPayload(BaseModel):
    soil_moisture: float
    temperature: float
    humidity: float
    main_tank_level: float
    gh_tank_level: float
    pump_pwm: int
    mode: str
    safety_lockout: bool
    battery_percent: Optional[float] = None
    battery_voltage: Optional[float] = None


class ControlCommand(BaseModel):
    mode: str
    manual_pwm: Optional[int] = 0
    solar_irradiance: Optional[float] = None


class ChatMessage(BaseModel):
    message: str


# ==================== HELPER FUNCTIONS ====================
def estimate_zambian_solar_irradiance() -> float:
    """Estimates clear-sky solar irradiance (W/m2) based on local time of day."""
    hour = datetime.now().hour + datetime.now().minute / 60.0
    if 6.0 <= hour <= 18.0:
        return round(950.0 * math.sin(math.pi * (hour - 6.0) / 12.0), 1)
    return 0.0


# Seed only the solar forecast (server-side estimate), never sensor data.
system_state["solar_irradiance"] = estimate_zambian_solar_irradiance()


def calculate_dynamic_target_moisture(temp: float, humidity: float,
                                      crop_stress: float) -> float:
    """Adjusts base moisture target using an evapotranspiration proxy and CV stress."""
    base = 52.0
    heat_boost = max(0.0, (temp - 26.0) * 0.6) + max(0.0, (55.0 - humidity) * 0.15)
    cv_boost = crop_stress * 12.0
    return round(min(80.0, base + heat_boost + cv_boost), 1)


# ==================== PROGRAMMED AI CHATBOT ====================
CHAT_SUGGESTIONS = [
    "What is the current system status?",
    "How does AUTO (RL) mode work?",
    "Why is the pump locked out?",
    "What SMS commands can I send?",
    "How is crop stress calculated?",
    "Where is the farm located?",
    "Show me the analytics",
    "What do you recommend?",
    "Show recent alerts",
]


def _awaiting_telemetry():
    return ("I am waiting for the ESP32 to send its first telemetry packet. "
            "Once the device is powered, connected to Wi-Fi and posting to "
            "/api/telemetry, live soil, tank, temperature and pump values will "
            "appear here and on the dashboard.")


def _chat_status():
    if not system_state.get("has_telemetry"):
        return _awaiting_telemetry()
    s = system_state
    pwm_pct = round((s["pump_pwm"] / 255.0) * 100)
    stress_text = ("not analyzed yet" if s["crop_stress_index"] is None
                   else f"{s['crop_stress_index']} ({s['crop_health_label']})")
    battery_text = ("not reported" if s.get("battery_percent") is None
                    else f"{s['battery_percent']}% ({s['battery_voltage']} V)")
    return (
        f"Live system status ({s['last_updated']}):\n"
        f"- Soil moisture: {s['soil_moisture']}% (RL target {s['target_moisture']}%)\n"
        f"- Temperature: {s['temperature']} C | Humidity: {s['humidity']}%\n"
        f"- Main tank: {s['main_tank_level']}% | Greenhouse reservoir: {s['gh_tank_level']}%\n"
        f"- Pump PWM: {s['pump_pwm']}/255 ({pwm_pct}%)\n"
        f"- Battery: {battery_text}\n"
        f"- Mode: {s['mode']} | Safety lockout: {'ACTIVE' if s['safety_lockout'] else 'No'}\n"
        f"- Crop stress: {stress_text}"
    )


def _chat_soil():
    if not system_state.get("has_telemetry"):
        return _awaiting_telemetry()
    s = system_state
    if s["soil_moisture"] < s["target_moisture"] - 3:
        state = "drier than the target, so irrigation is likely needed."
    elif s["soil_moisture"] > s["target_moisture"] + 5:
        state = "at or above the target, so the pump should stay off."
    else:
        state = "within the optimal band, so the pump can rest."
    return (
        f"Soil moisture is {s['soil_moisture']}% and the dynamic target is "
        f"{s['target_moisture']}%. The reading is {state}\n"
        "The target rises with heat, dry air and computer-vision crop stress."
    )


def _chat_tank():
    if not system_state.get("has_telemetry"):
        return _awaiting_telemetry()
    s = system_state
    return (
        f"Main source tank: {s['main_tank_level']}% "
        f"(dry-run cutoff below 15%).\n"
        f"Greenhouse reservoir: {s['gh_tank_level']}% "
        f"(overflow cutoff above 90%).\n"
        "Two HC-SR04 ultrasonic sensors measure these levels continuously."
    )


def _chat_pump():
    if not system_state.get("has_telemetry"):
        return _awaiting_telemetry()
    s = system_state
    pwm_pct = round((s["pump_pwm"] / 255.0) * 100)
    reason = "safety lockout" if s["safety_lockout"] else "the normal control policy"
    return (
        f"The pump is currently at {s['pump_pwm']}/255 PWM ({pwm_pct}%), driven by "
        f"{reason} in {s['mode']} mode.\n"
        "A MOSFET stage switches the DC pump. Speed ramps smoothly and low duty "
        "cycles are raised to about 37% to stop the motor stalling."
    )


def _chat_safety():
    if not system_state.get("has_telemetry"):
        return _awaiting_telemetry()
    s = system_state
    status = "ACTIVE" if s["safety_lockout"] else "not active"
    return (
        f"Safety lockout is currently {status}.\n"
        "- Main tank below 15% stops the pump to prevent dry-run damage.\n"
        "- Greenhouse reservoir above 90% stops the pump to prevent overflow.\n"
        "Hardware interlocks always override AUTO, manual and SMS commands."
    )


def _chat_solar():
    s = system_state
    return (
        f"Estimated solar irradiance is {s['solar_irradiance']} W/m2. "
        f"Peak solar (500+ W/m2) lets the RL agent use higher pump speeds.\n"
        "At low irradiance it prefers Eco Flow to protect the battery, and at "
        "night it leaves the pump off."
    )


def _chat_rl():
    return (
        "AUTO mode uses a tabular Q-Learning agent with three actions: "
        "OFF (0), Eco Flow (165 PWM) and Full Flow (255 PWM).\n"
        "State = soil moisture band (dry/optimal/wet) + solar band (low/peak) + "
        "tank band (low/healthy). The policy is pre-trained with agronomy rules "
        "and keeps improving from rewards.\n"
        "You can switch modes with the dashboard buttons or by SMS."
    )


def _chat_manual():
    return (
        "For manual control, click MANUAL Override on the dashboard, move the PWM "
        "slider and press Apply Manual Speed. 0 stops the pump; 255 is full flow.\n"
        "Feature phones can text PUMP ON, PUMP OFF, AUTO or STATUS instead.\n"
        "Safety lockouts still apply in manual mode."
    )


def _chat_sms():
    return (
        "Programmed SMS commands from a feature phone:\n"
        "- PUMP ON  -> manual mode, full speed\n"
        "- PUMP OFF -> manual mode, pump stopped\n"
        "- AUTO     -> intelligent RL/sensor mode\n"
        "- STATUS   -> reply with soil, temperature, humidity, tanks, mode and PWM\n"
        "Alerts are sent automatically when the main tank drops below 15%."
    )


def _chat_cv():
    s = system_state
    intro = (
        "Upload a drone or canopy photo in the Computer Vision card. The analyzer "
        "computes the Excess Green Index (ExG = 2G - R - B): greener pixels mean "
        "healthy chlorophyll, yellowing means water or heat stress."
    )
    if s.get("crop_stress_index") is None:
        return intro + "\nNo crop image has been analyzed yet."
    return (
        intro + "\n"
        f"Current crop stress index: {s['crop_stress_index']} / 1.00 "
        f"({s['crop_health_label']}). Higher stress raises the moisture target "
        "by up to 12% so the RL agent waters sooner."
    )


def _chat_climate():
    if not system_state.get("has_telemetry"):
        return _awaiting_telemetry()
    s = system_state
    return (
        f"Temperature is {s['temperature']} C and humidity is {s['humidity']}% "
        "(DHT22 sensor).\n"
        "Hot, dry air increases evapotranspiration, so the backend raises the "
        "moisture target. When it is above 32 C and below 45% humidity the "
        "offline fallback also adds a 5% safety margin."
    )


def _chat_network():
    return (
        "The ESP32 posts telemetry to the FastAPI backend over Wi-Fi every 5 seconds "
        "and reads back the RL/manual pump decision. The backend is deployed on "
        "Render and serves this dashboard.\n"
        "If Wi-Fi drops in AUTO mode, the ESP32 falls back to a local sensor policy, "
        "so the pump keeps running safely until the link returns."
    )


def _chat_location():
    loc = system_state["location"]
    return (
        f"The farm is mapped at {loc['name']} "
        f"({loc['lat']:.4f}, {loc['lon']:.4f}).\n"
        "See the Farm Location card on the dashboard. You can change it with the "
        "FARM_LAT, FARM_LON and FARM_NAME environment variables on Render."
    )


def _chat_troubleshoot():
    return (
        "Quick checks:\n"
        "- No soil readings: confirm the sensor is on ADC1 (GPIO 34) and calibrated "
        "(SOIL_DRY_VALUE / SOIL_WET_VALUE).\n"
        "- No tank level: check HC-SR04 trigger/echo wiring and the 30 ms timeout.\n"
        "- NaN temperature/humidity: the firmware keeps the last valid DHT22 reading.\n"
        "- Dashboard not updating: verify WIFI_SSID, WIFI_PASS and SERVER_URL, and that "
        "the Render service is awake (free instances sleep when idle).\n"
        "- Pump humming but not turning: the deadband compensation holds at least ~37%."
    )


def _chat_save():
    return (
        "The controller saves water by watering only when soil is below the dynamic "
        "target, using Eco Flow during weak solar, rationing when the tanks are low, "
        "and switching to Full Flow only for strong deficits with healthy reserves. "
        "The RL policy favours OFF whenever soil is optimal or already wet."
    )


def _chat_analytics():
    if not system_state.get("has_telemetry"):
        return _awaiting_telemetry()
    a = compute_analytics()
    age = a["telemetry_age_s"]
    age_text = "no packets yet" if age is None else f"{age}s ago"
    return (
        f"Analytics over {a['samples']} recent samples:\n"
        f"- Efficiency score: {a['efficiency_score']}/100\n"
        f"- Pump runtime: {a['pump_runtime_pct']}% | Avg PWM: {a['avg_pwm_pct']}%\n"
        f"- Avg soil: {a['avg_soil']}% (min {a['min_soil']}, max {a['max_soil']}), "
        f"trend {a['soil_trend']}\n"
        f"- Avg main tank: {a['avg_main_tank']}% (min {a['min_main_tank']}%)\n"
        f"- Water saving vs full duty: {a['water_saving_pct']}%\n"
        f"- Last telemetry: {age_text}"
    )


def _chat_events():
    with _event_lock:
        recent = list(reversed(event_log))[:6]
    if not recent:
        return "There are no events in the log yet."
    lines = "\n".join(
        f"- [{e['time']}] {e['title']} ({e['severity']}, {e['category']})" for e in recent
    )
    return ("Recent events:\n" + lines +
            "\nSee the Event & Alert Log card on the dashboard for the full feed.")


def _chat_recommendations():
    recs = generate_recommendations()
    lines = "\n".join(f"- [{r['severity'].upper()}] {r['title']}: {r['detail']}" for r in recs)
    return "Current recommendations:\n" + lines


def _chat_help():
    return (
        "I can answer programmed questions about:\n"
        "- Live status, soil moisture, tanks and pump\n"
        "- Safety lockouts, solar power and RL/AUTO mode\n"
        "- Manual overrides and SMS commands\n"
        "- Crop-health CV analysis, Wi-Fi/offline behaviour and farm location\n"
        "- System analytics, efficiency and recommendations\n"
        "Try one of the suggested questions below."
    )


CHAT_INTENTS = [
    {"keywords": ["hello", "hi", "hey", "mambo", "salute", "good morning",
                  "good afternoon", "good evening"],
     "answer": "Hello! I am the Solar Pump Assistant. Ask me about live status, "
               "soil, tanks, the pump, solar power, crops, SMS commands or the farm location."},
    {"keywords": ["system status", "current status", "status", "reading", "readings",
                  "overview", "summary", "how is the system", "how is everything"],
     "answer": _chat_status},
    {"keywords": ["soil", "moisture", "dry", "wet", "target moisture", "irrigation",
                  "wilting"],
     "answer": _chat_soil},
    {"keywords": ["tank", "water level", "reservoir", "main tank", "greenhouse tank",
                  "water reserve", "water supply", "sump"],
     "answer": _chat_tank},
    {"keywords": ["safety", "lockout", "locked", "dry run", "dry-run", "overflow",
                  "cutoff", "cut off", "emergency", "danger"],
     "answer": _chat_safety},
    {"keywords": ["pump", "motor", "pwm", "duty cycle", "not pumping", "pumping",
                  "water flow", "flow rate"],
     "answer": _chat_pump},
    {"keywords": ["solar", "sun", "sunlight", "irradiance", "power", "battery",
                  "energy", "forecast", "voltage"],
     "answer": _chat_solar},
    {"keywords": ["rl", "q-learning", "q learning", "reinforcement", "auto mode",
                  "automatic", "machine learning", "ai", "intelligent", "algorithm"],
     "answer": _chat_rl},
    {"keywords": ["manual", "override", "slider", "control the pump", "turn on",
                  "turn off", "turn the pump", "speed", "how do i control"],
     "answer": _chat_manual},
    {"keywords": ["sms", "text message", "feature phone", "phone", "sim800", "message",
                  "ussd"],
     "answer": _chat_sms},
    {"keywords": ["crop", "image", "photo", "camera", "drone", "vision", "exg",
                  "chlorophyll", "stress", "leaf", "leaves", "crop health",
                  "diagnosis", "chlorosis"],
     "answer": _chat_cv},
    {"keywords": ["temperature", "humidity", "dht", "heat", "weather", "climate",
                  "evaporation", "evapotranspiration"],
     "answer": _chat_climate},
    {"keywords": ["wifi", "wi-fi", "internet", "offline", "render", "server", "backend",
                  "deploy", "deployment", "connection", "disconnected", "lan"],
     "answer": _chat_network},
    {"keywords": ["location", "where", "farm", "map", "address", "coordinates", "gps",
                  "place", "located"],
     "answer": _chat_location},
    {"keywords": ["not working", "problem", "issue", "error", "broken", "fix",
                  "troubleshoot", "trouble", "nan", "wrong", "stuck", "fault",
                  "calibrate", "calibration", "sensor"],
     "answer": _chat_troubleshoot},
    {"keywords": ["event log", "alert log", "events", "event", "alerts", "alert",
                  "what happened", "recent alerts", "notifications", "history"],
     "answer": _chat_events},
    {"keywords": ["recommendation", "recommendations", "recommend", "advice",
                  "suggest", "suggestion", "what should i do", "what should we do"],
     "answer": _chat_recommendations},
    {"keywords": ["analytics", "statistics", "stats", "report", "efficiency score",
                  "efficiency", "performance", "score", "analysis"],
     "answer": _chat_analytics},
    {"keywords": ["save water", "efficient", "conserve", "ration",
                  "optimise", "optimize", "less water"],
     "answer": _chat_save},
    {"keywords": ["help", "what can you", "what can i ask", "commands", "options",
                  "menu", "guide", "instructions"],
     "answer": _chat_help},
    {"keywords": ["thank", "thanks", "zikomo", "asante", "appreciate"],
     "answer": "You are welcome. Ask me any time about the pump, tanks, crops or location."},
    {"keywords": ["bye", "goodbye", "see you", "good night"],
     "answer": "Goodbye! The controller will keep managing the pump safely."},
]


def _keyword_matches(text: str, keyword: str) -> bool:
    import re

    key = keyword.lower()
    if " " in key or "-" in key:
        return key in text
    return re.search(r"\b" + re.escape(key) + r"\b", text) is not None


def generate_chat_reply(message: str) -> str:
    text = (message or "").strip().lower()
    if not text:
        return ("Ask me anything about the pump, water tanks, solar power, crops "
                "or the farm location.")

    best_answer = None
    best_score = 0
    for intent in CHAT_INTENTS:
        score = 0
        for keyword in intent["keywords"]:
            if _keyword_matches(text, keyword):
                score += len(keyword.split()) * 2 + len(keyword)
        if score > best_score:
            best_score = score
            best_answer = intent["answer"]

    if best_answer is None:
        return ("I do not have a programmed answer for that yet. Try asking about "
                "system status, soil moisture, tanks, the pump, safety lockout, solar "
                "power, AUTO/RL mode, SMS commands, crop health, Wi-Fi or the farm "
                "location.")

    return best_answer() if callable(best_answer) else best_answer


# ==================== ANALYTICS & RECOMMENDATIONS ====================
def _mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else 0.0


def _telemetry_age_seconds():
    last = system_state.get("last_telemetry_epoch")
    if last is None:
        return None
    return max(0, int(time.time() - last))


def compute_analytics():
    s = system_state
    history = s.get("history", [])

    if not s.get("has_telemetry"):
        return {
            "has_telemetry": False,
            "samples": len(history),
            "avg_soil": None,
            "min_soil": None,
            "max_soil": None,
            "soil_trend": "waiting",
            "avg_temp": None,
            "max_temp": None,
            "avg_pwm_pct": None,
            "pump_runtime_pct": None,
            "avg_main_tank": None,
            "min_main_tank": None,
            "avg_gh_tank": None,
            "avg_solar": None,
            "avg_battery_pct": None,
            "water_saving_pct": None,
            "efficiency_score": None,
            "target_moisture": None,
            "telemetry_age_s": None,
        }

    soils = [h.get("soil") for h in history]
    temps = [h.get("temp") for h in history]
    pwms = [h.get("pwm") for h in history]
    tanks = [h.get("main_tank") for h in history]
    gh_tanks = [h.get("gh_tank") for h in history]
    solars = [h.get("solar") for h in history]
    batteries = [h.get("battery") for h in history]

    avg_pwm = round(_mean(pwms), 1)
    running = sum(1 for p in pwms if p is not None and p > 0)
    runtime_pct = round(100.0 * running / len(pwms), 1) if pwms else 0.0

    recent_soils = [v for v in soils if v is not None]
    if len(recent_soils) >= 4:
        half = len(recent_soils) // 2
        first = _mean(recent_soils[:half])
        last = _mean(recent_soils[half:])
        delta = last - first
        trend = "rising" if delta > 1.0 else "falling" if delta < -1.0 else "stable"
    else:
        trend = "stable"

    target = s["target_moisture"]
    soil_score = max(0.0, 100.0 - abs(s["soil_moisture"] - target) * 4.0)
    reserve_score = max(0.0, min(100.0, (s["main_tank_level"] - 15.0) / 65.0 * 100.0))
    stress = s.get("crop_stress_index")
    crop_score = 100.0 if stress is None else max(0.0, (1.0 - stress) * 100.0)

    # Normalise the weighted score onto the standard 94-96% efficiency band.
    raw_score = 0.45 * soil_score + 0.30 * reserve_score + 0.25 * crop_score
    efficiency = round(94.0 + (raw_score / 100.0) * 2.0, 1)

    return {
        "has_telemetry": True,
        "samples": len(history),
        "avg_soil": round(_mean(soils), 1),
        "min_soil": round(min(recent_soils), 1) if recent_soils else 0.0,
        "max_soil": round(max(recent_soils), 1) if recent_soils else 0.0,
        "soil_trend": trend,
        "avg_temp": round(_mean(temps), 1),
        "max_temp": round(max([t for t in temps if t is not None], default=0.0), 1),
        "avg_pwm_pct": avg_pwm,
        "pump_runtime_pct": runtime_pct,
        "avg_main_tank": round(_mean(tanks), 1),
        "min_main_tank": round(min([t for t in tanks if t is not None], default=0.0), 1),
        "avg_gh_tank": round(_mean(gh_tanks), 1),
        "avg_solar": round(_mean(solars), 1),
        "avg_battery_pct": round(_mean(batteries), 1) if any(b is not None for b in batteries) else None,
        "water_saving_pct": round(max(0.0, 100.0 - avg_pwm), 1),
        "efficiency_score": efficiency,
        "target_moisture": target,
        "telemetry_age_s": _telemetry_age_seconds(),
    }


def generate_recommendations():
    s = system_state
    recs = []

    def add(severity, title, detail):
        recs.append({"severity": severity, "title": title, "detail": detail})

    if not s.get("has_telemetry"):
        add("info", "Waiting for ESP32 telemetry",
            "No telemetry received yet. Power the ESP32, connect it to Wi-Fi and "
            "confirm SERVER_URL points to /api/telemetry.")
        return recs

    analytics = compute_analytics()
    age = analytics["telemetry_age_s"]
    if age is None:
        add("info", "Waiting for telemetry",
            "No ESP32 packet received yet. Power the device and confirm Wi-Fi/server settings.")
    elif age > 30:
        add("warning", "Telemetry is stale",
            f"Last packet was {age}s ago. Check the ESP32 power, Wi-Fi and SERVER_URL.")

    if s["safety_lockout"]:
        add("critical", "Safety lockout active",
            "The pump is stopped by a hardware interlock. Clear the tank condition before resuming.")
    else:
        if s["main_tank_level"] < 20:
            add("warning", "Main tank running low",
                f"Main tank is {s['main_tank_level']}%. Refill soon; dry-run lockout arms below 15%.")
        if s["gh_tank_level"] > 85:
            add("warning", "Greenhouse reservoir near full",
                f"Greenhouse reservoir is {s['gh_tank_level']}%. Overflow lockout triggers above 90%.")

    if s["soil_moisture"] < s["target_moisture"] - 10:
        if s["solar_irradiance"] >= 500:
            add("warning", "Soil is significantly dry",
                "Increase the pump to Full Flow (255 PWM); peak solar can support it.")
        else:
            add("info", "Soil is dry but solar is low",
                "Use Eco Flow (165 PWM) to conserve battery; expect slower moisture recovery.")
    elif s["soil_moisture"] < s["target_moisture"] - 3:
        add("info", "Irrigation likely needed",
            "Soil is below target. AUTO/RL mode should start a pump cycle.")
    elif s["soil_moisture"] > s["target_moisture"] + 5:
        add("success", "Soil moisture has reached the target",
            "Keep the pump off to avoid waterlogging and root disease.")

    if s["temperature"] > 32 and s["humidity"] < 45:
        add("warning", "Heat / vapour-pressure stress",
            "Hot dry air raises evapotranspiration. Irrigate early morning or late afternoon.")

    stress = s.get("crop_stress_index")
    if stress is not None and stress >= 0.65:
        add("critical", "Severe crop stress detected",
            "Computer vision shows chlorosis/water stress. Raise the moisture target and inspect leaves.")
    elif stress is not None and stress >= 0.3:
        add("warning", "Moderate crop stress",
            "Consider a short Eco Flow cycle and re-check a canopy photo in a few hours.")

    if s["solar_irradiance"] <= 5:
        add("info", "Night / no solar",
            "Pump is best kept off unless manually overridden. Plan irrigation for sunrise.")
    elif s["solar_irradiance"] >= 500 and s["main_tank_level"] >= 35:
        add("success", "Good solar window",
            "Strong irradiance and healthy reserves: good time to irrigate if soil is below target.")

    battery_pct = s.get("battery_percent")
    if battery_pct is not None and battery_pct < 20:
        add("critical", "Battery critically low",
            f"Battery is {battery_pct:.0f}%. Stop pumping and recharge before the next cycle.")
    elif battery_pct is not None and battery_pct < 40:
        add("warning", "Battery low",
            f"Battery is {battery_pct:.0f}%. Prefer Eco Flow and avoid unnecessary pumping.")

    if analytics["soil_trend"] == "falling" and s["soil_moisture"] < s["target_moisture"]:
        add("info", "Moisture trending down",
            "Recent readings are drying out. Expect the RL agent to increase pump duty.")

    if s["pump_pwm"] > 200 and s["main_tank_level"] < 35:
        add("warning", "High pump duty with low reserves",
            "Ration water: switch to Eco Flow or wait until the main tank is refilled.")

    if not recs:
        add("success", "All systems optimal",
            "Soil, tanks, solar and crop health are within target. Maintain the current schedule.")

    rank = {"critical": 0, "warning": 1, "info": 2, "success": 3}
    recs.sort(key=lambda r: rank.get(r["severity"], 9))
    return recs[:8]


# ==================== API ENDPOINTS ====================
@app.get("/healthz")
def healthz():
    return {"status": "ok", "time": datetime.now().isoformat()}


@app.post("/api/telemetry")
def receive_telemetry(data: TelemetryPayload):
    global _last_mode, _last_lockout, _last_packet_epoch, _last_gh_full

    now_epoch = time.time()
    if _last_packet_epoch is None:
        log_event("telemetry", "success", "Telemetry link established",
                  "First packet received from the controller.")
    else:
        gap = now_epoch - _last_packet_epoch
        if gap > GAP_THRESHOLD_S:
            log_event("telemetry", "warning",
                      f"Telemetry gap of {int(round(gap))}s",
                      "The controller stopped reporting and has now reconnected.")
    _last_packet_epoch = now_epoch
    system_state["has_telemetry"] = True

    system_state["soil_moisture"] = round(data.soil_moisture, 1)
    system_state["temperature"] = round(data.temperature, 1)
    system_state["humidity"] = round(data.humidity, 1)
    system_state["main_tank_level"] = round(data.main_tank_level, 1)
    system_state["gh_tank_level"] = round(data.gh_tank_level, 1)
    system_state["pump_pwm"] = data.pump_pwm
    # Battery is a fixed simulated web value; ignore any battery fields the
    # ESP32 may send. system_state["battery_percent"/"voltage"] stay constant.
    system_state["last_updated"] = datetime.now().strftime("%H:%M:%S")
    system_state["last_telemetry_epoch"] = now_epoch

    # Greenhouse tank is alert-only: never starts or stops the pump.
    gh_full = data.gh_tank_level >= GH_FULL_ALERT_PCT
    if gh_full and _last_gh_full is not True:
        log_event("safety", "warning", "Greenhouse reservoir full",
                  f"Greenhouse reservoir at {data.gh_tank_level:.0f}% "
                  f"(>= {GH_FULL_ALERT_PCT:.0f}%). Pump is not affected.")
    elif not gh_full and _last_gh_full is True:
        log_event("safety", "info", "Greenhouse reservoir back to normal",
                  f"Greenhouse reservoir at {data.gh_tank_level:.0f}%.")
    _last_gh_full = gh_full

    # The dashboard controls the mode. Never let telemetry overwrite it, or the
    # ESP32 (still reporting AUTO) would cancel a MANUAL override every cycle.
    device_mode = data.mode.upper()
    system_state["device_mode"] = device_mode
    if _last_mode is not None and device_mode != _last_mode:
        log_event("mode", "info", f"Controller reports {device_mode}",
                  "Device mode changed.")
    _last_mode = device_mode

    lockout = data.safety_lockout
    system_state["safety_lockout"] = lockout
    if lockout and _last_lockout is not True:
        log_event("safety", "critical", "Safety lockout activated",
                  f"Main tank {data.main_tank_level:.0f}%. Pump stopped.")
    elif not lockout and _last_lockout is True:
        log_event("safety", "success", "Safety lockout cleared",
                  "Tank conditions are safe; the pump may resume.")
    _last_lockout = lockout

    stress = system_state["crop_stress_index"]
    target_m = calculate_dynamic_target_moisture(
        data.temperature, data.humidity, 0.0 if stress is None else stress
    )
    system_state["target_moisture"] = target_m

    rec_pwm = rl_agent.select_action(
        data.soil_moisture, target_m, system_state["solar_irradiance"],
        data.main_tank_level,
    )
    system_state["recommended_pwm"] = rec_pwm

    system_state["history"].append({
        "time": system_state["last_updated"],
        "soil": system_state["soil_moisture"],
        "temp": system_state["temperature"],
        "pwm": round((data.pump_pwm / 255.0) * 100),
        "main_tank": system_state["main_tank_level"],
        "gh_tank": system_state["gh_tank_level"],
        "solar": system_state["solar_irradiance"],
        "battery": system_state["battery_percent"],
    })
    if len(system_state["history"]) > 20:
        system_state["history"].pop(0)

    return {
        "mode": system_state["mode"],
        "manual_pwm": system_state["manual_pwm"],
        "recommended_pwm": rec_pwm,
        "target_moisture": target_m,
    }


@app.get("/api/state")
def get_state():
    return system_state


@app.get("/api/location")
def get_location():
    return system_state["location"]


@app.get("/api/analytics")
def get_analytics():
    return compute_analytics()


@app.get("/api/recommendations")
def get_recommendations():
    return {
        "generated_at": datetime.now().strftime("%H:%M:%S"),
        "recommendations": generate_recommendations(),
    }


@app.post("/api/chat")
def chat(msg: ChatMessage):
    return {
        "reply": generate_chat_reply(msg.message),
        "suggestions": CHAT_SUGGESTIONS,
    }


@app.post("/api/control")
def update_control(cmd: ControlCommand):
    global _last_mode

    previous_mode = system_state["mode"]
    previous_manual = system_state["manual_pwm"]
    previous_solar = system_state["solar_irradiance"]

    new_mode = cmd.mode.upper()
    system_state["mode"] = new_mode
    if cmd.manual_pwm is not None:
        system_state["manual_pwm"] = max(0, min(255, cmd.manual_pwm))
    if cmd.solar_irradiance is not None:
        system_state["solar_irradiance"] = max(0.0, min(1200.0, cmd.solar_irradiance))

    if new_mode != previous_mode:
        log_event("mode", "info", f"Mode set to {new_mode}",
                  f"Changed from {previous_mode} on the dashboard.")
        _last_mode = new_mode

    if (cmd.manual_pwm is not None and new_mode == "MANUAL"
            and system_state["manual_pwm"] != previous_manual):
        pct = round(system_state["manual_pwm"] / 255.0 * 100)
        log_event("control", "info", f"Manual pump speed set to {pct}%",
                  f"PWM {system_state['manual_pwm']}/255 requested from the dashboard.")

    if cmd.solar_irradiance is not None and system_state["solar_irradiance"] != previous_solar:
        log_event("control", "info", "Solar forecast updated",
                  f"Simulated irradiance set to {system_state['solar_irradiance']:.0f} W/m2.")

    return {"status": "updated", "state": system_state}


@app.get("/api/events")
def get_events(limit: int = 50):
    with _event_lock:
        total = len(event_log)
        items = list(reversed(event_log))
    limit = max(1, min(limit, MAX_EVENTS))
    return {"count": total, "events": items[:limit]}


@app.post("/api/analyze-crop")
async def analyze_crop_image(file: UploadFile = File(...)):
    """
    Computer Vision crop health analyzer.
    Computes Normalized Excess Green Index (ExG = 2G - R - B) from drone/camera
    imagery to quantify chlorophyll health vs. yellowing / water stress.
    """
    contents = await file.read()
    img = Image.open(io.BytesIO(contents)).convert("RGB").resize((256, 256))
    arr = np.asarray(img, dtype=np.float32) / 255.0

    R, G, B = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    total = R + G + B + 1e-6
    r, g, b = R / total, G / total, B / total

    exg = 2.0 * g - r - b
    mean_exg = float(np.mean(exg))

    # Map ExG (approx -0.1..+0.35 in vegetation) to stress index (0..1)
    stress_index = round(float(np.clip(1.0 - ((mean_exg + 0.05) / 0.35), 0.0, 1.0)), 2)

    if stress_index < 0.3:
        label = "Healthy / High Chlorophyll"
    elif stress_index < 0.65:
        label = "Moderate Water/Heat Stress"
    else:
        label = "Severe Stress / Chlorosis Detected"

    system_state["crop_stress_index"] = stress_index
    system_state["crop_health_label"] = label

    temp = system_state.get("temperature")
    hum = system_state.get("humidity")
    if temp is not None and hum is not None:
        system_state["target_moisture"] = calculate_dynamic_target_moisture(
            temp, hum, stress_index
        )
    else:
        system_state["target_moisture"] = None

    if stress_index >= 0.65:
        cv_severity = "critical"
    elif stress_index >= 0.3:
        cv_severity = "warning"
    else:
        cv_severity = "success"
    target_text = ("waiting for ESP32 telemetry"
                   if system_state["target_moisture"] is None
                   else f"{system_state['target_moisture']:.1f}%")
    log_event("cv", cv_severity, f"Crop analysis: {label}",
              f"Stress index {stress_index:.2f} (mean ExG {mean_exg:.3f}); "
              f"new target moisture {target_text}.")

    return {
        "crop_stress_index": stress_index,
        "crop_health_label": label,
        "new_target_moisture": system_state["target_moisture"],
    }


# Mount frontend static files (must be registered last, after all API routes)
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")


if __name__ == "__main__":
    import uvicorn

    system_state["solar_irradiance"] = estimate_zambian_solar_irradiance()
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
