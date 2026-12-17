/*
 * ======================================================================================
 * SmartWeatherDash - ESP8266 Onboarding Station with Modern Captive Portal
 * ======================================================================================
 * Features:
 * 1. Lightweight Captive Portal Onboarding (Single-Core ESP8266 friendly):
 *    - Launches Hotspot "SmartWeather-Setup" (Password: "password123") at 192.168.4.1
 *    - Compact inline styling + script stored in Flash (PROGMEM), zero external CDNs
 *    - Separate sections for Wi-Fi, Backend Server URL, Device Name (e.g. Home 1),
 *      and Location Name + Latitude/Longitude (Solar/Lunar & Map)
 *    - Captures Laptop/Phone Unix epoch & timezone offset for Solar/Lunar/Clock sync
 *    - Persists validated config to ESP8266 Flash/EEPROM
 * 2. Automatic Reconnection:
 *    - On future boots, connects directly to saved Wi-Fi and uses saved EEPROM config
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
#define CONFIG_MAGIC_V2 0x53574432UL // Legacy "SWD2"
#define CONFIG_MAGIC 0x53574433UL    // "SWD3"
#define SERVER_URL_MAX_LEN 128
#define DEVICE_NAME_MAX_LEN 48
#define LOCATION_NAME_MAX_LEN 64

struct LegacyConfigV2 {
  uint32_t magic;
  char serverURL[SERVER_URL_MAX_LEN];
  char mapsLink[160];
  double latitude;
  double longitude;
  int32_t tzOffsetMin;
  uint32_t savedEpoch;
  uint8_t hasCustomCoords;
};

struct DeviceConfig {
  uint32_t magic;
  char serverURL[SERVER_URL_MAX_LEN];
  char deviceName[DEVICE_NAME_MAX_LEN];
  char locationName[LOCATION_NAME_MAX_LEN];
  double latitude;
  double longitude;
  int32_t tzOffsetMin;
  uint32_t savedEpoch;
  uint8_t hasCustomCoords;
};

DeviceConfig deviceConfig = {
    CONFIG_MAGIC,
    "http://10.218.2.125:8000/api/ingest",
    "Home 1",
    "Barrackpore, West Bengal",
    22.738318, // Default fallback: Barrackpore
    88.479709,
    330, // Default fallback: UTC+05:30 (IST)
    0,
    0};

bool shouldSaveConfig = false;
bool portalParamsPersisted = false;
bool bmpAvailable = false;
ESP8266WebServer lanServer(80);
bool lanServerStarted = false;

WiFiManagerParameter *g_paramSrv = nullptr;
WiFiManagerParameter *g_paramDev = nullptr;
WiFiManagerParameter *g_paramLoc = nullptr;
WiFiManagerParameter *g_paramLat = nullptr;
WiFiManagerParameter *g_paramLng = nullptr;
WiFiManagerParameter *g_paramTime = nullptr;

unsigned long lastSend = 0;
const unsigned long sendInterval = 300000; // 5 minutes (in milliseconds)

// Lightweight captive portal theme + separate sections + laptop-time sync in PROGMEM.
const char PORTAL_HEAD[] PROGMEM = R"rawliteral(<style>*{box-sizing:border-box}body{margin:0;padding:12px;background:radial-gradient(circle at 20% 0,#0f2942,#080f1e 65%);color:#e2e8f0;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;min-height:100vh}body>div,.wrap{max-width:430px!important;margin:10px auto!important;padding:18px!important;background:rgba(15,23,42,.92)!important;border:1px solid rgba(56,189,248,.25);border-radius:16px;box-shadow:0 16px 40px rgba(0,0,0,.45);text-align:left!important;display:block!important}.sec{margin-top:12px;padding:11px;border-radius:11px;background:rgba(30,41,59,.45);border:1px solid rgba(148,163,184,.18)}.st{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.06em;color:#38bdf8;margin-bottom:4px}.row2{display:grid;grid-template-columns:1fr 1fr;gap:8px}label,.lb{display:block;margin:8px 0 3px;font-size:12px;font-weight:600;color:#94a3b8}input,select{width:100%!important;padding:9px 11px!important;background:#0b1220!important;color:#f1f5f9!important;border:1px solid #334155!important;border-radius:9px!important;font-size:14px!important;outline:none}input:focus{border-color:#38bdf8!important;box-shadow:0 0 0 3px rgba(56,189,248,.18)}button,input[type=submit]{width:100%!important;margin-top:13px!important;padding:11px!important;border:0!important;border-radius:10px!important;background:linear-gradient(135deg,#0284c7,#2563eb)!important;color:#fff!important;font-size:14px!important;font-weight:700!important;cursor:pointer}.btn-warn{background:rgba(239,68,68,.2)!important;border:1px solid rgba(239,68,68,.45)!important;color:#fca5a5!important}svg{width:18px;height:18px;max-width:24px;max-height:24px;vertical-align:middle}.q a,a{color:#38bdf8;text-decoration:none}.q{display:flex;align-items:center;justify-content:space-between;gap:8px;background:rgba(30,41,59,.55);border:1px solid rgba(148,163,184,.15);border-radius:8px;padding:7px 9px;margin:5px 0}.hd{padding-bottom:10px;margin-bottom:10px;border-bottom:1px solid rgba(148,163,184,.16)}.tt{font-size:17px;font-weight:800;color:#f8fafc}.sub{font-size:12px;color:#38bdf8;margin-top:2px}.b{margin-top:6px;padding:6px 9px;border-radius:8px;font-size:11.5px;line-height:1.35;background:rgba(30,41,59,.7);color:#cbd5e1;border:1px solid rgba(148,163,184,.2)}.ok{background:rgba(16,185,129,.14);color:#6ee7b7;border-color:rgba(16,185,129,.35)}</style><script>(function(){function g(i){return document.getElementById(i)}function nU(v){v=(v||'').trim();if(!v)return'';if(!/^https?:\/\//i.test(v))v='http://'+v;var m=v.match(/^(https?:\/\/)([^\/]+)(.*)$/i);if(!m)return v;var s=m[1],h=m[2],p=m[3]||'';if(/^http:\/\//i.test(s)&&h.indexOf(':')<0&&(!p||p=='/'))h+=':8000';if(!p||p=='/')p='/api/ingest';return s+h+p}function lb(e,t){if(!e)return;var l=document.querySelector('label[for="'+e.id+'"]');if(!l){l=document.createElement('label');l.className='lb';l.htmlFor=e.id;e.parentNode.insertBefore(l,e)}l.textContent=t;return l}function mkSec(fm,t,els){var a=els.filter(Boolean);if(!a.length)return null;var c=document.createElement('div');c.className='sec';var h=document.createElement('div');h.className='st';h.textContent=t;c.appendChild(h);var f=a[0],l=document.querySelector('label[for="'+f.id+'"]')||f;(l.parentNode||fm).insertBefore(c,l);a.forEach(function(e){var lbEl=document.querySelector('label[for="'+e.id+'"]');if(lbEl)c.appendChild(lbEl);c.appendChild(e)});return c}function run(){try{var bx=document.querySelector('body>div,.wrap');if(bx&&!g('sw-hd')){var hd=document.createElement('div');hd.id='sw-hd';hd.className='hd';hd.innerHTML='<div class="tt">SmartWeather Station</div><div class="sub">ESP8266 Wi-Fi, Device &amp; Location Setup</div>';bx.insertBefore(hd,bx.firstChild)}var s=g('s'),p=g('p'),sr=g('srv'),dv=g('dev'),lc=g('loc'),la=g('lat'),ln=g('lng'),tm=g('tm');var fm=(lc||dv||sr||s)&&((lc||dv||sr||s).form)||document.querySelector('form');lb(s,'Wi-Fi Network (SSID)');lb(p,'Wi-Fi Password');lb(sr,'Backend Server IP or URL');lb(dv,'Custom Station Name (e.g. Home 1, Farm 1)');lb(lc,'Location Name (shown on Weather Dashboard)');lb(la,'Latitude (Solar & Lunar)');lb(ln,'Longitude (Solar & Lunar)');if(fm&&!fm.dataset.swSec){fm.dataset.swSec='1';mkSec(fm,'Backend Connection',[sr]);mkSec(fm,'Weather Station Identity',[dv]);var ls=mkSec(fm,'Station Location & Coordinates',[lc,la,ln]);if(ls&&la&&ln){var r=document.createElement('div');r.className='row2';[la,ln].forEach(function(e){var w=document.createElement('div');var x=document.querySelector('label[for="'+e.id+'"]');if(x)w.appendChild(x);w.appendChild(e);r.appendChild(w)});ls.appendChild(r)}}if(sr&&!g('sw-sp')){var sp=document.createElement('div');sp.className='b';sp.id='sw-sp';sr.parentNode.insertBefore(sp,sr.nextSibling);var us=function(){var u=nU(sr.value);sp.textContent=u?'Ingest URL: '+u:'Enter backend IP (e.g. 10.218.2.125)'};sr.addEventListener('input',us);us()}if(tm&&!g('sw-ck')){var tl=document.querySelector('label[for="tm"]');if(tl)tl.style.display='none';tm.style.display='none';var ck=document.createElement('div');ck.className='b ok';ck.id='sw-ck';tm.parentNode.insertBefore(ck,tm);var uc=function(){var d=new Date(),tz=-d.getTimezoneOffset(),sg=tz>=0?'+':'-',az=Math.abs(tz),hh=('0'+Math.floor(az/60)).slice(-2),mm=('0'+(az%60)).slice(-2);tm.value=Math.floor(d.getTime()/1000)+','+tz;ck.textContent='Clock Sync: '+d.toLocaleTimeString()+' (UTC'+sg+hh+':'+mm+')'};uc();setInterval(uc,1000);if(fm)fm.addEventListener('submit',function(){uc();if(sr&&sr.value.trim())sr.value=nU(sr.value)})}}catch(e){}}if(document.readyState=='loading')document.addEventListener('DOMContentLoaded',run);else run()})()</script>)rawliteral";

// ==============================
// Config & Helper Functions
// ==============================
bool isValidCoordPair(double lat, double lng) {
  return !isnan(lat) && !isinf(lat) && !isnan(lng) && !isinf(lng) &&
         lat >= -90.0 && lat <= 90.0 && lng >= -180.0 && lng <= 180.0;
}

void copyTrimmedField(const char *src, char *dst, size_t maxLen) {
  if (src == nullptr || maxLen == 0) {
    return;
  }
  String s(src);
  s.trim();
  if (s.length() == 0) {
    return;
  }
  strncpy(dst, s.c_str(), maxLen - 1);
  dst[maxLen - 1] = '\0';
}

void sanitizeJsonText(const char *src, char *dst, size_t maxLen) {
  if (maxLen == 0) {
    return;
  }
  if (src == nullptr) {
    dst[0] = '\0';
    return;
  }
  size_t out = 0;
  for (size_t i = 0; src[i] != '\0' && out + 1 < maxLen; i++) {
    unsigned char ch = (unsigned char)src[i];
    if (ch < 32) {
      continue;
    }
    if (ch == '"' || ch == '\\') {
      if (out + 2 >= maxLen) {
        break;
      }
      dst[out++] = '\\';
    }
    dst[out++] = (char)ch;
  }
  dst[out] = '\0';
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
  // Always sync system clock in UTC so ESP8266 core does not double-shift offsets;
  // local offset tzMin is applied explicitly via gmtime() when formatting device_time.
  configTime(0, 0, "pool.ntp.org", "time.nist.gov");
  Serial.print("Synchronizing UTC clock (TZ offset ");
  Serial.print(tzMin);
  Serial.print(" min)");

  time_t now = time(nullptr);
  int retries = 0;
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
    Serial.println("[OK] UTC clock seeded immediately from laptop time.");
  } else if (now >= 1700000000L) {
    Serial.println("[OK] UTC time synchronized via NTP.");
  } else {
    Serial.println(
        "[WARNING] Time sync pending (will continue NTP retry in background).");
  }
}

void saveCustomConfigToEEPROM() {
  deviceConfig.magic = CONFIG_MAGIC;
  EEPROM.begin(EEPROM_SIZE);
  EEPROM.put(0, deviceConfig);
  EEPROM.commit();
  EEPROM.end();
  Serial.println(
      "[EEPROM] Station config (URL, Device, Location, Coords, TZ) saved.");
}

void persistPortalParams() {
  if (g_paramDev) {
    Serial.print("[PORTAL] dev=");
    Serial.println(g_paramDev->getValue());
    copyTrimmedField(g_paramDev->getValue(), deviceConfig.deviceName,
                     DEVICE_NAME_MAX_LEN);
  }
  if (g_paramLoc) {
    Serial.print("[PORTAL] loc=");
    Serial.println(g_paramLoc->getValue());
    copyTrimmedField(g_paramLoc->getValue(), deviceConfig.locationName,
                     LOCATION_NAME_MAX_LEN);
  }
  if (g_paramSrv) {
    Serial.print("[PORTAL] srv=");
    Serial.println(g_paramSrv->getValue());
    normalizeServerURL(g_paramSrv->getValue(), deviceConfig.serverURL,
                       SERVER_URL_MAX_LEN);
  }
  if (g_paramLat && g_paramLng) {
    char *endLat = nullptr;
    char *endLng = nullptr;
    const char *latRaw = g_paramLat->getValue();
    const char *lngRaw = g_paramLng->getValue();
    double parsedFormLat = strtod(latRaw ? latRaw : "", &endLat);
    double parsedFormLng = strtod(lngRaw ? lngRaw : "", &endLng);
    if (endLat != latRaw && endLng != lngRaw &&
        isValidCoordPair(parsedFormLat, parsedFormLng)) {
      deviceConfig.latitude = parsedFormLat;
      deviceConfig.longitude = parsedFormLng;
      deviceConfig.hasCustomCoords = 1;
    }
  }
  if (g_paramTime) {
    parseLaptopTimeParam(g_paramTime->getValue(), deviceConfig.savedEpoch,
                         deviceConfig.tzOffsetMin);
  }

  saveCustomConfigToEEPROM();
  portalParamsPersisted = true;
}

void saveConfigCallback() {
  Serial.println("[WIFI-MGR] Configuration updated by user in captive portal.");
  shouldSaveConfig = true;
  if (!portalParamsPersisted) {
    persistPortalParams();
  }
}

void loadCustomConfigFromEEPROM() {
  DeviceConfig loaded;
  EEPROM.begin(EEPROM_SIZE);
  EEPROM.get(0, loaded);

  if (loaded.magic == CONFIG_MAGIC) {
    EEPROM.end();
    loaded.serverURL[SERVER_URL_MAX_LEN - 1] = '\0';
    loaded.deviceName[DEVICE_NAME_MAX_LEN - 1] = '\0';
    loaded.locationName[LOCATION_NAME_MAX_LEN - 1] = '\0';

    if (strlen(loaded.serverURL) > 0 &&
        strstr(loaded.serverURL, "192.168.1.100") == nullptr) {
      strncpy(deviceConfig.serverURL, loaded.serverURL, SERVER_URL_MAX_LEN - 1);
      deviceConfig.serverURL[SERVER_URL_MAX_LEN - 1] = '\0';
    }
    copyTrimmedField(loaded.deviceName, deviceConfig.deviceName,
                     DEVICE_NAME_MAX_LEN);
    copyTrimmedField(loaded.locationName, deviceConfig.locationName,
                     LOCATION_NAME_MAX_LEN);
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
    Serial.print("[EEPROM] Loaded Device    : ");
    Serial.println(deviceConfig.deviceName);
    Serial.print("[EEPROM] Loaded Location  : ");
    Serial.print(deviceConfig.locationName);
    Serial.printf(" (%.6f, %.6f, TZ %ld min)\n", deviceConfig.latitude,
                  deviceConfig.longitude, (long)deviceConfig.tzOffsetMin);
    return;
  }

  if (loaded.magic == CONFIG_MAGIC_V2) {
    LegacyConfigV2 legacyV2;
    EEPROM.get(0, legacyV2);
    EEPROM.end();
    legacyV2.serverURL[SERVER_URL_MAX_LEN - 1] = '\0';
    if (strlen(legacyV2.serverURL) > 0 &&
        strstr(legacyV2.serverURL, "192.168.1.100") == nullptr) {
      strncpy(deviceConfig.serverURL, legacyV2.serverURL,
              SERVER_URL_MAX_LEN - 1);
      deviceConfig.serverURL[SERVER_URL_MAX_LEN - 1] = '\0';
    }
    if (isValidCoordPair(legacyV2.latitude, legacyV2.longitude)) {
      deviceConfig.latitude = legacyV2.latitude;
      deviceConfig.longitude = legacyV2.longitude;
    }
    if (legacyV2.tzOffsetMin >= -720 && legacyV2.tzOffsetMin <= 840) {
      deviceConfig.tzOffsetMin = legacyV2.tzOffsetMin;
    }
    deviceConfig.savedEpoch = legacyV2.savedEpoch;
    deviceConfig.hasCustomCoords = legacyV2.hasCustomCoords;
    Serial.println("[EEPROM] Migrated v2 settings; using default device/location labels.");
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

  // Get synchronized local timestamp from UTC clock + explicit TZ offset
  time_t utcNow = time(nullptr);
  char timeStringBuff[30];
  if (utcNow > 100000) {
    time_t localNow = utcNow + (time_t)deviceConfig.tzOffsetMin * 60L;
    struct tm *timeinfo = gmtime(&localNow);
    if (timeinfo != nullptr) {
      strftime(timeStringBuff, sizeof(timeStringBuff), "%Y-%m-%d %H:%M:%S",
               timeinfo);
    } else {
      strcpy(timeStringBuff, "Time not synchronized");
    }
  } else {
    strcpy(timeStringBuff, "Time not synchronized");
  }

  // Serial Monitor Output
  Serial.print("Device Name : ");
  Serial.println(deviceConfig.deviceName);
  Serial.print("Location    : ");
  Serial.print(deviceConfig.locationName);
  Serial.printf(" (%.6f, %.6f, TZ %ld min)\n", deviceConfig.latitude,
                deviceConfig.longitude, (long)deviceConfig.tzOffsetMin);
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
  Serial.print("Target URL  : ");
  Serial.println(deviceConfig.serverURL);

  char safeDevice[DEVICE_NAME_MAX_LEN * 2];
  char safeLocation[LOCATION_NAME_MAX_LEN * 2];
  sanitizeJsonText(deviceConfig.deviceName, safeDevice, sizeof(safeDevice));
  sanitizeJsonText(deviceConfig.locationName, safeLocation,
                   sizeof(safeLocation));

  // Build JSON Payload in stack buffer (avoids ESP8266 String heap churn)
  char json[512];
  snprintf(
      json, sizeof(json),
      "{\"temperature\":%.1f,\"humidity\":%.1f,\"air_quality\":%d,"
      "\"pressure\":%.2f,\"sunlight\":\"%s\",\"rain\":\"%s\","
      "\"device_time\":\"%s\",\"latitude\":%.6f,\"longitude\":%.6f,"
      "\"tz_offset\":%ld,\"device_name\":\"%s\",\"location_name\":\"%s\"}",
      temperature, humidity, airQuality, pressure, sunlightStatus, rainStatus,
      timeStringBuff, deviceConfig.latitude, deviceConfig.longitude,
      (long)deviceConfig.tzOffsetMin, safeDevice, safeLocation);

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
  // WiFiManager Setup Flow (declared before wifiManager for safe C++ unwind)
  // ============================================================
  String portalHead = FPSTR(PORTAL_HEAD);
  char latBuf[16];
  char lngBuf[16];
  char tmBuf[28];
  snprintf(latBuf, sizeof(latBuf), "%.6f", deviceConfig.latitude);
  snprintf(lngBuf, sizeof(lngBuf), "%.6f", deviceConfig.longitude);
  snprintf(tmBuf, sizeof(tmBuf), "%lu,%ld",
           (unsigned long)deviceConfig.savedEpoch,
           (long)deviceConfig.tzOffsetMin);

  WiFiManagerParameter custom_server_url(
      "srv", "Backend IP or URL (e.g. 10.218.2.125)", deviceConfig.serverURL,
      SERVER_URL_MAX_LEN);
  WiFiManagerParameter custom_device_name(
      "dev", "Custom Station Name (e.g. Home 1, Farm 1)",
      deviceConfig.deviceName, DEVICE_NAME_MAX_LEN);
  WiFiManagerParameter custom_location_name(
      "loc", "Location Name (e.g. Kolkata, West Bengal)",
      deviceConfig.locationName, LOCATION_NAME_MAX_LEN);
  WiFiManagerParameter custom_lat("lat", "Latitude", latBuf, sizeof(latBuf));
  WiFiManagerParameter custom_lng("lng", "Longitude", lngBuf, sizeof(lngBuf));
  WiFiManagerParameter custom_time("tm", "Device Clock", tmBuf, sizeof(tmBuf));

  g_paramSrv = &custom_server_url;
  g_paramDev = &custom_device_name;
  g_paramLoc = &custom_location_name;
  g_paramLat = &custom_lat;
  g_paramLng = &custom_lng;
  g_paramTime = &custom_time;
  portalParamsPersisted = false;

  WiFiManager wifiManager;
  wifiManager.setCustomHeadElement(portalHead.c_str());
  wifiManager.setSaveParamsCallback(persistPortalParams);
  wifiManager.setSaveConfigCallback(saveConfigCallback);
  wifiManager.addParameter(&custom_server_url);
  wifiManager.addParameter(&custom_device_name);
  wifiManager.addParameter(&custom_location_name);
  wifiManager.addParameter(&custom_lat);
  wifiManager.addParameter(&custom_lng);
  wifiManager.addParameter(&custom_time);

  // Hotspot portal timeout (180 seconds)
  wifiManager.setConfigPortalTimeout(180);

  Serial.println("[WIFI-MGR] Connecting to saved Wi-Fi...");
  Serial.println(
      "           (If not found, Hotspot 'SmartWeather-Setup' will start)");

  if (!wifiManager.autoConnect("SmartWeather-Setup", "password123")) {
    g_paramSrv = nullptr;
    g_paramDev = nullptr;
    g_paramLoc = nullptr;
    g_paramLat = nullptr;
    g_paramLng = nullptr;
    g_paramTime = nullptr;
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

  // Ensure portal parameters save even if only SaveConfigCallback fired
  if (shouldSaveConfig && !portalParamsPersisted) {
    persistPortalParams();
  }
  g_paramSrv = nullptr;
  g_paramDev = nullptr;
  g_paramLoc = nullptr;
  g_paramLat = nullptr;
  g_paramLng = nullptr;
  g_paramTime = nullptr;

  // Synchronize UTC clock & apply laptop timezone offset
  applyClockSync(deviceConfig.savedEpoch, deviceConfig.tzOffsetMin);

  // Start lightweight LAN setup dashboard on http://<ESP-IP>/ so names/location/IP
  // can be updated anytime without erasing Wi-Fi.
  auto htmlEscape = [](const char *s) -> String {
    String out;
    if (!s) return out;
    while (*s) {
      if (*s == '&') out += F("&amp;");
      else if (*s == '<') out += F("&lt;");
      else if (*s == '>') out += F("&gt;");
      else if (*s == '"') out += F("&quot;");
      else if (*s == '\'') out += F("&#39;");
      else out += *s;
      s++;
    }
    return out;
  };

  lanServer.on("/", HTTP_GET, [htmlEscape]() {
    String h = F("<!doctype html><html><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'><title>SmartWeather Station</title>");
    h += FPSTR(PORTAL_HEAD);
    h += F("</head><body><div class=wrap><div class=hd id=sw-hd><div class=tt>SmartWeather Station</div><div class=sub>Connected &bull; ");
    h += WiFi.localIP().toString();
    h += F("</div></div>");
    if (lanServer.hasArg("saved")) {
      h += F("<div class='b ok'>Saved to EEPROM and sending updated reading to dashboard!</div>");
    }
    h += F("<form method='POST' action='/save' data-sw-sec='1'><div class=sec><div class=st>Backend Connection</div><label class=lb for=srv>Backend Server IP or URL</label><input id=srv name=srv value='");
    h += htmlEscape(deviceConfig.serverURL);
    h += F("'></div><div class=sec><div class=st>Weather Station Identity</div><label class=lb for=dev>Custom Station Name (e.g. Home 1, Farm 1)</label><input id=dev name=dev maxlength=47 value='");
    h += htmlEscape(deviceConfig.deviceName);
    h += F("'></div><div class=sec><div class=st>Station Location &amp; Coordinates</div><label class=lb for=loc>Location Name (shown on Weather Dashboard)</label><input id=loc name=loc maxlength=63 value='");
    h += htmlEscape(deviceConfig.locationName);
    h += F("'><div class=row2><div><label class=lb for=lat>Latitude</label><input id=lat name=lat value='");
    h += String(deviceConfig.latitude, 6);
    h += F("'></div><div><label class=lb for=lng>Longitude</label><input id=lng name=lng value='");
    h += String(deviceConfig.longitude, 6);
    h += F("'></div></div></div><input type=hidden id=tm name=tm><button type=submit>Save &amp; Send Reading Now</button></form><form method='POST' action='/reset-wifi'><button type=submit class='btn-warn'>Reset Wi-Fi &amp; Open Setup Hotspot</button></form></div></body></html>");
    lanServer.send(200, "text/html", h);
  });

  lanServer.on("/save", HTTP_POST, []() {
    if (lanServer.hasArg("srv")) {
      normalizeServerURL(lanServer.arg("srv").c_str(), deviceConfig.serverURL, SERVER_URL_MAX_LEN);
    }
    if (lanServer.hasArg("dev")) {
      copyTrimmedField(lanServer.arg("dev").c_str(), deviceConfig.deviceName, DEVICE_NAME_MAX_LEN);
    }
    if (lanServer.hasArg("loc")) {
      copyTrimmedField(lanServer.arg("loc").c_str(), deviceConfig.locationName, LOCATION_NAME_MAX_LEN);
    }
    if (lanServer.hasArg("lat") && lanServer.hasArg("lng")) {
      String laStr = lanServer.arg("lat"), lnStr = lanServer.arg("lng");
      char *eLa = nullptr, *eLn = nullptr;
      double la = strtod(laStr.c_str(), &eLa);
      double ln = strtod(lnStr.c_str(), &eLn);
      if (eLa != laStr.c_str() && eLn != lnStr.c_str() && isValidCoordPair(la, ln)) {
        deviceConfig.latitude = la;
        deviceConfig.longitude = ln;
        deviceConfig.hasCustomCoords = 1;
      }
    }
    if (lanServer.hasArg("tm")) {
      parseLaptopTimeParam(lanServer.arg("tm").c_str(), deviceConfig.savedEpoch, deviceConfig.tzOffsetMin);
    }
    saveCustomConfigToEEPROM();
    lanServer.sendHeader("Location", "/?saved=1");
    lanServer.send(303, "text/plain", "Saved");
    lastSend = millis() - sendInterval; // Send updated names/location immediately
  });

  lanServer.on("/reset-wifi", HTTP_POST, []() {
    lanServer.send(200, "text/plain", "Resetting Wi-Fi credentials and rebooting into SmartWeather-Setup...");
    delay(400);
    WiFiManager wm;
    wm.resetSettings();
    delay(400);
    ESP.restart();
  });

  lanServer.begin();
  lanServerStarted = true;
  Serial.print("LAN Setup URL  : http://");
  Serial.print(WiFi.localIP());
  Serial.println("/");

  Serial.println("=================================================");
  Serial.println("Monitoring active. Initial reading starting...");
  Serial.println("=================================================");
  Serial.flush();

  // Send first reading immediately
  lastSend = millis() - sendInterval;
}

// ==============================
// LOOP
// ==============================
void loop() {
  if (lanServerStarted) {
    lanServer.handleClient();
  }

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
