/*
  BarkListener  -  standalone bark listener for M5StickC Plus / Plus SE
  -------------------------------------------------------------------
  Board:      Tools > Board > M5Stack > M5StickCPlus
  Libraries:  M5Unified + M5GFX (Library Manager)

  What it does
  - Listens all the time on the built-in mic (8 kHz, 16-bit mono).
  - Screen: live level (dB), noise floor, trigger level, counters,
    and a scrolling history graph (1 min / 10 min / 1 hr).
  - Recording rules:
      * a spike = a sharp jump in loudness, however long it rings on
        (a truck or a long rumble swells slowly, so it is not a string of spikes)
      * 4 spikes within 10 s start a recording (same rule as the Pi and Android)
      * while barking continues, each recording is max 5 minutes,
        then a new recording starts right away
      * stops after 30 s of quiet (rounded up to the next 10 s file)
  - Audio is streamed to the cloud while recording, as 10-second WAV
    files (the Stick has no room to store clips itself). The website joins
    recordings less than 60 s apart into one episode, keeps only the first
    and the last 5 minutes of barking, drops the quiet tail, and silences
    any stretch where a voice is heard.

  Setup (no code editing)
  - First start: the Stick makes a Wi-Fi hotspot "BarkStick-XXXXXX".
    Join it with a phone, pick your Wi-Fi, type the password, Save.
  - The 6-character code XXXXXX (end of the Stick's MAC address) is shown
    on the info screen. Type it on app.barkmeter.com > Bark Stick listeners.
  - The Stick makes its own secret key on first start and keeps it.

  Cloud (app.barkmeter.com, Authorization: Bearer <key>)
    POST /api/stick/hello?code=XXXXXX            check-in (every 5 min)
    POST /api/stick/clip?code=&clip=&part=N&lead=S   one 10 s WAV per part (lead = seconds of barking before the start)
    POST /api/stick/clip?code=&clip=&end=1&parts=&bark=&peak=&loud=a,b,c   (loud blocks per part)

  Buttons
    Side / power button:  click = next page: Main > Info > Sensitivity > Screen
                          hold side button 3 s = new Wi-Fi setup
    Big M5 button (A):    click = Main: history 1 MIN / 10 MIN / 1 HR
                                  Sensitivity / Screen pages: change setting
                          hold  = screen off/on
    The screen turns off after the "Screen" timeout; any button wakes it.
    Sensitivity and screen timeout can also be set from the PC page.

  Updates
    Every check-in the website says which firmware is newest. When the Stick is
    not recording it downloads it (certificate checked, SHA-256 checked), installs
    it and restarts (about a minute). If anything fails it keeps the old version.
    Arduino IDE: Tools > Partition Scheme > "Minimal SPIFFS (1.9MB APP with OTA)".

  PC view
    On the same Wi-Fi, open  http://barklistener.local  in a browser
    (or http://<IP shown on the info screen>).
    "Check for update" on that page checks the website right away and installs a newer version.
*/

#include <M5Unified.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <WebServer.h>
#include <ESPmDNS.h>
#include <DNSServer.h>
#include <Preferences.h>
#include <esp_system.h>
#include <time.h>
#include <math.h>
#include <string.h>
#include <HTTPClient.h>
#include <Update.h>
#include <mbedtls/md.h>

// Firmware version: GitHub builds set the build number; a build from the Arduino IDE is 0,
// so a Stick flashed by hand updates itself to the newest GitHub build at its next check-in.
#ifndef FW_VERSION
#define FW_VERSION 0
#endif

// ====================== SETTINGS ======================
const char* UPLOAD_HOST = "app.barkmeter.com";       // Bark Meter website
const char* TZ_INFO     = "PST8PDT,M3.2.0,M11.1.0";  // Pacific time
const char* HOSTNAME    = "barklistener";            // http://barklistener.local
// Wi-Fi name/password, device code and key are NOT set here (see top).
// ======================================================

Preferences prefs;
String wifiSsid, wifiPass, devKey;
char   devCode[7] = "------";
volatile bool linked = false, keyError = false, everCheckedIn = false;
volatile int  lastHelloCode = 0;

// ---------- audio ----------
constexpr uint32_t SAMPLE_RATE   = 8000;
constexpr size_t   BLOCK_SAMPLES = 800;                 // 100 ms
constexpr size_t   BLOCK_BYTES   = BLOCK_SAMPLES * 2;
constexpr int      SEG_BLOCKS    = 100;                 // 10 s per file
constexpr uint32_t SEG_BYTES     = SEG_BLOCKS * BLOCK_BYTES;
constexpr int      MAX_PARTS     = 30;                  // 30 x 10 s = 5 min
constexpr int      POOL_MAX      = 30;                  // up to 3 s of buffer
constexpr uint32_t KEEP_FREE_HEAP = 130000;             // leave room for Wi-Fi + HTTPS

// ---------- recording rules ----------
constexpr uint32_t STOP_QUIET_MS = 30000;  // 30 s quiet stops it
constexpr float    MIN_TRIGGER_DB = -58.0f; // never trigger below this level
const float  SENS_DB[3]   = {8.0f, 11.0f, 14.0f};    // dB above the noise floor (HIGH, MED, LOW), as on the Pi
constexpr int      SPIKES_NEEDED    = 4;     // this many spikes ...
constexpr uint32_t SPIKE_WINDOW_MS  = 10000; // ... within this long = barking
const char*  SENS_NAME[3] = {"HIGH", "MED", "LOW"};

// ---------- screen / history ----------
constexpr int GX = 0, GY = 66, GW = 240, GH = 69;    // graph area
const uint16_t PER_PX2[3]    = {5, 50, 300};          // half-blocks per pixel
const char*    SCALE_NAME[3] = {"1 MIN", "10 MIN", "1 HR"};

// ---------- shared state ----------
struct Block {
  int16_t  data[BLOCK_SAMPLES];
  char     clipId[20];
  uint32_t clipNo;
  uint16_t part;
  uint16_t idx;
  bool     lastOfClip;
  uint16_t barkSec;    // set on the last block: loud seconds in this recording
  int16_t  peakDb;     // set on the last block: loudest 100 ms level
  uint8_t  partLoud;   // loud 100 ms blocks so far in this 10 s part (0-100)
};

QueueHandle_t freeQ, dataQ;
int poolCount = 0;

volatile float    levelDb = -100, floorDb = -60, trigDb = -45;
volatile bool     loudNow = false, barkActive = false, recording = false;
volatile uint32_t runStartMs = 0, lastLoudMs = 0, recStartMs = 0;
volatile uint32_t barks = 0, clipsDone = 0, blocksHeard = 0, droppedBlocks = 0;
volatile uint32_t upOk = 0, upFail = 0;
volatile int      lastHttp = 0, sensIdx = 1, scaleIdx = 0;
volatile uint16_t curPart = 0;

int8_t   hist[3][GW];
uint8_t  hflag[3][GW];          // 1 = loud, 2 = recording, 4 = barking pattern heard
uint16_t hhead[3] = {0, 0, 0};  // next write = oldest
float    accMax[3]  = {-100, -100, -100};
uint8_t  accFlag[3] = {0, 0, 0};
uint16_t accCnt[3]  = {0, 0, 0};

M5Canvas graph(&M5.Display);
static const uint8_t ZEROS[BLOCK_BYTES] = {0};

// ================= MIC TASK =================
static uint32_t clipNo = 0;
static char     clipId[20] = "";
static int      blkInSeg = 0;
static uint16_t part = 0;
static uint32_t spikeMs[SPIKES_NEEDED] = {0};   // times of the latest spikes, newest first (0 = none)
static uint32_t partSecs = 0;                   // bit n = second n of this 10 s part has a spike
volatile uint32_t clipLead = 0;                 // seconds from the first of the 4 spikes to the recording's start
static uint32_t clipLoudBlocks = 0;
static uint8_t  partLoudCnt = 0;
static float    clipPeak = -100;

void makeClipId(char* out, size_t n) {
  time_t t = time(nullptr);
  if (t > 1700000000) {
    struct tm tmv;
    localtime_r(&t, &tmv);
    strftime(out, n, "%Y%m%d-%H%M%S", &tmv);
  } else {
    snprintf(out, n, "boot-%lu", (unsigned long)(millis() / 1000));
  }
}

void startClip(uint32_t now) {
  clipNo++;
  part = 0;
  blkInSeg = 0;
  makeClipId(clipId, sizeof(clipId));
  recStartMs = now;
  clipLoudBlocks = 0;
  partLoudCnt = 0;
  partSecs = 0;
  clipPeak = -100;
  recording = true;
}

void emitBlock(const int16_t* s, bool last) {
  Block* b = nullptr;
  TickType_t wait = last ? pdMS_TO_TICKS(150) : 0;
  if (xQueueReceive(freeQ, &b, wait) != pdTRUE) { droppedBlocks++; return; }
  memcpy(b->data, s, BLOCK_BYTES);
  strcpy(b->clipId, clipId);
  b->clipNo = clipNo;
  b->part = part;
  b->idx = blkInSeg;
  b->lastOfClip = last;
  b->barkSec = (uint16_t)(clipLoudBlocks / 10);
  b->peakDb = (int16_t)lroundf(clipPeak);
  b->partLoud = partLoudCnt;
  xQueueSend(dataQ, &b, portMAX_DELAY);
}

// Counts sharp jumps in loudness, the same way as SpikeDetector on the Pi (barkpi.py) and Android.
// Fed one 50 ms step at a time; true = a spike just started.
struct SpikeDetector {
  float floor = -60, peak = -120, valley = -120, recent = -120;
  bool inSpike = false;
  int since = 1000;

  bool feed(float db, float rise) {
    if (since < 1000) since++;
    // noise floor: falls fast, rises slowly (0.25 dB/s), so barking doesn't lift it
    if (db < floor) floor += (db - floor) * 0.3f; else floor = min(floor + 0.0125f, -25.0f);
    recent -= 0.15f;                                   // memory of recent spikes fades 3 dB a second
    if (inSpike) {
      peak = max(peak, db);
      recent = max(recent, db);
      if (db < peak - 8.0f) { inSpike = false; valley = db; }
      return false;
    }
    valley = min(valley, db);
    // 8 dB up from the last dip, not an echo (12 dB quieter than recent spikes), at most one per 250 ms
    if (db > max(floor + rise, MIN_TRIGGER_DB) && db > valley + 8.0f && db > recent - 12.0f && since >= 5) {
      inSpike = true; peak = db; recent = max(recent, db); since = 0;
      return true;
    }
    return false;
  }
};
static SpikeDetector det;

// Level of the sample-to-sample change, in dB: a simple treble filter that drops hum, wind and traffic rumble.
float trebleDb(const int16_t* s, size_t n) {
  float e = 0;
  for (size_t i = 1; i < n; i++) { float d = (float)s[i] - s[i - 1]; e += d * d; }
  return 10.0f * log10f(e / (n - 1) / 1073741824.0f + 1e-12f);
}

