/*
 * Intelligent Solar Water Pump Controller - ESP32 Firmware
 * ---------------------------------------------------------
 * Hardware:
 *   - Capacitive soil moisture sensor (ADC1)
 *   - DHT22 temperature / humidity
 *   - 2x HC-SR04 ultrasonic tank level sensors
 *   - DC pump via MOSFET + PWM (LEDC)
 *   - SIM800L GSM module for SMS control (feature phones)
 *   - Wi-Fi HTTP(S) link to the FastAPI backend (Render)
 *
 * Libraries (Arduino Library Manager):
 *   - DHT sensor library (Adafruit) 2.x
 *   - Adafruit Unified Sensor
 *   - ArduinoJson 6.21.x  (this sketch uses StaticJsonDocument)
 *
 * ESP32 Arduino core: 3.x (uses ledcAttach/ledcWrite).
 * For core 2.x replace the PWM setup with ledcSetup + ledcAttachPin.
 */

#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include <DHT.h>
#include <HardwareSerial.h>

// ==================== CONFIGURATION (EDIT THESE) ====================
const char* WIFI_SSID = "YOUR_WIFI_SSID";
const char* WIFI_PASS = "YOUR_WIFI_PASSWORD";

// Render deployment URL, e.g. "https://your-app-name.onrender.com/api/telemetry"
const char* SERVER_URL = "https://your-app-name.onrender.com/api/telemetry";

const char* FARMER_PHONE = "+260970000000";  // Zambian number for SMS alerts

// ==================== PIN DEFINITIONS ====================
#define DHTPIN 4
#define DHTTYPE DHT22
#define SOIL_PIN 34          // Analog ADC1 pin (safe to use with Wi-Fi)

#define TRIG_TANK 5          // Main water tank ultrasonic
#define ECHO_TANK 18
#define TRIG_GH 19            // Greenhouse tank/sump ultrasonic
#define ECHO_GH 21

#define PUMP_PWM_PIN 25      // MOSFET gate (via 100-220 ohm resistor)
#define GSM_RX 16            // SIM800L TX -> ESP32 RX
#define GSM_TX 17            // SIM800L RX <- ESP32 TX

// ==================== TANK & SENSOR CALIBRATION ====================
const float MAIN_TANK_HEIGHT_CM = 100.0;
const float GH_TANK_HEIGHT_CM = 50.0;
const int SOIL_DRY_VALUE = 3200;  // Raw ADC in dry air/soil
const int SOIL_WET_VALUE = 1400;  // Raw ADC in saturated soil

// ==================== PWM & HARDWARE OBJECTS ====================
const int PWM_FREQ = 2000;
const int PWM_RES = 8;
int currentPWM = 0;

DHT dht(DHTPIN, DHTTYPE);
HardwareSerial sim800(2);
WiFiClientSecure secureClient;

// ==================== SYSTEM STATE ====================
String controlMode = "AUTO";  // "AUTO" (RL/Sensor) or "MANUAL"
int targetPWM = 0;
float rlTargetMoisture = 55.0;
bool lowTankAlertSent = false;

unsigned long lastSyncTime = 0;
const unsigned long SYNC_INTERVAL = 5000;  // Backend sync every 5 s

unsigned long lastDhtRead = 0;
const unsigned long DHT_INTERVAL = 2000;   // DHT22 min sampling period
float lastTemp = 25.0;
float lastHum = 50.0;

unsigned long lastWifiAttempt = 0;
const unsigned long WIFI_RETRY_INTERVAL = 15000;

// ==================== HELPER FUNCTIONS ====================
float readUltrasonicPercent(int trigPin, int echoPin, float maxHeightCm) {
  digitalWrite(trigPin, LOW);
  delayMicroseconds(2);
  digitalWrite(trigPin, HIGH);
  delayMicroseconds(10);
  digitalWrite(trigPin, LOW);

  long duration = pulseIn(echoPin, HIGH, 30000);  // 30 ms timeout
  if (duration == 0) return -1.0;                 // Timeout / error

  float distanceCm = (duration * 0.0343) / 2.0;
  float waterHeight = constrain(maxHeightCm - distanceCm, 0.0, maxHeightCm);
  return (waterHeight / maxHeightCm) * 100.0;
}

