"""
pxv.py - the ".pxv" pixel-video container played by the ESP32 firmware.

Layout (all integers little-endian)
-----------------------------------
 0  char[4]  "PXV1"
 4  u16      grid_w        pixel-grid width  (e.g. 80)
 6  u16      grid_h        pixel-grid height (e.g. 45)
 8  u8       scale         screen pixels per grid pixel (e.g. 4)
 9  u8       fps
10  u16      palette_n     1..256 colours
12  u32      frame_count
16  u16      screen_w      320
18  u16      screen_h      240
20  u16      strip_h       height of the lyrics strip at the bottom (0 = none)
22  u16      lyric_count
24  u32      lyric_off     file offset of the lyric block (0 = none)
28  u32      frames_off    file offset of the first frame
32  palette_n * 3 bytes    RGB888 palette
    lyric block (if lyric_count):
        u16 fg565, u16 bg565
        lyric_count * { u32 t_ms, u32 bitmap_off }   (bitmap_off 0xFFFFFFFF = blank strip)
        bitmaps: strip_h rows * ceil(screen_w/8) bytes, 1bpp, MSB first, 1 = text pixel
    frames: for each frame  { u16 payload_len, u8 mode, payload }
        mode 0  raw     indices, packed 2 per byte (high nibble first) if palette_n <= 16, else 1 per byte
        mode 1  tokens  see encode_tokens(), decoded in place over the previous frame
        mode 2  same    identical to previous frame, payload_len = 0

The video is drawn at (0,0), grid_w*scale x grid_h*scale; the lyric strip occupies the
bottom strip_h rows of the screen.  Before the first frame the "previous frame" is all zeros.
"""
import struct
from dataclasses import dataclass, field

import numpy as np

MAGIC = b"PXV1"
HEADER = struct.Struct("<4sHHBBHIHHHHII")
assert HEADER.size == 32
BLANK = 0xFFFFFFFF
MODE_RAW, MODE_TOKENS, MODE_SAME = 0, 1, 2

# default lyric colours (RGB888)
LYRIC_FG = (255, 222, 89)
LYRIC_BG = (12, 12, 24)


# ----------------------------------------------------------------- colour helpers
def rgb565(r, g, b):
    return ((int(r) & 0xF8) << 8) | ((int(g) & 0xFC) << 3) | (int(b) >> 3)


def rgb565_to_rgb888(v):
    r, g, b = (v >> 11) & 31, (v >> 5) & 63, v & 31
    return ((r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2))


# ----------------------------------------------------------------- frame codec
def pack_raw(idx, palette_n):
    idx = np.asarray(idx, dtype=np.uint8)
    if palette_n <= 16:
        if len(idx) % 2:
            idx = np.append(idx, 0).astype(np.uint8)
        return ((idx[0::2] << 4) | idx[1::2]).astype(np.uint8).tobytes()
    return idx.tobytes()


def unpack_raw(payload, npix, palette_n):
    a = np.frombuffer(payload, dtype=np.uint8)
    if palette_n <= 16:
        out = np.empty(len(a) * 2, dtype=np.uint8)
        out[0::2] = a >> 4
        out[1::2] = a & 15
        return out[:npix].copy()
    return a[:npix].copy()


def _run_from(mask):
    """r[i] = number of consecutive True values in mask starting at i."""
    n = len(mask)
    pos = np.arange(n)
    nxt_false = np.minimum.accumulate(np.where(~mask, pos, n)[::-1])[::-1]
    return np.where(mask, nxt_false - pos, 0)


def encode_tokens(cur, prev):
    """
    Token stream, one control byte each:
        00nnnnnn  literal: n+1 index bytes follow
        01nnnnnn  skip:    keep n+1 pixels from the previous frame
        10nnnnnn  fill:    n+1 copies of the next byte
    """
    cur = np.asarray(cur, dtype=np.uint8)
    prev = np.asarray(prev, dtype=np.uint8)
    n = len(cur)
    skip = _run_from(cur == prev).tolist()
    change = np.zeros(n + 1, dtype=bool)
    change[1:n] = cur[1:] != cur[:-1]
    change[n] = True
    pos = np.arange(n + 1)
    nxt = np.minimum.accumulate(np.where(change, pos, n)[::-1])[::-1]
    fill = (nxt[1:] - pos[:n]).tolist()          # run of equal values starting at i
    c = cur.tolist()

    out = bytearray()
    lit = 0
    i = 0

    def flush(a, b):
        while a < b:
            m = min(b - a, 64)
            out.append(m - 1)
            out.extend(c[a:a + m])
            a += m

    while i < n:
        s, f = skip[i], fill[i]
        use_skip = s >= 3
        use_fill = f >= 4
        if use_skip and use_fill:
            # bytes per covered pixel: skip costs 1 byte, fill costs 2
            if min(s, 64) * 2 >= min(f, 64):
                use_fill = False
            else:
                use_skip = False
        if use_skip:
            flush(lit, i)
            k = s
            while k > 0:
                m = min(k, 64)
                out.append(0x40 | (m - 1))
                k -= m
            i += s
            lit = i
        elif use_fill:
            flush(lit, i)
            k = f
            while k > 0:
                m = min(k, 64)
                out.append(0x80 | (m - 1))
                out.append(c[i])
                k -= m
            i += f
            lit = i
        else:
            i += 1
    flush(lit, n)
    return bytes(out)