void processBlock(const int16_t* s) {
  const float rise = SENS_DB[sensIdx];
  const float db = trebleDb(s, BLOCK_SAMPLES);
  bool spike = det.feed(trebleDb(s, BLOCK_SAMPLES / 2), rise);
  if (det.feed(trebleDb(s + BLOCK_SAMPLES / 2, BLOCK_SAMPLES / 2), rise)) spike = true;
  levelDb = db;
  blocksHeard++;
  floorDb = det.floor;
  const float trig = max(det.floor + rise, MIN_TRIGGER_DB);
  trigDb = trig;
  bool loud = db > trig;
  loudNow = loud;

  uint32_t now = millis();
  if (spike) {
    barks++;
    for (int i = SPIKES_NEEDED - 1; i > 0; i--) spikeMs[i] = spikeMs[i - 1];
    spikeMs[0] = now ? now : 1;
  }
  const uint32_t first = spikeMs[SPIKES_NEEDED - 1];
  bool active = first && now - first <= SPIKE_WINDOW_MS;
  if (active && !barkActive) runStartMs = first;
  barkActive = active;
  // Once recording, 2 spikes in 10 s keep it going, so slower barking isn't cut off.
  if (spike && (active || (recording && spikeMs[1] && now - spikeMs[1] <= SPIKE_WINDOW_MS))) lastLoudMs = now;

  if (!recording && active) {
    clipLead = (now - first + 500) / 1000;
    startClip(now);
  }

  if (recording) {
    // barking time = the seconds with a spike in them (counted in 100 ms blocks, 10 per second)
    if (spike && !(partSecs & (1u << (blkInSeg / 10)))) { partSecs |= 1u << (blkInSeg / 10); clipLoudBlocks += 10; partLoudCnt += 10; }
    if (db > clipPeak) clipPeak = db;
    bool clipEnd = false;
    if (blkInSeg == SEG_BLOCKS - 1) {   // last block of a 10 s file
      bool quiet = (now - lastLoudMs) >= STOP_QUIET_MS;
      clipEnd = quiet || (part + 1 >= MAX_PARTS);
    }
    emitBlock(s, clipEnd);
    if (++blkInSeg >= SEG_BLOCKS) { blkInSeg = 0; part++; partLoudCnt = 0; partSecs = 0; }
    curPart = part;
    if (clipEnd) {
      recording = false;
      clipsDone++;
      // hit 5 min while barking is still going: start the next one now
      if (now - lastLoudMs < STOP_QUIET_MS) { clipLead = 0; startClip(now); }
    }
  }

  // history graph buckets (peak level per pixel)
  for (int k = 0; k < 3; k++) {
    if (db > accMax[k]) accMax[k] = db;
    accFlag[k] |= (loud ? 1 : 0) | (recording ? 2 : 0) | (barkActive ? 4 : 0);
    accCnt[k] += 2;
    if (accCnt[k] >= PER_PX2[k]) {
      float v = accMax[k];
      if (v < -100) v = -100;
      if (v > 0) v = 0;
      hist[k][hhead[k]]  = (int8_t)lroundf(v);
      hflag[k][hhead[k]] = accFlag[k];
      hhead[k] = (hhead[k] + 1) % GW;
      accMax[k] = -100; accFlag[k] = 0; accCnt[k] = 0;
    }
  }
}

void micTask(void*) {
  static int16_t cap[3][BLOCK_SAMPLES];
  int k = 0;
  uint32_t n = 0;
  for (;;) {
    // record() queues this buffer; it waits while both queue slots are busy.
    // When it returns, the buffer queued two calls ago is finished.
    if (!M5.Mic.record(cap[k], BLOCK_SAMPLES, SAMPLE_RATE)) { vTaskDelay(1); continue; }
    n++;
    k = (k + 1) % 3;
    if (n >= 3) processBlock(cap[k]);   // (k+1)%3 of the old k = the finished one
  }
}

// ================= UPLOAD TASK =================
WiFiClientSecure net;
bool     segOpen = false, segGood = false;
uint32_t segClip = 0;
int      segPart = -1, segNext = 0;
char     segClipId[20];
uint32_t lastHelloMs = 0;

bool openPost(const char* path, const char* query, const char* ctype, uint32_t len) {
  if (WiFi.status() != WL_CONNECTED) return false;
  net.setInsecure();   // skips certificate check (simple; see notes)
  if (!net.connect(UPLOAD_HOST, 443)) return false;
  net.printf("POST %s?code=%s&%s HTTP/1.1\r\nHost: %s\r\nAuthorization: Bearer %s\r\n"
             "Content-Type: %s\r\nContent-Length: %lu\r\nConnection: close\r\n\r\n",
             path, devCode, query, UPLOAD_HOST, devKey.c_str(), ctype, (unsigned long)len);
  return true;
}

// Reads the reply: returns the HTTP status (-1 = no reply); body (first 600 chars) into *body.
int finishPost(String* body = nullptr) {
  uint32_t t0 = millis();
  while (net.connected() && !net.available() && millis() - t0 < 10000) delay(10);
  int code = -1;
  if (net.available()) {
    String line = net.readStringUntil('\n');   // "HTTP/1.1 200 OK"
    int sp = line.indexOf(' ');
    if (sp > 0) code = line.substring(sp + 1).toInt();
    if (body) {
      while (net.connected() || net.available()) {      // skip headers
        String h = net.readStringUntil('\n');
        if (h == "\r" || h.length() == 0) break;
      }
      t0 = millis();
      while ((net.connected() || net.available()) && body->length() < 600 && millis() - t0 < 5000) {
        if (net.available()) *body += (char)net.read(); else delay(5);
      }
    }
  }
  net.stop();
  return code;
}

