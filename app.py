import io
import math
import os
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
system_state = {
    "soil_moisture": 48.0,
    "temperature": 27.5,
    "humidity": 58.0,
    "main_tank_level": 80.0,
    "gh_tank_level": 45.0,
    "pump_pwm": 0,
    "mode": "AUTO",            # "AUTO" or "MANUAL"
    "manual_pwm": 0,
    "recommended_pwm": 0,
    "safety_lockout": False,
    "solar_irradiance": 780.0,  # W/m2 (simulated daytime irradiance or API fed)
    "crop_stress_index": 0.15,  # 0.0 (Healthy) to 1.0 (Severe Stress) from CV
    "crop_health_label": "Healthy Canopy",
    "target_moisture": 55.0,
    "last_updated": datetime.now().strftime("%H:%M:%S"),
    "location": {
        "name": FARM_NAME,
        "lat": FARM_LAT,
        "lon": FARM_LON,
        "radius_m": FARM_RADIUS_M,
    },
    "history": [],
}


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
]


def _chat_status():
    s = system_state
    pwm_pct = round((s["pump_pwm"] / 255.0) * 100)
    return (
        f"Live system status ({s['last_updated']}):\n"
        f"- Soil moisture: {s['soil_moisture']}% (RL target {s['target_moisture']}%)\n"
        f"- Temperature: {s['temperature']} C | Humidity: {s['humidity']}%\n"
        f"- Main tank: {s['main_tank_level']}% | Greenhouse reservoir: {s['gh_tank_level']}%\n"
        f"- Pump PWM: {s['pump_pwm']}/255 ({pwm_pct}%)\n"
        f"- Mode: {s['mode']} | Safety lockout: {'ACTIVE' if s['safety_lockout'] else 'No'}\n"
        f"- Crop stress: {s['crop_stress_index']} ({s['crop_health_label']})"
    )


def _chat_soil():
    s = system_state
    if s["soil_moisture"] < s["target_moisture"] - 3:
        state = "drier than the target, so irrigation is likely needed."
    elif s["soil_moisture"] > s["target_moisture"] + 5:
        state = "wetter than the target, so the pump should stay off."
    else:
        state = "within the optimal band, so the pump can rest."
    return (
        f"Soil moisture is {s['soil_moisture']}% and the dynamic target is "
        f"{s['target_moisture']}%. The reading is {state}\n"
        "The target rises with heat, dry air and computer-vision crop stress."
    )


def _chat_tank():
    s = system_state
    return (
        f"Main source tank: {s['main_tank_level']}% "
        f"(dry-run cutoff below 15%).\n"
        f"Greenhouse reservoir: {s['gh_tank_level']}% "
        f"(overflow cutoff above 90%).\n"
        "Two HC-SR04 ultrasonic sensors measure these levels continuously."
    )


def _chat_pump():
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
    return (
        "Upload a drone or canopy photo in the Computer Vision card. The analyzer "
        "computes the Excess Green Index (ExG = 2G - R - B): greener pixels mean "
        "healthy chlorophyll, yellowing means water or heat stress.\n"
        f"Current crop stress index: {s['crop_stress_index']} / 1.00 "
        f"({s['crop_health_label']}). Higher stress raises the moisture target "
        "by up to 12% so the RL agent waters sooner."
    )


def _chat_climate():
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


def _chat_help():
    return (
        "I can answer programmed questions about:\n"
        "- Live status, soil moisture, tanks and pump\n"
        "- Safety lockouts, solar power and RL/AUTO mode\n"
        "- Manual overrides and SMS commands\n"
        "- Crop-health CV analysis, Wi-Fi/offline behaviour and farm location\n"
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
    {"keywords": ["save water", "efficiency", "efficient", "conserve", "ration",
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


# ==================== API ENDPOINTS ====================
@app.get("/healthz")
def healthz():
    return {"status": "ok", "time": datetime.now().isoformat()}


@app.post("/api/telemetry")
def receive_telemetry(data: TelemetryPayload):
    system_state["soil_moisture"] = round(data.soil_moisture, 1)
    system_state["temperature"] = round(data.temperature, 1)
    system_state["humidity"] = round(data.humidity, 1)
    system_state["main_tank_level"] = round(data.main_tank_level, 1)
    system_state["gh_tank_level"] = round(data.gh_tank_level, 1)
    system_state["pump_pwm"] = data.pump_pwm
    system_state["mode"] = data.mode.upper()
    system_state["safety_lockout"] = data.safety_lockout
    system_state["last_updated"] = datetime.now().strftime("%H:%M:%S")

    target_m = calculate_dynamic_target_moisture(
        data.temperature, data.humidity, system_state["crop_stress_index"]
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


@app.post("/api/chat")
def chat(msg: ChatMessage):
    return {
        "reply": generate_chat_reply(msg.message),
        "suggestions": CHAT_SUGGESTIONS,
    }


@app.post("/api/control")
def update_control(cmd: ControlCommand):
    system_state["mode"] = cmd.mode.upper()
    if cmd.manual_pwm is not None:
        system_state["manual_pwm"] = max(0, min(255, cmd.manual_pwm))
    if cmd.solar_irradiance is not None:
        system_state["solar_irradiance"] = max(0.0, min(1200.0, cmd.solar_irradiance))
    return {"status": "updated", "state": system_state}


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
    system_state["target_moisture"] = calculate_dynamic_target_moisture(
        system_state["temperature"], system_state["humidity"], stress_index
    )

    return {
        "crop_stress_index": stress_index,
        "crop_health_label": label,
        "new_target_moisture": system_state["target_moisture"],
    }


# Mount frontend static files (must be registered last, after all API routes)
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")


if __name__ == "__main__":
    import uvicorn

    system_state["solar_irradiance"] = estimate_zambian_solar_irradiance() or 750.0
    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