def decode_tokens(payload, buf):
    """Decode a token stream in place over `buf` (np.uint8 array holding the previous frame)."""
    n = len(buf)
    p = 0
    pos = 0
    L = len(payload)
    while pos < n:
        if p >= L:
            raise ValueError("token stream ended early")
        c = payload[p]
        p += 1
        k = (c & 0x3F) + 1
        t = c >> 6
        if pos + k > n:
            raise ValueError("token overruns frame")
        if t == 0:
            buf[pos:pos + k] = np.frombuffer(payload, dtype=np.uint8, count=k, offset=p)
            p += k
        elif t == 1:
            pass
        elif t == 2:
            buf[pos:pos + k] = payload[p]
            p += 1
        else:
            raise ValueError("bad token")
        pos += k
    return buf


def encode_frame(cur, prev, palette_n):
    """Pick the smallest representation. Returns (mode, payload)."""
    if np.array_equal(cur, prev):
        return MODE_SAME, b""
    raw = pack_raw(cur, palette_n)
    tok = encode_tokens(cur, prev)
    if len(tok) < len(raw):
        return MODE_TOKENS, tok
    return MODE_RAW, raw


# ----------------------------------------------------------------- lyric strip helpers
def strip_row_bytes(screen_w):
    return (screen_w + 7) // 8


def pack_strip(bits):
    """bits: bool array (strip_h, screen_w) -> bytes (MSB first)."""
    return np.packbits(np.asarray(bits, dtype=bool), axis=1).tobytes()


def unpack_strip(data, strip_h, screen_w):
    a = np.frombuffer(data, dtype=np.uint8).reshape(strip_h, strip_row_bytes(screen_w))
    return np.unpackbits(a, axis=1)[:, :screen_w].astype(bool)


# ----------------------------------------------------------------- writer / reader
@dataclass
class PxvMeta:
    grid_w: int
    grid_h: int
    scale: int
    fps: int
    screen_w: int = 320
    screen_h: int = 240
    strip_h: int = 0
    lyric_fg: tuple = LYRIC_FG
    lyric_bg: tuple = LYRIC_BG


class PxvWriter:
    """Streaming writer: add frames one at a time, then call finish()."""

    def __init__(self, meta, palette, lyrics=None):
        """
        palette: (N,3) uint8 array.
        lyrics:  list of (t_ms, bits_or_None) sorted by time; bits is a bool (strip_h, screen_w) array.
        """
        self.meta = meta
        self.palette = np.asarray(palette, dtype=np.uint8).reshape(-1, 3)
        self.lyrics = lyrics or []
        self.npix = meta.grid_w * meta.grid_h
        self.prev = np.zeros(self.npix, dtype=np.uint8)
        self.frames = bytearray()
        self.count = 0
        self.mode_counts = [0, 0, 0]
        if len(self.palette) < 1 or len(self.palette) > 256:
            raise ValueError("palette must have 1..256 colours")

    def add_frame(self, idx):
        idx = np.asarray(idx, dtype=np.uint8)
        mode, payload = encode_frame(idx, self.prev, len(self.palette))
        if len(payload) > 0xFFFF:
            raise ValueError("frame too large for the format (use a bigger pixel size)")
        self.frames += struct.pack("<HB", len(payload), mode) + payload
        self.mode_counts[mode] += 1
        self.prev = idx.copy()
        self.count += 1

    def finish(self, path):
        m = self.meta
        pal_bytes = self.palette.tobytes()
        off = HEADER.size + len(pal_bytes)
        lyric_block = b""
        lyric_off = 0
        if self.lyrics:
            if m.strip_h <= 0:
                raise ValueError("lyrics need strip_h > 0")
            lyric_off = off
            table_len = 4 + 8 * len(self.lyrics)
            bmp_base = off + table_len
            bitmap_len = strip_row_bytes(m.screen_w) * m.strip_h
            seen = {}
            bitmaps = bytearray()
            table = bytearray(struct.pack("<HH", rgb565(*m.lyric_fg), rgb565(*m.lyric_bg)))
            for t_ms, bits in self.lyrics:
                if bits is None or not np.any(bits):
                    table += struct.pack("<II", int(t_ms), BLANK)
                    continue
                data = pack_strip(bits)
                assert len(data) == bitmap_len
                if data not in seen:          # repeated lines (chorus) are stored once
                    seen[data] = bmp_base + len(bitmaps)
                    bitmaps += data
                table += struct.pack("<II", int(t_ms), seen[data])
            lyric_block = bytes(table) + bytes(bitmaps)
            off += len(lyric_block)
        frames_off = off
        header = HEADER.pack(MAGIC, m.grid_w, m.grid_h, m.scale, m.fps, len(self.palette),
                             self.count, m.screen_w, m.screen_h, m.strip_h,
                             len(self.lyrics), lyric_off, frames_off)
        with open(path, "wb") as f:
            f.write(header)
            f.write(pal_bytes)
            f.write(lyric_block)
            f.write(bytes(self.frames))
        return HEADER.size + len(pal_bytes) + len(lyric_block) + len(self.frames)


