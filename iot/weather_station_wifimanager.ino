/*
 * ======================================================================================
 * SmartWeatherDash - ESP8266 Onboarding Station with Modern Captive Portal
 * ======================================================================================
 * Features:
 * 1. Lightweight Captive Portal Onboarding (Single-Core ESP8266 friendly):
 *    - Launches Hotspot "SmartWeather-Setup" (Password: "password123") at 192.168.4.1
 *    - Compact inline styling + script stored in Flash (PROGMEM), zero external CDNs
 *    - Accepts simple Backend IP (e.g. 10.163.219.125) OR full http(s) URL
 *    - Parses Google Maps links directly in portal & firmware for Latitude/Longitude
 *    - Captures Laptop/Phone Unix epoch & timezone offset for Solar/Lunar/Clock sync
 *    - Persists validated config to ESP8266 Flash/EEPROM
 * 2. Automatic Reconnection:
 *    - On future boots, connects directly to saved Wi-Fi and uses saved coords/URL/TZ
 * 3. Factory Reset:
 *    - Type "reset" in Serial Monitor OR hold FLASH button (GPIO 0 / D3) on boot
 * 4. Sensors:
 *    - DHT11 (D4): Temperature & Humidity
 *    - BMP085/BMP180 (I2C): Barometric Pressure
 *    - MQ-135 (A0): Air Quality
 *    - LDR (D5): Sunlight detection
 *    - Rain Sensor (D6): Rain detection
 * ======================================================================================
 * Required Arduino Libraries:
 * - WiFiManager by tzapu (install via Arduino Library Manager)
 * - DHT sensor library by Adafruit
 * - Adafruit BMP085 / BMP180 Library
 * - Adafruit Unified Sensor
 * ======================================================================================
 */

#include <Adafruit_BMP085.h>
#include <DHT.h>
#include <DNSServer.h>
#include <EEPROM.h>
#include <ESP8266HTTPClient.h>
#include <ESP8266WebServer.h>
#include <ESP8266WiFi.h>
#include <WiFiManager.h> // https://github.com/tzapu/WiFiManager
#include <Wire.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>
#include <time.h>

// ==============================
// Sensor Pins
// ==============================
#define DHTPIN D4
#define DHTTYPE DHT11

#define MQ135_PIN A0
#define LDR_PIN D5
#define RAIN_PIN D6
#define RESET_PIN D3 // Flash button on NodeMCU (GPIO 0)

DHT dht(DHTPIN, DHTTYPE);
Adafruit_BMP085 bmp;

// ==============================
// Storage & Configuration
// ==============================
#define EEPROM_SIZE 512
#define CONFIG_MAGIC 0x53574432UL // "SWD2"
#define SERVER_URL_MAX_LEN 128
#define MAPS_LINK_MAX_LEN 160

struct DeviceConfig {
  uint32_t magic;
  char serverURL[SERVER_URL_MAX_LEN];
  char mapsLink[MAPS_LINK_MAX_LEN];
  double latitude;
  double longitude;
  int32_t tzOffsetMin;
  uint32_t savedEpoch;
  uint8_t hasCustomCoords;
};

DeviceConfig deviceConfig = {
    CONFIG_MAGIC,
    "http://10.163.219.125:8000/api/ingest",
    "",
    22.738318, // Default fallback: Barrackpore
    88.479709,
    330, // Default fallback: UTC+05:30 (IST)
    0,
    0};

bool shouldSaveConfig = false;
bool bmpAvailable = false;

unsigned long lastSend = 0;
const unsigned long sendInterval = 300000; // 5 minutes (in milliseconds)

