#!/usr/bin/env python3
# /// script
# requires-python = ">=3.9"
# dependencies = ["qrcode"]
# ///
"""
babymon.py - baby monitor: Mac (camera + mic) -> HLS -> Safari on iPhone.

Mac:    brew install ffmpeg cloudflared
        uv run babymon.py
iPhone: scan the QR code printed in the terminal, tap "Start".

Settings via environment variables:
  VIDEO=0     avfoundation video device index, "none" = audio only
  AUDIO=0     avfoundation audio device index
  FPS=5       frames per second sent to the phone
  WIDTH=640   picture width sent to the phone
  VKBPS=200   video bitrate cap, kbit/s
  GAIN=3      microphone gain (multiplier)
  MOTION=1.5  motion alert: percent of the frame that must change; 0 = off
  TUNNEL=1    0 = do not start cloudflared, local network only
  PORT=8080
List devices:  ffmpeg -f avfoundation -list_devices true -i ""
"""
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("PORT", "8080"))
VIDEO = os.environ.get("VIDEO", "0")
AUDIO = os.environ.get("AUDIO", "0")
FPS = int(os.environ.get("FPS", "5"))
WIDTH = int(os.environ.get("WIDTH", "640"))
VKBPS = int(os.environ.get("VKBPS", "200"))
GAIN = os.environ.get("GAIN", "3")
MOTION = float(os.environ.get("MOTION", "1.5"))
TUNNEL = os.environ.get("TUNNEL", "1") != "0"
# Raw ffmpeg input override (for testing / non-standard capture setups).
RAW_INPUT = os.environ.get("BABYMON_INPUT")

SEG = 2  # seconds per HLS segment; Safari buffers ~3 segments before playing
OUT = Path(tempfile.gettempdir()) / "babymon"
TOKEN_FILE = Path.home() / ".babymon_token"
ALLOWED = re.compile(r"^(stream\.m3u8|seg\d+\.ts)$")
MIME = {".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t"}

MOT_W, MOT_H = 48, 27   # tiny grayscale copy of the picture used for motion detection
MOT_PIXEL = 15          # how much one cell must change (0-255) to count as changed
motion = {"ts": 0.0, "level": 0.0}  # time of the last motion, last measured level in %

stop = threading.Event()
procs = {}  # name -> running child process


def get_token():
    # Stable token, so it does not change between runs.
    if TOKEN_FILE.exists():
        t = TOKEN_FILE.read_text().strip()
        if t:
            return t
    t = secrets.token_urlsafe(12)
    TOKEN_FILE.write_text(t)
    TOKEN_FILE.chmod(0o600)
    return t


def ffmpeg_cmd():
    audio_only = VIDEO == "none"
    if RAW_INPUT:
        inp = RAW_INPUT.split()
    elif audio_only:
        inp = ["-f", "avfoundation", "-i", f":{AUDIO}"]
    else:
        inp = ["-f", "avfoundation", "-framerate", "30", "-pixel_format", "uyvy422",
               "-video_size", "1280x720", "-i", f"{VIDEO}:{AUDIO}"]
    detect = MOTION > 0 and not audio_only
    tail = []
    if audio_only:
        video = ["-map", "0:a", "-vn"]
    else:
        gop = str(FPS * SEG)  # exactly one keyframe at the start of every segment
        main = f"fps={FPS},scale={WIDTH}:-2,format=yuv420p[vout]"
        if detect:
            graph = (f"[0:v]split=2[m][d];[m]{main};"
                     f"[d]fps=2,scale={MOT_W}:{MOT_H},format=gray[mot]")
            tail = ["-map", "[mot]", "-f", "rawvideo", "pipe:1"]
        else:
            graph = f"[0:v]{main}"
        video = ["-filter_complex", graph, "-map", "[vout]", "-map", "0:a",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
                 "-maxrate", f"{VKBPS}k", "-bufsize", f"{VKBPS * 2}k",
                 "-g", gop, "-keyint_min", gop, "-sc_threshold", "0"]
    return (["ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin"] + inp + video + [
        # aresample fills gaps in the microphone timestamps so the player never starves
        "-af", f"aresample=async=1:first_pts=0,volume={GAIN}",
        "-c:a", "aac", "-b:a", "48k", "-ar", "44100", "-ac", "1",
        "-f", "hls", "-hls_time", str(SEG), "-hls_list_size", "6",
        "-hls_flags", "delete_segments+independent_segments+temp_file",
        # Segment numbers only grow across restarts, so the player never sees a rewind.
        "-start_number", str(int(time.time())),
        "-hls_segment_filename", str(OUT / "seg%d.ts"),
        str(OUT / "stream.m3u8"),
    ] + tail)


