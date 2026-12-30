#!/usr/bin/env python3
"""
app.py - local web page: upload a video (or paste a URL) -> pixel version -> preview -> send to the ESP32.

    python app.py            # then open http://127.0.0.1:5000  (it tries to open your browser itself)
"""
import argparse
import os
import re
import shutil
import tempfile
import threading
import time
import traceback
import uuid
import webbrowser

from flask import Flask, abort, jsonify, request, send_file, send_from_directory

import convert
import pxv

HERE = os.path.dirname(os.path.abspath(__file__))
JOBS_DIR = os.path.join(tempfile.gettempdir(), "pixel_player_jobs")
os.makedirs(JOBS_DIR, exist_ok=True)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 ** 3

JOBS = {}
RUN_LOCK = threading.Lock()          # one conversion at a time keeps the PC responsive

# overall progress window of each stage (percent)
STAGES = {"download": (0, 15), "frames": (15, 50), "palette": (50, 54), "lyrics": (54, 60),
          "encode": (60, 85), "preview": (85, 99)}


def _hex_rgb(s, default):
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", (s or "").strip())
    if not m:
        return default
    v = m.group(1)
    return tuple(int(v[i:i + 2], 16) for i in (0, 2, 4))


def _num(form, key, default, cast=float, lo=None, hi=None):
    raw = (form.get(key) or "").strip()
    if raw == "":
        return default
    v = cast(raw)
    if lo is not None:
        v = max(lo, v)
    if hi is not None:
        v = min(hi, v)
    return v


def _run_job(jid, params):
    job = JOBS[jid]
    jdir = job["dir"]

    def progress(stage, frac, msg=""):
        lo, hi = STAGES.get(stage, (0, 99))
        job["progress"] = max(job["progress"], lo + (hi - lo) * max(0.0, min(frac, 1.0)))
        job["stage"] = stage
        job["message"] = msg

    try:
        with RUN_LOCK:
            job["state"] = "running"
            out = os.path.join(jdir, "video.pxv")
            stats = convert.convert(params.pop("source"), out, progress=progress, workdir=os.path.join(jdir, "work"),
                                    **params)
            progress("preview", 0.0, "building preview")
            convert.make_preview(out, os.path.join(jdir, "preview.mp4"),
                                 progress=lambda s, f, m="": progress("preview", f, m))
            shutil.rmtree(os.path.join(jdir, "work"), ignore_errors=True)
        job.update(state="done", progress=100, stage="done", message="done", stats=stats, pxv=out)
    except Exception as e:                                 # shown to the user, details to the console
        traceback.print_exc()
        job.update(state="error", error=str(e) or e.__class__.__name__)


@app.get("/")
def index():
    return PAGE


@app.get("/fonts/<path:name>")
def fonts(name):
    return send_from_directory(os.path.join(HERE, "fonts"), name)


@app.post("/api/convert")
def api_convert():
    f = request.form
    jid = uuid.uuid4().hex[:10]
    jdir = os.path.join(JOBS_DIR, jid)
    os.makedirs(os.path.join(jdir, "work"), exist_ok=True)

    url = (f.get("url") or "").strip()
    up = request.files.get("video")
    if up and up.filename:
        ext = re.sub(r"[^a-z0-9]", "", os.path.splitext(up.filename)[1].lower())[:5] or "mp4"
        source = os.path.join(jdir, "work", "upload." + ext)
        up.save(source)
    elif url:
        if not convert.is_url(url):
            return jsonify(error="That does not look like a web address (it should start with http:// or https://)"), 400
        source = url
    else:
        return jsonify(error="Choose a video file or paste a link first."), 400

    lrc_text = None
    lf = request.files.get("lrc_file")
    if lf and lf.filename:
        lrc_text = lf.read().decode("utf-8-sig", "replace")
    elif (f.get("lrc_text") or "").strip():
        lrc_text = f.get("lrc_text")

    try:
        scale = int(_num(f, "scale", 4, int, 1, 10))
        params = dict(
            source=source, scale=scale,
            fps=_num(f, "fps", 12, int, 4, 30),
            colors=_num(f, "colors", 16, int, 2, 256),
            palette=f.get("palette") if f.get("palette") in ("auto", "pico8", "gameboy") else "auto",
            dither=f.get("dither") if f.get("dither") in ("none", "bayer") else "none",
            fit=f.get("fit") if f.get("fit") in ("crop", "pad") else "crop",
            start=_num(f, "start", 0.0, float, 0.0),
            duration=_num(f, "duration", None, float, 0.5),
            lrc_text=lrc_text,
            lyric_search=(f.get("lyric_search") or "").strip() or None,
            lyric_offset_ms=_num(f, "lyric_offset", 0, int, -60000, 60000),
            lyric_fg=_hex_rgb(f.get("lyric_fg"), pxv.LYRIC_FG),
            lyric_bg=_hex_rgb(f.get("lyric_bg"), pxv.LYRIC_BG),
        )
    except ValueError:
        return jsonify(error="One of the numbers in the settings is not valid."), 400

    JOBS[jid] = dict(id=jid, dir=jdir, state="queued", progress=0, stage="queued", message="waiting", created=time.time())
    threading.Thread(target=_run_job, args=(jid, params), daemon=True).start()
    return jsonify(job=jid)