// Lightweight (< 3.2 KB) captive portal theme + Google Maps & laptop-time helper in PROGMEM.
// Copied once during setup() and freed before normal monitoring loop starts.
const char PORTAL_HEAD[] PROGMEM = R"rawliteral(<style>*{box-sizing:border-box}body{margin:0;padding:12px;background:radial-gradient(circle at 20% 0,#0f2942,#080f1e 65%);color:#e2e8f0;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;min-height:100vh}body>div,.wrap{max-width:430px!important;margin:10px auto!important;padding:18px!important;background:rgba(15,23,42,.92)!important;border:1px solid rgba(56,189,248,.25);border-radius:16px;box-shadow:0 16px 40px rgba(0,0,0,.45);text-align:left!important;display:block!important}label,.lb{display:block;margin:10px 0 4px;font-size:12px;font-weight:600;color:#94a3b8}input,select{width:100%!important;padding:9px 11px!important;background:#0b1220!important;color:#f1f5f9!important;border:1px solid #334155!important;border-radius:9px!important;font-size:14px!important;outline:none}input:focus{border-color:#38bdf8!important;box-shadow:0 0 0 3px rgba(56,189,248,.18)}button,input[type=submit]{width:100%!important;margin-top:13px!important;padding:11px!important;border:0!important;border-radius:10px!important;background:linear-gradient(135deg,#0284c7,#2563eb)!important;color:#fff!important;font-size:14px!important;font-weight:700!important;cursor:pointer}.q a,a{color:#38bdf8;text-decoration:none}.q{background:rgba(30,41,59,.55);border:1px solid rgba(148,163,184,.15);border-radius:8px;padding:7px 9px;margin:5px 0}.hd{padding-bottom:10px;margin-bottom:10px;border-bottom:1px solid rgba(148,163,184,.16)}.tt{font-size:17px;font-weight:800;color:#f8fafc}.sub{font-size:12px;color:#38bdf8;margin-top:2px}.b{margin-top:5px;padding:6px 9px;border-radius:8px;font-size:11.5px;line-height:1.35;background:rgba(30,41,59,.7);color:#cbd5e1;border:1px solid rgba(148,163,184,.2)}.ok{background:rgba(16,185,129,.14);color:#6ee7b7;border-color:rgba(16,185,129,.35)}.warn{background:rgba(245,158,11,.14);color:#fcd34d;border-color:rgba(245,158,11,.35)}</style><script>(function(){function g(i){return document.getElementById(i)}function nU(v){v=(v||'').trim();if(!v)return'';if(!/^https?:\/\//i.test(v))v='http://'+v;var m=v.match(/^(https?:\/\/)([^\/]+)(.*)$/i);if(!m)return v;var s=m[1],h=m[2],p=m[3]||'';if(/^http:\/\//i.test(s)&&h.indexOf(':')<0&&(!p||p=='/'))h+=':8000';if(!p||p=='/')p='/api/ingest';return s+h+p}function pM(u){u=(u||'').trim();if(!u)return null;var rx=[/!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)/,/@(-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?)/,/[?&](?:q|query|ll|center|sll|destination)=([+-]?\d+(?:\.\d+)?)(?:,|%2C)\s*([+-]?\d+(?:\.\d+)?)/i,/^geo:([+-]?\d+(?:\.\d+)?),\s*([+-]?\d+(?:\.\d+)?)/i,/^\s*([+-]?\d{1,2}(?:\.\d+)?)[,\s]+([+-]?\d{1,3}(?:\.\d+)?)\s*$/];for(var i=0;i<rx.length;i++){var m=u.match(rx[i]);if(m){var a=parseFloat(m[1]),o=parseFloat(m[2]);if(isFinite(a)&&isFinite(o)&&a>=-90&&a<=90&&o>=-180&&o<=180)return[a,o]}}return null}function lb(e,t){if(!e||document.querySelector('label[for="'+e.id+'"]'))return;var d=document.createElement('label');d.className='lb';d.htmlFor=e.id;d.textContent=t;e.parentNode.insertBefore(d,e)}function run(){var bx=document.querySelector('body>div,.wrap');if(bx&&!g('sw-hd')){var hd=document.createElement('div');hd.id='sw-hd';hd.className='hd';hd.innerHTML='<div class="tt">SmartWeather Station</div><div class="sub">ESP8266 Wi-Fi, Backend &amp; Celestial Setup</div>';bx.insertBefore(hd,bx.firstChild)}var s=g('s'),p=g('p'),sr=g('srv'),gm=g('gmap'),la=g('lat'),ln=g('lng'),tm=g('tm');lb(s,'Wi-Fi Network (SSID)');lb(p,'Wi-Fi Password');lb(sr,'Backend Server IP or URL');lb(gm,'Google Maps Location Link');lb(la,'Latitude (Solar & Lunar)');lb(ln,'Longitude (Solar & Lunar)');if(sr){var sp=document.createElement('div');sp.className='b';sp.id='sw-sp';sr.parentNode.insertBefore(sp,sr.nextSibling);var us=function(){var u=nU(sr.value);sp.textContent=u?'Ingest URL: '+u:'Enter backend IP (e.g. 10.163.219.125)'};sr.addEventListener('input',us);us()}if(gm){var mp=document.createElement('div');mp.className='b';mp.id='sw-mp';gm.parentNode.insertBefore(mp,gm.nextSibling);var um=function(){var v=gm.value.trim();if(!v){mp.className='b';mp.textContent='Paste Google Maps URL (@lat,lng or q=lat,lng)';return}var c=pM(v);if(c){if(la)la.value=c[0].toFixed(6);if(ln)ln.value=c[1].toFixed(6);mp.className='b ok';mp.textContent='Coords detected: '+c[0].toFixed(6)+', '+c[1].toFixed(6)}else if(/goo\.gl|maps\.app/i.test(v)){mp.className='b warn';mp.textContent='Short link needs internet. Open in browser & paste full @lat,lng URL or enter Lat/Lng.'}else{mp.className='b warn';mp.textContent='No coordinates found yet. Enter Lat/Lng manually below.'}};gm.addEventListener('input',um);gm.addEventListener('paste',function(){setTimeout(um,20)});um()}if(tm){var tl=document.querySelector('label[for="tm"]');if(tl)tl.style.display='none';tm.style.display='none';var ck=document.createElement('div');ck.className='b ok';ck.id='sw-ck';tm.parentNode.insertBefore(ck,tm);var uc=function(){var d=new Date(),tz=-d.getTimezoneOffset(),sg=tz>=0?'+':'-',az=Math.abs(tz),hh=('0'+Math.floor(az/60)).slice(-2),mm=('0'+(az%60)).slice(-2);tm.value=Math.floor(d.getTime()/1000)+','+tz;ck.textContent='Laptop Clock Sync: '+d.toLocaleTimeString()+' (UTC'+sg+hh+':'+mm+')'};uc();setInterval(uc,1000);var fm=document.querySelector('form');if(fm)fm.addEventListener('submit',function(){uc();if(sr&&sr.value.trim())sr.value=nU(sr.value)})}}if(document.readyState=='loading')document.addEventListener('DOMContentLoaded',run);else run()})()</script>)rawliteral";

