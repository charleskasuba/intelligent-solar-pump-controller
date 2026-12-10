#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>
#include <DHT.h>
#include <WebServer.h>
#include <BluetoothSerial.h>

// ==================== WIFI & BACKEND CONFIGURATION ====================
// Everything is configured in this single file. No secrets.h needed.
// Replace the two placeholder lines with your own Wi-Fi details before flashing.
const char* WIFI_SSID = "Pixel_2587";
const char* WIFI_PASS = "password";

// SoftAP fallback: connect your phone to this network and open http://192.168.4.1
const char* AP_SSID = "SolarPump";
const char* AP_PASS = "pump12345";   // must be at least 8 characters

// ==================== TRANSPORT MODE ====================
// true  = USB / Bluetooth serial bridge (PC forwards data to Render; ESP32 Wi-Fi not used)
// false = ESP32 connects to Wi-Fi / SoftAP directly
const bool USE_SERIAL_BRIDGE = true;

// Bluetooth Classic SPP name (pair with this from the PC).
// NOTE: Bluetooth Classic is supported on the classic ESP32 (WROOM/WROVER),
// not on ESP32-S3/C3 (those only support BLE).
const char* BT_NAME = "SolarPump-BT";

// Render backend endpoint (HTTPS). Update the host if your Render URL differs.
const char* SERVER_URL = "https://intelligent-solar-pump-controller.onrender.com/api/telemetry";

// ==================== ESP32 PIN DEFINITIONS ====================
#define DHTPIN 4
#define DHTTYPE DHT22
#define SOIL_PIN 34          // ADC1 input-only pin (safe to use alongside Wi-Fi)

// Ultrasonic Sensor 1: Main Tank (3.3V)
#define TRIG_MAIN_TANK 19
#define ECHO_MAIN_TANK 32

// Ultrasonic Sensor 2: Greenhouse Tank (3.3V)
#define TRIG_GH_TANK 5
#define ECHO_GH_TANK 18

// 12V DC Pump via IRLZ44N MOSFET (avoiding GPIO 25 & 26)
#define PUMP_PWM_PIN 27

// 12V battery monitor through a resistor divider (ADC1 input-only pin)
#define BATTERY_PIN 35

// I2C 16x2 LCD (SDA = GPIO 21, SCL = GPIO 22). Address is auto-detected (0x27 or 0x3F).
LiquidCrystal_I2C* lcd = nullptr;

// ==================== TANK & SENSOR CALIBRATION ====================
const float MAIN_TANK_HEIGHT_CM = 38.0;
const float GH_TANK_HEIGHT_CM   = 100.0;

const int SOIL_DRY_RAW = 2500;
const int SOIL_WET_RAW = 1150;

// Battery divider: BATTERY_PIN reads (Vbat * R2 / (R1 + R2)).
// Set the ratio to (R1 + R2) / R2 for your resistor values.
const float BATTERY_DIVIDER_RATIO = 5.0f;
const float BATTERY_EMPTY_V = 10.5f;   // 0%
const float BATTERY_FULL_V  = 12.56f;  // 100% (12.34 V ~ 89%)

// ==================== PUMP OPERATING CONDITIONS ====================
const float MAIN_TANK_MIN_PCT    = 15.0; // Dry-run cutoff below 15%
const float MAIN_TANK_RESUME_PCT = 20.0; // Resume threshold after dry-run lockout
const float GH_TANK_MAX_PCT      = 90.0; // Overflow cutoff above 90%

const float BASE_SOIL_ON_PCT     = 50.0; // Legacy reference
const float BASE_SOIL_OFF_PCT    = 65.0; // Target moisture fallback

// Pump trigger: run a 30 s burst whenever soil moisture is below this value.
const float SOIL_TRIGGER_PCT     = 80.0;

const float HIGH_TEMP_C          = 32.0;
const float LOW_HUMIDITY_PCT     = 45.0;
const float HEAT_BOOST_PCT       = 5.0;