// ---------- self-update ----------
// Root certificates the Bark Meter website (Cloudflare) can be issued under: Let's Encrypt,
// Google Trust Services, SSL.com and Sectigo (from the Mozilla list via certifi). Firmware download only.
const char UPDATE_ROOTS[] PROGMEM =
  // ISRG Root X1
  "-----BEGIN CERTIFICATE-----\n"
  "MIIFazCCA1OgAwIBAgIRAIIQz7DSQONZRGPgu2OCiwAwDQYJKoZIhvcNAQELBQAw\n"
  "TzELMAkGA1UEBhMCVVMxKTAnBgNVBAoTIEludGVybmV0IFNlY3VyaXR5IFJlc2Vh\n"
  "cmNoIEdyb3VwMRUwEwYDVQQDEwxJU1JHIFJvb3QgWDEwHhcNMTUwNjA0MTEwNDM4\n"
  "WhcNMzUwNjA0MTEwNDM4WjBPMQswCQYDVQQGEwJVUzEpMCcGA1UEChMgSW50ZXJu\n"
  "ZXQgU2VjdXJpdHkgUmVzZWFyY2ggR3JvdXAxFTATBgNVBAMTDElTUkcgUm9vdCBY\n"
  "MTCCAiIwDQYJKoZIhvcNAQEBBQADggIPADCCAgoCggIBAK3oJHP0FDfzm54rVygc\n"
  "h77ct984kIxuPOZXoHj3dcKi/vVqbvYATyjb3miGbESTtrFj/RQSa78f0uoxmyF+\n"
  "0TM8ukj13Xnfs7j/EvEhmkvBioZxaUpmZmyPfjxwv60pIgbz5MDmgK7iS4+3mX6U\n"
  "A5/TR5d8mUgjU+g4rk8Kb4Mu0UlXjIB0ttov0DiNewNwIRt18jA8+o+u3dpjq+sW\n"
  "T8KOEUt+zwvo/7V3LvSye0rgTBIlDHCNAymg4VMk7BPZ7hm/ELNKjD+Jo2FR3qyH\n"
  "B5T0Y3HsLuJvW5iB4YlcNHlsdu87kGJ55tukmi8mxdAQ4Q7e2RCOFvu396j3x+UC\n"
  "B5iPNgiV5+I3lg02dZ77DnKxHZu8A/lJBdiB3QW0KtZB6awBdpUKD9jf1b0SHzUv\n"
  "KBds0pjBqAlkd25HN7rOrFleaJ1/ctaJxQZBKT5ZPt0m9STJEadao0xAH0ahmbWn\n"
  "OlFuhjuefXKnEgV4We0+UXgVCwOPjdAvBbI+e0ocS3MFEvzG6uBQE3xDk3SzynTn\n"
  "jh8BCNAw1FtxNrQHusEwMFxIt4I7mKZ9YIqioymCzLq9gwQbooMDQaHWBfEbwrbw\n"
  "qHyGO0aoSCqI3Haadr8faqU9GY/rOPNk3sgrDQoo//fb4hVC1CLQJ13hef4Y53CI\n"
  "rU7m2Ys6xt0nUW7/vGT1M0NPAgMBAAGjQjBAMA4GA1UdDwEB/wQEAwIBBjAPBgNV\n"
  "HRMBAf8EBTADAQH/MB0GA1UdDgQWBBR5tFnme7bl5AFzgAiIyBpY9umbbjANBgkq\n"
  "hkiG9w0BAQsFAAOCAgEAVR9YqbyyqFDQDLHYGmkgJykIrGF1XIpu+ILlaS/V9lZL\n"
  "ubhzEFnTIZd+50xx+7LSYK05qAvqFyFWhfFQDlnrzuBZ6brJFe+GnY+EgPbk6ZGQ\n"
  "3BebYhtF8GaV0nxvwuo77x/Py9auJ/GpsMiu/X1+mvoiBOv/2X/qkSsisRcOj/KK\n"
  "NFtY2PwByVS5uCbMiogziUwthDyC3+6WVwW6LLv3xLfHTjuCvjHIInNzktHCgKQ5\n"
  "ORAzI4JMPJ+GslWYHb4phowim57iaztXOoJwTdwJx4nLCgdNbOhdjsnvzqvHu7Ur\n"
  "TkXWStAmzOVyyghqpZXjFaH3pO3JLF+l+/+sKAIuvtd7u+Nxe5AW0wdeRlN8NwdC\n"
  "jNPElpzVmbUq4JUagEiuTDkHzsxHpFKVK7q4+63SM1N95R1NbdWhscdCb+ZAJzVc\n"
  "oyi3B43njTOQ5yOf+1CceWxG1bQVs5ZufpsMljq4Ui0/1lvh+wjChP4kqKOJ2qxq\n"
  "4RgqsahDYVvTH9w7jXbyLeiNdd8XM2w9U/t7y0Ff/9yi0GE44Za4rF2LN9d11TPA\n"
  "mRGunUHBcnWEvgJBQl9nJEiU0Zsnvgc/ubhPgXRR4Xq37Z0j4r7g1SgEEzwxA57d\n"
  "emyPxgcYxn/eR44/KJ4EBs+lVDR3veyJm+kXQ99b21/+jh5Xos1AnX5iItreGCc=\n"
  "-----END CERTIFICATE-----\n"
  // ISRG Root X2
  "-----BEGIN CERTIFICATE-----\n"
  "MIICGzCCAaGgAwIBAgIQQdKd0XLq7qeAwSxs6S+HUjAKBggqhkjOPQQDAzBPMQsw\n"
  "CQYDVQQGEwJVUzEpMCcGA1UEChMgSW50ZXJuZXQgU2VjdXJpdHkgUmVzZWFyY2gg\n"
  "R3JvdXAxFTATBgNVBAMTDElTUkcgUm9vdCBYMjAeFw0yMDA5MDQwMDAwMDBaFw00\n"
  "MDA5MTcxNjAwMDBaME8xCzAJBgNVBAYTAlVTMSkwJwYDVQQKEyBJbnRlcm5ldCBT\n"
  "ZWN1cml0eSBSZXNlYXJjaCBHcm91cDEVMBMGA1UEAxMMSVNSRyBSb290IFgyMHYw\n"
  "EAYHKoZIzj0CAQYFK4EEACIDYgAEzZvVn4CDCuwJSvMWSj5cz3es3mcFDR0HttwW\n"
  "+1qLFNvicWDEukWVEYmO6gbf9yoWHKS5xcUy4APgHoIYOIvXRdgKam7mAHf7AlF9\n"
  "ItgKbppbd9/w+kHsOdx1ymgHDB/qo0IwQDAOBgNVHQ8BAf8EBAMCAQYwDwYDVR0T\n"
  "AQH/BAUwAwEB/zAdBgNVHQ4EFgQUfEKWrt5LSDv6kviejM9ti6lyN5UwCgYIKoZI\n"
  "zj0EAwMDaAAwZQIwe3lORlCEwkSHRhtFcP9Ymd70/aTSVaYgLXTWNLxBo1BfASdW\n"
  "tL4ndQavEi51mI38AjEAi/V3bNTIZargCyzuFJ0nN6T5U6VR5CmD1/iQMVtCnwr1\n"
  "/q4AaOeMSQ+2b1tbFfLn\n"
  "-----END CERTIFICATE-----\n"
  // GTS Root R1
  "-----BEGIN CERTIFICATE-----\n"
  "MIIFVzCCAz+gAwIBAgINAgPlk28xsBNJiGuiFzANBgkqhkiG9w0BAQwFADBHMQsw\n"
  "CQYDVQQGEwJVUzEiMCAGA1UEChMZR29vZ2xlIFRydXN0IFNlcnZpY2VzIExMQzEU\n"
  "MBIGA1UEAxMLR1RTIFJvb3QgUjEwHhcNMTYwNjIyMDAwMDAwWhcNMzYwNjIyMDAw\n"
  "MDAwWjBHMQswCQYDVQQGEwJVUzEiMCAGA1UEChMZR29vZ2xlIFRydXN0IFNlcnZp\n"
  "Y2VzIExMQzEUMBIGA1UEAxMLR1RTIFJvb3QgUjEwggIiMA0GCSqGSIb3DQEBAQUA\n"
  "A4ICDwAwggIKAoICAQC2EQKLHuOhd5s73L+UPreVp0A8of2C+X0yBoJx9vaMf/vo\n"
  "27xqLpeXo4xL+Sv2sfnOhB2x+cWX3u+58qPpvBKJXqeqUqv4IyfLpLGcY9vXmX7w\n"
  "Cl7raKb0xlpHDU0QM+NOsROjyBhsS+z8CZDfnWQpJSMHobTSPS5g4M/SCYe7zUjw\n"
  "TcLCeoiKu7rPWRnWr4+wB7CeMfGCwcDfLqZtbBkOtdh+JhpFAz2weaSUKK0Pfybl\n"
  "qAj+lug8aJRT7oM6iCsVlgmy4HqMLnXWnOunVmSPlk9orj2XwoSPwLxAwAtcvfaH\n"
  "szVsrBhQf4TgTM2S0yDpM7xSma8ytSmzJSq0SPly4cpk9+aCEI3oncKKiPo4Zor8\n"
  "Y/kB+Xj9e1x3+naH+uzfsQ55lVe0vSbv1gHR6xYKu44LtcXFilWr06zqkUspzBmk\n"
  "MiVOKvFlRNACzqrOSbTqn3yDsEB750Orp2yjj32JgfpMpf/VjsPOS+C12LOORc92\n"
  "wO1AK/1TD7Cn1TsNsYqiA94xrcx36m97PtbfkSIS5r762DL8EGMUUXLeXdYWk70p\n"
  "aDPvOmbsB4om3xPXV2V4J95eSRQAogB/mqghtqmxlbCluQ0WEdrHbEg8QOB+DVrN\n"
  "VjzRlwW5y0vtOUucxD/SVRNuJLDWcfr0wbrM7Rv1/oFB2ACYPTrIrnqYNxgFlQID\n"
  "AQABo0IwQDAOBgNVHQ8BAf8EBAMCAYYwDwYDVR0TAQH/BAUwAwEB/zAdBgNVHQ4E\n"
  "FgQU5K8rJnEaK0gnhS9SZizv8IkTcT4wDQYJKoZIhvcNAQEMBQADggIBAJ+qQibb\n"
  "C5u+/x6Wki4+omVKapi6Ist9wTrYggoGxval3sBOh2Z5ofmmWJyq+bXmYOfg6LEe\n"
  "QkEzCzc9zolwFcq1JKjPa7XSQCGYzyI0zzvFIoTgxQ6KfF2I5DUkzps+GlQebtuy\n"
  "h6f88/qBVRRiClmpIgUxPoLW7ttXNLwzldMXG+gnoot7TiYaelpkttGsN/H9oPM4\n"
  "7HLwEXWdyzRSjeZ2axfG34arJ45JK3VmgRAhpuo+9K4l/3wV3s6MJT/KYnAK9y8J\n"
  "ZgfIPxz88NtFMN9iiMG1D53Dn0reWVlHxYciNuaCp+0KueIHoI17eko8cdLiA6Ef\n"
  "MgfdG+RCzgwARWGAtQsgWSl4vflVy2PFPEz0tv/bal8xa5meLMFrUKTX5hgUvYU/\n"
  "Z6tGn6D/Qqc6f1zLXbBwHSs09dR2CQzreExZBfMzQsNhFRAbd03OIozUhfJFfbdT\n"
  "6u9AWpQKXCBfTkBdYiJ23//OYb2MI3jSNwLgjt7RETeJ9r/tSQdirpLsQBqvFAnZ\n"
  "0E6yove+7u7Y/9waLd64NnHi/Hm3lCXRSHNboTXns5lndcEZOitHTtNCjv0xyBZm\n"
  "2tIMPNuzjsmhDYAPexZ3FL//2wmUspO8IFgV6dtxQ/PeEMMA3KgqlbbC1j+Qa3bb\n"
  "bP6MvPJwNQzcmRk13NfIRmPVNnGuV/u3gm3c\n"
  "-----END CERTIFICATE-----\n"
  // GTS Root R3
  "-----BEGIN CERTIFICATE-----\n"
  "MIICCTCCAY6gAwIBAgINAgPluILrIPglJ209ZjAKBggqhkjOPQQDAzBHMQswCQYD\n"
  "VQQGEwJVUzEiMCAGA1UEChMZR29vZ2xlIFRydXN0IFNlcnZpY2VzIExMQzEUMBIG\n"
  "A1UEAxMLR1RTIFJvb3QgUjMwHhcNMTYwNjIyMDAwMDAwWhcNMzYwNjIyMDAwMDAw\n"
  "WjBHMQswCQYDVQQGEwJVUzEiMCAGA1UEChMZR29vZ2xlIFRydXN0IFNlcnZpY2Vz\n"
  "IExMQzEUMBIGA1UEAxMLR1RTIFJvb3QgUjMwdjAQBgcqhkjOPQIBBgUrgQQAIgNi\n"
  "AAQfTzOHMymKoYTey8chWEGJ6ladK0uFxh1MJ7x/JlFyb+Kf1qPKzEUURout736G\n"
  "jOyxfi//qXGdGIRFBEFVbivqJn+7kAHjSxm65FSWRQmx1WyRRK2EE46ajA2ADDL2\n"
  "4CejQjBAMA4GA1UdDwEB/wQEAwIBhjAPBgNVHRMBAf8EBTADAQH/MB0GA1UdDgQW\n"
  "BBTB8Sa6oC2uhYHP0/EqEr24Cmf9vDAKBggqhkjOPQQDAwNpADBmAjEA9uEglRR7\n"
  "VKOQFhG/hMjqb2sXnh5GmCCbn9MN2azTL818+FsuVbu/3ZL3pAzcMeGiAjEA/Jdm\n"
  "ZuVDFhOD3cffL74UOO0BzrEXGhF16b0DjyZ+hOXJYKaV11RZt+cRLInUue4X\n"
  "-----END CERTIFICATE-----\n"
  // GTS Root R4
  "-----BEGIN CERTIFICATE-----\n"
  "MIICCTCCAY6gAwIBAgINAgPlwGjvYxqccpBQUjAKBggqhkjOPQQDAzBHMQswCQYD\n"
  "VQQGEwJVUzEiMCAGA1UEChMZR29vZ2xlIFRydXN0IFNlcnZpY2VzIExMQzEUMBIG\n"
  "A1UEAxMLR1RTIFJvb3QgUjQwHhcNMTYwNjIyMDAwMDAwWhcNMzYwNjIyMDAwMDAw\n"
  "WjBHMQswCQYDVQQGEwJVUzEiMCAGA1UEChMZR29vZ2xlIFRydXN0IFNlcnZpY2Vz\n"
  "IExMQzEUMBIGA1UEAxMLR1RTIFJvb3QgUjQwdjAQBgcqhkjOPQIBBgUrgQQAIgNi\n"
  "AATzdHOnaItgrkO4NcWBMHtLSZ37wWHO5t5GvWvVYRg1rkDdc/eJkTBa6zzuhXyi\n"
  "QHY7qca4R9gq55KRanPpsXI5nymfopjTX15YhmUPoYRlBtHci8nHc8iMai/lxKvR\n"
  "HYqjQjBAMA4GA1UdDwEB/wQEAwIBhjAPBgNVHRMBAf8EBTADAQH/MB0GA1UdDgQW\n"
  "BBSATNbrdP9JNqPV2Py1PsVq8JQdjDAKBggqhkjOPQQDAwNpADBmAjEA6ED/g94D\n"
  "9J+uHXqnLrmvT/aDHQ4thQEd0dlq7A/Cr8deVl5c1RxYIigL9zC2L7F8AjEA8GE8\n"
  "p/SgguMh1YQdc4acLa/KNJvxn7kjNuK8YAOdgLOaVsjh4rsUecrNIdSUtUlD\n"
  "-----END CERTIFICATE-----\n"
  // SSL.com Root Certification Authority RSA
  "-----BEGIN CERTIFICATE-----\n"
  "MIIF3TCCA8WgAwIBAgIIeyyb0xaAMpkwDQYJKoZIhvcNAQELBQAwfDELMAkGA1UE\n"
  "BhMCVVMxDjAMBgNVBAgMBVRleGFzMRAwDgYDVQQHDAdIb3VzdG9uMRgwFgYDVQQK\n"
  "DA9TU0wgQ29ycG9yYXRpb24xMTAvBgNVBAMMKFNTTC5jb20gUm9vdCBDZXJ0aWZp\n"
  "Y2F0aW9uIEF1dGhvcml0eSBSU0EwHhcNMTYwMjEyMTczOTM5WhcNNDEwMjEyMTcz\n"
  "OTM5WjB8MQswCQYDVQQGEwJVUzEOMAwGA1UECAwFVGV4YXMxEDAOBgNVBAcMB0hv\n"
  "dXN0b24xGDAWBgNVBAoMD1NTTCBDb3Jwb3JhdGlvbjExMC8GA1UEAwwoU1NMLmNv\n"
  "bSBSb290IENlcnRpZmljYXRpb24gQXV0aG9yaXR5IFJTQTCCAiIwDQYJKoZIhvcN\n"
  "AQEBBQADggIPADCCAgoCggIBAPkP3aMrfcvQKv7sZ4Wm5y4bunfh4/WvpOz6Sl2R\n"
  "xFdHaxh3a3by/ZPkPQ/CFp4LZsNWlJ4Xg4XOVu/yFv0AYvUiCVToZRdOQbngT0aX\n"
  "qhvIuG5iXmmxX9sqAn78bMrzQdjt0Oj8P2FI7bADFB0QDksZ4LtO7IZl/zbzXmcC\n"
  "C52GVWH9ejjt/uIZALdvoVBidXQ8oPrIJZK0bnoix/geoeOy3ZExqysdBP+lSgQ3\n"
  "6YWkMyv94tZVNHwZpEpox7Ko07fKoZOI68GXvIz5HdkihCR0xwQ9aqkpk8zruFvh\n"
  "/l8lqjRYyMEjVJ0bmBHDOJx+PYZspQ9AhnwC9FwCTyjLrnGfDzrIM/4RJTXq/LrF\n"
  "YD3ZfBjVsqnTdXgDciLKOsMf7yzlLqn6niy2UUb9rwPW6mBo6oUWNmuF6R7As93E\n"
  "JNyAKoFBbZQ+yODJgUEAnl6/f8UImKIYLEJAs/lvOCdLToD0PYFH4Ih86hzOtXVc\n"
  "US4cK38acijnALXRdMbX5J+tB5O2UzU1/Dfkw/ZdFr4hc96SCvigY2q8lpJqPvi8\n"
  "ZVWb3vUNiSYE/CUapiVpy8JtynziWV+XrOvvLsi81xtZPCvM8hnIk2snYxnP/Okm\n"
  "+Mpxm3+T/jRnhE6Z6/yzeAkzcLpmpnbtG3PrGqUNxCITIJRWCk4sbE6x/c+cCbqi\n"
  "M+2HAgMBAAGjYzBhMB0GA1UdDgQWBBTdBAkHovV6fVJTEpKV7jiAJQ2mWTAPBgNV\n"
  "HRMBAf8EBTADAQH/MB8GA1UdIwQYMBaAFN0ECQei9Xp9UlMSkpXuOIAlDaZZMA4G\n"
  "A1UdDwEB/wQEAwIBhjANBgkqhkiG9w0BAQsFAAOCAgEAIBgRlCn7Jp0cHh5wYfGV\n"
  "cpNxJK1ok1iOMq8bs3AD/CUrdIWQPXhq9LmLpZc7tRiRux6n+UBbkflVma8eEdBc\n"
  "Hadm47GUBwwyOabqG7B52B2ccETjit3E+ZUfijhDPwGFpUenPUayvOUiaPd7nNgs\n"
  "PgohyC0zrL/FgZkxdMF1ccW+sfAjRfSda/wZY52jvATGGAslu1OJD7OAUN5F7kR/\n"
  "q5R4ZJjT9ijdh9hwZXT7DrkT66cPYakylszeu+1jTBi7qUD3oFRuIIhxdRjqerQ0\n"
  "cuAjJ3dctpDqhiVAq+8zD8ufgr6iIPv2tS0a5sKFsXQP+8hlAqRSAUfdSSLBv9jr\n"
  "a6x+3uxjMxW3IwiPxg+NQVrdjsW5j+VFP3jbutIbQLH+cU0/4IGiul607BXgk90I\n"
  "H37hVZkLId6Tngr75qNJvTYw/ud3sqB1l7UtgYgXZSD32pAAn8lSzDLKNXz1PQ/Y\n"
  "K9f1JmzJBjSWFupwWRoyeXkLtoh/D1JIPb9s2KJELtFOt3JY04kTlf5Eq/jXixtu\n"
  "nLwsoFvVagCvXzfh1foQC5ichucmj87w7G6KVwuA406ywKBjYZC6VWg3dGq2ktuf\n"
  "oYYitmUnDuy2n0Jg5GfCtdpBC8TTi2EbvPofkSvXRAdeuims2cXp71NIWuuA8ShY\n"
  "Ic2wBlX7Jz9TkHCpBB5XJ7k=\n"
  "-----END CERTIFICATE-----\n"
  // SSL.com Root Certification Authority ECC
  "-----BEGIN CERTIFICATE-----\n"
  "MIICjTCCAhSgAwIBAgIIdebfy8FoW6gwCgYIKoZIzj0EAwIwfDELMAkGA1UEBhMC\n"
  "VVMxDjAMBgNVBAgMBVRleGFzMRAwDgYDVQQHDAdIb3VzdG9uMRgwFgYDVQQKDA9T\n"
  "U0wgQ29ycG9yYXRpb24xMTAvBgNVBAMMKFNTTC5jb20gUm9vdCBDZXJ0aWZpY2F0\n"
  "aW9uIEF1dGhvcml0eSBFQ0MwHhcNMTYwMjEyMTgxNDAzWhcNNDEwMjEyMTgxNDAz\n"
  "WjB8MQswCQYDVQQGEwJVUzEOMAwGA1UECAwFVGV4YXMxEDAOBgNVBAcMB0hvdXN0\n"
  "b24xGDAWBgNVBAoMD1NTTCBDb3Jwb3JhdGlvbjExMC8GA1UEAwwoU1NMLmNvbSBS\n"
  "b290IENlcnRpZmljYXRpb24gQXV0aG9yaXR5IEVDQzB2MBAGByqGSM49AgEGBSuB\n"
  "BAAiA2IABEVuqVDEpiM2nl8ojRfLliJkP9x6jh3MCLOicSS6jkm5BBtHllirLZXI\n"
  "7Z4INcgn64mMU1jrYor+8FsPazFSY0E7ic3s7LaNGdM0B9y7xgZ/wkWV7Mt/qCPg\n"
  "CemB+vNH06NjMGEwHQYDVR0OBBYEFILRhXMw5zUE044CkvvlpNHEIejNMA8GA1Ud\n"
  "EwEB/wQFMAMBAf8wHwYDVR0jBBgwFoAUgtGFczDnNQTTjgKS++Wk0cQh6M0wDgYD\n"
  "VR0PAQH/BAQDAgGGMAoGCCqGSM49BAMCA2cAMGQCMG/n61kRpGDPYbCWe+0F+S8T\n"
  "kdzt5fxQaxFGRrMcIQBiu77D5+jNB5n5DQtdcj7EqgIwH7y6C+IwJPt8bYBVCpk+\n"
  "gA0z5Wajs6O7pdWLjwkspl1+4vAHCGht0nxpbl/f5Wpl\n"
  "-----END CERTIFICATE-----\n"
  // USERTrust RSA Certification Authority
  "-----BEGIN CERTIFICATE-----\n"
  "MIIF3jCCA8agAwIBAgIQAf1tMPyjylGoG7xkDjUDLTANBgkqhkiG9w0BAQwFADCB\n"
  "iDELMAkGA1UEBhMCVVMxEzARBgNVBAgTCk5ldyBKZXJzZXkxFDASBgNVBAcTC0pl\n"
  "cnNleSBDaXR5MR4wHAYDVQQKExVUaGUgVVNFUlRSVVNUIE5ldHdvcmsxLjAsBgNV\n"
  "BAMTJVVTRVJUcnVzdCBSU0EgQ2VydGlmaWNhdGlvbiBBdXRob3JpdHkwHhcNMTAw\n"
  "MjAxMDAwMDAwWhcNMzgwMTE4MjM1OTU5WjCBiDELMAkGA1UEBhMCVVMxEzARBgNV\n"
  "BAgTCk5ldyBKZXJzZXkxFDASBgNVBAcTC0plcnNleSBDaXR5MR4wHAYDVQQKExVU\n"
  "aGUgVVNFUlRSVVNUIE5ldHdvcmsxLjAsBgNVBAMTJVVTRVJUcnVzdCBSU0EgQ2Vy\n"
  "dGlmaWNhdGlvbiBBdXRob3JpdHkwggIiMA0GCSqGSIb3DQEBAQUAA4ICDwAwggIK\n"
  "AoICAQCAEmUXNg7D2wiz0KxXDXbtzSfTTK1Qg2HiqiBNCS1kCdzOiZ/MPans9s/B\n"
  "3PHTsdZ7NygRK0faOca8Ohm0X6a9fZ2jY0K2dvKpOyuR+OJv0OwWIJAJPuLodMkY\n"
  "tJHUYmTbf6MG8YgYapAiPLz+E/CHFHv25B+O1ORRxhFnRghRy4YUVD+8M/5+bJz/\n"
  "Fp0YvVGONaanZshyZ9shZrHUm3gDwFA66Mzw3LyeTP6vBZY1H1dat//O+T23LLb2\n"
  "VN3I5xI6Ta5MirdcmrS3ID3KfyI0rn47aGYBROcBTkZTmzNg95S+UzeQc0PzMsNT\n"
  "79uq/nROacdrjGCT3sTHDN/hMq7MkztReJVni+49Vv4M0GkPGw/zJSZrM233bkf6\n"
  "c0Plfg6lZrEpfDKEY1WJxA3Bk1QwGROs0303p+tdOmw1XNtB1xLaqUkL39iAigmT\n"
  "Yo61Zs8liM2EuLE/pDkP2QKe6xJMlXzzawWpXhaDzLhn4ugTncxbgtNMs+1b/97l\n"
  "c6wjOy0AvzVVdAlJ2ElYGn+SNuZRkg7zJn0cTRe8yexDJtC/QV9AqURE9JnnV4ee\n"
  "UB9XVKg+/XRjL7FQZQnmWEIuQxpMtPAlR1n6BB6T1CZGSlCBst6+eLf8ZxXhyVeE\n"
  "Hg9j1uliutZfVS7qXMYoCAQlObgOK6nyTJccBz8NUvXt7y+CDwIDAQABo0IwQDAd\n"
  "BgNVHQ4EFgQUU3m/WqorSs9UgOHYm8Cd8rIDZsswDgYDVR0PAQH/BAQDAgEGMA8G\n"
  "A1UdEwEB/wQFMAMBAf8wDQYJKoZIhvcNAQEMBQADggIBAFzUfA3P9wF9QZllDHPF\n"
  "Up/L+M+ZBn8b2kMVn54CVVeWFPFSPCeHlCjtHzoBN6J2/FNQwISbxmtOuowhT6KO\n"
  "VWKR82kV2LyI48SqC/3vqOlLVSoGIG1VeCkZ7l8wXEskEVX/JJpuXior7gtNn3/3\n"
  "ATiUFJVDBwn7YKnuHKsSjKCaXqeYalltiz8I+8jRRa8YFWSQEg9zKC7F4iRO/Fjs\n"
  "8PRF/iKz6y+O0tlFYQXBl2+odnKPi4w2r78NBc5xjeambx9spnFixdjQg3IM8WcR\n"
  "iQycE0xyNN+81XHfqnHd4blsjDwSXWXavVcStkNr/+XeTWYRUc+ZruwXtuhxkYze\n"
  "Sf7dNXGiFSeUHM9h4ya7b6NnJSFd5t0dCy5oGzuCr+yDZ4XUmFF0sbmZgIn/f3gZ\n"
  "XHlKYC6SQK5MNyosycdiyA5d9zZbyuAlJQG03RoHnHcAP9Dc1ew91Pq7P8yF1m9/\n"
  "qS3fuQL39ZeatTXaw2ewh0qpKJ4jjv9cJ2vhsE/zB+4ALtRZh8tSQZXq9EfX7mRB\n"
  "VXyNWQKV3WKdwrnuWih0hKWbt5DHDAff9Yk2dDLWKMGwsAvgnEzDHNb842m1R0aB\n"
  "L6KCq9NjRHDEjf8tM7qtj3u1cIiuPhnPQCjY/MiQu12ZIvVS5ljFH4gxQ+6IHdfG\n"
  "jjxDah2nGN59PRbxYvnKkKj9\n"
  "-----END CERTIFICATE-----\n"
  // USERTrust ECC Certification Authority
  "-----BEGIN CERTIFICATE-----\n"
  "MIICjzCCAhWgAwIBAgIQXIuZxVqUxdJxVt7NiYDMJjAKBggqhkjOPQQDAzCBiDEL\n"
  "MAkGA1UEBhMCVVMxEzARBgNVBAgTCk5ldyBKZXJzZXkxFDASBgNVBAcTC0plcnNl\n"
  "eSBDaXR5MR4wHAYDVQQKExVUaGUgVVNFUlRSVVNUIE5ldHdvcmsxLjAsBgNVBAMT\n"
  "JVVTRVJUcnVzdCBFQ0MgQ2VydGlmaWNhdGlvbiBBdXRob3JpdHkwHhcNMTAwMjAx\n"
  "MDAwMDAwWhcNMzgwMTE4MjM1OTU5WjCBiDELMAkGA1UEBhMCVVMxEzARBgNVBAgT\n"
  "Ck5ldyBKZXJzZXkxFDASBgNVBAcTC0plcnNleSBDaXR5MR4wHAYDVQQKExVUaGUg\n"
  "VVNFUlRSVVNUIE5ldHdvcmsxLjAsBgNVBAMTJVVTRVJUcnVzdCBFQ0MgQ2VydGlm\n"
  "aWNhdGlvbiBBdXRob3JpdHkwdjAQBgcqhkjOPQIBBgUrgQQAIgNiAAQarFRaqflo\n"
  "I+d61SRvU8Za2EurxtW20eZzca7dnNYMYf3boIkDuAUU7FfO7l0/4iGzzvfUinng\n"
  "o4N+LZfQYcTxmdwlkWOrfzCjtHDix6EznPO/LlxTsV+zfTJ/ijTjeXmjQjBAMB0G\n"
  "A1UdDgQWBBQ64QmG1M8ZwpZ2dEl23OA1xmNjmjAOBgNVHQ8BAf8EBAMCAQYwDwYD\n"
  "VR0TAQH/BAUwAwEB/zAKBggqhkjOPQQDAwNoADBlAjA2Z6EWCNzklwBBHU6+4WMB\n"
  "zzuqQhFkoJ2UOQIReVx7Hfpkue4WQrO/isIJxOzksU0CMQDpKmFHjFJKS04YcPbW\n"
  "RNZu9YO6bVi9JNlWSOrvxKJGgYhqOkbRqZtNyWHa0V1Xahg=\n"
  "-----END CERTIFICATE-----\n"