// ==============================
// Config & Parser Helpers
// ==============================
bool isValidCoordPair(double lat, double lng) {
  return !isnan(lat) && !isinf(lat) && !isnan(lng) && !isinf(lng) &&
         lat >= -90.0 && lat <= 90.0 && lng >= -180.0 && lng <= 180.0;
}

void normalizeServerURL(const char *raw, char *out, size_t maxLen) {
  String s = raw ? String(raw) : String("");
  s.trim();
  if (s.length() == 0) {
    return;
  }
  String lower = s;
  lower.toLowerCase();
  if (!lower.startsWith("http://") && !lower.startsWith("https://")) {
    s = "http://" + s;
    lower = "http://" + lower;
  }
  int schemeEnd = s.indexOf("://");
  int hostStart = schemeEnd >= 0 ? schemeEnd + 3 : 0;
  int pathStart = s.indexOf('/', hostStart);
  String host = pathStart >= 0 ? s.substring(hostStart, pathStart)
                               : s.substring(hostStart);
  String path = pathStart >= 0 ? s.substring(pathStart) : "";
  String scheme = s.substring(0, hostStart);

  if (lower.startsWith("http://") && host.indexOf(':') < 0 &&
      (path.length() == 0 || path == "/")) {
    host += ":8000";
  }
  if (path.length() == 0 || path == "/") {
    path = "/api/ingest";
  }
  String normalized = scheme + host + path;
  strncpy(out, normalized.c_str(), maxLen - 1);
  out[maxLen - 1] = '\0';
}

