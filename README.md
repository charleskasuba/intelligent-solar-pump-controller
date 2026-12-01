# Intelligent Solar Water Pump Controller

Three-tier AgriTech system for a solar-powered DC irrigation pump with:

- **ESP32 firmware** — capacitive soil moisture, DHT22, dual ultrasonic tank levels, MOSFET PWM pump drive, SIM800L SMS control, hardware dry-run/overflow interlocks, Wi-Fi sync with the backend.
- **FastAPI backend** — tabular **Q-Learning** irrigation policy, **ExG computer-vision** crop-stress analyzer, dynamic moisture targeting, solar-irradiance forecast proxy, REST APIs.
- **Dashboard** — responsive vanilla HTML/CSS/JS control center with live gauges, tank visualizers, telemetry trend chart, manual/RL overrides, and a crop-image uploader.

## Project structure

```
.
├── app.py                     # FastAPI backend (RL + CV + REST)
├── requirements.txt
├── render.yaml                # Render blueprint
├── Procfile
├── static/
│   ├── index.html
│   ├── style.css
│   └── app.js
└── firmware/
    └── esp32_controller/
        └── esp32_controller.ino
```

## Run locally

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 8000
```

Open http://localhost:8000

## API

| Method | Path              | Purpose                              |
|--------|-------------------|--------------------------------------|
| GET    | `/healthz`        | Render health check                  |
| POST   | `/api/telemetry`  | ESP32 telemetry in, pump commands out|
| GET    | `/api/state`      | Full system state for the dashboard  |
| POST   | `/api/control`    | Set mode / manual PWM / solar value   |
| POST   | `/api/analyze-crop` | Upload image, get crop stress index |

## Deploy to Render

1. Push this repository to GitHub.
2. In Render, choose **New + → Blueprint** and select this repo (it reads `render.yaml`), or create a **Web Service** manually:
   - **Environment:** Python 3
   - **Build command:** `pip install -r requirements.txt`
   - **Start command:** `uvicorn app:app --host 0.0.0.0 --port $PORT`
3. After deploy, note your URL: `https://<your-app>.onrender.com`.
4. Point the firmware at `https://<your-app>.onrender.com/api/telemetry`.

> Free Render instances sleep after inactivity. The first request after idling can take ~30-60s; the ESP32 firmware uses an 8s HTTP timeout and its local edge fallback so the pump keeps running safely while the backend wakes.

## Firmware setup

Open `firmware/esp32_controller/esp32_controller.ino` and edit:

```cpp
const char* WIFI_SSID  = "YOUR_WIFI_SSID";
const char* WIFI_PASS  = "YOUR_WIFI_PASSWORD";
const char* SERVER_URL = "https://your-app-name.onrender.com/api/telemetry";
const char* FARMER_PHONE = "+260970000000";
```

Install libraries via Arduino Library Manager:

- DHT sensor library (Adafruit)
- Adafruit Unified Sensor
- ArduinoJson **6.21.x**

Board: **ESP32 Dev Module** (Arduino ESP32 core 3.x; `ledcAttach`/`ledcWrite`).

### SMS commands (feature phones)

| SMS        | Effect                          |
|------------|---------------------------------|
| `PUMP ON`  | Manual mode, full speed         |
| `PUMP OFF` | Manual mode, pump off           |
| `AUTO`     | Intelligent RL / sensor mode    |
| `STATUS`   | Reply with current sensor report|

## Safety logic

- Main tank **< 15%** → pump lockout (dry-run protection) + SMS alert.
- Greenhouse reservoir **> 90%** → pump lockout (overflow protection).
- Hardware interlocks always override RL/manual/solar decisions.
- If Wi-Fi is unavailable in AUTO mode, the ESP32 falls back to a local sensor policy.

## Notes

- Backend state is in-memory; restarting the service resets telemetry (fine for a free demo).
- Never commit real Wi-Fi credentials or phone numbers. Keep them as placeholders or use a private `secrets.h`.
