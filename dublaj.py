#!/usr/bin/env python3
"""Azərbaycanca dublaj: video + SRT -> dublajlı, altyazılı MP4 (Termux, Windows, Linux, Mac)."""
import asyncio, json, os, re, shutil, subprocess, sys, threading, uuid, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

PORT = 8765
RATE = 24000
WORK = Path.home() / "dublaj_work"
TERMUX = "com.termux" in os.environ.get("PREFIX", "")
DOWNLOADS = Path.home() / ("storage/downloads" if TERMUX else "Downloads")
VOICES = {"babek": "az-AZ-BabekNeural", "banu": "az-AZ-BanuNeural"}
JOBS = {}
BUSY = threading.Lock()

def run(cmd, cwd=None):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True)
    if p.returncode:
        raise RuntimeError(p.stderr.decode(errors="replace")[-600:])
    return p.stdout

def parse_srt(path):
    raw = path.read_bytes()
    enc = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
    text = raw.decode(enc).replace("\r", "")
    stamp = r"(\d+):(\d\d):(\d\d)[,.](\d{1,3})"
    cues = []
    for block in re.split(r"\n\s*\n", text):
        m = re.search(stamp + r"\s*-->\s*" + stamp + r"[^\n]*\n(.*)", block, re.S)
        if not m:
            continue
        g = m.groups()
        t = lambda i: int(g[i])*3600 + int(g[i+1])*60 + int(g[i+2]) + int(g[i+3].ljust(3, "0"))/1000
        body = " ".join(re.sub(r"<[^>]+>|\{[^}]+\}", "", g[8]).split())
        if body:
            cues.append((t(0), t(4), body))
    if not cues:
        raise ValueError("SRT faylında vaxtlı mətn tapılmadı.")
    return sorted(cues)

def synth(text, voice, out):
    import edge_tts
    for attempt in range(3):
        try:
            asyncio.run(asyncio.wait_for(edge_tts.Communicate(text, voice).save(str(out)), 60))
            return
        except Exception:
            if attempt == 2:
                raise RuntimeError("Səs alınmadı. İnterneti yoxlayın, bir az sonra təkrar edin.")
            threading.Event().wait(3 * (attempt + 1))

def pcm(path, tempo=1.0):
    return run(["ffmpeg", "-v", "error", "-i", str(path), "-af", f"atempo={tempo:.3f}",
                "-f", "s16le", "-ac", "1", "-ar", str(RATE), "-"])

def probe(path):
    info = json.loads(run(["ffprobe", "-v", "error", "-show_entries",
                           "format=duration:stream=codec_type", "-of", "json", str(path)]))
    kinds = [s.get("codec_type") for s in info.get("streams", [])]
    if "video" not in kinds:
        raise ValueError("Bu fayl video deyil.")
    return float(info["format"]["duration"]), "audio" in kinds

def srt_time(s):
    ms = round(s * 1000)
    return f"{ms//3600000:02}:{ms//60000%60:02}:{ms//1000%60:02},{ms%1000:03}"

