// config.h - the only file most people need to edit.
#pragma once

// ---------- WiFi -------------------------------------------------------------------------------
// Put your home WiFi here to upload videos from your PC over your network.
// Leave WIFI_SSID empty (or if it can't connect) and the board makes its own hotspot instead:
//   connect to "PixelPlayer" (password below) and open http://192.168.4.1
#define WIFI_SSID ""
#define WIFI_PASS ""
#define AP_SSID   "PixelPlayer"
#define AP_PASS   "pixel1234"      // at least 8 characters
#define HOSTNAME  "pixelplayer"    // http://pixelplayer.local when on your home WiFi

// ---------- display wiring (ESP32 DevKit, hardware SPI "VSPI") ---------------------------------
//   Display pin -> ESP32 GPIO
//   SCL / SCK   -> PIN_SCLK        SDA / MOSI -> PIN_MOSI
//   CS          -> PIN_CS          DC         -> PIN_DC
//   RES / RST   -> PIN_RST         BLK / LED  -> PIN_BL (or straight to 3V3, then set PIN_BL to -1)
//   VCC -> 3V3, GND -> GND
#define PIN_SCLK 18
#define PIN_MOSI 23
#define PIN_CS    5
#define PIN_DC   16
#define PIN_RST  17
#define PIN_BL    4

#define SPI_FREQ        40000000   // try 80000000 for faster redraws if the picture stays clean
#define PANEL_INVERT    true       // colours look like a negative?      -> flip this
#define PANEL_RGB_ORDER false      // reds and blues swapped?            -> flip this
#define SCREEN_ROTATION 1          // picture upside down?               -> use 3
#define BRIGHTNESS      200        // 0-255, only used when PIN_BL >= 0

// ---------- controls ---------------------------------------------------------------------------
#define PIN_BUTTON    0            // the BOOT button on the dev board
#define LONG_PRESS_MS 800          // hold this long to go back to the first frame
#define LOOP_PLAYBACK false        // true = start over when the video ends