;

volatile bool otaNow = false;
static long     fwLatest = 0;
static long     fwSize = 0;
static char     fwSha[65] = "";
static uint32_t lastOtaTry = 0;
volatile bool updateAsk = false;     // "Check for update" button on the PC page
const char* volatile updMsg = "";

long jsonNum(const String& b, const char* key) {
  int i = b.indexOf(key);
  return i < 0 ? 0 : b.substring(i + strlen(key)).toInt();
}

// Check-in reply: ..."fw":12,"fwSize":1234567,"fwSha":"abc..."
void readFirmwareInfo(const String& b) {
  fwLatest = jsonNum(b, "\"fw\":");
  fwSize = jsonNum(b, "\"fwSize\":");
  int i = b.indexOf("\"fwSha\":\"");
  if (i >= 0 && b.length() >= (unsigned)(i + 9 + 64)) b.substring(i + 9, i + 9 + 64).toCharArray(fwSha, sizeof(fwSha));
  else fwSha[0] = 0;
}

bool updateDue() {
  return fwLatest > FW_VERSION && fwSize > 0 && fwSha[0] && !recording &&
         (lastOtaTry == 0 || millis() - lastOtaTry > 3600000UL);   // retry at most once an hour
}

static char updFail[64] = "Update failed";   // why the last update failed, for the page