@app.get("/api/job/<jid>")
def api_job(jid):
    job = JOBS.get(jid)
    if not job:
        abort(404)
    out = {k: job.get(k) for k in ("state", "progress", "stage", "message", "error", "stats")}
    return jsonify(out)


@app.get("/api/job/<jid>/preview.mp4")
def api_preview(jid):
    job = JOBS.get(jid)
    if not job or job["state"] != "done":
        abort(404)
    return send_file(os.path.join(job["dir"], "preview.mp4"), mimetype="video/mp4", conditional=True)


@app.get("/api/job/<jid>/video.pxv")
def api_download(jid):
    job = JOBS.get(jid)
    if not job or job["state"] != "done":
        abort(404)
    return send_file(job["pxv"], mimetype="application/octet-stream", as_attachment=True, download_name="video.pxv")


def _valid_host(h):
    return bool(re.fullmatch(r"[A-Za-z0-9.\-]+(:\d{1,5})?", h or ""))


@app.get("/api/ping")
def api_ping():
    import requests
    host = request.args.get("host", "").strip()
    if not _valid_host(host):
        return jsonify(ok=False, message="Type the player's address, e.g. 192.168.1.50 or pixelplayer.local"), 400
    try:
        s = requests.Session()
        s.trust_env = False                                # LAN device: never go through a proxy
        r = s.get("http://%s/status" % host, timeout=4)
        return jsonify(ok=r.status_code == 200, status=r.json())
    except Exception as e:
        return jsonify(ok=False, message="Could not reach %s (%s)" % (host, e.__class__.__name__))


