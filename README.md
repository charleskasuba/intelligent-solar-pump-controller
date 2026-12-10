# Intelligent Solar Water Pump Controller

Three-tier AgriTech system for a solar-powered DC irrigation pump with:

- **ESP32 firmware** — capacitive soil moisture, DHT22, dual ultrasonic tank levels, MOSFET PWM pump drive, SIM800L SMS control, hardware dry-run/overflow interlocks, Wi-Fi sync with the backend.
- **FastAPI backend** — tabular **Q-Learning** irrigation policy, **ExG computer-vision** crop-stress analyzer, dynamic moisture targeting, solar-irradiance forecast proxy, REST APIs.
- **Dashboard** — responsive vanilla HTML/CSS/JS control center with live gauges, tank visualizers, telemetry trend chart, **system analytics**, **severity-ranked recommendations**, a filterable **timestamped event/alert log**, manual/RL overrides, a crop-image uploader, a live-GPS OpenStreetMap, and a programmed **AI chatbot** for feature-phone-style Q&A.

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
| POST   | `/api/chat`       | Programmed Q&A chatbot (keyword intents + live answers) |
| GET    | `/api/location`   | Farm coordinates used by the map      |
| GET    | `/api/analytics`  | Rolling analytics (efficiency, runtime, trends, water saving) |
| GET    | `/api/recommendations` | Actionable recommendations with severity |
| GET    | `/api/events`     | Timestamped event/alert log (`?limit=50`) |

### Live data only (no demo values)

Sensor fields start as `null` and the dashboard shows `--` / "Waiting for ESP32 telemetry" until the controller posts to `/api/telemetry`. There are no seeded soil, temperature, humidity, tank, PWM or crop-stress values. `GET /api/state` exposes `has_telemetry` so any client can detect the live/offline state. The solar irradiance value is a server-side forecast (not an ESP32 sensor) and can be overridden from the dashboard.

The ESP32 should POST its JSON telemetry to:

```
https://<your-app>.onrender.com/api/telemetry
```

and it will receive back `mode`, `manual_pwm`, `recommended_pwm` and `target_moisture` in the same response.

Optional battery fields are accepted in the same telemetry body (the ESP32 sketch sends them from GPIO 35):

```json
{ "battery_percent": 89, "battery_voltage": 12.34 }
```

The dashboard battery card shows the requested seed of **89% / 12.34 V** until the ESP32 reports its own reading, then switches to live values. The ESP32 maps 10.5-12.56 V to 0-100% (`12.34 V ≈ 89%`); adjust `BATTERY_DIVIDER_RATIO` and the empty/full voltages in `code/code.ino` for your resistor divider.

### Weather conditions

The **Weather Conditions** card calls the free Open-Meteo API from the browser using the live GPS location (falling back to the configured farm coordinates). It shows current temperature, condition, humidity, wind, rain, rain probability and a 3-day forecast. No API key is required, and the **Refresh weather** button forces an update. Weather is fetched at most every 10 minutes unless the location moves significantly.

## Deploy to Render

> **Python version:** Render now defaults to Python 3.14, where the pinned `numpy`/`pillow`/`pydantic` versions have no prebuilt wheels and the build fails compiling Rust. This repo includes a `.python-version` file (`3.12.4`) so Render installs Python 3.12. If you still see `Using Python version 3.14`, add a `PYTHON_VERSION=3.12.4` environment variable to the service and redeploy.

1. Push this repository to GitHub.
2. In Render, choose **New + → Blueprint** and select this repo (it reads `render.yaml`), or create a **Web Service** manually:
   - **Environment:** Python 3
   - **Build command:** `pip install -r requirements.txt`
   - **Start command:** `uvicorn app:app --host 0.0.0.0 --port $PORT`
3. After deploy, note your URL: `https://<your-app>.onrender.com`.
4. Point the firmware at `https://<your-app>.onrender.com/api/telemetry`.

### Farm location (live browser GPS)

The **Farm Location** map uses the browser **Geolocation API** (`navigator.geolocation.watchPosition`), so it shows the user's live position with an accuracy circle and updates continuously. Browsers only allow geolocation on **HTTPS or localhost** — Render serves HTTPS, so it works there. The user must grant location permission.

Click **Use my live location** to re-request/re-center. If geolocation is denied or unavailable, the map falls back to the configured farm reference:

