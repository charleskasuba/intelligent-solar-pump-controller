#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>
#include <DHT.h>

// ==================== WI-FI & BACKEND CONFIGURATION ====================
// Everything is configured in this single file.
const char* WIFI_SSID = "Pixel_2587";
const char* WIFI_PASS = "password";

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

// I2C 16x2 LCD (SDA = GPIO 21, SCL = GPIO 22). Address is auto-detected.
LiquidCrystal_I2C* lcd = nullptr;

// ==================== TANK & SENSOR CALIBRATION ====================
const float MAIN_TANK_HEIGHT_CM = 38.0;
const float GH_TANK_HEIGHT_CM   = 38.0;

const int SOIL_DRY_RAW = 2500;
const int SOIL_WET_RAW = 1150;

// Battery divider: BATTERY_PIN reads (Vbat * R2 / (R1 + R2)).
// Set the ratio to (R1 + R2) / R2 for your resistor values.
const float BATTERY_DIVIDER_RATIO = 5.0f;
const float BATTERY_EMPTY_V = 10.5f;   // 0%
const float BATTERY_FULL_V  = 12.56f;  // 100% (12.34 V ~ 89%)

// Battery is simulated/fixed on both the web dashboard and the LCD.
const int   SIM_BATTERY_PERCENT = 89;
const float SIM_BATTERY_VOLTAGE = 12.34f;

// ==================== PUMP OPERATING CONDITIONS ====================
// The reservoir tank only blocks pumping when it is too low.
const float RESERVOIR_MIN_PCT    = 30.0;

const float BASE_SOIL_OFF_PCT    = 65.0; // Target moisture fallback

// Pump trigger 1: soil moisture below 65% -> 30 s burst.
const float SOIL_TRIGGER_PCT     = 65.0;

// Pump trigger 2: temperature above 35 C -> 10 s burst.
const float HIGH_TEMP_C          = 35.0;

const int PWM_FREQ     = 2000;
const int PWM_RES      = 8;
const int PUMP_MIN_PWM = 100;
const int PWM_GENTLE   = 155;
const int PWM_FULL     = 230;

// ==================== TIMED PUMP CYCLE ====================
// Soil trigger runs 30 s; high-temperature trigger runs 10 s; then rest.
const unsigned long PUMP_RUN_MS  = 30000UL;  // 30 s burst for dry soil
const unsigned long TEMP_RUN_MS  = 10000UL;  // 10 s burst for high temperature
const unsigned long PUMP_REST_MS = 60000UL;  // 60 s rest before the next burst

// ==================== STATE VARIABLES ====================
int currentPWM = 0;
bool isWatering = false;
bool autoPulseActive = false;
unsigned long autoPulseStart = 0;
unsigned long activePulseDuration = PUMP_RUN_MS;
unsigned long lastPulseEnd = 0;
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

// Wi-Fi connection state (avoids calling WiFi.begin while connecting)
unsigned long wifiAttemptStart = 0;
bool wifiConnecting = false;

DHT dht(DHTPIN, DHTTYPE);
WiFiClientSecure secureClient;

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

void updateLCD(float tempC, float humidityPct, float soilPct, float mainTankPct,
               float ghTankPct, float batteryVoltage) {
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
    lcd->print("B:");
    lcd->print(SIM_BATTERY_PERCENT);
    lcd->print("% ");
    lcd->print(batteryVoltage, 2);
    lcd->print("V");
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
  http.setConnectTimeout(15000);
  http.setTimeout(20000);  // allow time for a cold Render instance to wake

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
  // Battery is simulated on the web dashboard, so it is not sent from the ESP32.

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
    Serial.printf("Dashboard POST failed: %d (%s)\n",
                  httpCode, http.errorToString(httpCode).c_str());

    if (httpCode == -1) {
      Serial.printf("  IP: %s  GW: %s  DNS: %s  RSSI: %d dBm\n",
                    WiFi.localIP().toString().c_str(),
                    WiFi.gatewayIP().toString().c_str(),
                    WiFi.dnsIP().toString().c_str(),
                    WiFi.RSSI());

      IPAddress renderIp;
      if (WiFi.hostByName("intelligent-solar-pump-controller.onrender.com", renderIp)) {
        Serial.print("  Render DNS resolved: ");
        Serial.println(renderIp);

        WiFiClient tcp;
        if (tcp.connect(renderIp, 443)) {
          Serial.println("  TCP Render:443 OK (network allows it)");
          tcp.stop();
        } else {
          Serial.println("  TCP Render:443 FAILED");
        }

        WiFiClient tcp2;
        if (tcp2.connect(IPAddress(1, 1, 1, 1), 443)) {
          Serial.println("  TCP 1.1.1.1:443 OK");
          tcp2.stop();
        } else {
          Serial.println("  TCP 1.1.1.1:443 FAILED -> hotspot has no internet / captive portal");
        }
      } else {
        Serial.println("  Render DNS lookup FAILED -> the hotspot has no internet?");
      }
    }
  }

  http.end();
}

// ==================== WI-FI CONNECTION ====================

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

