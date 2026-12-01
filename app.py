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