| Variable        | Default              | Meaning                    |
|-----------------|----------------------|----------------------------|
| `FARM_NAME`     | `Lusaka Farm, Zambia`| Fallback label             |
| `FARM_LAT`      | `-15.3875`           | Fallback latitude          |
| `FARM_LON`      | `28.3228`            | Fallback longitude         |
| `FARM_RADIUS_M` | `750`                | Fallback circle radius (m) |

Set these in Render → Environment if you want a specific default reference.

### Programmed chatbot

The floating **Ask AI** button opens a rule-based assistant (`/api/chat`). It matches keyword intents and answers with live telemetry where useful. Topics include system status, soil, tanks, pump/PWM, safety lockouts, solar, AUTO/RL mode, manual overrides, SMS commands, crop-health CV, Wi-Fi/offline behaviour, troubleshooting, analytics and farm location. Suggested questions appear as clickable chips.

### Analytics & recommendations

The backend keeps a rolling telemetry window and computes (`/api/analytics`):

- Efficiency score (0–100) from soil-vs-target closeness, tank reserve and crop health
- Pump runtime % and average PWM duty
- Average/min/max soil, temperature and tank levels
- Soil trend (rising / falling / stable)
- Water saving vs. full duty
- Telemetry age (staleness)

`/api/recommendations` turns those metrics into severity-ranked actions (`critical`, `warning`, `info`, `success`) covering safety lockouts, low tanks, dry/over-wet soil, heat stress, crop stress, solar windows, water rationing, stale telemetry and fallback guidance. Both are shown as dashboard cards and can also be asked via the chatbot.

### Event & alert log

The backend records timestamped events (`/api/events`, newest first, capped at 200):

- **Safety** — lockout activated/cleared
- **Mode** — mode changes reported by the controller or set on the dashboard
- **Control** — manual pump speed and solar-forecast overrides
- **Crop CV** — every image analysis result with its stress index
- **Telemetry** — link established and gaps longer than 20 s
- **System** — backend startup

The dashboard **Event & Alert Log** card is filterable by category and refreshes every 5 s. Ask the chatbot "show recent alerts" for a summary.

> Free Render instances sleep after inactivity. The first request after idling can take ~30-60s; the ESP32 firmware uses an 8s HTTP timeout and its local edge fallback so the pump keeps running safely while the backend wakes.

## Firmware setup

The active ESP32 sketch is **`code/code.ino`** (16x2 I2C LCD, DHT22, dual ultrasonic tanks, MOSFET PWM). Everything is configured in this single file — no extra headers. It posts to the Render backend over HTTPS and reads control commands back.

Edit the configuration block at the top of `code/code.ino`:

```cpp
const char* WIFI_SSID = "YOUR_WIFI_SSID";
const char* WIFI_PASS = "YOUR_WIFI_PASSWORD";
const char* SERVER_URL = "https://<your-app>.onrender.com/api/telemetry";
```

> Keep your Wi-Fi password out of GitHub. The committed file uses placeholders; type your real SSID/password in the Arduino IDE before flashing.

Install libraries via Arduino Library Manager:

- DHT sensor library (Adafruit)
- Adafruit Unified Sensor
- ArduinoJson **6.21.x**
- LiquidCrystal_I2C

Board: **ESP32 Dev Module** (Arduino ESP32 core 3.x; `ledcAttach`/`ledcWrite`).

Battery monitoring uses GPIO 35 through a resistor divider. Set `BATTERY_DIVIDER_RATIO = (R1 + R2) / R2` for your resistors (default `5.0` for a divider that keeps the ADC below 3.3 V on a 12 V battery). With `BATTERY_EMPTY_V = 10.5` and `BATTERY_FULL_V = 12.56`, a reading of 12.34 V reports about 89%.

**Timed pump cycle (local sensor control only):** in AUTO mode the pump is driven only by **temperature and soil moisture**; tank levels act as safety limits, not triggers — the backend/RL recommended PWM is no longer used to actuate the pump. A 30 s burst triggers when soil moisture is below **80%** (`SOIL_TRIGGER_PCT`).