def motion_loop(pipe):
    """Compare consecutive tiny frames coming from ffmpeg; record when the picture changes."""
    size, prev, seen, last_print = MOT_W * MOT_H, None, 0, 0.0
    while True:
        cur = pipe.read(size)
        if len(cur) < size:
            return
        seen += 1
        if prev is not None and seen > 10:  # skip the first 5 s: camera exposure settles
            changed = sum(1 for a, b in zip(cur, prev) if abs(a - b) > MOT_PIXEL)
            level = motion["level"] = round(100.0 * changed / size, 1)
            if level >= MOTION:
                now = motion["ts"] = time.time()
                if now - last_print > 5:
                    last_print = now
                    print(f"[motion] {time.strftime('%H:%M:%S')}  {level}% of the frame changed",
                          flush=True)
        prev = cur


def capture_loop():
    """Run ffmpeg forever; restart it if it dies."""
    while not stop.is_set():
        shutil.rmtree(OUT, ignore_errors=True)
        OUT.mkdir(parents=True, exist_ok=True)
        cmd = ffmpeg_cmd()
        detect = cmd[-1] == "pipe:1"
        p = procs["ffmpeg"] = subprocess.Popen(
            cmd, stdout=subprocess.PIPE if detect else subprocess.DEVNULL)
        if detect:
            threading.Thread(target=motion_loop, args=(p.stdout,), daemon=True).start()
        code = p.wait()
        if stop.is_set():
            break
        print(f"[babymon] ffmpeg exited ({code}), restarting in 2 s", flush=True)
        time.sleep(2)


def qr_lines(url):
    """QR code as terminal lines: two modules per character row, fixed black on white."""
    import qrcode
    q = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_L)
    q.add_data(url)
    q.make(fit=True)
    m = q.get_matrix()  # True = dark module, border included
    if len(m) % 2:
        m.append([False] * len(m[0]))
    lines = []
    for y in range(0, len(m), 2):
        row = "".join(f"\033[38;5;{16 if top else 231};48;5;{16 if bot else 231}m▀"
                      for top, bot in zip(m[y], m[y + 1]))
        lines.append(row + "\033[0m")
    return lines


def announce(url, title):
    print(f"\n  {title}\n  {url}\n")
    try:
        for line in qr_lines(url):
            print("  " + line)
    except ImportError:
        print("  (no QR code: start with `uv run babymon.py`, or pip install qrcode)")
    print(flush=True)


def report_when_live(host):
    """Quick-tunnel names can take minutes to appear in DNS; say when the link starts working.

    Asked over DNS-over-HTTPS so the answer does not depend on the local network's resolver.
    """
    import json
    import urllib.request
    t0 = time.time()
    while time.time() - t0 < 1800 and not stop.is_set():
        try:
            req = urllib.request.Request(
                f"https://cloudflare-dns.com/dns-query?name={host}&type=A",
                headers={"accept": "application/dns-json"})
            with urllib.request.urlopen(req, timeout=5) as r:
                if json.load(r).get("Answer"):
                    print(f"\a[babymon] {time.strftime('%H:%M:%S')}  THE LINK IS LIVE NOW "
                          f"(took {int(time.time() - t0)} s) - open it on the phone", flush=True)
                    return
        except Exception:
            pass
        time.sleep(10)
    if not stop.is_set():
        print("[babymon] the link is still not in DNS after 30 min - restart the script",
              flush=True)


