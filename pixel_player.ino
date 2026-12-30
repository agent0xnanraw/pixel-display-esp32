// Pixel Player - plays .pxv pixel videos with synced lyrics on an ST7789 display (ESP32).
//
// Libraries to install (Arduino IDE -> Library Manager):  "LovyanGFX" by lovyan03
// Board: "ESP32 Dev Module", Partition Scheme: "No OTA (1MB APP/3MB SPIFFS)"  (gives ~3 MB for videos)
// Edit config.h for your WiFi and pins. See README.md for the full walkthrough.
//
// How it works: the converter on your PC turns a video into a small .pxv file. You upload that file
// through this board's web page (or the converter's "Send to player" button). It is stored in flash and
// played back from there, with the lyric lines drawn underneath in time with the video.

#include <Arduino.h>
#include <WiFi.h>
#include <WebServer.h>
#include <ESPmDNS.h>
#include <LittleFS.h>

#define LGFX_USE_V1
#include <LovyanGFX.hpp>

#include "config.h"
#include "pxv.h"

// ------------------------------------------------------------------------------------ display
class LGFX : public lgfx::LGFX_Device {
  lgfx::Panel_ST7789 _panel;
  lgfx::Bus_SPI _bus;
#if PIN_BL >= 0
  lgfx::Light_PWM _light;
#endif
 public:
  LGFX() {
    {
      auto cfg = _bus.config();
      cfg.spi_host = SPI3_HOST;  // "VSPI": SCK 18, MOSI 23
      cfg.spi_mode = 0;
      cfg.freq_write = SPI_FREQ;
      cfg.freq_read = 16000000;
      cfg.spi_3wire = false;
      cfg.use_lock = true;
      cfg.dma_channel = SPI_DMA_CH_AUTO;
      cfg.pin_sclk = PIN_SCLK;
      cfg.pin_mosi = PIN_MOSI;
      cfg.pin_miso = -1;
      cfg.pin_dc = PIN_DC;
      _bus.config(cfg);
      _panel.setBus(&_bus);
    }
    {
      auto cfg = _panel.config();
      cfg.pin_cs = PIN_CS;
      cfg.pin_rst = PIN_RST;
      cfg.pin_busy = -1;
      cfg.panel_width = 240;
      cfg.panel_height = 320;
      cfg.offset_x = 0;
      cfg.offset_y = 0;
      cfg.offset_rotation = 0;
      cfg.readable = false;
      cfg.invert = PANEL_INVERT;
      cfg.rgb_order = PANEL_RGB_ORDER;
      cfg.dlen_16bit = false;
      cfg.bus_shared = false;
      _panel.config(cfg);
    }
#if PIN_BL >= 0
    {
      auto cfg = _light.config();
      cfg.pin_bl = PIN_BL;
      cfg.invert = false;
      cfg.freq = 44100;
      cfg.pwm_channel = 7;
      _light.config(cfg);
      _panel.setLight(&_light);
    }
#endif
    setPanel(&_panel);
  }
};

static LGFX tft;
static WebServer server(80);

// ------------------------------------------------------------------------------------ state
static const char* VIDEO_PATH = "/video.pxv";
#define STRIP_CHUNK 4  // lyric strip is pushed 4 rows at a time

enum PlayState { ST_NO_FILE, ST_READY, ST_PLAYING, ST_PAUSED, ST_DONE };
enum Cmd { CMD_NONE, CMD_TOGGLE, CMD_RESTART };

static PlayState state = ST_NO_FILE;
static Cmd pendingCmd = CMD_NONE;
static bool pendingLoad = false;

static PxvHeader hdr;
static File vfile, lfile;  // lfile is a second handle used to fetch lyric bitmaps
static uint16_t pal565[256];
static uint8_t* cur = nullptr;      // current frame as palette indices
static uint8_t* payload = nullptr;  // compressed frame
static uint16_t* blk = nullptr;     // one scaled grid row (scale screen rows)
static uint16_t* sbuf = nullptr;    // a few rows of the lyric strip
static uint8_t* bmp = nullptr;      // one lyric bitmap
static uint32_t* lyricT = nullptr;
static uint32_t* lyricOff = nullptr;
static size_t npix = 0, payloadCap = 0;
static uint16_t lyricCount = 0, lyricFg = 0xFFFF, lyricBg = 0;
static uint32_t frameIdx = 0, t0 = 0, pausedAt = 0;
static int lyricShown = -2;
static bool forceDraw = false;
static char urlText[48] = "";
static bool apMode = false;