@dataclass
class PxvFile:
    meta: PxvMeta
    palette: np.ndarray
    frame_count: int
    lyrics: list = field(default_factory=list)       # [(t_ms, bits_or_None)]
    _data: bytes = b""
    _frames_off: int = 0

    def frames(self):
        """Yield decoded index arrays, one per frame (a fresh copy each time)."""
        npix = self.meta.grid_w * self.meta.grid_h
        buf = np.zeros(npix, dtype=np.uint8)
        p = self._frames_off
        d = self._data
        for _ in range(self.frame_count):
            length, mode = struct.unpack_from("<HB", d, p)
            p += 3
            payload = d[p:p + length]
            p += length
            if mode == MODE_RAW:
                buf = unpack_raw(payload, npix, len(self.palette))
            elif mode == MODE_TOKENS:
                decode_tokens(payload, buf)
            elif mode != MODE_SAME:
                raise ValueError("bad frame mode %d" % mode)
            yield buf.copy()

    def lyric_index(self, t_ms):
        """Index of the last lyric entry with time <= t_ms, or -1."""
        idx = -1
        for i, (t, _) in enumerate(self.lyrics):
            if t <= t_ms:
                idx = i
            else:
                break
        return idx

    def render_rgb565(self, idx, lyric_i):
        """Exactly what the panel should show: (screen_h, screen_w) uint16 array of RGB565."""
        m = self.meta
        pal565 = np.array([rgb565(*c) for c in self.palette], dtype=np.uint16)
        img = pal565[idx].reshape(m.grid_h, m.grid_w)
        img = np.repeat(np.repeat(img, m.scale, axis=0), m.scale, axis=1)
        fb = np.zeros((m.screen_h, m.screen_w), dtype=np.uint16)
        fb[:img.shape[0], :img.shape[1]] = img
        if m.strip_h:
            fg, bg = self.lyric_colors565
            strip = np.full((m.strip_h, m.screen_w), bg, dtype=np.uint16)
            if lyric_i >= 0 and self.lyrics[lyric_i][1] is not None:
                strip[self.lyrics[lyric_i][1]] = fg
            fb[m.screen_h - m.strip_h:, :] = strip
        return fb

    @property
    def lyric_colors565(self):
        return rgb565(*self.meta.lyric_fg), rgb565(*self.meta.lyric_bg)


def read_pxv(path):
    with open(path, "rb") as f:
        d = f.read()
    (magic, gw, gh, scale, fps, pn, nframes, sw, sh, strip_h, nlyr, lyr_off,
     frames_off) = HEADER.unpack_from(d, 0)
    if magic != MAGIC:
        raise ValueError("not a PXV1 file")
    pal = np.frombuffer(d, dtype=np.uint8, count=pn * 3, offset=HEADER.size).reshape(pn, 3)
    meta = PxvMeta(gw, gh, scale, fps, sw, sh, strip_h)
    lyrics = []
    if nlyr:
        fg, bg = struct.unpack_from("<HH", d, lyr_off)
        meta.lyric_fg, meta.lyric_bg = rgb565_to_rgb888(fg), rgb565_to_rgb888(bg)
        blen = strip_row_bytes(sw) * strip_h
        for i in range(nlyr):
            t_ms, boff = struct.unpack_from("<II", d, lyr_off + 4 + 8 * i)
            bits = None if boff == BLANK else unpack_strip(d[boff:boff + blen], strip_h, sw)
            lyrics.append((t_ms, bits))
    return PxvFile(meta, pal.copy(), nframes, lyrics, d, frames_off)
