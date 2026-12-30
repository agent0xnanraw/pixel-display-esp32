// pxv.h - reader for the .pxv pixel-video format (see converter/pxv.py for the full layout).
// Plain C++ with no Arduino dependencies, so it can also be tested on a PC.
#pragma once
#include <stdint.h>
#include <stddef.h>
#include <string.h>

#define PXV_HEADER_SIZE 32
#define PXV_BLANK 0xFFFFFFFFu

enum { PXV_MODE_RAW = 0, PXV_MODE_TOKENS = 1, PXV_MODE_SAME = 2 };

struct PxvHeader {
  uint16_t grid_w, grid_h;
  uint8_t scale, fps;
  uint16_t palette_n;
  uint32_t frame_count;
  uint16_t screen_w, screen_h, strip_h, lyric_count;
  uint32_t lyric_off, frames_off;
};

static inline uint16_t pxv_u16(const uint8_t* p) { return (uint16_t)(p[0] | (p[1] << 8)); }
static inline uint32_t pxv_u32(const uint8_t* p) {
  return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static inline uint16_t pxv_rgb565(uint8_t r, uint8_t g, uint8_t b) {
  return (uint16_t)(((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3));
}

// Parse and sanity-check the 32-byte header.
static inline bool pxv_parse_header(const uint8_t* b, PxvHeader& h) {
  if (memcmp(b, "PXV1", 4) != 0) return false;
  h.grid_w = pxv_u16(b + 4);
  h.grid_h = pxv_u16(b + 6);
  h.scale = b[8];
  h.fps = b[9];
  h.palette_n = pxv_u16(b + 10);
  h.frame_count = pxv_u32(b + 12);
  h.screen_w = pxv_u16(b + 16);
  h.screen_h = pxv_u16(b + 18);
  h.strip_h = pxv_u16(b + 20);
  h.lyric_count = pxv_u16(b + 22);
  h.lyric_off = pxv_u32(b + 24);
  h.frames_off = pxv_u32(b + 28);
  if (h.grid_w == 0 || h.grid_h == 0 || h.scale == 0 || h.fps == 0) return false;
  if (h.palette_n < 1 || h.palette_n > 256) return false;
  if ((uint32_t)h.grid_w * h.scale > h.screen_w) return false;
  if ((uint32_t)h.grid_h * h.scale + h.strip_h > h.screen_h) return false;
  if ((uint32_t)h.grid_w * h.grid_h > 65000u) return false;
  return true;
}

// ---- frame decoding -------------------------------------------------------------------------

// Token stream, decoded in place over the previous frame:
//   00nnnnnn literal (n+1 index bytes follow)   01nnnnnn skip (keep n+1 pixels)   10nnnnnn fill (n+1 x next byte)
static inline bool pxv_decode_tokens(const uint8_t* p, size_t len, uint8_t* cur, size_t npix) {
  size_t in = 0, pos = 0;
  while (pos < npix) {
    if (in >= len) return false;
    uint8_t c = p[in++];
    size_t k = (size_t)(c & 0x3F) + 1;
    uint8_t t = c >> 6;
    if (pos + k > npix) return false;
    if (t == 0) {
      if (in + k > len) return false;
      memcpy(cur + pos, p + in, k);
      in += k;
    } else if (t == 1) {
      // keep previous pixels
    } else if (t == 2) {
      if (in >= len) return false;
      memset(cur + pos, p[in++], k);
    } else {
      return false;
    }
    pos += k;
  }
  return true;
}

static inline bool pxv_unpack_raw(const uint8_t* p, size_t len, uint8_t* cur, size_t npix, uint16_t palette_n) {
  if (palette_n <= 16) {
    if (len < (npix + 1) / 2) return false;
    for (size_t i = 0; i < npix; i++) {
      uint8_t b = p[i >> 1];
      cur[i] = (i & 1) ? (b & 15) : (b >> 4);
    }
  } else {
    if (len < npix) return false;
    memcpy(cur, p, npix);
  }
  return true;
}

// Decode one frame into `cur` (indices, grid_w*grid_h). Sets *changed. Returns false if the data is corrupt.
static inline bool pxv_decode_frame(uint8_t mode, const uint8_t* p, size_t len, uint8_t* cur, size_t npix,
                                    uint16_t palette_n, bool* changed) {
  *changed = true;
  if (mode == PXV_MODE_SAME) { *changed = false; return true; }
  if (mode == PXV_MODE_RAW) return pxv_unpack_raw(p, len, cur, npix, palette_n);
  if (mode == PXV_MODE_TOKENS) return pxv_decode_tokens(p, len, cur, npix);
  return false;
}

// ---- drawing helpers ------------------------------------------------------------------------

// Expand one row of grid pixels into `scale` identical screen rows (grid_w*scale*scale RGB565 values in `out`).
static inline void pxv_expand_rows(const uint8_t* row, uint16_t grid_w, uint8_t scale, const uint16_t* pal565,
                                   uint16_t* out) {
  const size_t W = (size_t)grid_w * scale;
  for (uint16_t x = 0; x < grid_w; x++) {
    uint16_t c = pal565[row[x]];
    for (uint8_t s = 0; s < scale; s++) out[(size_t)x * scale + s] = c;
  }
  for (uint8_t r = 1; r < scale; r++) memcpy(out + (size_t)r * W, out, W * sizeof(uint16_t));
}

// Expand rows [row0, row0+nrows) of a 1bpp MSB-first strip bitmap into RGB565 (nrows*screen_w values).
static inline void pxv_expand_strip(const uint8_t* bmp, uint16_t screen_w, int row0, int nrows, uint16_t fg,
                                    uint16_t bg, uint16_t* out) {
  const int rowBytes = (screen_w + 7) / 8;
  for (int r = 0; r < nrows; r++) {
    const uint8_t* src = bmp + (size_t)(row0 + r) * rowBytes;
    for (int x = 0; x < screen_w; x++) out[(size_t)r * screen_w + x] = (src[x >> 3] & (0x80 >> (x & 7))) ? fg : bg;
  }
}

// Index of the last lyric whose time is <= t_ms, or -1 if none yet.
static inline int pxv_lyric_index(const uint32_t* times, uint16_t count, uint32_t t_ms) {
  int lo = 0, hi = (int)count - 1, ans = -1;
  while (lo <= hi) {
    int mid = (lo + hi) / 2;
    if (times[mid] <= t_ms) { ans = mid; lo = mid + 1; }
    else hi = mid - 1;
  }
  return ans;
}