const int PWM_FREQ     = 2000;
const int PWM_RES      = 8;
const int PUMP_MIN_PWM = 100;
const int PWM_GENTLE   = 155;
const int PWM_FULL     = 230;

// ==================== TIMED PUMP CYCLE ====================
// When a watering condition triggers, the pump runs for 30 seconds, then rests.
const unsigned long PUMP_RUN_MS  = 30000UL;  // 30 s pump burst
const unsigned long PUMP_REST_MS = 60000UL;  // 60 s rest before the next burst

// ==================== STATE VARIABLES ====================
int currentPWM = 0;
bool isWatering = false;
bool autoPulseActive = false;
unsigned long autoPulseStart = 0;
unsigned long lastPulseEnd = 0;
bool dryRunLockout = false;
bool showTankPage = false;
String statusReason = "IDLE";

// Dashboard Sync Variables
String controlMode = "AUTO"; // "AUTO" or "MANUAL" from dashboard
int manualPWM = 0;
int rlRecommendedPWM = 0;
float rlTargetMoisture = 55.0;
bool backendSynced = false;

unsigned long lastSyncTime = 0;
const unsigned long SYNC_INTERVAL_MS = 3000; // Send telemetry every 3 seconds

// Wi-Fi connection state (avoids calling WiFi.begin while a connection is in progress)
unsigned long wifiAttemptStart = 0;
bool wifiConnecting = false;

DHT dht(DHTPIN, DHTTYPE);
WiFiClientSecure secureClient;
WebServer server(80);
BluetoothSerial SerialBT;

// Latest readings shared with the local SoftAP web page
float gSoil = 0.0f;
float gTemp = 0.0f;
float gHum = 0.0f;
float gMainTank = 0.0f;
float gGhTank = 0.0f;
float gBatteryVoltage = 0.0f;
int gBatteryPercent = 0;
bool gLockout = false;
String gStatus = "IDLE";

// ==================== SENSOR FUNCTIONS ====================

float readUltrasonicDistanceCm(int trigPin, int echoPin) {
  digitalWrite(trigPin, LOW);
  delayMicroseconds(2);
  digitalWrite(trigPin, HIGH);
  delayMicroseconds(10);
  digitalWrite(trigPin, LOW);

  long duration = pulseIn(echoPin, HIGH, 30000);
  if (duration == 0) return -1.0;
  return (duration * 0.0343f) / 2.0f;
}

float readTankLevelPercent(int trigPin, int echoPin, float tankHeightCm) {
  float distanceCm = readUltrasonicDistanceCm(trigPin, echoPin);
  if (distanceCm < 0.0f) return -1.0;
  float waterHeightCm = constrain(tankHeightCm - distanceCm, 0.0f, tankHeightCm);
  return (waterHeightCm / tankHeightCm) * 100.0f;
}

int readSoilRawAverage() {
  long total = 0;
  for (int i = 0; i < 10; i++) {
    total += analogRead(SOIL_PIN);
    delay(10);
  }
  return (int)(total / 10);
}

float soilRawToPercent(int rawVal) {
  float pct = ((rawVal - SOIL_DRY_RAW) / (float)(SOIL_WET_RAW - SOIL_DRY_RAW)) * 100.0f;
  return constrain(pct, 0.0f, 100.0f);
}

float readBatteryVoltage() {
  long total = 0;
  for (int i = 0; i < 10; i++) {
    total += analogRead(BATTERY_PIN);
    delay(5);
  }
  float adcVolts = (total / 10.0f) / 4095.0f * 3.3f;
  return adcVolts * BATTERY_DIVIDER_RATIO;
}

int batteryPercentFromVoltage(float voltage) {
  float pct = (voltage - BATTERY_EMPTY_V) / (BATTERY_FULL_V - BATTERY_EMPTY_V) * 100.0f;
  return (int)constrain(pct, 0.0f, 100.0f);
}

// ==================== PUMP & LCD FUNCTIONS ====================