// Downloads and installs the newest firmware, then restarts. Returns false (old version kept) on any problem.
bool doUpdate() {
  lastOtaTry = millis();
  otaNow = true;
  Serial.printf("Update: %d -> %ld (%ld bytes)\n", (int)FW_VERSION, fwLatest, fwSize);
  bool ok = false;
  snprintf(updFail, sizeof(updFail), "Update failed (could not start) - old version kept");
  WiFiClientSecure c;
  c.setCACert(UPDATE_ROOTS);          // real certificate check for code downloads
  HTTPClient http;
  http.setTimeout(20000);
  char url[128];
  snprintf(url, sizeof(url), "https://%s/api/stick/firmware?code=%s", UPLOAD_HOST, devCode);
  if (http.begin(c, url)) {
    http.addHeader("Authorization", String("Bearer ") + devKey);
    int code = http.GET();
    long len = http.getSize();
    if (code == 200 && len == fwSize && Update.begin(len)) {
      mbedtls_md_context_t md;
      mbedtls_md_init(&md);
      mbedtls_md_setup(&md, mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), 0);
      mbedtls_md_starts(&md);
      WiFiClient* s = http.getStreamPtr();
      static uint8_t buf[1024];
      long left = len;
      uint32_t t0 = millis(), lastData = millis();
      while (left > 0 && millis() - t0 < 300000UL && millis() - lastData < 30000UL) {
        size_t av = s->available();
        if (!av) { delay(5); continue; }
        size_t want = av < sizeof(buf) ? av : sizeof(buf);
        if ((long)want > left) want = left;
        int n = s->readBytes(buf, want);
        if (n <= 0) break;
        lastData = millis();
        mbedtls_md_update(&md, buf, n);
        if (Update.write(buf, n) != (size_t)n) break;
        left -= n;
      }
      uint8_t dig[32];
      mbedtls_md_finish(&md, dig);
      mbedtls_md_free(&md);
      char hex[65];
      for (int i = 0; i < 32; i++) sprintf(hex + i * 2, "%02x", dig[i]);
      if (left == 0 && strcmp(hex, fwSha) == 0 && Update.end(true)) ok = true;
      else {
        Serial.println("Update: download or checksum failed"); Update.abort();
        snprintf(updFail, sizeof(updFail), "Update failed at %d%% (Wi-Fi %d dBm) - old version kept", (int)((len - left) * 100 / len), (int)WiFi.RSSI());
      }
    } else {
      Serial.printf("Update: HTTP %d, size %ld\n", code, len);
      snprintf(updFail, sizeof(updFail), "Update failed (code %d) - old version kept", code);
    }
    http.end();
  }
  otaNow = false;
  if (ok) {
    Serial.println("Update installed, restarting");
    delay(500);
    ESP.restart();
  }
  return ok;
}

void sayHello() {
  lastHelloMs = millis();
  if (WiFi.status() != WL_CONNECTED) return;
  char hq[16];
  snprintf(hq, sizeof(hq), "v=%d", (int)FW_VERSION);
  if (!openPost("/api/stick/hello", hq, "text/plain", 0)) {
    lastHelloCode = -2;
    Serial.printf("Check-in: could not connect, free memory %u\n", (unsigned)ESP.getFreeHeap());
    return;
  }
  String body;
  int code = finishPost(&body);
  lastHelloCode = code;
  Serial.printf("Check-in: HTTP %d, free memory %u\n", code, (unsigned)ESP.getFreeHeap());
  if (code == 200) {
    everCheckedIn = true;
    keyError = false;
    linked = body.indexOf("\"linked\":true") >= 0;
    readFirmwareInfo(body);
  } else if (code == 403) {
    keyError = true;
    linked = false;
  }
}

void sendBytes(const uint8_t* p, size_t n) {
  if (!segGood) return;
  if (net.write(p, n) != n) segGood = false;
}

void wavHeader(uint8_t* h, uint32_t dataBytes) {
  auto w32 = [&](int o, uint32_t v) { h[o] = v; h[o+1] = v >> 8; h[o+2] = v >> 16; h[o+3] = v >> 24; };
  auto w16 = [&](int o, uint16_t v) { h[o] = v; h[o+1] = v >> 8; };
  memcpy(h, "RIFF", 4);  w32(4, 36 + dataBytes);
  memcpy(h + 8, "WAVEfmt ", 8);
  w32(16, 16); w16(20, 1); w16(22, 1);
  w32(24, SAMPLE_RATE); w32(28, SAMPLE_RATE * 2);
  w16(32, 2); w16(34, 16);
  memcpy(h + 36, "data", 4); w32(40, dataBytes);
}

// Loud blocks per 10 s part of the current recording, sent with the "end" message ("40,38,0,...")
// so the website can drop the quiet tail and keep the first and last 5 minutes of barking.
static char     loudList[200] = "";
static size_t   loudLen = 0;
static uint16_t loudParts = 0;
static uint32_t loudClip = 0;
static uint8_t  segLoud = 0;

void addLoud(uint8_t v) {
  char t[6];
  int n = snprintf(t, sizeof(t), loudParts ? ",%u" : "%u", (unsigned)v);
  if (loudLen + n < sizeof(loudList)) { memcpy(loudList + loudLen, t, n + 1); loudLen += n; }
  loudParts++;
}

void beginSegment(const Block* b) {
  if (b->clipNo != loudClip) { loudClip = b->clipNo; loudLen = 0; loudList[0] = 0; loudParts = 0; }
  segLoud = 0;
  segClip = b->clipNo;
  segPart = b->part;
  segNext = 0;
  strcpy(segClipId, b->clipId);
  char q[96];
  snprintf(q, sizeof(q), "clip=%s&part=%u&lead=%u", segClipId, (unsigned)segPart, (unsigned)clipLead);
  // Not linked yet: the website would refuse it, so don't send (audio is dropped).
  segGood = linked && openPost("/api/stick/clip", q, "audio/wav", 44 + SEG_BYTES);
  segOpen = true;
  uint8_t h[44];
  wavHeader(h, SEG_BYTES);
  sendBytes(h, 44);
}

void endSegment(bool lastOfClip, uint16_t barkSec, int16_t peakDb) {
  while (segNext < SEG_BLOCKS) { sendBytes(ZEROS, BLOCK_BYTES); segNext++; }
  int code = -1;
  if (segGood) code = finishPost(); else net.stop();
  lastHttp = code;
  if (code >= 200 && code < 300) upOk++; else if (linked) upFail++;
  if (code == 403) sayHello();          // unlinked or key problem: refresh status
  segOpen = false;
  while (loudParts < segPart) addLoud(0);   // a part that never arrived counts as quiet
  if (loudParts == segPart) addLoud(segLoud);
  if (lastOfClip && linked) {
    char q[320];
    snprintf(q, sizeof(q), "clip=%s&end=1&parts=%u&bark=%u&peak=%d&loud=%s",
             segClipId, (unsigned)(segPart + 1), (unsigned)barkSec, (int)peakDb, loudList);
    if (openPost("/api/stick/clip", q, "text/plain", 0)) finishPost();
  }
}