bool extractPairAfter(const char *p, double &outLat, double &outLng) {
  if (p == nullptr || *p == '\0') {
    return false;
  }
  char *end1 = nullptr;
  double lat = strtod(p, &end1);
  if (end1 == p) {
    return false;
  }
  const char *q = end1;
  while (*q == ' ' || *q == '\t') {
    q++;
  }
  if (*q == ',') {
    q++;
  } else if (strncmp(q, "%2C", 3) == 0 || strncmp(q, "%2c", 3) == 0) {
    q += 3;
  } else if (*end1 != ' ') {
    return false;
  }
  while (*q == ' ' || *q == '\t') {
    q++;
  }
  char *end2 = nullptr;
  double lng = strtod(q, &end2);
  if (end2 == q || !isValidCoordPair(lat, lng)) {
    return false;
  }
  outLat = lat;
  outLng = lng;
  return true;
}

bool parseCoordsFromText(const char *text, double &outLat, double &outLng) {
  if (text == nullptr) {
    return false;
  }
  String s(text);
  s.trim();
  if (s.length() == 0) {
    return false;
  }
  const char *cstr = s.c_str();

  // 1. Exact Google Maps pin markers: !3dLAT!4dLNG
  const char *p3d = strstr(cstr, "!3d");
  if (p3d != nullptr) {
    char *end1 = nullptr;
    double lat = strtod(p3d + 3, &end1);
    if (end1 != p3d + 3 && strncmp(end1, "!4d", 3) == 0) {
      char *end2 = nullptr;
      double lng = strtod(end1 + 3, &end2);
      if (end2 != end1 + 3 && isValidCoordPair(lat, lng)) {
        outLat = lat;
        outLng = lng;
        return true;
      }
    }
  }

  // 2. Viewport center marker: @LAT,LNG
  const char *at = strchr(cstr, '@');
  if (at != nullptr && extractPairAfter(at + 1, outLat, outLng)) {
    return true;
  }

  // 3. Query parameters: q=, query=, ll=, center=, sll=, destination=
  static const char *keys[] = {"?q=",     "&q=",    "?query=",       "&query=",
                               "?ll=",    "&ll=",   "?center=",      "&center=",
                               "?sll=",   "&sll=",  "?destination=", "&destination="};
  for (size_t i = 0; i < sizeof(keys) / sizeof(keys[0]); i++) {
    const char *hit = strstr(cstr, keys[i]);
    if (hit != nullptr &&
        extractPairAfter(hit + strlen(keys[i]), outLat, outLng)) {
      return true;
    }
  }

  // 4. geo:LAT,LNG
  if (strncasecmp(cstr, "geo:", 4) == 0 &&
      extractPairAfter(cstr + 4, outLat, outLng)) {
    return true;
  }

  // 5. Raw "LAT, LNG" or "LAT LNG"
  return extractPairAfter(cstr, outLat, outLng);
}

void parseLaptopTimeParam(const char *val, uint32_t &epochOut,
                          int32_t &tzOut) {
  if (val == nullptr || *val == '\0') {
    return;
  }
  char *end1 = nullptr;
  unsigned long ep = strtoul(val, &end1, 10);
  if (end1 != val && ep > 1700000000UL) {
    epochOut = (uint32_t)ep;
  }
  if (end1 != nullptr && *end1 == ',') {
    char *end2 = nullptr;
    long tz = strtol(end1 + 1, &end2, 10);
    if (end2 != end1 + 1 && tz >= -720 && tz <= 840) {
      tzOut = (int32_t)tz;
    }
  }
}