@app.post("/api/send/<jid>")
def api_send(jid):
    import requests
    job = JOBS.get(jid)
    if not job or job["state"] != "done":
        abort(404)
    host = ((request.get_json(silent=True) or {}).get("host") or "").strip()
    if not _valid_host(host):
        return jsonify(ok=False, message="Type the player's address, e.g. 192.168.1.50 or pixelplayer.local"), 400
    try:
        s = requests.Session()
        s.trust_env = False
        with open(job["pxv"], "rb") as fh:
            r = s.post("http://%s/upload" % host, files={"file": ("video.pxv", fh, "application/octet-stream")},
                       timeout=(6, 300))
        if r.status_code == 200:
            return jsonify(ok=True, message="Sent! Press the BOOT button on the board to play.")
        return jsonify(ok=False, message="Player said: %s" % r.text[:200])
    except Exception as e:
        return jsonify(ok=False, message="Could not send to %s (%s). Is the board on the same WiFi?" % (host, e.__class__.__name__))


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pixel Player converter</title>
<style>
@font-face{font-family:"PS2P";src:url(/fonts/PressStart2P-Regular.ttf)}
:root{--bg:#0d0d18;--card:#17172a;--line:#2a2a47;--ink:#eceaf5;--dim:#9a98b5;--accent:#ffde59;--ok:#6be08a;--bad:#ff7b7b}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:760px;margin:0 auto;padding:24px 16px 80px}
h1{font:20px/1.4 "PS2P",monospace;color:var(--accent);margin:8px 0 4px;letter-spacing:1px}
.sub{color:var(--dim);margin:0 0 20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin:14px 0}
h2{font:12px/1.4 "PS2P",monospace;margin:0 0 12px;color:var(--ink)}
label{display:block;font-size:14px;color:var(--dim);margin:10px 0 4px}
input[type=text],input[type=number],select,textarea{width:100%;background:#0f0f1f;color:var(--ink);border:1px solid var(--line);
 border-radius:8px;padding:9px 10px;font:inherit}
textarea{min-height:90px;font-family:ui-monospace,Consolas,monospace;font-size:13px}
input[type=file]{color:var(--dim);max-width:100%}
.row{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.tabs{display:flex;gap:8px;margin-bottom:6px}
.tab{background:#0f0f1f;color:var(--dim);border:1px solid var(--line);border-radius:8px;padding:7px 14px;cursor:pointer;font:inherit}
.tab.on{color:#111;background:var(--accent);border-color:var(--accent);font-weight:600}
button.go,button.act{background:var(--accent);color:#111;border:0;border-radius:10px;padding:12px 20px;font:600 16px system-ui;cursor:pointer}
button.act{padding:9px 14px;font-size:15px}
button:disabled{opacity:.5;cursor:default}
a.act{display:inline-block;background:#0f0f1f;color:var(--ink);border:1px solid var(--line);border-radius:10px;padding:9px 14px;text-decoration:none}
.bar{height:12px;background:#0f0f1f;border-radius:6px;overflow:hidden;border:1px solid var(--line)}
.bar>i{display:block;height:100%;width:0;background:var(--accent);transition:width .25s}
.msg{color:var(--dim);font-size:14px;margin-top:6px;min-height:1.3em}
.err{color:var(--bad)} .ok{color:var(--ok)}
video{width:100%;max-width:640px;image-rendering:pixelated;background:#000;border-radius:8px;display:block}
.stats{color:var(--dim);font-size:14px;margin:10px 0}
details{margin-top:10px} summary{cursor:pointer;color:var(--dim)}
.hint{font-size:13px;color:var(--dim)}
</style></head><body><main>
<h1>PIXEL PLAYER</h1>
<p class="sub">Turn any video into a tiny pixel video (with lyrics) for your ESP32 display.</p>

<form id="f">
<div class="card"><h2>1 &middot; Video</h2>
 <div class="tabs"><button type="button" class="tab on" data-t="file">Upload a file</button>
 <button type="button" class="tab" data-t="url">Paste a link</button></div>
 <div id="t-file"><input type="file" name="video" id="video" accept="video/*,.mkv,.mov,.webm"></div>
 <div id="t-url" hidden><input type="text" name="url" id="url" placeholder="https://www.youtube.com/watch?v=...  (or a direct .mp4 link)"></div>
 <div class="row"><div><label>Start at (seconds)</label><input type="number" name="start" min="0" step="0.5" placeholder="0"></div>
 <div><label>Use only (seconds)</label><input type="number" name="duration" min="1" step="0.5" placeholder="whole video"></div></div>
</div>

<div class="card"><h2>2 &middot; Lyrics <span class="hint">(optional)</span></h2>
 <label>Paste synced lyrics (LRC) &mdash; lines like <code>[01:23.45] words</code></label>
 <textarea name="lrc_text" placeholder="[00:12.30] First line of the song&#10;[00:16.80] Second line..."></textarea>
 <div class="row"><div><label>&hellip;or upload an .lrc file</label><input type="file" name="lrc_file" accept=".lrc,.txt"></div>
 <div><label>&hellip;or search LRCLIB</label><input type="text" name="lyric_search" placeholder="Artist - Song title"></div></div>
 <details><summary>Lyric style</summary><div class="row">
  <div><label>Shift lyrics (ms, + = later)</label><input type="number" name="lyric_offset" step="100" placeholder="0"></div>
  <div><label>Text colour</label><input type="color" name="lyric_fg" value="#ffde59"></div>
  <div><label>Background</label><input type="color" name="lyric_bg" value="#0c0c18"></div></div></details>
</div>

<div class="card"><h2>3 &middot; Look</h2>
 <div class="row">
  <div><label>Pixel size</label><select name="scale"><option value="5">Chunky (64 px wide)</option><option value="4" selected>Normal (80 px wide)</option><option value="2">Fine (160 px wide)</option></select></div>
  <div><label>Colours</label><select name="colors"><option>4</option><option>8</option><option selected>16</option><option>32</option><option>64</option></select></div>
  <div><label>Palette</label><select name="palette"><option value="auto">From the video</option><option value="pico8">PICO-8 (retro)</option><option value="gameboy">Game Boy (4 greens)</option></select></div>
  <div><label>Frames per second</label><select name="fps"><option>8</option><option>10</option><option selected>12</option><option>15</option><option>20</option></select></div>
 </div>
 <details><summary>More</summary><div class="row">
  <div><label>Dither</label><select name="dither"><option value="none">Off (smaller file)</option><option value="bayer">Retro dots</option></select></div>
  <div><label>If not 16:9</label><select name="fit"><option value="crop">Crop to fill</option><option value="pad">Black bars</option></select></div></div></details>
</div>

<button class="go" id="go" type="submit">Convert</button>
</form>

<div class="card" id="prog" hidden><div class="bar"><i id="bar"></i></div><div class="msg" id="pmsg"></div></div>

<div class="card" id="res" hidden><h2>Result</h2>
 <video id="pv" controls loop muted playsinline></video>
 <div class="stats" id="stats"></div>
 <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center">
  <a class="act" id="dl" href="#">Download .pxv</a></div>
 <label>Send straight to the player (same WiFi)</label>
 <div style="display:flex;gap:10px;flex-wrap:wrap">
  <input type="text" id="host" style="flex:1;min-width:200px" placeholder="pixelplayer.local or 192.168.x.x">
  <button class="act" id="send" type="button">Send to player</button></div>
 <div class="msg" id="smsg"></div>
 <p class="hint">The board shows its address on screen. If it is in hotspot mode, join the WiFi named PixelPlayer first and use 192.168.4.1.</p>
</div>
</main>
<script>
const $=id=>document.getElementById(id);
let job=null, tab='file';
document.querySelectorAll('.tab').forEach(b=>b.onclick=()=>{tab=b.dataset.t;
 document.querySelectorAll('.tab').forEach(x=>x.classList.toggle('on',x===b));
 $('t-file').hidden=tab!=='file';$('t-url').hidden=tab!=='url'});
try{$('host').value=localStorage.getItem('pp_host')||'pixelplayer.local'}catch(e){$('host').value='pixelplayer.local'}

$('f').onsubmit=async e=>{e.preventDefault();
 const fd=new FormData($('f'));
 if(tab==='file'){fd.delete('url')}else{fd.delete('video')}
 $('go').disabled=true;$('res').hidden=true;$('prog').hidden=false;$('bar').style.width='2%';
 $('pmsg').className='msg';$('pmsg').textContent='uploading...';
 let r;try{r=await fetch('/api/convert',{method:'POST',body:fd})}catch(err){fail('Could not reach the converter.');return}
 const j=await r.json();if(!r.ok){fail(j.error||'Something went wrong');return}
 job=j.job;poll()};

function fail(m){$('pmsg').className='msg err';$('pmsg').textContent=m;$('go').disabled=false}

async function poll(){
 const r=await fetch('/api/job/'+job);const j=await r.json();
 $('bar').style.width=Math.max(2,j.progress||0)+'%';
 $('pmsg').textContent=(j.message||j.stage||'')+(j.progress?' ('+Math.round(j.progress)+'%)':'');
 if(j.state==='error'){fail(j.error);return}
 if(j.state==='done'){done(j.stats);return}
 setTimeout(poll,500)}

function done(s){
 $('go').disabled=false;$('prog').hidden=true;$('res').hidden=false;
 $('pv').src='/api/job/'+job+'/preview.mp4?'+Date.now();$('pv').play().catch(()=>{});
 $('dl').href='/api/job/'+job+'/video.pxv';
 const kb=Math.round(s.bytes/1024), fit=s.fits_3mb;
 let t=s.frames+' frames &middot; '+s.seconds.toFixed(1)+' s &middot; '+s.grid[0]+'&times;'+s.grid[1]+' pixels &middot; '+s.colors+' colours &middot; <b>'+kb+' KB</b> ('+s.kb_per_sec.toFixed(1)+' KB/s)';
 t+=fit?' &middot; <span class="ok">fits in the board (about 3 MB)</span>':' &middot; <span class="err">too big for the board &mdash; shorten it, use fewer colours/fps, or a chunkier pixel size</span>';
 if(s.lyric_lines)t+='<br>'+s.lyric_lines+' lyric lines';
 if(s.notes&&s.notes.length)t+='<br>'+s.notes.map(n=>'&bull; '+n.replace(/</g,'&lt;')).join('<br>');
 $('stats').innerHTML=t;$('smsg').textContent='';}

$('send').onclick=async()=>{const host=$('host').value.trim();
 try{localStorage.setItem('pp_host',host)}catch(e){}
 $('send').disabled=true;$('smsg').className='msg';$('smsg').textContent='sending... (a few seconds per MB)';
 try{const r=await fetch('/api/send/'+job,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({host})});
  const j=await r.json();$('smsg').className='msg '+(j.ok?'ok':'err');$('smsg').textContent=j.message}
 catch(e){$('smsg').className='msg err';$('smsg').textContent='Could not reach the converter.'}
 $('send').disabled=false};
</script></body></html>"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    url = "http://127.0.0.1:%d" % a.port
    print("Pixel Player converter running at", url, "(Ctrl+C to stop)")
    if not a.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=a.port, threaded=True)


if __name__ == "__main__":
    main()