// ------------------------------------------------------------------------------------ messages
static void showMessage(const char* l1, const char* l2 = "", const char* l3 = "", const char* l4 = "") {
  tft.fillScreen(TFT_BLACK);
  tft.setTextColor(TFT_WHITE, TFT_BLACK);
  tft.setTextSize(2);
  const char* lines[4] = {l1, l2, l3, l4};
  for (int i = 0; i < 4; i++) {
    tft.setCursor(8, 16 + i * 34);
    tft.print(lines[i]);
  }
}

static void showNoFile(const char* why = "No video yet.") {
  showMessage("PIXEL PLAYER", why, apMode ? "Join WiFi PixelPlayer" : "Open on same WiFi:", urlText);
}

// ------------------------------------------------------------------------------------ video loading
static void freeVideo() {
  if (vfile) vfile.close();
  if (lfile) lfile.close();
  free(cur); cur = nullptr;
  free(payload); payload = nullptr;
  free(blk); blk = nullptr;
  free(sbuf); sbuf = nullptr;
  free(bmp); bmp = nullptr;
  free(lyricT); lyricT = nullptr;
  free(lyricOff); lyricOff = nullptr;
  lyricCount = 0;
  state = ST_NO_FILE;
}

static bool loadVideo() {
  freeVideo();
  if (!LittleFS.exists(VIDEO_PATH)) return false;
  vfile = LittleFS.open(VIDEO_PATH, "r");
  if (!vfile) return false;

  uint8_t h[PXV_HEADER_SIZE];
  if (vfile.read(h, PXV_HEADER_SIZE) != PXV_HEADER_SIZE || !pxv_parse_header(h, hdr)) {
    freeVideo();
    return false;
  }
  uint8_t pb[768];
  size_t pbytes = (size_t)hdr.palette_n * 3;
  if (vfile.read(pb, pbytes) != pbytes) {
    freeVideo();
    return false;
  }
  memset(pal565, 0, sizeof(pal565));
  for (uint16_t i = 0; i < hdr.palette_n; i++) pal565[i] = pxv_rgb565(pb[3 * i], pb[3 * i + 1], pb[3 * i + 2]);

  npix = (size_t)hdr.grid_w * hdr.grid_h;
  payloadCap = npix + 64;
  cur = (uint8_t*)malloc(npix);
  payload = (uint8_t*)malloc(payloadCap);
  blk = (uint16_t*)malloc((size_t)hdr.grid_w * hdr.scale * hdr.scale * sizeof(uint16_t));
  if (!cur || !payload || !blk) {
    freeVideo();
    return false;
  }

  if (hdr.strip_h && hdr.lyric_count && hdr.lyric_off) {
    size_t rowBytes = (hdr.screen_w + 7) / 8;
    bmp = (uint8_t*)malloc(rowBytes * hdr.strip_h);
    sbuf = (uint16_t*)malloc((size_t)hdr.screen_w * STRIP_CHUNK * sizeof(uint16_t));
    lyricT = (uint32_t*)malloc((size_t)hdr.lyric_count * sizeof(uint32_t));
    lyricOff = (uint32_t*)malloc((size_t)hdr.lyric_count * sizeof(uint32_t));
    lfile = LittleFS.open(VIDEO_PATH, "r");
    bool ok = bmp && sbuf && lyricT && lyricOff && lfile && lfile.seek(hdr.lyric_off);
    uint8_t b4[4], e[8];
    if (ok && lfile.read(b4, 4) == 4) {
      lyricFg = pxv_u16(b4);
      lyricBg = pxv_u16(b4 + 2);
      for (uint16_t i = 0; ok && i < hdr.lyric_count; i++) {
        if (lfile.read(e, 8) != 8) { ok = false; break; }
        lyricT[i] = pxv_u32(e);
        lyricOff[i] = pxv_u32(e + 4);
      }
    } else {
      ok = false;
    }
    if (ok) {
      lyricCount = hdr.lyric_count;
    } else {  // play the video without lyrics rather than failing
      if (lfile) lfile.close();
      free(bmp); bmp = nullptr;
      free(sbuf); sbuf = nullptr;
      free(lyricT); lyricT = nullptr;
      free(lyricOff); lyricOff = nullptr;
    }
  }
  return true;
}

// ------------------------------------------------------------------------------------ decoding + drawing
static bool rewindVideo() {
  memset(cur, 0, npix);  // frame "before" the first one is all index 0
  frameIdx = 0;
  lyricShown = -2;
  return vfile.seek(hdr.frames_off);
}