void applyClockSync(uint32_t seedEpoch, int32_t tzMin) {
  configTime((long)tzMin * 60L, 0, "pool.ntp.org", "time.nist.gov");
  Serial.print("Synchronizing time (TZ offset ");
  Serial.print(tzMin);
  Serial.print(" min)");

  time_t now = time(nullptr);
  int retries = 0;
  // Wait briefly (3s) so live NTP takes priority when online
  while (now < 1700000000L && retries < 6) {
    delay(500);
    Serial.print(".");
    now = time(nullptr);
    retries++;
  }
  Serial.println();

  if (now < 1700000000L && seedEpoch > 1700000000UL) {
    struct timeval tv;
    tv.tv_sec = (time_t)seedEpoch;
    tv.tv_usec = 0;
    settimeofday(&tv, nullptr);
    Serial.println("[OK] Clock seeded immediately from laptop time.");
  } else if (now >= 1700000000L) {
    Serial.println("[OK] Time synchronized via NTP.");
  } else {
    Serial.println(
        "[WARNING] Time sync pending (will continue NTP retry in background).");
  }
}

// Callback notifying us of the need to save config
void saveConfigCallback() {
  Serial.println("[WIFI-MGR] Configuration updated by user in captive portal.");
  shouldSaveConfig = true;
}

// Save structured DeviceConfig to EEPROM
void saveCustomConfigToEEPROM() {
  deviceConfig.magic = CONFIG_MAGIC;
  EEPROM.begin(EEPROM_SIZE);
  EEPROM.put(0, deviceConfig);
  EEPROM.commit();
  EEPROM.end();
  Serial.println("[EEPROM] Station config (URL, Coords, TZ) saved to flash.");
}

// Load structured DeviceConfig from EEPROM (with legacy raw-URL migration)
void loadCustomConfigFromEEPROM() {
  DeviceConfig loaded;
  EEPROM.begin(EEPROM_SIZE);
  EEPROM.get(0, loaded);

  if (loaded.magic == CONFIG_MAGIC) {
    EEPROM.end();
    loaded.serverURL[SERVER_URL_MAX_LEN - 1] = '\0';
    loaded.mapsLink[MAPS_LINK_MAX_LEN - 1] = '\0';
    if (strlen(loaded.serverURL) > 0 &&
        strstr(loaded.serverURL, "192.168.1.100") == nullptr) {
      strncpy(deviceConfig.serverURL, loaded.serverURL, SERVER_URL_MAX_LEN - 1);
      deviceConfig.serverURL[SERVER_URL_MAX_LEN - 1] = '\0';
    }
    strncpy(deviceConfig.mapsLink, loaded.mapsLink, MAPS_LINK_MAX_LEN - 1);
    deviceConfig.mapsLink[MAPS_LINK_MAX_LEN - 1] = '\0';

    if (isValidCoordPair(loaded.latitude, loaded.longitude)) {
      deviceConfig.latitude = loaded.latitude;
      deviceConfig.longitude = loaded.longitude;
    }
    if (loaded.tzOffsetMin >= -720 && loaded.tzOffsetMin <= 840) {
      deviceConfig.tzOffsetMin = loaded.tzOffsetMin;
    }
    deviceConfig.savedEpoch = loaded.savedEpoch;
    deviceConfig.hasCustomCoords = loaded.hasCustomCoords;

    Serial.print("[EEPROM] Loaded Server URL: ");
    Serial.println(deviceConfig.serverURL);
    Serial.printf("[EEPROM] Loaded Location  : %.6f, %.6f (TZ %ld min)\n",
                  deviceConfig.latitude, deviceConfig.longitude,
                  (long)deviceConfig.tzOffsetMin);
    return;
  }

  // Legacy migration check: raw "http..." string stored at offset 0
  char legacyUrl[SERVER_URL_MAX_LEN];
  for (int i = 0; i < SERVER_URL_MAX_LEN; i++) {
    legacyUrl[i] = EEPROM.read(i);
  }
  EEPROM.end();
  legacyUrl[SERVER_URL_MAX_LEN - 1] = '\0';

  if (legacyUrl[0] == 'h' && legacyUrl[1] == 't' && legacyUrl[2] == 't' &&
      legacyUrl[3] == 'p' && strstr(legacyUrl, "192.168.1.100") == nullptr) {
    strncpy(deviceConfig.serverURL, legacyUrl, SERVER_URL_MAX_LEN - 1);
    deviceConfig.serverURL[SERVER_URL_MAX_LEN - 1] = '\0';
    Serial.print("[EEPROM] Migrated legacy Server URL: ");
    Serial.println(deviceConfig.serverURL);
  } else {
    Serial.print("[EEPROM] Using default Server URL: ");
    Serial.println(deviceConfig.serverURL);
  }
}