def tunnel_loop(token):
    """Run cloudflared forever; print the public link + QR each time it gets one."""
    while not stop.is_set():
        p = procs["cloudflared"] = subprocess.Popen(
            ["cloudflared", "tunnel", "--no-autoupdate", "--url", f"http://localhost:{PORT}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        announced = False
        for line in p.stderr:  # also drains the pipe for the lifetime of the tunnel
            m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", line)
            if m and not announced:
                announced = True
                announce(f"{m.group(0)}/{token}/",
                         "Link for the phone (may need SEVERAL MINUTES before it works):")
                threading.Thread(target=report_when_live, args=(m.group(0).split("//")[1],),
                                 daemon=True).start()
        p.wait()
        if stop.is_set():
            break
        print("[babymon] cloudflared exited, restarting in 5 s - THE LINK WILL CHANGE",
              flush=True)
        time.sleep(5)


PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>Baby monitor</title>
<style>
  html, body { margin: 0; height: 100%; background: #000; color: #ccc;
               font: 16px -apple-system, sans-serif; }
  video, canvas { position: fixed; inset: 0; width: 100%; height: 100%;
                  object-fit: contain; background: #000; }
  canvas { display: none; }
  #bar { position: fixed; left: 0; right: 0; top: 0; padding: 10px 14px;
         padding-top: max(10px, env(safe-area-inset-top));
         background: rgba(0,0,0,.55); font-variant-numeric: tabular-nums; }
  #bar.ok { color: #6c6; } #bar.warn { color: #fc3; }
  #bar.bad { color: #fff; background: #b00; }
  #mot { position: fixed; right: 12px; bottom: max(12px, env(safe-area-inset-bottom));
         padding: 10px 14px; font-size: 15px; border-radius: 10px; border: 0;
         background: rgba(60,60,60,.8); color: #fff; }
  #start { position: fixed; inset: 0; margin: auto; width: 220px; height: 80px;
           font-size: 24px; border-radius: 16px; border: 0; background: #2a6; color: #fff; }
</style></head><body>
<video id="v" playsinline></video>
<canvas id="snap"></canvas>
<div id="bar">Not started</div>
<button id="mot"></button>
<button id="start">Start</button>
<script>
const BUFFERING_AFTER = 3000;   // ms without progress -> show "buffering" (player retries itself)
const RELOAD_AFTER    = 12000;  // ms without progress -> reconnect from scratch
const RETRY_EVERY     = 10000;  // ms between reconnect attempts
const ALARM_AFTER     = 30000;  // ms without progress -> sound the alarm
const CHIME_EVERY     = 5000;   // ms between motion signals while motion continues

const v = document.getElementById('v'), bar = document.getElementById('bar');
const snap = document.getElementById('snap'), ctx = snap.getContext('2d');
const motBtn = document.getElementById('mot');
let lastT = null, lastAdvance = 0, lastReload = 0, alarm = null, lost = 0, haveSnap = false;
let chime = null, lastChime = 0, motionAge = null, motionOn = true;
try { motionOn = localStorage.getItem('motion') !== 'off'; } catch (_) {}

function showMot() { motBtn.textContent = 'Motion signal: ' + (motionOn ? 'ON' : 'OFF'); }
showMot();
motBtn.onclick = () => {
  motionOn = !motionOn; showMot();
  try { localStorage.setItem('motion', motionOn ? 'on' : 'off'); } catch (_) {}
};

function toneUrl(parts) {       // parts: [[frequency Hz or 0 for silence, seconds], ...] -> WAV
  const sr = 8000, n = Math.round(sr * parts.reduce((a, p) => a + p[1], 0));
  const buf = new ArrayBuffer(44 + n * 2), d = new DataView(buf);
  const w = (o, s) => { for (let i = 0; i < s.length; i++) d.setUint8(o + i, s.charCodeAt(i)); };
  w(0, 'RIFF'); d.setUint32(4, 36 + n * 2, true); w(8, 'WAVEfmt ');
  d.setUint32(16, 16, true); d.setUint16(20, 1, true); d.setUint16(22, 1, true);
  d.setUint32(24, sr, true); d.setUint32(28, sr * 2, true);
  d.setUint16(32, 2, true); d.setUint16(34, 16, true);
  w(36, 'data'); d.setUint32(40, n * 2, true);
  let i = 0;
  for (const [f, sec] of parts)
    for (let k = 0; k < Math.round(sr * sec) && i < n; k++, i++)
      d.setInt16(44 + i * 2, (f ? Math.sin(2 * Math.PI * f * i / sr) * 0.9 : 0) * 32767, true);
  return URL.createObjectURL(new Blob([buf], { type: 'audio/wav' }));
}

function snapshot() {           // remember the last good frame
  if (!v.videoWidth) return;
  if (snap.width !== v.videoWidth) { snap.width = v.videoWidth; snap.height = v.videoHeight; }
  try { ctx.drawImage(v, 0, 0); haveSnap = true; } catch (_) {}
}

function load() {
  if (haveSnap) snap.style.display = 'block';   // keep the last frame on screen meanwhile
  lastReload = Date.now();
  lastT = null;                 // re-baseline; a reload alone is not "progress"
  v.src = 'stream.m3u8?t=' + lastReload;
  v.load();
  v.play().catch(() => {});
}

function buffered() {
  const t = v.currentTime;
  for (let i = 0; i < v.buffered.length; i++)
    if (v.buffered.start(i) <= t + 0.1 && t <= v.buffered.end(i)) return v.buffered.end(i) - t;
  return 0;
}

function pollMotion() {         // tiny request, independent of the video stream
  fetch('status?t=' + Date.now(), { cache: 'no-store' })
    .then(r => r.json()).then(s => { motionAge = s.motion_age; }).catch(() => {});
}

function tick() {
  const now = Date.now(), t = v.currentTime;
  pollMotion();
  const moving = motionOn && motionAge !== null && motionAge < 3;
  if (moving && now - lastChime > CHIME_EVERY) {
    lastChime = now; chime.currentTime = 0; chime.play().catch(() => {});
  }
  if (lastT === null) {
    if (t > 0 && v.readyState >= 2) lastT = t;
  } else if (Math.abs(t - lastT) > 0.05) {
    lastT = t; lastAdvance = now;
  }
  const stall = now - lastAdvance, sec = Math.round(stall / 1000);

  if (stall < BUFFERING_AFTER) {
    if (!alarm.paused) { alarm.pause(); alarm.currentTime = 0; }
    snap.style.display = 'none';
    snapshot();
    bar.className = moving ? 'warn' : 'ok';
    bar.textContent = (moving ? 'MOTION  ' : 'Live  ') + new Date().toLocaleTimeString() +
                      '   buffer ' + buffered().toFixed(0) + ' s' +
                      (lost ? '   reconnects: ' + lost : '');
    return;
  }
  if (v.paused) v.play().catch(() => {});
  if (stall > RELOAD_AFTER && now - lastReload > RETRY_EVERY) { lost++; load(); }
  if (stall > ALARM_AFTER && alarm.paused) alarm.play().catch(() => {});
  if (stall > ALARM_AFTER)       { bar.className = 'bad';  bar.textContent = 'NO SIGNAL for ' + sec + ' s'; }
  else if (stall > RELOAD_AFTER) { bar.className = 'warn'; bar.textContent = 'Reconnecting, ' + sec + ' s without signal'; }
  else                           { bar.className = 'warn'; bar.textContent = 'Buffering, ' + sec + ' s'; }
}

document.getElementById('start').onclick = async (e) => {
  e.target.remove();
  // Unlock the alarm element inside the user gesture so it may play later on its own.
  alarm = new Audio(toneUrl([[880, 0.6], [0, 0.4]])); alarm.loop = true;
  chime = new Audio(toneUrl([[1320, 0.12], [0, 0.08], [1320, 0.12], [0, 0.1]]));
  for (const a of [alarm, chime]) {
    a.muted = true;
    try { await a.play(); } catch (_) {}
    a.pause(); a.currentTime = 0; a.muted = false;
  }
  lastAdvance = Date.now();
  load();
  setInterval(tick, 1000);
  const lock = () => navigator.wakeLock && navigator.wakeLock.request('screen').catch(() => {});
  lock();
  document.addEventListener('visibilitychange', () => { if (!document.hidden) lock(); });
};
</script></body></html>
""".encode()


class Handler(BaseHTTPRequestHandler):
    token = ""

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        parts = path.strip("/").split("/")
        if len(parts) > 2 or not secrets.compare_digest(parts[0], self.token):
            return self.send_error(404)
        if len(parts) == 1 and not path.endswith("/"):
            # /TOKEN -> /TOKEN/ so relative URLs resolve inside the token "folder"
            self.send_response(302)
            self.send_header("Location", f"/{self.token}/")
            self.end_headers()
            return
        name = parts[1] if len(parts) == 2 and parts[1] else "index.html"
        if name == "index.html":
            return self.reply(PAGE, "text/html; charset=utf-8")
        if name == "status":
            age = round(time.time() - motion["ts"], 1) if motion["ts"] else None
            body = '{"motion_age": %s, "level": %s}' % (
                "null" if age is None else age, motion["level"])
            return self.reply(body.encode(), "application/json")
        if not ALLOWED.match(name):
            return self.send_error(404)
        try:
            data = (OUT / name).read_bytes()
        except OSError:
            return self.send_error(404)
        self.reply(data, MIME[Path(name).suffix])

    def reply(self, data, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args):
        pass


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg not found: brew install ffmpeg")
    token = Handler.token = get_token()

    if sys.platform == "darwin":  # keep the Mac awake while we run
        subprocess.Popen(["caffeinate", "-dims", "-w", str(os.getpid())])

    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    threading.Thread(target=capture_loop, daemon=True).start()

    def shutdown(*_):
        stop.set()
        for p in procs.values():
            if p.poll() is None:
                p.terminate()
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    local = f"http://{local_ip()}:{PORT}/{token}/"
    if TUNNEL and shutil.which("cloudflared"):
        print(f"\n  Same network: {local}\n  Starting cloudflared tunnel...", flush=True)
        threading.Thread(target=tunnel_loop, args=(token,), daemon=True).start()
    else:
        if TUNNEL:
            print("\n  cloudflared not found (brew install cloudflared): local network only")
        announce(local, "Open on the phone (same network):")
    srv.serve_forever()


if __name__ == "__main__":
    main()
