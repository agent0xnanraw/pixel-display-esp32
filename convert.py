#!/usr/bin/env python3
"""
convert.py - video file or URL  ->  .pxv pixel video (+ optional synced lyrics) for the ESP32 player.

    python convert.py song.mp4 -o song.pxv
    python convert.py "https://www.youtube.com/watch?v=..." -o song.pxv --lrc song.lrc
    python convert.py clip.mp4 -o clip.pxv --scale 2 --colors 32 --palette auto --start 12 --duration 30

Needs: numpy, Pillow, imageio-ffmpeg (or ffmpeg on PATH), yt-dlp (only for URLs),
       uharfbuzz + freetype-py (only for lyrics; Bangla shaping).
"""
import argparse
import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile

import numpy as np

import lyrics as lyr
import pxv

SCREEN_W, SCREEN_H = 320, 240
STRIP_H = 60

PALETTES = {
    "pico8": [(0, 0, 0), (29, 43, 83), (126, 37, 83), (0, 135, 81), (171, 82, 54), (95, 87, 79),
              (194, 195, 199), (255, 241, 232), (255, 0, 77), (255, 163, 0), (255, 236, 39),
              (0, 228, 54), (41, 173, 255), (131, 118, 156), (255, 119, 168), (255, 204, 170)],
    "gameboy": [(15, 56, 15), (48, 98, 48), (139, 172, 15), (155, 188, 15)],
}

BAYER4 = np.array([[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]], dtype=np.float32) / 16.0 - 0.5


def _noop(stage, frac, msg=""):
    pass


# ------------------------------------------------------------------ tools
def ffmpeg_exe():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        raise RuntimeError("ffmpeg not found. Run: pip install imageio-ffmpeg")


def probe_duration(path):
    """Seconds, parsed from `ffmpeg -i` output (so ffprobe isn't needed)."""
    p = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", path], capture_output=True, text=True)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr)
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def is_url(s):
    return bool(re.match(r"^https?://", s.strip(), re.I))