float readSoilMoisturePercent() {
  long sum = 0;
  for (int i = 0; i < 10; i++) {
    sum += analogRead(SOIL_PIN);
    delay(10);
  }
  int avgRaw = sum / 10;
  float pct = map(avgRaw, SOIL_DRY_VALUE, SOIL_WET_VALUE, 0, 100);
  return constrain(pct, 0.0, 100.0);
}

void setPumpSpeedSmooth(int desiredPWM) {
  desiredPWM = constrain(desiredPWM, 0, 255);
  // Deadband compensation: DC pumps typically stall below ~35% duty cycle
  if (desiredPWM > 0 && desiredPWM < 95) desiredPWM = 95;

  while (currentPWM != desiredPWM) {
    if (currentPWM < desiredPWM) currentPWM += 5;
    else currentPWM -= 5;
    currentPWM = constrain(currentPWM, 0, 255);
    ledcWrite(PUMP_PWM_PIN, currentPWM);
    delay(15);
  }
}

void sendSMS(String number, String message) {
  sim800.println("AT+CMGF=1");
  delay(200);
  sim800.print("AT+CMGS=\"");
  sim800.print(number);
  sim800.println("\"");
  delay(200);
  sim800.print(message);
  delay(200);
  sim800.write(26);  // CTRL+Z
  delay(1000);
}

void checkIncomingSMS(float soil, float temp, float hum, float mainTank, float ghTank) {
  if (!sim800.available()) return;

  String sms = sim800.readString();
  sms.toUpperCase();

  if (sms.indexOf("PUMP ON") >= 0) {
    controlMode = "MANUAL";
    targetPWM = 255;
    sendSMS(FARMER_PHONE, "OK: Pump turned ON (Manual Mode).");
  } else if (sms.indexOf("PUMP OFF") >= 0) {
    controlMode = "MANUAL";
    targetPWM = 0;
    sendSMS(FARMER_PHONE, "OK: Pump turned OFF (Manual Mode).");
  } else if (sms.indexOf("AUTO") >= 0) {
    controlMode = "AUTO";
    sendSMS(FARMER_PHONE, "OK: Switched to Intelligent AUTO Mode.");
  } else if (sms.indexOf("STATUS") >= 0) {
    String report = "SOLAR PUMP STATUS:\nSoil: " + String(soil, 1) + "%\n" +
                    "Temp: " + String(temp, 1) + "C | Hum: " + String(hum, 0) + "%\n" +
                    "MainTank: " + String(mainTank, 0) + "% | GH_Tank: " + String(ghTank, 0) + "%\n" +
                    "Mode: " + controlMode + " | PWM: " + String((currentPWM * 100) / 255) + "%";
    sendSMS(FARMER_PHONE, report);
  }
}

void connectWiFi() {
  if (WiFi.status() == WL_CONNECTED) return;
  if (millis() - lastWifiAttempt < WIFI_RETRY_INTERVAL) return;

  lastWifiAttempt = millis();
  Serial.println("Reconnecting to Wi-Fi...");
  WiFi.disconnect();
  WiFi.begin(WIFI_SSID, WIFI_PASS);
}

void syncWithBackend(float soil, float temp, float hum, float mainTank,
                     float ghTank, bool lockout) {
  if (WiFi.status() != WL_CONNECTED) return;

  HTTPClient http;
  String url = String(SERVER_URL);

  if (url.startsWith("https")) {
    secureClient.setInsecure();  // Render uses a trusted cert; setInsecure avoids clock issues
    http.begin(secureClient, SERVER_URL);
  } else {
    http.begin(SERVER_URL);
  }
  http.addHeader("Content-Type", "application/json");
  http.setTimeout(8000);

  StaticJsonDocument<512> doc;
  doc["soil_moisture"] = soil;
  doc["temperature"] = temp;
  doc["humidity"] = hum;
  doc["main_tank_level"] = mainTank;
  doc["gh_tank_level"] = ghTank;
  doc["pump_pwm"] = currentPWM;
  doc["mode"] = controlMode;
  doc["safety_lockout"] = lockout;

  String payload;
  serializeJson(doc, payload);

  int httpResponseCode = http.POST(payload);
  if (httpResponseCode == 200) {
    String response = http.getString();
    StaticJsonDocument<512> resDoc;
    if (!deserializeJson(resDoc, response)) {
      controlMode = resDoc["mode"].as<String>();
      rlTargetMoisture = resDoc["target_moisture"] | 55.0;
      if (controlMode == "MANUAL") {
        targetPWM = resDoc["manual_pwm"] | 0;
      } else {
        targetPWM = resDoc["recommended_pwm"] | 0;
      }
    }
  } else {
    Serial.printf("Backend POST failed: %d\n", httpResponseCode);
  }
  http.end();
}