void uploadTask(void*) {
  Block* b;
  for (;;) {
    // Check in every 5 min (every 20 s until linked), between files.
    uint32_t every = linked ? 300000 : 20000;
    if (!segOpen && (lastHelloMs == 0 || millis() - lastHelloMs > every)) sayHello();
    if (!segOpen && updateAsk) {         // button on the PC page: check now, skip the hourly wait
      updateAsk = false;
      updMsg = "Checking...";
      sayHello();
      if (lastHelloCode != 200) updMsg = "Could not reach the website";
      else if (!(fwLatest > FW_VERSION && fwSize > 0 && fwSha[0])) updMsg = "Already the newest version";
      else if (recording) updMsg = "Recording now - try again when it stops";
      else { updMsg = "Updating... the Stick restarts in about a minute"; if (!doUpdate()) updMsg = updFail; }
    }
    if (!segOpen && updateDue()) doUpdate();
    if (xQueueReceive(dataQ, &b, pdMS_TO_TICKS(1000)) != pdTRUE) continue;
    if (segOpen && (b->clipNo != segClip || b->part != segPart)) endSegment(false, 0, 0);
    if (!segOpen) beginSegment(b);
    while (segNext < b->idx) { sendBytes(ZEROS, BLOCK_BYTES); segNext++; }  // fill dropped audio
    if (b->idx == segNext) { sendBytes((const uint8_t*)b->data, BLOCK_BYTES); segNext++; }
    if (b->partLoud > segLoud) segLoud = b->partLoud;
    bool last = b->lastOfClip;
    uint16_t bs = b->barkSec;
    int16_t pk = b->peakDb;
    xQueueSend(freeQ, &b, 0);
    if (segNext >= SEG_BLOCKS) endSegment(last, bs, pk);
  }
}

// ================= SCREEN =================
bool screenOn = true;
int  screenMode = 0;        // 0 = main, 1 = info, 2 = sensitivity, 3 = screen timeout
constexpr int PAGES = 4;
bool needClear = true;
const uint16_t TIMEOUT_SEC[5]  = {0, 30, 60, 300, 900};
const char*    TIMEOUT_NAME[5] = {"Never", "30 sec", "1 min", "5 min", "15 min"};
volatile int   timeoutIdx = 2;
uint32_t lastActivityMs = 0;
String   lineCache[5];
uint16_t colorCache[5];

int dbToY(float db) {
  if (db > -10) db = -10;
  if (db < -90) db = -90;
  return (int)((-10.0f - db) / 80.0f * (GH - 1));
}

const char* statusWord(uint16_t* color, uint32_t* secs) {
  uint32_t now = millis();
  if (otaNow)     { *color = TFT_CYAN;   *secs = 0; return "UPDATING"; }
  if (recording)  { *color = TFT_RED;    *secs = (now - recStartMs) / 1000; return "RECORDING"; }
  if (barkActive) { *color = TFT_YELLOW; *secs = (now - runStartMs) / 1000; return "BARKING"; }
  *color = TFT_GREEN; *secs = 0; return "LISTENING";
}

const char* wifiText() {
  switch (WiFi.status()) {
    case WL_CONNECTED:      return "CONNECTED";
    case WL_NO_SSID_AVAIL:  return "NOT FOUND";
    case WL_CONNECT_FAILED: return "BAD PASSWORD";
    case WL_CONNECTION_LOST:return "LOST";
    default:                return "CONNECTING";
  }
}

// One status for Wi-Fi + website: "Online" means both are working.
String onlineText(uint16_t* c) {
  if (WiFi.status() != WL_CONNECTED) { *c = TFT_RED; return String("WiFi ") + wifiText(); }
  if (keyError)       { *c = TFT_RED;    return "Key error"; }
  if (!everCheckedIn) { *c = TFT_YELLOW; return lastHelloCode == -2 ? "Cloud: no connect" : lastHelloCode ? "Cloud error " + String(lastHelloCode) : "Connecting..."; }
  if (!linked)        { *c = TFT_YELLOW; return "Not linked yet"; }
  if (lastHttp != 0 && (lastHttp < 200 || lastHttp > 299)) { *c = TFT_ORANGE; return "Upload problem"; }
  *c = TFT_GREEN; return "Online";
}

int wifiBars() {
  if (WiFi.status() != WL_CONNECTED) return 0;
  int r = WiFi.RSSI();
  return r >= -55 ? 4 : r >= -65 ? 3 : r >= -75 ? 2 : r >= -85 ? 1 : 0;
}

void drawBars(int x, int y) {          // 4-bar signal icon, 26 x 16
  uint16_t c; onlineText(&c);
  int n = wifiBars();
  for (int i = 0; i < 4; i++) {
    int h = 4 + i * 4;
    M5.Display.fillRect(x + i * 7, y + 16 - h, 5, h, i < n ? c : 0x39E7);
  }
  if (WiFi.status() != WL_CONNECTED) {   // red X when offline
    M5.Display.drawLine(x, y, x + 25, y + 16, TFT_RED);
    M5.Display.drawLine(x, y + 16, x + 25, y, TFT_RED);
  }
}

// Draws one line of a text page (5 lines, 27 px each); only redraws when it changes.
void pageLine(int i, const String& text, uint16_t color, int rightPad = 0) {
  if (lineCache[i] == text && colorCache[i] == color) return;
  lineCache[i] = text; colorCache[i] = color;
  auto& d = M5.Display;
  int y = i * 27;
  d.fillRect(0, y, 240 - rightPad, 27, TFT_BLACK);
  d.setTextSize(1);                    // the main page leaves size 3 set; fonts scale with it
  d.setFont(&fonts::FreeSansBold12pt7b);
  if (d.textWidth(text) > 236 - rightPad) d.setFont(&fonts::FreeSansBold9pt7b);
  d.setTextColor(color);
  d.setTextDatum(middle_left);
  d.drawString(text, 2, y + 14);
  d.setFont(&fonts::Font0);
  d.setTextDatum(top_left);
}

void clearPageCache() { for (int i = 0; i < 5; i++) { lineCache[i] = "\x01"; colorCache[i] = 0; } }

void drawMain() {
  auto& d = M5.Display;
  d.setTextSize(2);
  d.setTextColor(TFT_WHITE, TFT_BLACK);
  char title[20];
  if (keyError) { d.setTextColor(TFT_RED, TFT_BLACK); snprintf(title, sizeof(title), "%-15s", "KEY ERROR"); }
  else if (everCheckedIn && !linked) { d.setTextColor(TFT_YELLOW, TFT_BLACK); snprintf(title, sizeof(title), "LINK %-10s", devCode); }
  else snprintf(title, sizeof(title), "%-15s", "BARK MONITOR");
  d.setCursor(0, 2); d.print(title);
  d.fillRect(210, 0, 30, 18, TFT_BLACK);
  drawBars(212, 1);

  // big status
  uint16_t c; uint32_t secs;
  const char* w = statusWord(&c, &secs);
  char buf[24], line[24];
  if (recording) snprintf(buf, sizeof(buf), "REC %lu:%02lu", (unsigned long)(secs / 60), (unsigned long)(secs % 60));
  else if (barkActive) snprintf(buf, sizeof(buf), "BARKING %lus", (unsigned long)secs);
  else snprintf(buf, sizeof(buf), "%s", w);
  snprintf(line, sizeof(line), "%-13s", buf);
  d.setTextSize(3);
  d.setTextColor(c, TFT_BLACK);
  d.setCursor(0, 24); d.print(line);

  // live level bar (moves = it's listening)
  int lw = (int)((levelDb + 90.0f) / 80.0f * 240.0f);
  if (lw < 0) lw = 0;
  if (lw > 240) lw = 240;
  int tx = (int)((trigDb + 90.0f) / 80.0f * 240.0f);
  d.fillRect(0, 54, lw, 7, loudNow ? TFT_ORANGE : TFT_CYAN);
  d.fillRect(lw, 54, 240 - lw, 7, 0x18E3);
  if (tx > 0 && tx < 240) d.drawFastVLine(tx, 52, 11, TFT_YELLOW);
}

// Graph look shared with the Pi's page: the scale follows the sound, and each stretch is labeled.
// The Stick can't check whether a sound is a dog, so it never says more than "Possible barking".
struct Stretch { const char* label; const char* brief; uint8_t r, g, b; };        // the color of the bars and the label's frame
const Stretch STRETCH[3] = {
  {"Listening",        "",      94,  94,  94},
  {"Possible barking", "Bark?", 239, 159, 39},
  {"Recording",        "REC",   226, 75,  74},
};

int stretchOf(uint8_t fl) { return (fl & 2) ? 2 : (fl & 4) ? 1 : 0; }

void drawGraph() {
  int s = scaleIdx;
  // scale: from a bit under the usual quiet level to just above the loudest point (or the trigger line)
  uint16_t count[101] = {0};
  int n = 0, top = -100;
  for (int i = 0; i < GW; i++) {
    int v = hist[s][i];
    if (v <= -100) continue;
    if (v > 0) v = 0;
    count[v + 100]++; n++;
    if (v > top) top = v;
  }
  int quiet = -70;
  if (n) {
    int seen = 0;
    for (int i = 0; i <= 100; i++) { seen += count[i]; if (seen * 10 > n) { quiet = i - 100; break; } }
  }
  float trig = trigDb;
  float lo = quiet - 10, hi = max(trig, (float)(n ? top : -40)) + 3;
  if (hi - lo < 25) hi = lo + 25;
  auto yOf = [&](float v) { v = v < lo ? lo : v > hi ? hi : v; return (int)((GH - 1) - (v - lo) / (hi - lo) * (GH - 4)); };

  graph.fillSprite(TFT_BLACK);
  const int head = hhead[s];
  for (int i = 0; i < GW; i++) {
    int idx = (head + i) % GW;
    int8_t v = hist[s][idx];
    if (v <= -100) continue;
    uint8_t fl = hflag[s][idx];
    const Stretch& t = STRETCH[(fl & 1) && !stretchOf(fl) ? 1 : stretchOf(fl)];
    int y = yOf(v);
    graph.drawFastVLine(i, y, GH - y, graph.color565(t.r, t.g, t.b));
  }
  int ty = yOf(trig);
  for (int x = 0; x < GW; x += 6) graph.drawFastHLine(x, ty, 3, graph.color565(68, 204, 255));

  // labels along the base, where the stretch is wide enough
  graph.setTextSize(1);
  graph.setFont(&fonts::Font2);
  graph.setTextDatum(middle_center);
  for (int i = 0; i < GW;) {
    int idx = (head + i) % GW;
    if (hist[s][idx] <= -100) { i++; continue; }
    int st = stretchOf(hflag[s][idx]), k = i;
    while (k + 1 < GW && hist[s][(head + k + 1) % GW] > -100 && stretchOf(hflag[s][(head + k + 1) % GW]) == st) k++;
    int w = k - i + 1;
    const Stretch& t = STRETCH[st];
    const char* label = graph.textWidth(t.label) + 4 <= w ? t.label : t.brief;
    if (*label && graph.textWidth(label) + 4 <= w) {
      graph.fillRect(i, GH - 20, w, 18, TFT_BLACK);
      if (st) graph.drawRect(i, GH - 20, w, 18, graph.color565(t.r, t.g, t.b));
      graph.setTextColor(TFT_WHITE);
      graph.drawString(label, i + w / 2, GH - 11);
    }
    i = k + 1;
  }
  graph.setFont(&fonts::Font0);
  graph.setTextDatum(top_left);
  graph.setTextColor(TFT_LIGHTGREY);
  graph.setCursor(2, 2);
  graph.print(SCALE_NAME[s]);
  graph.pushSprite(GX, GY);
}

void drawInfo() {
  bool wifi = WiFi.status() == WL_CONNECTED;
  uint16_t c;
  String st = onlineText(&c);
  pageLine(0, String("Code ") + devCode, TFT_CYAN, 32);
  M5.Display.fillRect(208, 0, 32, 24, TFT_BLACK);
  drawBars(212, 4);
  pageLine(1, st, c);
  pageLine(2, wifi ? "IP " + WiFi.localIP().toString() : wifiSsid, TFT_WHITE);
  pageLine(3, "Up " + String((unsigned long)upOk) + "   Fail " + String((unsigned long)upFail), TFT_WHITE);
  pageLine(4, "Battery " + String((int)M5.Power.getBatteryLevel()) + "%   v" + String((int)FW_VERSION), TFT_WHITE);
}

