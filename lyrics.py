"""
lyrics.py - turn synced lyrics (LRC) into the 1-bit bitmaps the ESP32 blits onto the lyric strip.

Lines are rendered here on the PC, so the ESP32 never needs a font. That makes any language work,
including Bangla (conjuncts like ক্ষ / স্ত are shaped correctly by HarfBuzz).
"""
import functools
import os
import re
import unicodedata

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(HERE, "fonts")
FONT_PIXEL = os.path.join(FONT_DIR, "PressStart2P-Regular.ttf")
FONT_BANGLA = os.path.join(FONT_DIR, "NotoSansBengali-Bold.ttf")

PIXEL_SIZES = [24, 16, 8]                       # Press Start 2P is crisp at multiples of 8
BANGLA_SIZES = [30, 26, 22, 20, 18, 16, 14]
OTHER_SIZES = [28, 24, 20, 18, 16, 14, 12]


# ------------------------------------------------------------------ LRC parsing
_TS = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_WORD_TAG = re.compile(r"<\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?>")


def parse_lrc(text):
    """Parse LRC text -> sorted list of (time_ms, line_text). Empty text means 'clear the strip'."""
    offset = 0
    out = []
    for raw in text.replace("﻿", "").splitlines():
        line = raw.strip()
        if not line:
            continue
        m = re.match(r"^\[offset:\s*([+-]?\d+)\s*\]$", line, re.I)
        if m:
            offset = int(m.group(1))
            continue
        stamps = _TS.findall(line)
        if not stamps:
            continue                              # [ti:..] [ar:..] and untimed lines
        body = _WORD_TAG.sub("", _TS.sub("", line)).strip()
        for mm, ss, frac in stamps:
            ms = (int(mm) * 60 + int(ss)) * 1000 + (int(frac.ljust(3, "0")) if frac else 0)
            out.append((ms, body))
    # [offset:+N] may appear anywhere (usually the header): positive = lyrics appear N ms earlier
    out = [(ms - offset, body) for ms, body in out]
    out.sort(key=lambda x: x[0])
    return out


def fetch_lrclib(query, duration_s=None, timeout=10):
    """Look up synced lyrics on LRCLIB (free, no key). Returns (lrc_text, 'Title - Artist') or None."""
    import requests
    r = requests.get("https://lrclib.net/api/search", params={"q": query},
                     headers={"User-Agent": "pixel-player/1.0"}, timeout=timeout)
    r.raise_for_status()
    items = [i for i in r.json() if i.get("syncedLyrics")]
    if not items:
        return None
    if duration_s:
        items.sort(key=lambda i: abs((i.get("duration") or 0) - duration_s))
    best = items[0]
    return best["syncedLyrics"], "%s - %s" % (best.get("trackName", "?"), best.get("artistName", "?"))


# ------------------------------------------------------------------ text rendering engines
class HBEngine:
    """HarfBuzz shaping + FreeType rasterising. Pure pip wheels, same result on Windows/macOS/Linux."""
    name = "harfbuzz"

    def __init__(self):
        import freetype
        import uharfbuzz as hb
        self.ft, self.hb = freetype, hb
        self._faces = {}

    def _face(self, path, size):
        key = (path, size)
        if key not in self._faces:
            ftface = self.ft.Face(path)
            ftface.set_pixel_sizes(0, size)
            hbfont = self.hb.Font(self.hb.Face(self.hb.Blob.from_file_path(path)))
            hbfont.scale = (size * 64, size * 64)
            self._faces[key] = (ftface, hbfont)
        return self._faces[key]

    def has_glyphs(self, path, text):
        ftface, _ = self._face(path, 16)
        return all(ftface.get_char_index(ord(c)) != 0 for c in text if not c.isspace())

    def render(self, path, size, text):
        """-> uint8 coverage array, cropped to the ink."""
        ftface, hbfont = self._face(path, size)
        buf = self.hb.Buffer()
        buf.add_str(text)
        buf.guess_segment_properties()
        self.hb.shape(hbfont, buf, {"kern": True, "liga": True})
        infos, poss = buf.glyph_infos, buf.glyph_positions
        total = sum(p.x_advance for p in poss) // 64
        H, base, ox = size * 3, size * 2, size
        canvas = np.zeros((H, total + size * 2 + 4), dtype=np.uint8)
        pen = 0
        for info, pos in zip(infos, poss):
            ftface.load_glyph(info.codepoint, self.ft.FT_LOAD_RENDER)
            slot = ftface.glyph
            bm = slot.bitmap
            if bm.rows and bm.width:
                arr = np.array(bm.buffer, dtype=np.uint8).reshape(bm.rows, bm.pitch)[:, :bm.width]
                x0 = ox + pen + pos.x_offset // 64 + slot.bitmap_left
                y0 = base - slot.bitmap_top - pos.y_offset // 64
                ya, xa = max(y0, 0), max(x0, 0)
                yb, xb = min(y0 + bm.rows, H), min(x0 + bm.width, canvas.shape[1])
                if yb > ya and xb > xa:
                    sub = arr[ya - y0:yb - y0, xa - x0:xb - x0]
                    canvas[ya:yb, xa:xb] = np.maximum(canvas[ya:yb, xa:xb], sub)
            pen += pos.x_advance // 64
        return _crop(canvas)