void startWiFiAttempt() {
  Serial.print("Connecting to Wi-Fi SSID: ");
  Serial.println(WIFI_SSID);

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
  Wire.setClock(100000);
  uint8_t lcdAddr = findLCDAddress();

  if (lcdAddr == 0) {
    Serial.println("No LCD on SDA=21/SCL=22. Trying swapped SDA=22/SCL=21...");
    Wire.end();
    Wire.begin(22, 21);
    Wire.setClock(100000);
    lcdAddr = findLCDAddress();
  }

  if (lcdAddr == 0) {
    Serial.println("LCD not found; trying 0x27 anyway");
    lcdAddr = 0x27;
  }
  lcd = new LiquidCrystal_I2C(lcdAddr, 16, 2);
  lcd->init();
  lcd->backlight();
  lcd->clear();
  lcd->setCursor(0, 0);
  lcd->print("Connecting WiFi");
  lcd->setCursor(0, 1);
  lcd->print(WIFI_SSID);

  WiFi.setAutoReconnect(false);
  WiFi.persistent(false);
  WiFi.setSleep(false);
  WiFi.mode(WIFI_STA);

  scanWiFiNetworks();
  delay(200);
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
    Serial.println("WiFi Connected! IP: " + WiFi.localIP().toString());
    Serial.print("Gateway: "); Serial.println(WiFi.gatewayIP());
    Serial.print("DNS: "); Serial.println(WiFi.dnsIP());
    Serial.printf("RSSI: %d dBm\n", WiFi.RSSI());

    IPAddress renderIp;
    if (WiFi.hostByName("intelligent-solar-pump-controller.onrender.com", renderIp)) {
      Serial.print("Render DNS resolved: ");
      Serial.println(renderIp);
    } else {
      Serial.println("Render DNS lookup FAILED at boot -> no internet on this Wi-Fi?");
    }

    lcd->print("WiFi Connected");
    lcd->setCursor(0, 1);
    lcd->print(WiFi.localIP().toString());
  } else {
    Serial.println("WiFi Offline - will keep retrying in background");
    lcd->print("WiFi Offline");
    lcd->setCursor(0, 1);
    lcd->print("Retrying...");
  }
  delay(1500);
}

void loop() {
  ensureWiFi();

  float tempC = dht.readTemperature();
  float humidityPct = dht.readHumidity();
  int soilRaw = readSoilRawAverage();
  float soilPct = soilRawToPercent(soilRaw);
  float mainTankPct = readTankLevelPercent(TRIG_MAIN_TANK, ECHO_MAIN_TANK, MAIN_TANK_HEIGHT_CM);
  float ghTankPct = readTankLevelPercent(TRIG_GH_TANK, ECHO_GH_TANK, GH_TANK_HEIGHT_CM);
  // Fixed simulated battery values (same as the web dashboard).
  float batteryVoltage = SIM_BATTERY_VOLTAGE;
  int batteryPct = SIM_BATTERY_PERCENT;

  // Hold the last valid ultrasonic reading so brief sensor timeouts do not
  // make the tank jump to 0 on the web dashboard.
  static float lastMainTankPct = -1.0f;
  static float lastGhTankPct = -1.0f;
  if (mainTankPct >= 0.0f) lastMainTankPct = mainTankPct;
  else mainTankPct = lastMainTankPct;
  if (ghTankPct >= 0.0f) lastGhTankPct = ghTankPct;
  else ghTankPct = lastGhTankPct;

  bool safetyLockout = false;

  // Reservoir safety: do not pump when the reservoir is below 30%.
  if (ghTankPct >= 0.0f && ghTankPct < RESERVOIR_MIN_PCT) {
    safetyLockout = true;
    isWatering = false;
    autoPulseActive = false;
    setPumpPWM(0);
    statusReason = "RES LOW";
  }

  // 2. Normal Operation
  if (!safetyLockout) {
    if (controlMode == "MANUAL") {
      // Dashboard Manual Override (runs until changed)
      autoPulseActive = false;
      setPumpPWM(manualPWM);
      statusReason = (manualPWM > 0) ? "MAN ON" : "MAN OFF";
    } else {
      // AUTO: soil below 65% -> 30 s burst; temperature above 35 C -> 10 s burst.
      // The greenhouse tank is alert-only and never affects the pump.
      bool soilDry = soilPct < SOIL_TRIGGER_PCT;
      bool hot = !isnan(tempC) && tempC > HIGH_TEMP_C;
      bool conditionTriggered = soilDry || hot;

      unsigned long now = millis();

      if (autoPulseActive) {
        if (now - autoPulseStart >= activePulseDuration) {
          autoPulseActive = false;
          lastPulseEnd = now;
        }
      } else if (conditionTriggered &&
                 (lastPulseEnd == 0 || now - lastPulseEnd >= PUMP_REST_MS)) {
        autoPulseActive = true;
        autoPulseStart = now;
        // Soil dryness uses 30 s; a heat-only trigger uses 10 s.
        activePulseDuration = soilDry ? PUMP_RUN_MS : TEMP_RUN_MS;
      }

      isWatering = autoPulseActive;

      if (autoPulseActive) {
        int desiredPWM = PWM_GENTLE;
        float deficit = SOIL_TRIGGER_PCT - soilPct;

        if (hot || deficit > 15.0f) {
          desiredPWM = PWM_FULL;
        }

        setPumpPWM(desiredPWM);
        if (hot && !soilDry) {
          statusReason = "TEMP RUN";
        } else {
          statusReason = (desiredPWM >= 200) ? "PUMP HI" : "PUMP LO";
        }
      } else {
        setPumpPWM(0);
        statusReason = conditionTriggered ? "WAIT" : "SOIL OK";
      }
    }
  }

  // 3. Send telemetry and receive commands from Render
  if (millis() - lastSyncTime >= SYNC_INTERVAL_MS) {
    lastSyncTime = millis();
    syncWithDashboard(soilPct, tempC, humidityPct, mainTankPct, ghTankPct,
                      safetyLockout, batteryVoltage, batteryPct);
  }

  updateLCD(tempC, humidityPct, soilPct, mainTankPct, ghTankPct, batteryVoltage);
  delay(2000);
}