// ==============================
// Send sensor readings to backend
// ==============================
void sendWeatherData() {
  Serial.println();
  Serial.println("====================================");
  Serial.println("       WEATHER STATION DATA");
  Serial.println("====================================");

  // Read sensors
  float temperature = dht.readTemperature();
  float humidity = dht.readHumidity();

  int airQuality = analogRead(MQ135_PIN);
  int sunlight = digitalRead(LDR_PIN);
  int rain = digitalRead(RAIN_PIN);

  float pressure = 0;
  if (bmpAvailable) {
    pressure = bmp.readPressure() / 100.0;
  }

  // DHT11 validation
  if (isnan(temperature) || isnan(humidity)) {
    Serial.println("[ERROR] DHT11 reading failed!");
    return;
  }

  const char *sunlightStatus = (sunlight == LOW) ? "Bright" : "Dark";
  const char *rainStatus = (rain == LOW) ? "Raining" : "No Rain";

  // Get synchronized timestamp
  time_t now = time(nullptr);
  struct tm *timeinfo = localtime(&now);

  char timeStringBuff[30];
  if (timeinfo != nullptr && now > 100000) {
    strftime(timeStringBuff, sizeof(timeStringBuff), "%Y-%m-%d %H:%M:%S",
             timeinfo);
  } else {
    strcpy(timeStringBuff, "Time not synchronized");
  }

  // Serial Monitor Output
  Serial.print("Temperature : ");
  Serial.print(temperature, 1);
  Serial.println(" °C");
  Serial.print("Humidity    : ");
  Serial.print(humidity, 1);
  Serial.println(" %");
  Serial.print("Air Quality : ");
  Serial.print(airQuality);
  Serial.println(" (raw ADC)");
  Serial.print("Pressure    : ");
  if (bmpAvailable) {
    Serial.print(pressure, 2);
    Serial.println(" hPa");
  } else {
    Serial.println("BMP180 unavailable");
  }
  Serial.print("Sunlight    : ");
  Serial.println(sunlightStatus);
  Serial.print("Rain        : ");
  Serial.println(rainStatus);
  Serial.print("Device Time : ");
  Serial.println(timeStringBuff);
  Serial.printf("Coordinates : %.6f, %.6f (TZ %ld min)\n",
                deviceConfig.latitude, deviceConfig.longitude,
                (long)deviceConfig.tzOffsetMin);
  Serial.print("Target URL  : ");
  Serial.println(deviceConfig.serverURL);

  // Build JSON Payload in stack buffer (avoids ESP8266 String heap churn)
  char json[340];
  snprintf(
      json, sizeof(json),
      "{\"temperature\":%.1f,\"humidity\":%.1f,\"air_quality\":%d,"
      "\"pressure\":%.2f,\"sunlight\":\"%s\",\"rain\":\"%s\","
      "\"device_time\":\"%s\",\"latitude\":%.6f,\"longitude\":%.6f,"
      "\"tz_offset\":%ld}",
      temperature, humidity, airQuality, pressure, sunlightStatus, rainStatus,
      timeStringBuff, deviceConfig.latitude, deviceConfig.longitude,
      (long)deviceConfig.tzOffsetMin);

  Serial.print("[JSON DATA] ");
  Serial.println(json);

  // Send to Backend
  if (WiFi.status() == WL_CONNECTED) {
    WiFiClient client;
    HTTPClient http;

    Serial.println("[BACKEND] Sending data...");
    if (http.begin(client, deviceConfig.serverURL)) {
      http.addHeader("Content-Type", "application/json");
      int httpResponseCode = http.POST((uint8_t *)json, strlen(json));

      Serial.print("HTTP Status: ");
      Serial.println(httpResponseCode);

      if (httpResponseCode > 0) {
        Serial.print("Server Response: ");
        Serial.println(http.getString());
      } else {
        Serial.print("HTTP Error: ");
        Serial.println(http.errorToString(httpResponseCode));
      }
      http.end();
    } else {
      Serial.println("[ERROR] Could not initialize HTTP client to " +
                     String(deviceConfig.serverURL));
    }
  } else {
    Serial.println("[ERROR] WiFi disconnected!");
  }

  Serial.println("====================================");
  Serial.println("Next reading in 5 minutes.");
  Serial.println("====================================");
}