It then rests 60 s (`PUMP_REST_MS`) before another burst if the soil is still below 80%. Full flow is used when it is hot (`>= 32 °C`) or when the moisture deficit is large; otherwise gentle flow. If the main tank is below 35% it always uses gentle flow to ration water. Safety cutoffs remain: main tank < 15% and greenhouse tank > 90%. The greenhouse level never starts the pump. Manual mode still runs continuously.

**Wi-Fi troubleshooting:** the ESP32 only supports **2.4 GHz** networks and WPA2. At boot the sketch scans for networks and prints each SSID to the Serial Monitor (115200 baud), marking the target SSID. It then prints the connection status every 5 s:

- `SSID not found` — wrong SSID, hotspot off, or a 5 GHz-only hotspot.
- `connect failed (wrong password / WPA3?)` — re-check the password; set security to WPA2.
- `connected` — the IP address is printed.

If your SSID is not listed, move closer or enable the 2.4 GHz band (on iPhone turn on "Maximize Compatibility"; on Android set the hotspot band to 2.4 GHz). The reconnect logic waits for an attempt to finish before retrying, avoiding the `sta is connecting, cannot set config` error.

### SoftAP local control (works without Wi-Fi)

The ESP32 runs in **AP+STA** mode and always broadcasts its own access point:

- SSID: **SolarPump**
- Password: **pump12345**
- Local dashboard: **http://192.168.4.1**

Connect your phone to `SolarPump` and open `192.168.4.1` to see live readings and switch AUTO/MANUAL or set pump speed. Change `AP_SSID` / `AP_PASS` in `code/code.ino` if you want different credentials.

> SoftAP has no internet by itself, so the **Render dashboard only updates when the ESP32 also connects to a 2.4 GHz Wi-Fi network** (STA). The local page keeps working regardless.

The AP name is exactly **`SolarPump`** (no space, capital S and P). At boot the Serial Monitor should print:

```
=== Solar Pump Controller booting ===
SoftAP: started
SoftAP SSID: SolarPump
SoftAP IP: 192.168.4.1
```

If the AP does not appear: confirm the latest `code.ino` was actually uploaded (no compile errors), make sure the board is powered from a strong 5 V supply (Wi-Fi draws a current spike), and toggle your phone’s Wi-Fi off/on. If Serial never prints the boot banner, the sketch did not upload.

### USB / Bluetooth serial bridge (no ESP32 Wi-Fi at all)

If the ESP32 Wi-Fi/SoftAP cannot be used, keep `USE_SERIAL_BRIDGE = true` at the top of `code/code.ino`. The ESP32 then skips all Wi-Fi/SoftAP code and instead:

- prints `TEL:{...}` JSON every 3 seconds over **USB Serial and Bluetooth Classic (SPP)**,
- reads `CMD:{...}` lines from either transport and applies `mode` / `manual_pwm`.

**Bluetooth (recommended if USB is unreliable):**

1. Power the ESP32 and pair **`SolarPump-BT`** from your PC’s Bluetooth settings.
2. Windows creates a “Standard Serial over Bluetooth link” COM port (Device Manager → Ports). Use the **outgoing** one.
3. Run the bridge:

```bash
pip install -r bridge/requirements.txt
python bridge/serial_bridge.py --url https://your-app.onrender.com
```

The script auto-detects the Bluetooth COM port; or pin it with `--port COMx`.

Bluetooth Classic is available on the classic ESP32 (WROOM/WROVER). ESP32-S3/C3 only support BLE, so use USB for those boards.

**USB:** run the same command; it auto-detects the USB COM port. The bridge POSTs each `TEL:` to `/api/telemetry`, then writes the returned command back to the ESP32 as `CMD:`. The Render dashboard (including its controls) works normally because the PC is now the ESP32’s network link.

Set `USE_SERIAL_BRIDGE = false` to go back to direct ESP32 Wi-Fi/SoftAP.

**LCD:** the 16x2 I2C address is auto-detected (PCF8574 `0x20-0x27`, PCF8574A `0x38-0x3F`) and the scan is printed to the Serial monitor. If the screen is blank, check the contrast potentiometer, the 5 V/GND wiring and the SDA=21 / SCL=22 connections.

> `firmware/esp32_controller/esp32_controller.ino` is kept as a reference variant (SIM800L SMS + different pin map). Use `code/code.ino` for the LCD build.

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

## Credits

Developed by **Julius Ngongola, Aggrey, Martin Mwila, Aaron Mwale** — CBU Students.