void setPumpPWM(int targetPWM) {
  targetPWM = constrain(targetPWM, 0, 255);
  if (targetPWM > 0 && targetPWM < PUMP_MIN_PWM) {
    targetPWM = PUMP_MIN_PWM;
  }

  while (currentPWM != targetPWM) {
    if (currentPWM < targetPWM) currentPWM += 5;
    else currentPWM -= 5;
    currentPWM = constrain(currentPWM, 0, 255);
    ledcWrite(PUMP_PWM_PIN, currentPWM);
    delay(15);
  }
}

void updateLCD(float tempC, float humidityPct, float soilPct, float mainTankPct, float ghTankPct) {
  if (lcd == nullptr) return;

  lcd->clear();

  if (!showTankPage) {
    lcd->setCursor(0, 0);
    lcd->print("S:");
    lcd->print(soilPct, 0);
    lcd->print("% ");
    lcd->print(statusReason);

    lcd->setCursor(0, 1);
    if (!isnan(tempC) && !isnan(humidityPct)) {
      lcd->print("T:");
      lcd->print(tempC, 1);
      lcd->print("C H:");
      lcd->print(humidityPct, 0);
      lcd->print("%");
    } else {
      lcd->print("DHT22 Read Err");
    }
  } else {
    lcd->setCursor(0, 0);
    lcd->print("M:");
    lcd->print(mainTankPct >= 0.0f ? String(mainTankPct, 0) + "%" : "ERR");
    lcd->print(" GH:");
    lcd->print(ghTankPct >= 0.0f ? String(ghTankPct, 0) + "%" : "ERR");

    lcd->setCursor(0, 1);
    lcd->print(WiFi.status() == WL_CONNECTED ? "WiFi:OK " : "WiFi:-- ");
    lcd->print(controlMode);
  }

  showTankPage = !showTankPage;
}

// ==================== DASHBOARD HTTP SYNC ====================

void syncWithDashboard(float soilPct, float tempC, float humidityPct,
                       float mainTankPct, float ghTankPct, bool safetyLockout,
                       float batteryVoltage, int batteryPct) {
  if (WiFi.status() != WL_CONNECTED) {
    backendSynced = false;
    return;
  }

  HTTPClient http;
  http.setTimeout(8000);  // allow time for a cold Render instance to wake

  String serverUrl = String(SERVER_URL);
  if (serverUrl.startsWith("https")) {
    secureClient.setInsecure();  // Render serves a valid cert; avoids ESP32 clock issues
    http.begin(secureClient, SERVER_URL);
  } else {
    http.begin(SERVER_URL);
  }
  http.addHeader("Content-Type", "application/json");

  StaticJsonDocument<512> doc;
  doc["soil_moisture"]   = soilPct;
  doc["temperature"]     = isnan(tempC) ? 0.0 : tempC;
  doc["humidity"]        = isnan(humidityPct) ? 0.0 : humidityPct;
  doc["main_tank_level"] = mainTankPct < 0.0f ? 0.0 : mainTankPct;
  doc["gh_tank_level"]   = ghTankPct < 0.0f ? 0.0 : ghTankPct;
  doc["pump_pwm"]        = currentPWM;
  doc["mode"]            = controlMode;
  doc["safety_lockout"]  = safetyLockout;
  doc["battery_voltage"] = batteryVoltage;
  doc["battery_percent"] = batteryPct;

  String payload;
  serializeJson(doc, payload);

  int httpCode = http.POST(payload);
  if (httpCode == 200) {
    String response = http.getString();
    StaticJsonDocument<512> resDoc;
    DeserializationError err = deserializeJson(resDoc, response);
    if (!err) {
      backendSynced    = true;
      controlMode      = resDoc["mode"] | "AUTO";
      manualPWM        = resDoc["manual_pwm"] | 0;
      rlRecommendedPWM = resDoc["recommended_pwm"] | 0;
      rlTargetMoisture = resDoc["target_moisture"] | BASE_SOIL_OFF_PCT;
    }
  } else {
    backendSynced = false;
    Serial.print("Dashboard POST failed, HTTP code: ");
    Serial.println(httpCode);
  }

  http.end();
}