// 1 = frame decoded and changed, 0 = decoded, identical to previous, -1 = end of file / corrupt data
static int decodeNext() {
  if (frameIdx >= hdr.frame_count) return -1;
  uint8_t fh[3];
  if (vfile.read(fh, 3) != 3) return -1;
  uint16_t len = pxv_u16(fh);
  uint8_t mode = fh[2];
  if (len > payloadCap) return -1;
  if (len && vfile.read(payload, len) != len) return -1;
  bool changed = false;
  if (!pxv_decode_frame(mode, payload, len, cur, npix, hdr.palette_n, &changed)) return -1;
  frameIdx++;
  return changed ? 1 : 0;
}

static void drawFrame() {
  const int W = hdr.grid_w * hdr.scale;
  tft.startWrite();
  for (uint16_t y = 0; y < hdr.grid_h; y++) {
    pxv_expand_rows(cur + (size_t)y * hdr.grid_w, hdr.grid_w, hdr.scale, pal565, blk);
    tft.pushImage(0, y * hdr.scale, W, hdr.scale, (const lgfx::rgb565_t*)blk);
  }
  tft.endWrite();
}

// idx < 0 (or a blank entry) clears the strip.
static void drawLyric(int idx) {
  if (!lyricCount) return;
  const int y0 = hdr.screen_h - hdr.strip_h;
  const int rowBytes = (hdr.screen_w + 7) / 8;
  bool blank = (idx < 0) || lyricOff[idx] == PXV_BLANK;
  if (!blank) {
    if (!lfile.seek(lyricOff[idx]) || lfile.read(bmp, (size_t)rowBytes * hdr.strip_h) != (size_t)rowBytes * hdr.strip_h) blank = true;
  }
  tft.startWrite();
  for (int r = 0; r < hdr.strip_h; r += STRIP_CHUNK) {
    int n = hdr.strip_h - r < STRIP_CHUNK ? hdr.strip_h - r : STRIP_CHUNK;
    if (blank) {
      for (int i = 0; i < n * hdr.screen_w; i++) sbuf[i] = lyricBg;
    } else {
      pxv_expand_strip(bmp, hdr.screen_w, r, n, lyricFg, lyricBg, sbuf);
    }
    tft.pushImage(0, y0 + r, hdr.screen_w, n, (const lgfx::rgb565_t*)sbuf);
  }
  tft.endWrite();
}

// ------------------------------------------------------------------------------------ playback control
static void showReady() {
  if (!cur) return;
  rewindVideo();
  if (decodeNext() >= 0) drawFrame();
  tft.setTextColor(TFT_WHITE, TFT_BLACK);
  tft.setTextSize(2);
  tft.setCursor(8, hdr.screen_h - 38);
  tft.print("BOOT button = play");
  tft.setCursor(8, hdr.screen_h - 20);
  tft.print(urlText);
  state = ST_READY;
}

static void startPlayback() {
  if (!cur) return;
  rewindVideo();
  forceDraw = true;  // repaint frame 0 even if it is all black (covers the "press BOOT" text)
  t0 = millis();
  state = ST_PLAYING;
}

static void finishPlayback() {
  if (LOOP_PLAYBACK) {
    startPlayback();
    return;
  }
  state = ST_DONE;
}

static void playTick() {
  const uint32_t t = millis() - t0;
  uint32_t target = (uint32_t)((uint64_t)t * hdr.fps / 1000);
  if (target >= hdr.frame_count) target = hdr.frame_count - 1;

  bool changed = false;
  while (frameIdx <= target) {  // if we are late, decode the skipped frames but only draw the last
    int r = decodeNext();
    if (r < 0) {
      finishPlayback();
      return;
    }
    if (r > 0) changed = true;
  }
  if (changed || forceDraw) {
    drawFrame();
    forceDraw = false;
  }
  if (lyricCount) {
    int li = pxv_lyric_index(lyricT, lyricCount, t);
    if (li != lyricShown) {
      drawLyric(li);
      lyricShown = li;
    }
  }
  if ((uint64_t)t * hdr.fps >= (uint64_t)hdr.frame_count * 1000) finishPlayback();
}