// ==============================
// SETUP
// ==============================
void setup() {
  Serial.begin(9600);
  delay(1000);

  pinMode(RESET_PIN, INPUT_PULLUP);
  pinMode(LDR_PIN, INPUT);
  pinMode(RAIN_PIN, INPUT);

  Serial.println();
  Serial.println("=================================================");
  Serial.println("   SMART WEATHER DASHBOARD - ONBOARDING BOOT");
  Serial.println("=================================================");

  // Load saved station configuration from EEPROM
  loadCustomConfigFromEEPROM();

  // Initialize sensors
  dht.begin();
  Wire.begin();
  bmpAvailable = bmp.begin();
  if (bmpAvailable) {
    Serial.println("[OK] BMP180/BMP085 barometric sensor detected.");
  } else {
    Serial.println("[WARNING] BMP180 not detected, continuing without it.");
  }

  // Check if factory reset requested via button hold (pin D3 / Flash)
  if (digitalRead(RESET_PIN) == LOW) {
    Serial.println(
        "[RESET] Flash button held on boot. Clearing Wi-Fi credentials!");
    WiFiManager wm;
    wm.resetSettings();
    delay(1000);
  }

  // ============================================================
  // WiFiManager Setup Flow (with lightweight modern portal UI)
  // ============================================================
  WiFiManager wifiManager;
  String portalHead = FPSTR(PORTAL_HEAD);
  wifiManager.setCustomHeadElement(portalHead.c_str());
  wifiManager.setSaveConfigCallback(saveConfigCallback);

  char latBuf[16];
  char lngBuf[16];
  char tmBuf[28];
  snprintf(latBuf, sizeof(latBuf), "%.6f", deviceConfig.latitude);
  snprintf(lngBuf, sizeof(lngBuf), "%.6f", deviceConfig.longitude);
  snprintf(tmBuf, sizeof(tmBuf), "%lu,%ld",
           (unsigned long)deviceConfig.savedEpoch,
           (long)deviceConfig.tzOffsetMin);

  WiFiManagerParameter custom_server_url(
      "srv", "Backend IP or URL (e.g. 10.163.219.125)", deviceConfig.serverURL,
      SERVER_URL_MAX_LEN);
  WiFiManagerParameter custom_maps_link(
      "gmap", "Google Maps Link (paste URL with @lat,lng)",
      deviceConfig.mapsLink, MAPS_LINK_MAX_LEN);
  WiFiManagerParameter custom_lat("lat", "Latitude", latBuf, sizeof(latBuf));
  WiFiManagerParameter custom_lng("lng", "Longitude", lngBuf, sizeof(lngBuf));
  WiFiManagerParameter custom_time("tm", "Device Clock", tmBuf, sizeof(tmBuf));

  wifiManager.addParameter(&custom_server_url);
  wifiManager.addParameter(&custom_maps_link);
  wifiManager.addParameter(&custom_lat);
  wifiManager.addParameter(&custom_lng);
  wifiManager.addParameter(&custom_time);

  // Hotspot portal timeout (180 seconds)
  wifiManager.setConfigPortalTimeout(180);

  Serial.println("[WIFI-MGR] Connecting to saved Wi-Fi...");
  Serial.println(
      "           (If not found, Hotspot 'SmartWeather-Setup' will start)");

  if (!wifiManager.autoConnect("SmartWeather-Setup", "password123")) {
    Serial.println("[WIFI-MGR] Portal timed out without connection. Restarting "
                   "ESP8266...");
    delay(3000);
    ESP.restart();
    delay(5000);
  }

  Serial.println();
  Serial.println("[OK] Connected to Home Wi-Fi successfully!");
  Serial.print("ESP8266 IP Address: ");
  Serial.println(WiFi.localIP());

  // Process & save updated portal parameters if changed
  if (shouldSaveConfig) {
    double prevLat = deviceConfig.latitude;
    double prevLng = deviceConfig.longitude;
    char prevMaps[MAPS_LINK_MAX_LEN];
    strncpy(prevMaps, deviceConfig.mapsLink, MAPS_LINK_MAX_LEN - 1);
    prevMaps[MAPS_LINK_MAX_LEN - 1] = '\0';

    normalizeServerURL(custom_server_url.getValue(), deviceConfig.serverURL,
                       SERVER_URL_MAX_LEN);

    strncpy(deviceConfig.mapsLink, custom_maps_link.getValue(),
            MAPS_LINK_MAX_LEN - 1);
    deviceConfig.mapsLink[MAPS_LINK_MAX_LEN - 1] = '\0';

    double formLat = prevLat;
    double formLng = prevLng;
    char *endLat = nullptr;
    char *endLng = nullptr;
    const char *latRaw = custom_lat.getValue();
    const char *lngRaw = custom_lng.getValue();
    double parsedFormLat = strtod(latRaw ? latRaw : "", &endLat);
    double parsedFormLng = strtod(lngRaw ? lngRaw : "", &endLng);
    bool hasFormCoords = (endLat != latRaw && endLng != lngRaw &&
                          isValidCoordPair(parsedFormLat, parsedFormLng));
    if (hasFormCoords) {
      formLat = parsedFormLat;
      formLng = parsedFormLng;
    }

    double mapLat = 0.0, mapLng = 0.0;
    bool hasMapCoords =
        parseCoordsFromText(deviceConfig.mapsLink, mapLat, mapLng);
    bool mapsChanged = (strcmp(prevMaps, deviceConfig.mapsLink) != 0);
    bool formUnchangedFromPrev = (fabs(formLat - prevLat) < 1e-6 &&
                                  fabs(formLng - prevLng) < 1e-6);

    if (hasMapCoords && (!hasFormCoords || (mapsChanged && formUnchangedFromPrev))) {
      deviceConfig.latitude = mapLat;
      deviceConfig.longitude = mapLng;
      deviceConfig.hasCustomCoords = 1;
    } else if (hasFormCoords) {
      deviceConfig.latitude = formLat;
      deviceConfig.longitude = formLng;
      deviceConfig.hasCustomCoords = 1;
    }

    parseLaptopTimeParam(custom_time.getValue(), deviceConfig.savedEpoch,
                         deviceConfig.tzOffsetMin);

    saveCustomConfigToEEPROM();
  }

  // Synchronize time with NTP & laptop fallback/timezone
  applyClockSync(deviceConfig.savedEpoch, deviceConfig.tzOffsetMin);

  Serial.println("=================================================");
  Serial.println("Monitoring active. Initial reading starting...");
  Serial.println("=================================================");

  // Send first reading immediately
  lastSend = millis() - sendInterval;
}

// ==============================
// LOOP
// ==============================
void loop() {
  // Check if user types "reset" in Serial Monitor to wipe Wi-Fi for testing
  if (Serial.available() > 0) {
    String cmd = Serial.readStringUntil('\n');
    cmd.trim();
    if (cmd.equalsIgnoreCase("reset")) {
      Serial.println(
          "[COMMAND] 'reset' received. Clearing saved Wi-Fi and rebooting...");
      WiFiManager wm;
      wm.resetSettings();
      delay(1000);
      ESP.restart();
    }
  }

  // Periodic sensor transmission every 5 minutes
  if (millis() - lastSend >= sendInterval) {
    lastSend = millis();
    sendWeatherData();
  }

  yield();
}