const char* wifiStatusText(wl_status_t status) {
  switch (status) {
    case WL_IDLE_STATUS:     return "IDLE / connecting";
    case WL_NO_SSID_AVAIL:   return "SSID not found (2.4 GHz? wrong name?)";
    case WL_SCAN_COMPLETED:  return "scan completed";
    case WL_CONNECTED:       return "connected";
    case WL_CONNECT_FAILED:  return "connect failed (wrong password / WPA3?)";
    case WL_CONNECTION_LOST: return "connection lost";
    case WL_DISCONNECTED:    return "disconnected";
    default:                 return "unknown";
  }
}

// ==================== USB / BLUETOOTH SERIAL BRIDGE ====================
String usbCommandLine = "";
String btCommandLine = "";

void sendSerialTelemetry(float soilPct, float tempC, float humidityPct,
                         float mainTankPct, float ghTankPct, bool safetyLockout,
                         float batteryVoltage, int batteryPct) {
  StaticJsonDocument<512> doc;
  doc["soil_moisture"] = soilPct;
  doc["temperature"] = isnan(tempC) ? 0.0 : tempC;
  doc["humidity"] = isnan(humidityPct) ? 0.0 : humidityPct;
  doc["main_tank_level"] = mainTankPct < 0.0f ? 0.0 : mainTankPct;
  doc["gh_tank_level"] = ghTankPct < 0.0f ? 0.0 : ghTankPct;
  doc["pump_pwm"] = currentPWM;
  doc["mode"] = controlMode;
  doc["safety_lockout"] = safetyLockout;
  doc["battery_voltage"] = batteryVoltage;
  doc["battery_percent"] = batteryPct;

  String json;
  serializeJson(doc, json);
  String line = "TEL:" + json;

  Serial.println(line);
  if (SerialBT.hasClient()) {
    SerialBT.println(line);
  }
}

void handleCommandLine(String line) {
  line.trim();
  if (!line.startsWith("CMD:")) return;

  StaticJsonDocument<512> doc;
  if (deserializeJson(doc, line.substring(4))) return;

  if (doc.containsKey("mode")) {
    String m = doc["mode"].as<String>();
    m.toUpperCase();
    if (m == "AUTO" || m == "MANUAL") controlMode = m;
  }
  if (doc.containsKey("manual_pwm")) {
    manualPWM = constrain(doc["manual_pwm"].as<int>(), 0, 255);
  }
  if (doc.containsKey("recommended_pwm")) {
    rlRecommendedPWM = doc["recommended_pwm"] | rlRecommendedPWM;
  }
  if (doc.containsKey("target_moisture")) {
    rlTargetMoisture = doc["target_moisture"] | rlTargetMoisture;
  }
  backendSynced = true;
}

void readCommandsFrom(Stream &stream, String &line) {
  while (stream.available()) {
    char c = (char)stream.read();

    if (c == '\n') {
      handleCommandLine(line);
      line = "";
    } else if (c != '\r') {
      line += c;
      if (line.length() > 600) line = "";
    }
  }
}

void readSerialCommands() {
  readCommandsFrom(Serial, usbCommandLine);
  readCommandsFrom(SerialBT, btCommandLine);
}

void startWiFiAttempt() {
  Serial.print("Connecting to Wi-Fi SSID: ");
  Serial.println(WIFI_SSID);
  Serial.print("Password length: ");
  Serial.println(strlen(WIFI_PASS));

  // Keep AP+STA so the SoftAP stays available during reconnects.
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  wifiAttemptStart = millis();
  wifiConnecting = true;
}