void drawSensitivity() {
  pageLine(0, "Sensitivity", TFT_CYAN);
  for (int i = 0; i < 3; i++)
    pageLine(1 + i, String(i == sensIdx ? "> " : "   ") + SENS_NAME[i], i == sensIdx ? TFT_GREEN : 0x7BEF);
  pageLine(4, "M5 button: change", 0x7BEF);
}

void drawTimeout() {
  pageLine(0, "Screen off after", TFT_CYAN);
  pageLine(1, "", TFT_BLACK);
  pageLine(2, String("> ") + TIMEOUT_NAME[timeoutIdx], TFT_GREEN);
  pageLine(3, "", TFT_BLACK);
  pageLine(4, "M5 button: change", 0x7BEF);
}

void saveSettings() {
  prefs.putUChar("sens", (uint8_t)sensIdx);
  prefs.putUChar("tmo", (uint8_t)timeoutIdx);
}

// ================= WEB PAGE (PC view) =================
WebServer server(80);
bool netStarted = false;

const char PAGE[] PROGMEM = R"HTML(<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Bark Monitor</title>
<style>
body{background:#111;color:#eee;font-family:Arial,sans-serif;margin:0;padding:16px}
.box{max-width:560px;margin:auto}
h1{font-size:22px;margin:0 0 8px;display:flex;justify-content:space-between;align-items:center}
#dot{width:14px;height:14px;border-radius:50%;background:#555;display:inline-block}
#st{font-size:44px;font-weight:bold;margin:6px 0}
#bar{height:12px;background:#222;position:relative;margin-bottom:10px}
#lvl{height:100%;width:0;background:#0cf}
#trg{position:absolute;top:-3px;width:2px;height:18px;background:#ff0}
canvas{width:100%;height:110px;background:#000;border-radius:8px;display:block}
.btns{margin:10px 0}
button{background:#222;color:#fff;border:1px solid #444;padding:6px 12px;margin-right:6px;cursor:pointer}
button.on{background:#0a5;border-color:#0a5}
#info{color:#888;font-size:13px}
.set{margin-top:14px;color:#ccc;font-size:14px}
.set select{background:#222;color:#fff;border:1px solid #444;padding:5px;margin:0 14px 0 6px}
#saved{color:#0c0}
</style></head><body><div class="box">
<h1>BARK MONITOR <span id="dot"></span></h1>
<div id="st">...</div>
<div id="bar"><div id="lvl"></div><div id="trg"></div></div>
<canvas id="g" width="480" height="110"></canvas>
<div class="btns"><button data-s="0" class="on">1 MIN</button><button data-s="1">10 MIN</button><button data-s="2">1 HR</button></div>
<div id="info"></div>
<div class="set">Sensitivity<select id="sens"><option value="0">HIGH</option><option value="1">MED</option><option value="2">LOW</option></select>
Screen off after<select id="tmo"><option value="0">Never</option><option value="1">30 sec</option><option value="2">1 min</option><option value="3">5 min</option><option value="4">15 min</option></select>
<span id="saved"></span></div>
<div class="set">Version <b id="ver">-</b> <button id="upd">Check for update</button> <span id="um"></span></div>
<div class="set"><button id="rb">Reboot</button> <span id="rm"></span></div>
</div><script>
let loaded=false;
['sens','tmo'].forEach(id=>document.getElementById(id).onchange=async()=>{
const q='sens='+document.getElementById('sens').value+'&tmo='+document.getElementById('tmo').value;
try{await fetch('/set?'+q,{method:'POST'});document.getElementById('saved').textContent='Saved';
setTimeout(()=>document.getElementById('saved').textContent='',2000);}catch(e){}});
let sc=0;const g=document.getElementById('g'),x=g.getContext('2d');
document.querySelectorAll('.btns button').forEach(b=>b.onclick=()=>{sc=+b.dataset.s;
document.querySelectorAll('.btns button').forEach(o=>o.classList.toggle('on',o===b));});
document.getElementById('upd').onclick=async()=>{document.getElementById('um').textContent='Checking...';
try{await fetch('/update',{method:'POST'});}catch(e){}};
document.getElementById('rb').onclick=async()=>{const m=document.getElementById('rm'),b=document.getElementById('rb');
if(!confirm('Reboot the stick? It stops listening for about half a minute, and a recording in progress may be cut short.'))return;
b.disabled=true;try{const r=await fetch('/reboot',{method:'POST'});if(!r.ok)throw 0;}catch(e){m.textContent='Could not reboot. Try again in a minute.';b.disabled=false;return;}
m.textContent='Rebooting... this page comes back by itself.';
setTimeout(()=>{const t=setInterval(async()=>{try{if((await fetch('/status')).ok){clearInterval(t);location.reload();}}catch(e){}},3000);},8000);};
const ST=[['#5e5e5e','Listening','#b3b3b3',''],['#ef9f27','Possible barking','#fac775','#ef9f27'],['#e24b4a','Recording','#f7c1c1','#e24b4a']];
const K=f=>f&2?2:f&4?1:0;
function draw(j){const W=g.width,H=g.height,h=[];
for(let i=0;i+1<j.h.length;i+=2){const a=j.h[i],b=j.h[i+1];h.push([Math.max(a>>3,b>>3)-100,(a&7)|(b&7)]);}
x.fillStyle='#000';x.fillRect(0,0,W,H);
const vs=h.map(p=>p[0]).filter(v=>v>-100).sort((a,b)=>a-b),q=vs.length?vs[Math.floor(vs.length*.1)]:-70;
let lo=q-10,hi=Math.max(j.trig,vs.length?vs[vs.length-1]:-40)+3;if(hi-lo<25)hi=lo+25;
const y=v=>H-(Math.max(lo,Math.min(hi,v))-lo)/(hi-lo)*(H-4),bw=W/h.length;
h.forEach((p,i)=>{if(p[0]<=-100)return;x.fillStyle=ST[K(p[1])||(p[1]&1)][0];const t=y(p[0]);x.fillRect(i*bw,t,bw-1,H-t);});
x.strokeStyle='#4cf';x.lineWidth=1;x.setLineDash([4,4]);x.beginPath();x.moveTo(0,y(j.trig));x.lineTo(W,y(j.trig));x.stroke();x.setLineDash([]);
x.font='12px sans-serif';x.textAlign='center';x.textBaseline='middle';
for(let i=0;i<h.length;){if(h[i][0]<=-100){i++;continue;}let k=i;const s=K(h[i][1]);while(k+1<h.length&&K(h[k+1][1])==s)k++;
const t=ST[s],w=(k-i+1)*bw,F=l=>l&&x.measureText(l).width+10<=w-2,l=F(t[1])?t[1]:['','Bark?','REC'][s];if(F(l)){const X=i*bw+1,B=H-26;x.fillStyle='rgba(0,0,0,.6)';x.fillRect(X,B,w-3,20);
if(t[3]){x.strokeStyle=t[3];x.strokeRect(X+.5,B+.5,w-4,19);}x.fillStyle=t[2];x.fillText(l,X+(w-3)/2,B+10);}
i=k+1;}}
const P=d=>Math.max(0,Math.min(100,(d+90)/80*100));
async function tick(){try{const r=await fetch('/status?s='+sc);const j=await r.json();
const st=document.getElementById('st');
if(!loaded){document.getElementById('sens').value=j.sens;document.getElementById('tmo').value=j.tmo;loaded=true;}
if(j.st=='RECORDING'){st.textContent='REC '+Math.floor(j.t/60)+':'+String(j.t%60).padStart(2,'0');st.style.color='#f33';}
else if(j.st=='BARKING'){st.textContent='BARKING '+j.t+'s';st.style.color='#ff0';}
else{st.textContent='LISTENING';st.style.color='#0f0';}
document.getElementById('lvl').style.width=P(j.lvl)+'%';
document.getElementById('lvl').style.background=j.lvl>j.trig?'#f90':'#0cf';
document.getElementById('trg').style.left=P(j.trig)+'%';
document.getElementById('dot').style.background=j.fail_now?'#f90':'#0f0';
draw(j);
document.getElementById('ver').textContent='v'+j.fw+(j.fwl>j.fw?' (v'+j.fwl+' available)':'');
if(j.um)document.getElementById('um').textContent=j.um;
document.getElementById('info').textContent='Code '+j.code+(j.linked?' (linked)':' (NOT linked)')+' | Barks '+j.barks+' | Clips '+j.clips+' | Uploads '+j.up+' ok, '+j.fail+' failed | Signal '+j.rssi+' dBm | IP '+j.ip;
}catch(e){document.getElementById('dot').style.background='#f33';}}
setInterval(tick,500);tick();
</script></body></html>)HTML";

void handleRoot() { server.send_P(200, "text/html", PAGE); }

void handleStatus() {
  int s = scaleIdx;
  if (server.hasArg("s")) { s = server.arg("s").toInt(); if (s < 0 || s > 2) s = 0; }
  static char js[2700];
  uint16_t c; uint32_t secs;
  const char* w = statusWord(&c, &secs);
  bool failNow = lastHttp != 0 && (lastHttp < 200 || lastHttp > 299);
  int n = snprintf(js, sizeof(js),
    "{\"st\":\"%s\",\"t\":%lu,\"lvl\":%d,\"trig\":%d,\"barks\":%lu,\"clips\":%lu,"
    "\"up\":%lu,\"fail\":%lu,\"fail_now\":%d,\"rssi\":%d,\"ip\":\"%s\",\"code\":\"%s\",\"linked\":%d,\"sens\":%d,\"tmo\":%d,\"fw\":%d,\"fwl\":%ld,\"um\":\"%s\",\"h\":[",
    w, (unsigned long)secs, (int)lroundf(levelDb), (int)lroundf(trigDb),
    (unsigned long)barks, (unsigned long)clipsDone, (unsigned long)upOk,
    (unsigned long)upFail, failNow ? 1 : 0, (int)WiFi.RSSI(),
    WiFi.localIP().toString().c_str(), devCode, linked ? 1 : 0, (int)sensIdx, (int)timeoutIdx,
    (int)FW_VERSION, fwLatest, (const char*)updMsg);
  for (int i = 0; i < GW && n < (int)sizeof(js) - 8; i++) {
    int idx = (hhead[s] + i) % GW;
    int code = (hist[s][idx] + 100) * 8 + (hflag[s][idx] & 7);
    n += snprintf(js + n, sizeof(js) - n, i ? ",%d" : "%d", code);
  }
  snprintf(js + n, sizeof(js) - n, "]}");
  server.send(200, "application/json", js);
}

void handleSet() {
  if (server.hasArg("sens")) { int v = server.arg("sens").toInt(); if (v >= 0 && v < 3) sensIdx = v; }
  if (server.hasArg("tmo"))  { int v = server.arg("tmo").toInt();  if (v >= 0 && v < 5) timeoutIdx = v; }
  saveSettings();
  needClear = true;
  lastActivityMs = millis();
  server.send(200, "application/json", "{\"ok\":true}");
}

void handleUpdate() {
  updateAsk = true;
  updMsg = "Checking...";
  server.send(200, "application/json", "{\"ok\":true}");
}

volatile uint32_t rebootAt = 0;       // "Reboot" button on the page: restart at this time (0 = no)

void handleReboot() {
  if (otaNow) { server.send(409, "application/json", "{\"ok\":false}"); return; }   // not in the middle of an update
  server.send(200, "application/json", "{\"ok\":true}");
  rebootAt = millis() + 1000;         // let the answer reach the browser first
  if (!rebootAt) rebootAt = 1;
}

void startNetServices() {
  MDNS.begin(HOSTNAME);
  server.on("/", handleRoot);
  server.on("/status", handleStatus);
  server.on("/set", HTTP_POST, handleSet);
  server.on("/update", HTTP_POST, handleUpdate);
  server.on("/reboot", HTTP_POST, handleReboot);
  server.begin();
  MDNS.addService("http", "tcp", 80);
  Serial.printf("Wi-Fi connected. Open http://%s.local or http://%s\n",
                HOSTNAME, WiFi.localIP().toString().c_str());
  netStarted = true;
}

// ================= WI-FI SETUP HOTSPOT =================
DNSServer dns;
String    setupOptions;

String htmlEsc(const String& in) {
  String o;
  for (size_t i = 0; i < in.length(); i++) {
    char c = in[i];
    if (c == '&') o += "&amp;"; else if (c == '<') o += "&lt;"; else if (c == '>') o += "&gt;";
    else if (c == '"') o += "&quot;"; else o += c;
  }
  return o;
}

void setupScreen() {
  auto& d = M5.Display;
  d.fillScreen(TFT_BLACK);
  d.setTextSize(2);
  const char* lines[8] = {"WI-FI SETUP", "On your phone, join", "this Wi-Fi network:", "", "A page will open.", "If not, browse to", "192.168.4.1", ""};
  char ap[24], code[24];
  snprintf(ap, sizeof(ap), "BarkStick-%s", devCode);
  snprintf(code, sizeof(code), "Code %s", devCode);
  lines[3] = ap; lines[7] = code;
  for (int i = 0; i < 8; i++) {
    d.setTextColor(i == 0 ? TFT_GREEN : i == 3 ? TFT_YELLOW : i == 7 ? TFT_CYAN : TFT_WHITE, TFT_BLACK);
    d.setCursor(0, 2 + i * 17);
    d.print(lines[i]);
  }
}

void handleSetupPage() {
  String pg = F("<!DOCTYPE html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
    "<title>Bark Stick Wi-Fi</title><style>body{font-family:Arial,sans-serif;background:#111;color:#eee;padding:18px;max-width:420px;margin:auto}"
    "select,input,button{width:100%;font-size:17px;padding:10px;margin:6px 0 14px;box-sizing:border-box;border-radius:8px;border:1px solid #444;background:#222;color:#eee}"
    "button{background:#2a2;border:0;font-weight:bold}</style></head><body><h2>Bark Stick Wi-Fi</h2>"
    "<form method='POST' action='/save'><label>Your Wi-Fi network</label><select name='ssid'>");
  pg += setupOptions;
  pg += F("<option value=''>Other (type below)</option></select>"
    "<label>Other network name (only if not in the list)</label><input name='ssid2' autocomplete='off'>"
    "<label>Wi-Fi password</label><input name='pass' type='password'>"
    "<button type='submit'>Save and connect</button></form>"
    "<p style='color:#999;font-size:14px'>2.4 GHz networks only. The Stick restarts after saving.</p></body></html>");
  server.send(200, "text/html", pg);
}

void handleSetupSave() {
  String ssid = server.arg("ssid2");
  ssid.trim();
  if (ssid.length() == 0) ssid = server.arg("ssid");
  String pass = server.arg("pass");
  if (ssid.length() == 0) { server.send(200, "text/html", "<p>Pick or type a network name. <a href='/'>Back</a></p>"); return; }
  prefs.putString("ssid", ssid);
  prefs.putString("pass", pass);
  server.send(200, "text/html", "<!DOCTYPE html><html><body style='font-family:Arial;background:#111;color:#eee;padding:20px'>"
    "<h2>Saved</h2><p>The Stick is restarting and joining <b>" + htmlEsc(ssid) + "</b>.<br>"
    "You can reconnect your phone to your normal Wi-Fi.</p></body></html>");
  delay(1500);
  ESP.restart();
}

void runWifiSetup() {      // never returns (restarts after saving)
  WiFi.mode(WIFI_AP_STA);
  int n = WiFi.scanNetworks();
  setupOptions = "";
  for (int i = 0; i < n; i++) {
    String name = WiFi.SSID(i);
    if (name.length() == 0) continue;
    bool dup = false;
    for (int k = 0; k < i; k++) if (WiFi.SSID(k) == name) { dup = true; break; }
    if (dup) continue;
    String e = htmlEsc(name);
    setupOptions += "<option value=\"" + e + "\">" + e + "</option>";
  }
  char ap[24];
  snprintf(ap, sizeof(ap), "BarkStick-%s", devCode);
  WiFi.softAP(ap);
  delay(300);
  dns.start(53, "*", WiFi.softAPIP());
  server.on("/", HTTP_GET, handleSetupPage);
  server.on("/save", HTTP_POST, handleSetupSave);
  server.onNotFound([]() {     // phones check a "captive portal" page: send them to the form
    server.sendHeader("Location", "http://192.168.4.1/", true);
    server.send(302, "text/plain", "");
  });
  server.begin();
  setupScreen();
  for (;;) {
    dns.processNextRequest();
    server.handleClient();
    delay(2);
  }
}

// ================= SETUP / LOOP =================
void loadIdentity() {
  prefs.begin("bark", false);
  wifiSsid = prefs.getString("ssid", "");
  wifiPass = prefs.getString("pass", "");
  devKey   = prefs.getString("key", "");
  sensIdx    = prefs.getUChar("sens", 1) % 3;
  timeoutIdx = prefs.getUChar("tmo", 2) % 5;
  WiFi.setHostname(HOSTNAME);
  WiFi.mode(WIFI_STA);              // MAC is readable once Wi-Fi is set up
  uint64_t mac = ESP.getEfuseMac();   // factory MAC, byte 0 in the low bits
  snprintf(devCode, sizeof(devCode), "%02X%02X%02X",
           (unsigned)((mac >> 24) & 0xFF), (unsigned)((mac >> 32) & 0xFF), (unsigned)((mac >> 40) & 0xFF));
  if (devKey.length() != 32) {      // first start: make and keep a random key
    char k[33];
    for (int i = 0; i < 16; i++) snprintf(k + i * 2, 3, "%02x", (unsigned)(esp_random() & 0xFF));
    devKey = k;
    prefs.putString("key", devKey);
  }
}

void setup() {
  auto cfg = M5.config();
  cfg.fallback_board = m5::board_t::board_M5StickCPlus;
  M5.begin(cfg);
  Serial.begin(115200);
  M5.Display.setRotation(1);
  M5.Display.setTextWrap(false);
  M5.Display.setBrightness(96);
  M5.Display.fillScreen(TFT_BLACK);

  loadIdentity();
  Serial.printf("Bark Stick code %s\n", devCode);
  if (wifiSsid.length() == 0) runWifiSetup();

  for (int k = 0; k < 3; k++) for (int i = 0; i < GW; i++) { hist[k][i] = -100; hflag[k][i] = 0; }
  graph.setColorDepth(8);
  graph.createSprite(GW, GH);

  // mic
  M5.Speaker.end();
  auto mc = M5.Mic.config();
  mc.sample_rate = SAMPLE_RATE;
  M5.Mic.config(mc);
  M5.Mic.begin();

  // audio buffer pool (as much as memory allows, up to POOL_MAX)
  freeQ = xQueueCreate(POOL_MAX, sizeof(Block*));
  dataQ = xQueueCreate(POOL_MAX, sizeof(Block*));
  while (poolCount < POOL_MAX && ESP.getFreeHeap() > KEEP_FREE_HEAP + sizeof(Block)) {
    Block* b = (Block*)malloc(sizeof(Block));
    if (!b) break;
    xQueueSend(freeQ, &b, 0);
    poolCount++;
  }

  // wifi + clock
  WiFi.setAutoReconnect(true);
  WiFi.begin(wifiSsid.c_str(), wifiPass.c_str());
  configTzTime(TZ_INFO, "pool.ntp.org", "time.nist.gov");
  Serial.printf("Connecting to Wi-Fi \"%s\"...\n", wifiSsid.c_str());

  xTaskCreatePinnedToCore(micTask, "mic", 4096, nullptr, 3, nullptr, 1);
  xTaskCreatePinnedToCore(uploadTask, "upload", 8192, nullptr, 1, nullptr, 0);
}

void loop() {
  M5.update();

  // hold the side button 3 s: forget Wi-Fi and restart into setup
  if (M5.BtnB.pressedFor(3000)) {
    prefs.remove("ssid");
    prefs.remove("pass");
    M5.Display.fillScreen(TFT_BLACK);
    M5.Display.setTextSize(2);
    M5.Display.setTextColor(TFT_YELLOW, TFT_BLACK);
    M5.Display.setCursor(0, 50);
    M5.Display.print("Wi-Fi setup...");
    delay(800);
    ESP.restart();
  }
  static uint32_t ignoreUntil = 0;
  bool anyPress = M5.BtnA.wasPressed() || M5.BtnB.wasPressed() || M5.BtnPWR.wasClicked();
  if (anyPress) {
    lastActivityMs = millis();
    if (!screenOn) {                 // first press only wakes the screen
      screenOn = true;
      M5.Display.wakeup(); M5.Display.setBrightness(96);
      needClear = true;
      ignoreUntil = millis() + 700;
    }
  }
  if (millis() >= ignoreUntil) {
    if (M5.BtnB.wasClicked() || M5.BtnPWR.wasClicked()) {
      screenMode = (screenMode + 1) % PAGES;
      needClear = true;
    }
    if (M5.BtnA.wasHold()) {
      screenOn = false;
      M5.Display.setBrightness(0); M5.Display.sleep();
    } else if (M5.BtnA.wasClicked()) {
      if (screenMode == 0) scaleIdx = (scaleIdx + 1) % 3;
      else if (screenMode == 2) { sensIdx = (sensIdx + 1) % 3; saveSettings(); }
      else if (screenMode == 3) { timeoutIdx = (timeoutIdx + 1) % 5; saveSettings(); }
    }
  }
  // screen timeout
  uint32_t tmo = TIMEOUT_SEC[timeoutIdx];
  if (screenOn && tmo && millis() - lastActivityMs > tmo * 1000UL) {
    screenOn = false;
    M5.Display.setBrightness(0); M5.Display.sleep();
  }

  // network services once Wi-Fi is up; report Wi-Fi changes on Serial
  static int lastWifi = -1;
  int ws = WiFi.status();
  if (ws != lastWifi) { Serial.printf("Wi-Fi: %s\n", wifiText()); lastWifi = ws; }
  if (ws == WL_CONNECTED && !netStarted) startNetServices();
  if (netStarted) server.handleClient();
  if (rebootAt && !otaNow && (int32_t)(millis() - rebootAt) >= 0) ESP.restart();

  static uint32_t lastDraw = 0;
  if (screenOn && millis() - lastDraw >= 200) {
    lastDraw = millis();
    if (needClear) { M5.Display.fillScreen(TFT_BLACK); clearPageCache(); needClear = false; }
    if (screenMode == 0) { drawMain(); drawGraph(); }
    else if (screenMode == 1) drawInfo();
    else if (screenMode == 2) drawSensitivity();
    else drawTimeout();
  }
  delay(5);
}