// ==================== SETUP ====================
void setup() {
  Serial.begin(115200);
  sim800.begin(9600, SERIAL_8N1, GSM_RX, GSM_TX);
  dht.begin();

  pinMode(TRIG_TANK, OUTPUT);
  pinMode(ECHO_TANK, INPUT);
  pinMode(TRIG_GH, OUTPUT);
  pinMode(ECHO_GH, INPUT);

  // ESP32 Arduino core 3.x PWM setup
  ledcAttach(PUMP_PWM_PIN, PWM_FREQ, PWM_RES);
  ledcWrite(PUMP_PWM_PIN, 0);

  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.print("Connecting to Wi-Fi");
  int attempts = 0;
  while (WiFi.status() != WL_CONNECTED && attempts < 20) {
    delay(500);
    Serial.print(".");
    attempts++;
  }
  Serial.println("\nSystem Ready.");

  // SIM800L: text mode + push incoming SMS to serial
  sim800.println("AT+CMGF=1");
  delay(200);
  sim800.println("AT+CNMI=1,2,0,0,0");
}

// ==================== MAIN LOOP ====================
void loop() {
  connectWiFi();

  // 1. Read sensors
  if (millis() - lastDhtRead >= DHT_INTERVAL) {
    lastDhtRead = millis();
    float t = dht.readTemperature();
    float h = dht.readHumidity();
    if (!isnan(t)) lastTemp = t;
    if (!isnan(h)) lastHum = h;
  }
  float temp = lastTemp;
  float hum = lastHum;

  float soil = readSoilMoisturePercent();
  float mainTank = readUltrasonicPercent(TRIG_TANK, ECHO_TANK, MAIN_TANK_HEIGHT_CM);
  float ghTank = readUltrasonicPercent(TRIG_GH, ECHO_GH, GH_TANK_HEIGHT_CM);

  // Fallback if an ultrasonic sensor briefly glitches
  if (mainTank < 0) mainTank = 50.0;
  if (ghTank < 0) ghTank = 50.0;

  // 2. Feature-phone SMS commands
  checkIncomingSMS(soil, temp, hum, mainTank, ghTank);

  // 3. Hardware safety interlocks (highest priority)
  bool safetyLockout = false;
  if (mainTank < 15.0) {
    safetyLockout = true;
    if (!lowTankAlertSent) {
      sendSMS(FARMER_PHONE,
              "ALERT: Main water tank below 15%. Pump locked out to prevent dry-run.");
      lowTankAlertSent = true;
    }
  } else if (mainTank > 25.0) {
    lowTankAlertSent = false;
  }

  if (ghTank > 90.0) {
    safetyLockout = true;  // Prevent greenhouse reservoir overflow
  }

  // 4. Local edge fallback when Wi-Fi is offline in AUTO mode
  if (WiFi.status() != WL_CONNECTED && controlMode == "AUTO") {
    float dynamicTarget = rlTargetMoisture + ((temp > 32.0 && hum < 45.0) ? 5.0 : 0.0);
    if (soil < dynamicTarget) {
      targetPWM = (dynamicTarget - soil > 15.0) ? 255 : 165;
    } else {
      targetPWM = 0;
    }
  }

  // 5. Actuate MOSFET pump driver
  if (safetyLockout) {
    setPumpSpeedSmooth(0);
  } else {
    setPumpSpeedSmooth(targetPWM);
  }

  // 6. Sync with Python RL/CV backend
  if (millis() - lastSyncTime >= SYNC_INTERVAL) {
    lastSyncTime = millis();
    syncWithBackend(soil, temp, hum, mainTank, ghTank, safetyLockout);
  }

  delay(500);
}