void ensureWiFi() {
  wl_status_t status = WiFi.status();

  if (status == WL_CONNECTED) {
    if (wifiConnecting) {
      wifiConnecting = false;
      Serial.print("Wi-Fi connected. IP: ");
      Serial.println(WiFi.localIP());
    }
    return;
  }

  unsigned long now = millis();

  // An explicit failure means the attempt finished; safe to retry sooner.
  if (status == WL_CONNECT_FAILED ||
      status == WL_NO_SSID_AVAIL ||
      status == WL_CONNECTION_LOST) {
    wifiConnecting = false;
  }

  // Never call WiFi.begin() while the stack is still trying to connect,
  // otherwise the ESP32 logs "sta is connecting, cannot set config".
  unsigned long waitMs = wifiConnecting ? 25000UL : 10000UL;
  if (now - wifiAttemptStart < waitMs) {
    static unsigned long lastStatusPrint = 0;
    if (now - lastStatusPrint >= 5000) {
      lastStatusPrint = now;
      Serial.printf("WiFi status: %s [%d]\n", wifiStatusText(status), status);
    }
    return;
  }

  Serial.printf("Wi-Fi not connected (%s). Retrying...\n", wifiStatusText(status));
  startWiFiAttempt();
}

void scanWiFiNetworks() {
  Serial.println("Scanning for 2.4 GHz Wi-Fi networks...");
  int found = WiFi.scanNetworks();
  if (found <= 0) {
    Serial.println("  No networks found (check the antenna / 2.4 GHz).");
    return;
  }

  bool targetFound = false;
  for (int i = 0; i < found; i++) {
    bool target = (WiFi.SSID(i) == WIFI_SSID);
    if (target) targetFound = true;
    Serial.printf("  %s (%d dBm)%s\n",
                  WiFi.SSID(i).c_str(), WiFi.RSSI(i),
                  target ? "  <-- target SSID" : "");
  }
  WiFi.scanDelete();

  if (!targetFound) {
    Serial.println("  Target SSID NOT found in the 2.4 GHz scan.");
    Serial.println("  The hotspot is probably 5 GHz, turned off, or has a different name.");
  }
}