def make(job, d, voice, subs, original):
    st = JOBS[job]
    cues = parse_srt(d / "input.srt")
    duration, has_audio = probe(d / "video")
    (d / "sub.srt").write_text("".join(
        f"{i}\n{srt_time(a)} --> {srt_time(b)}\n{t}\n\n" for i, (a, b, t) in enumerate(cues, 1)),
        encoding="utf-8")

    track = bytearray()
    for i, (start, end, text) in enumerate(cues):
        if start >= duration:
            break
        st["msg"] = f"Səsləndirilir: {i+1} / {len(cues)}"
        st["pct"] = int(80 * i / len(cues))
        mp3 = d / "line.mp3"
        synth(text, voice, mp3)
        data = pcm(mp3)
        # növbəti sətrə qədər olan boşluğa sığdır, ən çox 1.6 dəfə sürətləndir
        nxt = cues[i+1][0] if i + 1 < len(cues) else duration
        begin = max(int(start * RATE) * 2, len(track))   # səslər üst-üstə düşməsin
        slot = max(nxt - begin / (RATE * 2), 0.3)
        ratio = len(data) / (RATE * 2) / slot
        if ratio > 1.05:
            data = pcm(mp3, min(ratio, 1.6))
        track.extend(bytes(begin - len(track)))
        track.extend(data)
    (d / "dub.pcm").write_bytes(track)

    st["msg"], st["pct"] = "Video hazırlanır (uzun çəkə bilər)", 85
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", "video",
           "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", "dub.pcm"]
    if subs == "soft":
        cmd += ["-i", "sub.srt"]
    if has_audio and original > 0:
        audio = (f"[0:a]volume={original}[o];[1:a]apad[n];"
                 "[o][n]amix=inputs=2:duration=longest:normalize=0,alimiter[a]")
    else:
        audio = "[1:a]apad[a]"
    cmd += ["-filter_complex", audio, "-map", "0:v:0", "-map", "[a]"]
    if subs == "burn":
        cmd += ["-vf", "subtitles=sub.srt", "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "23", "-pix_fmt", "yuv420p"]
    else:
        cmd += ["-c:v", "copy"]
    if subs == "soft":
        cmd += ["-map", "2:s", "-c:s", "mov_text", "-metadata:s:s:0", "language=aze"]
    cmd += ["-c:a", "aac", "-b:a", "160k", "-t", f"{duration:.3f}", "out.mp4"]
    run(cmd, cwd=d)

def worker(job, d, voice, subs, original):
    st = JOBS[job]
    try:
        make(job, d, voice, subs, original)
        note = ""
        if DOWNLOADS.is_dir():
            shutil.copy(d / "out.mp4", DOWNLOADS / f"dublaj_{job}.mp4")
            note = f" Downloads qovluğunda: dublaj_{job}.mp4"
        st.update(msg="Hazırdır." + note, pct=100, done=True)
    except Exception as e:
        st.update(msg=str(e), error=True)
    finally:
        for name in ("video", "dub.pcm", "line.mp3"):
            (d / name).unlink(missing_ok=True)
        BUSY.release()

PAGE = """<!doctype html><html lang="az"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Dublaj</title>
<style>
:root{color-scheme:light dark;--bg:#eef3f2;--fg:#10262b;--box:#fff;--a:#00737a}
@media(prefers-color-scheme:dark){:root{--bg:#0d1c20;--fg:#e4f0ee;--box:#163038;--a:#3ec5bd}}
body{margin:0;background:var(--bg);color:var(--fg);font:17px/1.5 system-ui}
main{max-width:460px;margin:auto;padding:20px}
h1{font-size:30px;border-bottom:4px solid var(--a);padding-bottom:8px}
label{display:block;margin:16px 0 4px;font-weight:600}
input,select,button{box-sizing:border-box;width:100%;padding:12px;font:inherit;border-radius:8px;border:1px solid var(--a);background:var(--box);color:var(--fg)}
button{margin-top:22px;background:var(--a);color:var(--bg);font-weight:700}
button:disabled{opacity:.5}progress{width:100%;margin-top:18px;accent-color:var(--a)}
video{width:100%;margin-top:12px}a{color:var(--a)}
</style><main><h1>Azərbaycanca dublaj</h1>
<label for="v">Video</label><input id="v" type="file" accept="video/*">
<label for="s">Azərbaycanca altyazı (SRT)</label><input id="s" type="file" accept=".srt">
<label for="voice">Səs</label><select id="voice"><option value="babek">Babək (kişi)</option><option value="banu">Banu (qadın)</option></select>
<label for="subs">Altyazı</label><select id="subs"><option value="burn">Videonun üstünə yazılsın</option><option value="soft">Açıb-bağlanan (sürətli)</option><option value="none">Altyazısız</option></select>
<label for="orig">Orijinal səs</label><select id="orig"><option value="0.12">Arxada zəif qalsın</option><option value="0">Tam silinsin</option></select>
<button id="go">Dublaj et</button><progress id="bar" max="100" value="0" hidden></progress><p id="msg" role="status"></p><div id="res"></div></main>
<script>
const $=id=>document.getElementById(id);
async function api(url,opt){const r=await fetch(url,opt),j=await r.json();if(!r.ok)throw Error(j.msg);return j}
$('go').onclick=async()=>{
 const v=$('v').files[0],s=$('s').files[0];
 if(!v||!s){$('msg').textContent='Video və SRT faylını seçin.';return}
 $('go').disabled=true;$('bar').hidden=false;$('bar').value=0;$('res').textContent='';
 try{
  $('msg').textContent='Fayllar yüklənir';
  const {id}=await api('/new',{method:'POST'});
  await api(`/up?id=${id}&kind=video`,{method:'POST',body:v});
  await api(`/up?id=${id}&kind=srt`,{method:'POST',body:s});
  await api(`/start?id=${id}&voice=${$('voice').value}&subs=${$('subs').value}&orig=${$('orig').value}`,{method:'POST'});
  let j;
  do{await new Promise(r=>setTimeout(r,1500));j=await api('/status?id='+id);$('msg').textContent=j.msg;$('bar').value=j.pct}while(!j.done&&!j.error);
  if(j.done)$('res').innerHTML=`<video controls src="/file?id=${id}"></video><a download="dublaj.mp4" href="/file?id=${id}">Videonu yüklə</a>`;
 }catch(e){$('msg').textContent=e.message}
 $('go').disabled=false}
</script></html>"""

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, kind="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def query(self):
        u = urlparse(self.path)
        return u.path, {k: v[0] for k, v in parse_qs(u.query).items()}

    def do_GET(self):
        path, q = self.query()
        job = q.get("id", "")
        if path == "/":
            return self.send(200, PAGE.encode(), "text/html; charset=utf-8")
        if path == "/status" and job in JOBS:
            return self.send(200, JOBS[job])
        out = WORK / job / "out.mp4"
        if path == "/file" and job in JOBS and out.exists():
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(out.stat().st_size))
            self.end_headers()
            with out.open("rb") as f:
                shutil.copyfileobj(f, self.wfile)
            return
        self.send(404, {"msg": "Tapılmadı"})

    def do_POST(self):
        path, q = self.query()
        # başqa saytlardan gələn sorğuları rədd et
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            return self.send(403, {"msg": "İcazə yoxdur"})
        if path == "/new":
            job = uuid.uuid4().hex[:8]
            (WORK / job).mkdir(parents=True)
            JOBS[job] = {"msg": "Gözləyir", "pct": 0}
            return self.send(200, {"id": job})
        job = q.get("id", "")
        if job not in JOBS:
            return self.send(404, {"msg": "Səhifəni yeniləyin."})
        d = WORK / job
        if path == "/up":
            name = {"video": "video", "srt": "input.srt"}.get(q.get("kind"))
            if not name:
                return self.send(400, {"msg": "Yanlış fayl"})
            left = int(self.headers.get("Content-Length", 0))
            with (d / name).open("wb") as f:
                while left > 0:
                    chunk = self.rfile.read(min(left, 1 << 20))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            return self.send(200, {"ok": True})
        if path == "/start":
            if not BUSY.acquire(blocking=False):
                return self.send(409, {"msg": "Başqa video hazırlanır, gözləyin."})
            args = (job, d, VOICES.get(q.get("voice"), VOICES["babek"]),
                    q.get("subs", "burn"), 0.12 if q.get("orig") != "0" else 0.0)
            threading.Thread(target=worker, args=args, daemon=True).start()
            return self.send(200, {"ok": True})
        self.send(404, {"msg": "Tapılmadı"})

if __name__ == "__main__":
    # Windows konsolunda "ə" hərfi xəta verməsin
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            how = ("pkg install ffmpeg" if TERMUX else "winget install Gyan.FFmpeg" if os.name == "nt"
                   else "brew install ffmpeg" if sys.platform == "darwin" else "sudo apt install ffmpeg")
            sys.exit("FFmpeg yoxdur: " + how)
    try:
        import edge_tts  # noqa: F401
    except ImportError:
        sys.exit("edge-tts yoxdur: pip install edge-tts")
    WORK.mkdir(exist_ok=True)
    print(f"Brauzerdə açın: http://127.0.0.1:{PORT}")
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    if not TERMUX:
        webbrowser.open(f"http://127.0.0.1:{PORT}")
    server.serve_forever()