def download(url, workdir, progress=_noop):
    """Fetch a video with yt-dlp (YouTube and ~1000 other sites, or a direct .mp4 link)."""
    import yt_dlp

    def hook(d):
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            if total:
                progress("download", d.get("downloaded_bytes", 0) / total, "downloading video")

    opts = {
        "outtmpl": os.path.join(workdir, "source.%(ext)s"),
        # we only need pictures: small video-only stream is plenty for an 80x45 result
        "format": "bv*[height<=480]/b[height<=480]/bv*/b",
        "noplaylist": True, "quiet": True, "no_warnings": True,
        "progress_hooks": [hook], "ffmpeg_location": ffmpeg_exe(),
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    files = [f for f in glob.glob(os.path.join(workdir, "source.*")) if not f.endswith((".part", ".ytdl"))]
    if not files:
        raise RuntimeError("download finished but no file was found")
    return files[0], (info or {}).get("title")


# ------------------------------------------------------------------ frames
def read_frames(src, gw, gh, fps, start, duration, fit, saturation, contrast, progress=_noop, est_frames=None):
    ff = ffmpeg_exe()
    if fit == "pad":
        fit_vf = ("scale=%d:%d:force_original_aspect_ratio=decrease:flags=area,"
                  "pad=%d:%d:(ow-iw)/2:(oh-ih)/2:black" % (gw, gh, gw, gh))
    else:
        fit_vf = "scale=%d:%d:force_original_aspect_ratio=increase:flags=area,crop=%d:%d" % (gw, gh, gw, gh)
    vf = "fps=%d,%s,eq=saturation=%.2f:contrast=%.2f" % (fps, fit_vf, saturation, contrast)
    cmd = [ff, "-v", "error", "-nostdin"]
    if start:
        cmd += ["-ss", str(start)]
    cmd += ["-i", src]
    if duration:
        cmd += ["-t", str(duration)]
    cmd += ["-an", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    size = gw * gh * 3
    frames = []
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err)
        while True:
            chunk = proc.stdout.read(size)
            if len(chunk) < size:
                break
            frames.append(np.frombuffer(chunk, dtype=np.uint8).reshape(gh, gw, 3))
            if est_frames and len(frames) % 20 == 0:
                progress("frames", min(len(frames) / est_frames, 1.0), "reading frames")
        proc.wait()
        if proc.returncode != 0 or not frames:
            err.seek(0)
            lines = [l for l in err.read().decode("utf-8", "replace").splitlines() if l.strip()]
            raise RuntimeError("Could not read that file as a video (%s)" % (lines[-1] if lines else "no frames decoded"))
    return frames


def build_palette(frames, colors):
    from PIL import Image
    step = max(1, len(frames) // 240)
    mosaic = np.concatenate(frames[::step], axis=0)
    img = Image.fromarray(mosaic, "RGB").quantize(colors=colors, method=Image.Quantize.MEDIANCUT, kmeans=2,
                                                    dither=Image.Dither.NONE)
    pal = np.array(img.getpalette(), dtype=np.uint8).reshape(-1, 3)
    used = np.unique(np.asarray(img))
    pal = pal[used]
    luma = pal[:, 0] * 0.3 + pal[:, 1] * 0.59 + pal[:, 2] * 0.11
    return pal[np.argsort(luma)]


def make_lut(palette):
    """5-bit-per-channel lookup: LUT[(r>>3)<<10 | (g>>3)<<5 | (b>>3)] = nearest palette index."""
    lv = (np.arange(32) << 3) | (np.arange(32) >> 2)
    R, G, B = np.meshgrid(lv, lv, lv, indexing="ij")
    grid = np.stack([R, G, B], -1).reshape(-1, 3).astype(np.int32)
    best = np.full(len(grid), 1 << 60, dtype=np.int64)
    lut = np.zeros(len(grid), dtype=np.uint8)
    w = np.array([2, 4, 3], dtype=np.int64)               # eye is most sensitive to green
    for i, c in enumerate(palette.astype(np.int32)):
        d = (((grid - c) ** 2) * w).sum(axis=1)
        better = d < best
        best[better] = d[better]
        lut[better] = i
    return lut


def map_frame(rgb, lut, dither, n_colors):
    if dither == "bayer":
        gh, gw, _ = rgb.shape
        tile = np.tile(BAYER4, (gh // 4 + 1, gw // 4 + 1))[:gh, :gw]
        spread = 256.0 / max(n_colors, 2) * 0.8
        rgb = np.clip(rgb.astype(np.float32) + (tile * spread)[..., None], 0, 255).astype(np.uint8)
    q = rgb >> 3
    key = (q[..., 0].astype(np.int32) << 10) | (q[..., 1].astype(np.int32) << 5) | q[..., 2]
    return lut[key].reshape(-1)


# ------------------------------------------------------------------ main pipeline
def convert(source, out_path, scale=4, fps=12, colors=16, palette="auto", dither="none", fit="crop",
            start=0.0, duration=None, saturation=1.3, contrast=1.1,
            lrc_text=None, lyric_search=None, lyric_offset_ms=0, font=None,
            lyric_fg=pxv.LYRIC_FG, lyric_bg=pxv.LYRIC_BG, progress=_noop, workdir=None):
    """Returns a stats dict. `progress(stage, fraction, message)` is called along the way."""
    notes = []
    tmp = workdir or tempfile.mkdtemp(prefix="pxv_")
    cleanup = workdir is None
    try:
        title = None
        if is_url(source):
            progress("download", 0.0, "downloading video")
            src, title = download(source, tmp, progress)
        else:
            src = source
            if not os.path.exists(src):
                raise FileNotFoundError(src)
        total_s = probe_duration(src)
        clip_s = max((total_s or 0) - start, 0) if total_s else None
        if duration and clip_s:
            clip_s = min(clip_s, duration)
        elif duration:
            clip_s = duration

        # ---- lyrics (optional)
        entries = []
        if not lrc_text and lyric_search:
            progress("lyrics", 0.0, "searching LRCLIB")
            try:
                found = lyr.fetch_lrclib(lyric_search, duration_s=total_s)
                if found:
                    lrc_text = found[0]
                    notes.append("lyrics from LRCLIB: " + found[1])
                else:
                    notes.append("LRCLIB had no synced lyrics for %r" % lyric_search)
            except Exception as e:
                notes.append("lyrics lookup failed (%s); continuing without lyrics" % e)
        if lrc_text:
            entries = lyr.parse_lrc(lrc_text)
            if not entries:
                notes.append("no timestamps found in the lyrics text; expected lines like [01:23.45] words")
        strip_h = STRIP_H if entries else 0

        # ---- geometry
        area_h = SCREEN_H - strip_h
        if SCREEN_W % scale or area_h % scale:
            ok = [s for s in (1, 2, 4, 5, 8, 10) if SCREEN_W % s == 0 and area_h % s == 0]
            raise ValueError("pixel size %d does not divide the %dx%d video area; use one of %s"
                             % (scale, SCREEN_W, area_h, ok))
        gw, gh = SCREEN_W // scale, area_h // scale
        if gw * gh > 65000:
            raise ValueError("grid too large; use a bigger pixel size")

        # ---- frames
        est = int(clip_s * fps) if clip_s else None
        frames = read_frames(src, gw, gh, fps, start, duration, fit, saturation, contrast, progress, est)
        progress("palette", 0.0, "choosing colours")

        # ---- palette
        if palette in PALETTES:
            pal = np.array(PALETTES[palette], dtype=np.uint8)
        else:
            pal = build_palette(frames, int(colors))
        lut = make_lut(pal)

        # ---- lyrics bitmaps
        lyric_list = []
        if entries:
            progress("lyrics", 0.0, "drawing lyric lines")
            renderer = lyr.StripRenderer(SCREEN_W, strip_h, font=font)
            n_s = len(frames) / fps
            lyric_list = lyr.build_lyric_entries(entries, renderer, int(start * 1000), int(lyric_offset_ms),
                                                 int(n_s * 1000) + 1000)
            notes += sorted(set(renderer.warnings))
            if not lyric_list:
                strip_h = 0
                notes.append("no lyric lines fall inside the selected part of the video")

        meta = pxv.PxvMeta(gw, gh, scale, fps, SCREEN_W, SCREEN_H, strip_h, tuple(lyric_fg), tuple(lyric_bg))
        w = pxv.PxvWriter(meta, pal, lyric_list)
        for i, fr in enumerate(frames):
            w.add_frame(map_frame(fr, lut, dither, len(pal)))
            if i % 20 == 0:
                progress("encode", i / len(frames), "compressing frames")
        nbytes = w.finish(out_path)
        secs = len(frames) / fps
        return {
            "path": out_path, "bytes": nbytes, "frames": len(frames), "seconds": secs, "fps": fps,
            "grid": [gw, gh], "scale": scale, "colors": int(len(pal)),
            "lyric_lines": len(lyric_list), "title": title,
            "kb_per_sec": nbytes / 1024 / max(secs, 0.001),
            "modes": {"raw": w.mode_counts[0], "tokens": w.mode_counts[1], "same": w.mode_counts[2]},
            "fits_3mb": nbytes <= 3_000_000, "notes": notes,
        }
    finally:
        if cleanup:
            shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------------ preview
def rgb565_to_rgb(fb):
    fb = fb.astype(np.uint16)
    r, g, b = (fb >> 11) & 31, (fb >> 5) & 63, fb & 31
    return np.stack([(r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)], -1).astype(np.uint8)


def make_preview(pxv_path, mp4_path, zoom=2, progress=_noop):
    """Decode the .pxv exactly like the ESP32 does and write an MP4 of what the panel will show."""
    pf = pxv.read_pxv(pxv_path)
    m = pf.meta
    cmd = [ffmpeg_exe(), "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
           "-s", "%dx%d" % (m.screen_w, m.screen_h), "-r", str(m.fps), "-i", "-",
           "-vf", "scale=%d:%d:flags=neighbor" % (m.screen_w * zoom, m.screen_h * zoom),
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
           "-movflags", "+faststart", mp4_path]
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=err)
        li = -1
        for i, idx in enumerate(pf.frames()):
            t_ms = i * 1000 // m.fps
            while li + 1 < len(pf.lyrics) and pf.lyrics[li + 1][0] <= t_ms:
                li += 1
            proc.stdin.write(rgb565_to_rgb(pf.render_rgb565(idx, li)).tobytes())
            if i % 20 == 0:
                progress("preview", i / max(pf.frame_count, 1), "building preview")
        proc.stdin.close()
        proc.wait()
        if proc.returncode != 0:
            err.seek(0)
            raise RuntimeError("preview encode failed: " + err.read().decode("utf-8", "replace")[-300:])


# ------------------------------------------------------------------ CLI
def main():
    ap = argparse.ArgumentParser(description="Convert a video (file or URL) to a pixel video for the ESP32 player.")
    ap.add_argument("source", help="video file path or http(s) URL")
    ap.add_argument("-o", "--out", default="video.pxv")
    ap.add_argument("--scale", type=int, default=4, help="screen pixels per video pixel: 2 (fine), 4 (default), 5 (chunky)")
    ap.add_argument("--fps", type=int, default=12)
    ap.add_argument("--colors", type=int, default=16, help="palette size for --palette auto (2-256)")
    ap.add_argument("--palette", default="auto", choices=["auto"] + list(PALETTES))
    ap.add_argument("--dither", default="none", choices=["none", "bayer"])
    ap.add_argument("--fit", default="crop", choices=["crop", "pad"])
    ap.add_argument("--start", type=float, default=0.0, help="start at this many seconds")
    ap.add_argument("--duration", type=float, default=None, help="use only this many seconds")
    ap.add_argument("--saturation", type=float, default=1.3)
    ap.add_argument("--contrast", type=float, default=1.1)
    ap.add_argument("--lrc", help="synced lyrics file (.lrc)")
    ap.add_argument("--lyrics-search", help='find lyrics on LRCLIB, e.g. "Artist - Song"')
    ap.add_argument("--lyric-offset", type=int, default=0, help="shift lyrics by N ms (+ = later)")
    ap.add_argument("--font", help="TTF font for lyrics (default: bundled pixel font / Noto Sans Bengali)")
    ap.add_argument("--preview", help="also write an MP4 preview of what the display will show")
    a = ap.parse_args()

    lrc_text = None
    if a.lrc:
        with open(a.lrc, encoding="utf-8-sig") as f:
            lrc_text = f.read()

    last = {"stage": None}

    def prog(stage, frac, msg=""):
        if stage != last["stage"]:
            print("\n[%s] %s" % (stage, msg), end="", flush=True)
            last["stage"] = stage
        print("\r[%s] %3d%%  %s" % (stage, frac * 100, msg), end="", flush=True)

    st = convert(a.source, a.out, a.scale, a.fps, a.colors, a.palette, a.dither, a.fit, a.start, a.duration,
                 a.saturation, a.contrast, lrc_text, a.lyrics_search, a.lyric_offset, a.font, progress=prog)
    print()
    print("wrote %s: %d frames, %.1fs, %.0f KB (%.1f KB/s), %dx%d grid x%d, %d colours, %d lyric lines"
          % (st["path"], st["frames"], st["seconds"], st["bytes"] / 1024, st["kb_per_sec"],
             st["grid"][0], st["grid"][1], st["scale"], st["colors"], st["lyric_lines"]))
    print("frame modes:", st["modes"], "| fits in ~3 MB flash:", "yes" if st["fits_3mb"] else "NO - shorten, lower fps or use a bigger pixel size")
    for n in st["notes"]:
        print("note:", n)
    if a.preview:
        make_preview(a.out, a.preview)
        print("preview:", a.preview)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("\nerror:", e, file=sys.stderr)
        sys.exit(1)