// ==================== LOCAL SOFTAP WEB PAGE ====================
static const char LOCAL_PAGE[] = R"page(<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Solar Pump Local</title>
<style>
body{font-family:system-ui,sans-serif;background:#0f172a;color:#f1f5f9;margin:0;padding:16px}
h1{font-size:1.15rem;color:#10b981;margin:0 0 12px}
.card{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:14px;margin-bottom:12px}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:10px}
.label{font-size:.72rem;color:#94a3b8}
.v{font-size:1.35rem;font-weight:700;color:#10b981}
button{padding:10px 12px;border:0;border-radius:8px;margin:4px 4px 0 0;background:#334155;color:#fff;font-weight:600}
.on{background:#10b981;color:#06281e}.off{background:#ef4444}
</style></head><body>
<h1>Solar Pump - Local Control</h1>
<div class="card"><div class="grid">
<div><div class="label">Soil Moisture</div><div class="v" id="soil">--</div></div>
<div><div class="label">Temperature</div><div class="v" id="temp">--</div></div>
<div><div class="label">Main Tank</div><div class="v" id="main">--</div></div>
<div><div class="label">GH Tank</div><div class="v" id="gh">--</div></div>
<div><div class="label">Battery</div><div class="v" id="bat">--</div></div>
<div><div class="label">Pump</div><div class="v" id="pwm">--</div></div>
</div></div>
<div class="card">
<div>Mode: <b id="mode">--</b> | <span id="status">--</span></div>
<div style="margin-top:8px">
<button class="on" onclick="cmd('mode=AUTO')">AUTO</button>
<button class="off" onclick="cmd('mode=MANUAL&pwm=0')">PUMP OFF</button>
<button onclick="cmd('mode=MANUAL&pwm=155')">GENTLE</button>
<button onclick="cmd('mode=MANUAL&pwm=230')">FULL</button>
</div></div>
<script>
function cmd(q){fetch('/api/control?'+q);}
async function refresh(){
  try{
    const d=await (await fetch('/api/state')).json();
    document.getElementById('soil').textContent=d.soil_moisture.toFixed(1)+'%';
    document.getElementById('temp').textContent=d.temperature.toFixed(1)+' C';
    document.getElementById('main').textContent=d.main_tank_level.toFixed(0)+'%';
    document.getElementById('gh').textContent=d.gh_tank_level.toFixed(0)+'%';
    document.getElementById('bat').textContent=d.battery_percent+'% '+d.battery_voltage.toFixed(2)+'V';
    document.getElementById('pwm').textContent=Math.round(d.pump_pwm/255*100)+'%';
    document.getElementById('mode').textContent=d.mode;
    document.getElementById('status').textContent=d.status;
  }catch(e){}
}
setInterval(refresh,2000);refresh();
</script></body></html>)page";

void handleLocalRoot() {
  server.send(200, "text/html", LOCAL_PAGE);
}

void handleLocalState() {
  String json = "{";
  json += "\"soil_moisture\":" + String(gSoil, 1) + ",";
  json += "\"temperature\":" + String(gTemp, 1) + ",";
  json += "\"humidity\":" + String(gHum, 1) + ",";
  json += "\"main_tank_level\":" + String(gMainTank, 1) + ",";
  json += "\"gh_tank_level\":" + String(gGhTank, 1) + ",";
  json += "\"battery_voltage\":" + String(gBatteryVoltage, 2) + ",";
  json += "\"battery_percent\":" + String(gBatteryPercent) + ",";
  json += "\"pump_pwm\":" + String(currentPWM) + ",";
  json += "\"mode\":\"" + controlMode + "\",";
  json += "\"lockout\":" + String(gLockout ? "true" : "false") + ",";
  json += "\"status\":\"" + gStatus + "\"";
  json += "}";
  server.send(200, "application/json", json);
}

void handleLocalControl() {
  if (server.hasArg("mode")) {
    String m = server.arg("mode");
    m.toUpperCase();
    if (m == "AUTO" || m == "MANUAL") controlMode = m;
  }
  if (server.hasArg("pwm")) {
    manualPWM = constrain(server.arg("pwm").toInt(), 0, 255);
    controlMode = "MANUAL";
  }
  server.send(200, "application/json", "{\"ok\":true}");
}

void setupLocalWebServer() {
  server.on("/", handleLocalRoot);
  server.on("/api/state", handleLocalState);
  server.on("/api/control", handleLocalControl);
  server.begin();
  Serial.println("Local page: http://192.168.4.1");
}

// Auto-detect the LCD backpack address (PCF8574: 0x20-0x27, PCF8574A: 0x38-0x3F)
uint8_t findLCDAddress() {
  uint8_t preferred = 0;
  uint8_t candidate = 0;

  Serial.println("I2C scan:");
  for (uint8_t addr = 1; addr < 127; addr++) {
    Wire.beginTransmission(addr);
    if (Wire.endTransmission() == 0) {
      Serial.printf("  found 0x%02X\n", addr);
      if ((addr == 0x27 || addr == 0x3F) && preferred == 0) {
        preferred = addr;
      } else if (((addr >= 0x20 && addr <= 0x27) ||
                  (addr >= 0x38 && addr <= 0x3F)) && candidate == 0) {
        candidate = addr;
      }
    }
  }
  return preferred != 0 ? preferred : candidate;
}

// ==================== SETUP & LOOP ====================

void setup() {
  Serial.begin(115200);
  delay(200);
  Serial.println();
  Serial.println("=== Solar Pump Controller booting ===");

  dht.begin();

  pinMode(TRIG_MAIN_TANK, OUTPUT);
  pinMode(ECHO_MAIN_TANK, INPUT);
  pinMode(TRIG_GH_TANK, OUTPUT);
  pinMode(ECHO_GH_TANK, INPUT);

  ledcAttach(PUMP_PWM_PIN, PWM_FREQ, PWM_RES);
  ledcWrite(PUMP_PWM_PIN, 0);

  Wire.begin(21, 22);
  uint8_t lcdAddr = findLCDAddress();
  if (lcdAddr == 0) {
    Serial.println("LCD not found on 0x27/0x3F, trying 0x27 anyway");
    lcdAddr = 0x27;
  }
  lcd = new LiquidCrystal_I2C(lcdAddr, 16, 2);
  lcd->init();
  lcd->backlight();
  lcd->clear();
  lcd->setCursor(0, 0);

  if (USE_SERIAL_BRIDGE) {
    Serial.println("BRIDGE MODE: Wi-Fi disabled, using USB + Bluetooth serial.");

    // Bluetooth Classic SPP: pair the PC with BT_NAME and use its COM port.
    SerialBT.begin(BT_NAME);
    Serial.print("Bluetooth started: ");
    Serial.println(BT_NAME);
    Serial.println("Pair 'SolarPump-BT' on the PC, then run the bridge on its COM port.");

    lcd->print("BT Bridge Mode");
    lcd->setCursor(0, 1);
    lcd->print(BT_NAME);
    delay(1000);
    return;  // skip all Wi-Fi setup
  }

  lcd->print("Connecting WiFi");
  lcd->setCursor(0, 1);
  lcd->print(WIFI_SSID);

  WiFi.setAutoReconnect(false);
  WiFi.persistent(false);
  WiFi.setSleep(false);

  // Scan first (in STA mode), then start the AP so scanning cannot hide it.
  WiFi.mode(WIFI_STA);
  scanWiFiNetworks();
  delay(200);

  // SoftAP fallback so the pump can always be controlled locally.
  WiFi.mode(WIFI_AP_STA);
  bool apStarted = WiFi.softAP(AP_SSID, AP_PASS, 1, 0, 4);
  Serial.print("SoftAP: ");
  Serial.println(apStarted ? "started" : "FAILED");
  Serial.print("SoftAP SSID: ");
  Serial.println(AP_SSID);
  Serial.print("SoftAP IP: ");
  Serial.println(WiFi.softAPIP());
  setupLocalWebServer();

  startWiFiAttempt();

  unsigned long wifiStart = millis();
  unsigned long lastPrint = 0;
  while (WiFi.status() != WL_CONNECTED && millis() - wifiStart < 20000) {
    delay(500);
    Serial.print(".");
    if (millis() - lastPrint >= 5000) {
      lastPrint = millis();
      Serial.printf(" [%s]", wifiStatusText(WiFi.status()));
    }
  }
  Serial.println();

  lcd->clear();
  lcd->setCursor(0, 0);
  if (WiFi.status() == WL_CONNECTED) {
    Serial.println("\nWiFi Connected! IP: " + WiFi.localIP().toString());
    lcd->print("WiFi Connected");
    lcd->setCursor(0, 1);
    lcd->print(WiFi.localIP().toString());
  } else {
    Serial.println("\nWiFi Offline - SoftAP local mode");
    Serial.print("Open http://");
    Serial.println(WiFi.softAPIP());
    lcd->print("AP Local Mode");
    lcd->setCursor(0, 1);
    lcd->print(WiFi.softAPIP().toString());
  }
  delay(1500);
}

void loop() {
  if (!USE_SERIAL_BRIDGE) {
    ensureWiFi();
    server.handleClient();
  }

  readSerialCommands();

  float tempC = dht.readTemperature();
  float humidityPct = dht.readHumidity();
  int soilRaw = readSoilRawAverage();
  float soilPct = soilRawToPercent(soilRaw);
  float mainTankPct = readTankLevelPercent(TRIG_MAIN_TANK, ECHO_MAIN_TANK, MAIN_TANK_HEIGHT_CM);
  float ghTankPct = readTankLevelPercent(TRIG_GH_TANK, ECHO_GH_TANK, GH_TANK_HEIGHT_CM);
  float batteryVoltage = readBatteryVoltage();
  int batteryPct = batteryPercentFromVoltage(batteryVoltage);

  // Publish the latest readings to the local SoftAP page
  gSoil = soilPct;
  gTemp = isnan(tempC) ? 0.0f : tempC;
  gHum = isnan(humidityPct) ? 0.0f : humidityPct;
  gMainTank = mainTankPct;
  gGhTank = ghTankPct;
  gBatteryVoltage = batteryVoltage;
  gBatteryPercent = batteryPct;

  bool safetyLockout = false;

  // 1. Highest-Priority Hardware Safety Interlocks
  if (mainTankPct < 0.0f || ghTankPct < 0.0f) {
    safetyLockout = true;
    isWatering = false;
    setPumpPWM(0);
    statusReason = "SENS ERR";
  } else {
    if (mainTankPct < MAIN_TANK_MIN_PCT) {
      dryRunLockout = true;
    } else if (mainTankPct >= MAIN_TANK_RESUME_PCT) {
      dryRunLockout = false;
    }

    if (dryRunLockout) {
      safetyLockout = true;
      isWatering = false;
      setPumpPWM(0);
      statusReason = "LOW TANK";
    } else if (ghTankPct >= GH_TANK_MAX_PCT) {
      safetyLockout = true;
      isWatering = false;
      setPumpPWM(0);
      statusReason = "GH FULL";
    }
  }

  gLockout = safetyLockout;

  // Cancel any running pulse if a safety interlock engages
  if (safetyLockout && autoPulseActive) {
    autoPulseActive = false;
    lastPulseEnd = millis();
  }

  // 2. Normal Operation (When Safe)
  if (!safetyLockout) {
    if (controlMode == "MANUAL") {
      // Dashboard Manual Override (runs until changed)
      autoPulseActive = false;
      setPumpPWM(manualPWM);
      statusReason = (manualPWM > 0) ? "MAN ON" : "MAN OFF";
    } else {
      // AUTO Mode: local sensor control only (temperature, moisture, tank levels)
      // Soil moisture drives the pump; tank levels act only as safety limits.
      bool soilDry = soilPct < SOIL_TRIGGER_PCT;      // moisture below 80%
      bool conditionTriggered = soilDry;

      unsigned long now = millis();

      if (autoPulseActive) {
        // Stop after the 30 second burst
        if (now - autoPulseStart >= PUMP_RUN_MS) {
          autoPulseActive = false;
          lastPulseEnd = now;
        }
      } else if (conditionTriggered &&
                 (lastPulseEnd == 0 || now - lastPulseEnd >= PUMP_REST_MS)) {
        // A sensor condition triggered and the rest period elapsed: new 30 s burst
        autoPulseActive = true;
        autoPulseStart = now;
      }

      isWatering = autoPulseActive;

      if (autoPulseActive) {
        int desiredPWM = PWM_GENTLE;
        float deficit = SOIL_TRIGGER_PCT - soilPct;

        if (tempC >= HIGH_TEMP_C || deficit > 15.0f) {
          // Hot conditions or a large moisture deficit -> full flow
          desiredPWM = PWM_FULL;
        }

        // Low main tank -> ration water
        if (mainTankPct < 35.0f) {
          desiredPWM = PWM_GENTLE;
        }

        setPumpPWM(desiredPWM);
        statusReason = (desiredPWM >= 200) ? "PUMP HI" : "PUMP LO";
      } else {
        setPumpPWM(0);
        statusReason = conditionTriggered ? "WAIT" : "SOIL OK";
      }
    }
  }

  // 3. Send telemetry (USB bridge or Wi-Fi) and receive commands
  if (millis() - lastSyncTime >= SYNC_INTERVAL_MS) {
    lastSyncTime = millis();
    if (USE_SERIAL_BRIDGE) {
      sendSerialTelemetry(soilPct, tempC, humidityPct, mainTankPct, ghTankPct,
                          safetyLockout, batteryVoltage, batteryPct);
    } else {
      syncWithDashboard(soilPct, tempC, humidityPct, mainTankPct, ghTankPct,
                        safetyLockout, batteryVoltage, batteryPct);
    }
  }

  gStatus = statusReason;

  updateLCD(tempC, humidityPct, soilPct, mainTankPct, ghTankPct);

  // Service the local page / serial commands while waiting for the next cycle
  unsigned long waitStart = millis();
  while (millis() - waitStart < 2000) {
    if (!USE_SERIAL_BRIDGE) server.handleClient();
    readSerialCommands();
    delay(10);
  }
}