class PILEngine:
    """Fallback if uharfbuzz/freetype-py are missing. Fine for Latin; Bangla needs libraqm."""
    name = "pillow"

    def __init__(self):
        from PIL import features
        self.raqm = features.check("raqm")

    def _font(self, path, size):
        from PIL import ImageFont
        eng = ImageFont.Layout.RAQM if self.raqm else ImageFont.Layout.BASIC
        return ImageFont.truetype(path, size, layout_engine=eng)

    def has_glyphs(self, path, text):
        return True

    def render(self, path, size, text):
        from PIL import Image, ImageDraw
        font = self._font(path, size)
        w = int(font.getlength(text)) + size * 2 + 4
        img = Image.new("L", (w, size * 3), 0)
        ImageDraw.Draw(img).text((size, size), text, font=font, fill=255)
        return _crop(np.asarray(img))


def _crop(canvas):
    rows = np.flatnonzero(canvas.max(axis=1) > 0)
    cols = np.flatnonzero(canvas.max(axis=0) > 0)
    if len(rows) == 0:
        return np.zeros((0, 0), dtype=np.uint8)
    return canvas[rows[0]:rows[-1] + 1, cols[0]:cols[-1] + 1]


def make_engine():
    try:
        return HBEngine()
    except Exception:
        return PILEngine()


# ------------------------------------------------------------------ layout
_PUNCT = {"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-",
          "—": "-", "…": "...", " ": " "}


def has_bangla(text):
    return any("ঀ" <= c <= "৿" for c in text)


class StripRenderer:
    def __init__(self, width=320, height=60, font=None, engine=None, threshold=100):
        self.w, self.h = width, height
        self.font_override = font
        self.engine = engine or make_engine()
        self.threshold = threshold
        self._cache = functools.lru_cache(maxsize=4096)(self._render_cached)
        self.warnings = []

    def _pick(self, text):
        if self.font_override:
            is_pixel_font = "pressstart" in os.path.basename(self.font_override).lower()
            return self.font_override, (PIXEL_SIZES if is_pixel_font else OTHER_SIZES)
        if has_bangla(text):
            return FONT_BANGLA, BANGLA_SIZES
        if self.engine.has_glyphs(FONT_PIXEL, text):
            return FONT_PIXEL, PIXEL_SIZES
        # accents or symbols the pixel font lacks: Noto Sans Bengali also carries Latin
        if self.engine.has_glyphs(FONT_BANGLA, text):
            return FONT_BANGLA, BANGLA_SIZES
        self.warnings.append("some characters in %r are missing from the bundled fonts; pass --font" % text)
        return FONT_PIXEL, PIXEL_SIZES

    def _render_cached(self, path, size, text):
        return self.engine.render(path, size, text)

    def _wrap(self, text, path, size, max_w, max_lines):
        words = text.split()
        lines, cur = [], ""
        for wd in words:
            trial = (cur + " " + wd).strip()
            if self._cache(path, size, trial).shape[1] <= max_w or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = wd
        if cur:
            lines.append(cur)
        return lines if len(lines) <= max_lines else None

    def render(self, text):
        """-> bool array (h, w) or None for a blank line."""
        text = unicodedata.normalize("NFC", text.strip())
        if not text:
            return None
        path, sizes = self._pick(text)
        if not has_bangla(text):
            text = "".join(_PUNCT.get(c, c) for c in text)
        margin_x, margin_y, gap = 6, 3, 4
        max_w, max_h = self.w - 2 * margin_x, self.h - 2 * margin_y
        chosen = None
        for size in sizes:
            lines = self._wrap(text, path, size, max_w, 3)
            if not lines:
                continue
            maps = [self._cache(path, size, ln) for ln in lines]
            total_h = sum(m.shape[0] for m in maps) + gap * (len(maps) - 1)
            if total_h <= max_h and max(m.shape[1] for m in maps) <= max_w:
                chosen = maps
                break
        if chosen is None:                          # last resort: smallest size, may clip
            size = sizes[-1]
            lines = self._wrap(text, path, size, max_w, 99)
            chosen = [self._cache(path, size, ln) for ln in lines][:3]
            self.warnings.append("line too long to fit cleanly: %r" % text)
        total_h = sum(m.shape[0] for m in chosen) + gap * (len(chosen) - 1)
        out = np.zeros((self.h, self.w), dtype=bool)
        y = max((self.h - total_h) // 2, 0)
        for m in chosen:
            if m.size == 0:
                continue
            x = max((self.w - m.shape[1]) // 2, 0)
            hh = min(m.shape[0], self.h - y)
            ww = min(m.shape[1], self.w - x)
            if hh > 0:
                out[y:y + hh, x:x + ww] |= m[:hh, :ww] >= self.threshold
            y += m.shape[0] + gap
        return out


def build_lyric_entries(lrc_entries, renderer, start_ms=0, offset_ms=0, duration_ms=None):
    """
    lrc_entries: [(t_ms, text)] on the song timeline.
    start_ms/duration_ms: the trimmed window of the video; offset_ms: manual nudge (+ = later).
    Returns [(t_ms_in_video, bits_or_None)].
    """
    shifted = [(t - start_ms + offset_ms, txt) for t, txt in lrc_entries]
    if duration_ms is not None:
        shifted = [(t, txt) for t, txt in shifted if t <= duration_ms]
    before = [e for e in shifted if e[0] < 0]
    after = [e for e in shifted if e[0] >= 0]
    if before:                                   # line already showing when the clip starts
        after.insert(0, (0, before[-1][1]))
    out = []
    for t, txt in after:
        out.append((t, renderer.render(txt)))
    return out