static void applyCommand() {
  Cmd c = pendingCmd;
  pendingCmd = CMD_NONE;
  if (c == CMD_NONE) return;
  if (c == CMD_RESTART) {
    if (cur) showReady();
    return;
  }
  switch (state) {
    case ST_READY:
    case ST_DONE:
      startPlayback();
      break;
    case ST_PLAYING:
      pausedAt = millis();
      state = ST_PAUSED;
      break;
    case ST_PAUSED:
      t0 += millis() - pausedAt;
      state = ST_PLAYING;
      break;
    default:
      break;
  }
}

static void pollButton() {
  static bool down = false, longFired = false;
  static uint32_t downAt = 0;
  const bool pressed = digitalRead(PIN_BUTTON) == LOW;
  const uint32_t now = millis();
  if (pressed && !down) {
    down = true;
    longFired = false;
    downAt = now;
  } else if (pressed && down && !longFired && now - downAt >= LONG_PRESS_MS) {
    longFired = true;
    pendingCmd = CMD_RESTART;
  } else if (!pressed && down) {
    down = false;
    if (!longFired && now - downAt >= 30) pendingCmd = CMD_TOGGLE;
  }
}

// ------------------------------------------------------------------------------------ web server
static const char PAGE[] PROGMEM = R"rawliteral(<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Pixel Player</title>
<style>
body{font-family:system-ui,sans-serif;background:#0d0d18;color:#eee;max-width:460px;margin:0 auto;padding:20px 16px}
h1{font-size:20px;letter-spacing:2px;color:#ffde59}
.card{background:#17172a;border-radius:12px;padding:14px 16px;margin:14px 0}
button{font-size:16px;background:#ffde59;color:#111;border:0;border-radius:8px;padding:10px 16px;margin:4px 6px 4px 0;font-weight:600}
progress{width:100%;height:14px;margin-top:10px}.dim{color:#99a;font-size:14px}
</style></head><body><h1>PIXEL PLAYER</h1>
<div class=card id=st>loading...</div>
<div class=card><b>Upload a .pxv video</b><p class=dim>Make one with the converter on your computer.</p>
<input type=file id=f accept=".pxv"><br><br><button onclick=up()>Upload</button>
<progress id=p value=0 max=1 hidden></progress><div id=msg class=dim></div></div>
<div class=card><button onclick="c('play')">Play / Pause</button><button onclick="c('restart')">Back to start</button></div>
<script>
function st(){fetch('/status').then(r=>r.json()).then(j=>{document.getElementById('st').innerHTML=j.video?
('<b>'+j.state+'</b><br>'+j.seconds+' s &middot; '+j.fps+' fps &middot; '+j.lyrics+' lyric lines<br><span class=dim>'+j.used_kb+' KB used, '+j.free_kb+' KB free</span>')
:('<b>No video yet</b><br><span class=dim>'+j.free_kb+' KB free</span>')}).catch(function(){})}
function c(x){fetch('/cmd?c='+x).then(function(){setTimeout(st,300)})}
function up(){var f=document.getElementById('f').files[0];if(!f)return;var p=document.getElementById('p'),m=document.getElementById('msg');
p.hidden=false;var x=new XMLHttpRequest(),d=new FormData();d.append('file',f,'video.pxv');
x.upload.onprogress=function(e){p.value=e.loaded/e.total};
x.onload=function(){m.textContent=x.status==200?'Done. Press the BOOT button on the board to play.':'Upload failed: '+x.responseText;st()};
x.onerror=function(){m.textContent='Connection lost'};x.open('POST','/upload');x.send(d)}
st();setInterval(st,4000);
</script></body></html>)rawliteral";

static File upFile;
static bool upFail = false;
static uint32_t upBytes = 0;

static const char* stateName() {
  switch (state) {
    case ST_READY: return "ready";
    case ST_PLAYING: return "playing";
    case ST_PAUSED: return "paused";
    case ST_DONE: return "finished";
    default: return "no video";
  }
}

void handleRoot() { server.send_P(200, "text/html", PAGE); }

void handleStatus() {
  char j[256];
  const unsigned used = (unsigned)(LittleFS.usedBytes() / 1024), total = (unsigned)(LittleFS.totalBytes() / 1024);
  if (cur) {
    snprintf(j, sizeof j,
             "{\"video\":true,\"state\":\"%s\",\"frames\":%u,\"fps\":%u,\"seconds\":%u,\"lyrics\":%u,\"used_kb\":%u,\"free_kb\":%u}",
             stateName(), (unsigned)hdr.frame_count, (unsigned)hdr.fps, (unsigned)(hdr.frame_count / hdr.fps),
             (unsigned)lyricCount, used, total - used);
  } else {
    snprintf(j, sizeof j, "{\"video\":false,\"state\":\"no video\",\"used_kb\":%u,\"free_kb\":%u}", used, total - used);
  }
  server.send(200, "application/json", j);
}

void handleCmd() {
  String c = server.arg("c");
  if (c == "play") pendingCmd = CMD_TOGGLE;
  else if (c == "restart") pendingCmd = CMD_RESTART;
  server.send(200, "text/plain", "ok");
}

// The browser (or the PC converter) POSTs the .pxv file here; it is streamed straight into flash.
void handleUpload() {
  HTTPUpload& up = server.upload();
  if (up.status == UPLOAD_FILE_START) {
    freeVideo();  // closes files and frees buffers; the old video is deleted to make room
    LittleFS.remove(VIDEO_PATH);
    upFile = LittleFS.open(VIDEO_PATH, "w");
    upFail = !upFile;
    upBytes = 0;
    showMessage("PIXEL PLAYER", "Receiving video...");
  } else if (up.status == UPLOAD_FILE_WRITE) {
    if (upFile && !upFail) {
      if (upFile.write(up.buf, up.currentSize) != up.currentSize) upFail = true;
    }
    uint32_t before = upBytes / 65536;
    upBytes += up.currentSize;
    if (upBytes / 65536 != before) {
      char b[24];
      snprintf(b, sizeof b, "%u KB", (unsigned)(upBytes / 1024));
      tft.setTextColor(TFT_WHITE, TFT_BLACK);
      tft.setTextSize(2);
      tft.setCursor(8, 16 + 34);
      tft.print(b);
    }
  } else if (up.status == UPLOAD_FILE_END) {
    if (upFile) upFile.close();
    if (upFail || upBytes < PXV_HEADER_SIZE) LittleFS.remove(VIDEO_PATH);
  } else if (up.status == UPLOAD_FILE_ABORTED) {
    upFail = true;
    if (upFile) upFile.close();
    LittleFS.remove(VIDEO_PATH);
  }
}

void handleUploadDone() {
  if (upFail || upBytes < PXV_HEADER_SIZE) {
    server.send(500, "text/plain", "storage full or upload interrupted");
  } else {
    server.send(200, "text/plain", "OK");
  }
  pendingLoad = true;  // main loop loads and shows the new video
}

static void startNetwork() {
  bool connected = false;
  if (strlen(WIFI_SSID) > 0) {
    WiFi.mode(WIFI_STA);
    WiFi.setHostname(HOSTNAME);
    WiFi.begin(WIFI_SSID, WIFI_PASS);
    uint32_t t = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - t < 12000) delay(200);
    connected = WiFi.status() == WL_CONNECTED;
  }
  if (connected) {
    snprintf(urlText, sizeof urlText, "http://%s", WiFi.localIP().toString().c_str());
  } else {
    WiFi.mode(WIFI_AP);
    WiFi.softAP(AP_SSID, AP_PASS);
    apMode = true;
    snprintf(urlText, sizeof urlText, "http://%s", WiFi.softAPIP().toString().c_str());
  }
  if (MDNS.begin(HOSTNAME)) MDNS.addService("http", "tcp", 80);

  server.on("/", HTTP_GET, handleRoot);
  server.on("/status", HTTP_GET, handleStatus);
  server.on("/cmd", HTTP_GET, handleCmd);
  server.on("/upload", HTTP_POST, handleUploadDone, handleUpload);
  server.begin();
}

// ------------------------------------------------------------------------------------ Arduino entry points
void setup() {
  Serial.begin(115200);
  pinMode(PIN_BUTTON, INPUT_PULLUP);
  tft.init();
  tft.setRotation(SCREEN_ROTATION);
#if PIN_BL >= 0
  tft.setBrightness(BRIGHTNESS);
#endif
  showMessage("PIXEL PLAYER", "starting...");

  if (!LittleFS.begin(true)) {
    showMessage("Storage error", "LittleFS failed.", "Check the partition", "scheme in the IDE.");
  }
  startNetwork();
  Serial.printf("Pixel Player ready: %s\n", urlText);

  if (loadVideo()) showReady();
  else showNoFile();
}

void loop() {
  server.handleClient();
  pollButton();
  if (pendingLoad) {
    pendingLoad = false;
    if (loadVideo()) showReady();
    else showNoFile("That file did not load.");
  }
  applyCommand();
  if (state == ST_PLAYING) playTick();
  delay(1);
}
