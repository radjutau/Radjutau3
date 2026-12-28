#!/usr/bin/env python3
"""
RADJU TAU — live voice streaming server, built from scratch.

Frederick speaks live from his phone microphone. No music.
The phone opens /studio, enters the studio password, taps GO LIVE, and his
voice is streamed as MP3 to every listener and to Zara Radio.

How it works
    phone browser mic -> WebSocket (raw voice) -> ffmpeg -> MP3 stream
    listeners / Zara Radio -> /stream.mp3
    when nobody is live, the stream carries silence so Zara Radio and
    players stay connected and ready.

Endpoints
    /              listener page with play button
    /studio        phone page: password + GO LIVE button (microphone)
    /stream.mp3    the live MP3 stream (paste this into Zara Radio)
    /live.mp3      Icecast source mount for BroadcastSelf (PUT/SOURCE,
                   Basic auth user "source", studio password)
    /playlist.m3u  playlist file pointing at the stream
    /now.json      live or not, and listener count
    /health        plain "ok"

Configuration (environment variables)
    PORT             port to listen on          (default 8000)
    STATION_NAME     station name               (default "RADJU TAU")
    STUDIO_PASSWORD  password for going live    (required in production;
                     if unset, a random one is printed at startup)

Needs ffmpeg on the machine to encode MP3. Everything else is the Python
standard library, including the WebSocket implementation below.
"""

import base64
import hashlib
import hmac
import json
import os
import queue
import secrets
import struct
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

BASE = Path(__file__).resolve().parent
PORT = int(os.environ.get("PORT", "8000"))
STATION = os.environ.get("STATION_NAME", "RADJU TAU")
PASSWORD = os.environ.get("STUDIO_PASSWORD") or secrets.token_urlsafe(9)
VOICE_RATE = 24000          # phone sends mono voice at this sample rate
MP3_BYTES_PER_SEC = 128_000 // 8

# ---------------------------------------------------------------- broadcast
listeners = set()
listeners_lock = threading.Lock()
recent = bytearray()        # last ~4 seconds, so new listeners start fast
broadcast_lock = threading.Lock()
live = False
live_lock = threading.Lock()


def broadcast(data: bytes):
    with broadcast_lock:
        recent.extend(data)
        del recent[:-MP3_BYTES_PER_SEC]   # keep only the last second
        with listeners_lock:
            targets = list(listeners)
        for q in targets:
            try:
                q.put_nowait(data)
            except queue.Full:
                pass        # slow listener drops audio, never blocks others


def silence_loop():
    """Keep the stream alive with silence while nobody is live."""
    silence = (BASE / "silence.mp3").read_bytes()
    chunk = 4096
    pos = 0
    next_at = time.monotonic()
    while True:
        with live_lock:
            is_live = live
        if is_live:
            time.sleep(0.2)
            next_at = time.monotonic()
            continue
        data = silence[pos:pos + chunk]
        if len(data) < chunk:
            data += silence[:chunk - len(data)]
            pos = chunk - len(data) + (pos + chunk - len(silence)) % len(silence)
        else:
            pos += chunk
        pos %= len(silence)
        broadcast(data)
        next_at += chunk / MP3_BYTES_PER_SEC
        delay = next_at - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        else:
            next_at = time.monotonic()


# ------------------------------------------------------------------- pages
LISTENER_PAGE = """<!DOCTYPE html>
<html lang="mt"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{station}</title>
<style>
 body{{font-family:system-ui,sans-serif;background:#14100c;color:#f3e9d2;
      display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}}
 .card{{text-align:center;padding:2rem;max-width:26rem;width:100%}}
 h1{{font-size:1.8rem;margin:.2rem 0}} .sub{{opacity:.75;margin-bottom:1.5rem}}
 audio{{width:100%}} #state{{margin-top:1.2rem;font-style:italic}}
 .on{{color:#ff5a4e;font-weight:bold}}
</style></head><body><div class="card">
<h1>{station}</h1>
<div class="sub">Vuċi diretta &middot; live voice</div>
<audio controls preload="none" src="/stream.mp3"></audio>
<div id="state"></div>
<script>
async function tick(){{try{{const r=await fetch('/now.json');const d=await r.json();
 const el=document.getElementById('state');
 el.innerHTML=d.live?'<span class="on">&#9679; LIVE</span> — qed nitkellmu issa'
                    :'Mhux live bħalissa — not live right now';}}catch(e){{}}}}
tick();setInterval(tick,5000);
</script></div></body></html>"""

STUDIO_PAGE = """<!DOCTYPE html>
<html lang="mt"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{station} — Studio</title>
<style>
 body{{font-family:system-ui,sans-serif;background:#14100c;color:#f3e9d2;
      display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}}
 .card{{text-align:center;padding:2rem;max-width:26rem;width:100%}}
 h1{{font-size:1.6rem}} input{{font-size:1.1rem;padding:.7rem;width:100%;
      box-sizing:border-box;border-radius:.6rem;border:1px solid #555;margin-bottom:1rem}}
 button{{font-size:1.3rem;font-weight:bold;padding:1rem 2rem;border:0;border-radius:2rem;
      background:#c62828;color:#fff;width:100%}}
 button.live{{background:#2e7d32}}
 #msg{{margin-top:1.2rem;min-height:1.5em}}
 #meter{{height:10px;background:#333;border-radius:5px;margin-top:1rem;overflow:hidden}}
 #level{{height:100%;width:0;background:#ffb300}}
</style></head><body><div class="card">
<h1>{station} Studio</h1>
<p>Daħħal il-password, agħfas GO LIVE, u tkellem.<br>
Enter the password, tap GO LIVE, and speak.</p>
<input id="pw" type="password" placeholder="Studio password" autocomplete="current-password">
<button id="btn">GO LIVE</button>
<div id="meter"><div id="level"></div></div>
<div id="msg"></div>
<script>
const btn=document.getElementById('btn'),msg=document.getElementById('msg');
try{{const saved=localStorage.getItem('radjutau_pw');if(saved)document.getElementById('pw').value=saved;}}catch(e){{}}
let ws=null,ctx=null,stream=null,node=null,buffer=[],buffered=0;
let wantLive=false,pingTimer=null,reconnectTimer=null,wakeLock=null,retries=0;
const TARGET=24000;
async function keepAwake(){{
  try{{ if('wakeLock' in navigator) wakeLock=await navigator.wakeLock.request('screen'); }}catch(e){{}}
}}
document.addEventListener('visibilitychange',()=>{{
  if(wantLive&&document.visibilityState==='visible'){{
    keepAwake(); if(ctx)ctx.resume();
    if(!ws||ws.readyState>1) connect();
  }}
}});
async function start(){{
  const pw=document.getElementById('pw').value;
  if(!pw){{msg.textContent='Enter the password first.';return;}}
  try{{
    stream=await navigator.mediaDevices.getUserMedia(
      {{audio:{{echoCancellation:true,noiseSuppression:true,autoGainControl:true}}}});
  }}catch(e){{msg.textContent='Microphone permission refused.';return;}}
  ctx=new (window.AudioContext||window.webkitAudioContext)();
  await ctx.resume();
  const src=ctx.createMediaStreamSource(stream);
  node=ctx.createScriptProcessor(4096,1,1);
  const ratio=ctx.sampleRate/TARGET;
  node.onaudioprocess=(e)=>{{
    const input=e.inputBuffer.getChannelData(0);
    let peak=0;for(let i=0;i<input.length;i++)peak=Math.max(peak,Math.abs(input[i]));
    document.getElementById('level').style.width=Math.min(100,peak*140)+'%';
    if(!ws||ws.readyState!==1){{buffer=[];buffered=0;return;}}
    const outLen=Math.floor(input.length/ratio);
    const pcm=new Int16Array(outLen);
    for(let i=0;i<outLen;i++){{
      const start=Math.floor(i*ratio),end=Math.max(start+1,Math.floor((i+1)*ratio));
      let sum=0;for(let j=start;j<end&&j<input.length;j++)sum+=input[j];
      let v=sum/(end-start);v=Math.max(-1,Math.min(1,v));
      pcm[i]=v<0?v*32768:v*32767;
    }}
    buffer.push(pcm);buffered+=pcm.length;
    if(buffered>=TARGET/4){{
      const all=new Int16Array(buffered);let off=0;
      for(const b of buffer){{all.set(b,off);off+=b.length;}}
      buffer=[];buffered=0;
      try{{ws.send(all.buffer);}}catch(err){{}}
    }}
  }};
  src.connect(node);node.connect(ctx.destination);
  wantLive=true;retries=0;
  btn.textContent='STOP';btn.classList.add('live');
  keepAwake();
  connect();
}}
function connect(){{
  if(!wantLive)return;
  const pw=document.getElementById('pw').value;
  const proto=location.protocol==='https:'?'wss:':'ws:';
  msg.textContent=retries?'Reconnecting...':'Connecting...';
  ws=new WebSocket(proto+'//'+location.host+'/live-ws?key='+encodeURIComponent(pw));
  ws.binaryType='arraybuffer';
  ws.onopen=()=>{{
    retries=0;
    try{{localStorage.setItem('radjutau_pw',pw);}}catch(e){{}}
    msg.innerHTML='<b style="color:#ff5a4e">&#9679; LIVE</b> — you are on air. Keep this page open.';
    clearInterval(pingTimer);
    pingTimer=setInterval(()=>{{if(ws&&ws.readyState===1){{try{{ws.send('ping');}}catch(e){{}}}}}},20000);
  }};
  ws.onclose=(e)=>{{
    clearInterval(pingTimer);
    if(e.code===4401){{try{{localStorage.removeItem('radjutau_pw');}}catch(err){{}}stop(false);msg.textContent='Wrong password.';return;}}
    if(e.code===4409&&retries>5){{stop(false);msg.textContent='Someone is already live.';return;}}
    if(wantLive){{
      retries++;
      msg.textContent='Connection lost — reconnecting by itself...';
      clearTimeout(reconnectTimer);
      reconnectTimer=setTimeout(connect,2000);
    }}
  }};
  ws.onerror=()=>{{}};
}}
function stop(announce=true){{
  wantLive=false;
  clearInterval(pingTimer);clearTimeout(reconnectTimer);
  if(wakeLock){{try{{wakeLock.release();}}catch(e){{}} wakeLock=null;}}
  if(node){{node.disconnect();node=null;}}
  if(stream){{stream.getTracks().forEach(t=>t.stop());stream=null;}}
  if(ctx){{ctx.close();ctx=null;}}
  if(ws){{const w=ws;ws=null;try{{w.close();}}catch(e){{}}}}
  buffer=[];buffered=0;
  document.getElementById('level').style.width='0';
  btn.textContent='GO LIVE';btn.classList.remove('live');
  if(announce)msg.textContent='Stopped. You are off air.';
}}
btn.onclick=()=>{{wantLive?stop():start();}};
</script></div></body></html>"""


# --------------------------------------------------------------- websocket
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def ws_accept_key(key: str) -> str:
    digest = hashlib.sha1((key + WS_GUID).encode()).digest()
    return base64.b64encode(digest).decode()


def ws_read_exact(sock_file, n):
    data = b""
    while len(data) < n:
        part = sock_file.read(n - len(data))
        if not part:
            raise ConnectionError("closed")
        data += part
    return data


def ws_read_frame(sock_file):
    """Return (opcode, payload) for one complete (reassembled) message."""
    payload = b""
    opcode = None
    while True:
        head = ws_read_exact(sock_file, 2)
        fin = head[0] & 0x80
        op = head[0] & 0x0F
        masked = head[1] & 0x80
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack(">H", ws_read_exact(sock_file, 2))[0]
        elif length == 127:
            length = struct.unpack(">Q", ws_read_exact(sock_file, 8))[0]
        mask = ws_read_exact(sock_file, 4) if masked else None
        data = ws_read_exact(sock_file, length) if length else b""
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        if op in (0x9, 0xA, 0x8):       # ping / pong / close: control frames
            return op, data
        if opcode is None:
            opcode = op
        payload += data
        if fin:
            return opcode, payload


def ws_send_frame(sock, opcode, payload=b""):
    head = bytes([0x80 | opcode])
    if len(payload) < 126:
        head += bytes([len(payload)])
    elif len(payload) < 65536:
        head += bytes([126]) + struct.pack(">H", len(payload))
    else:
        head += bytes([127]) + struct.pack(">Q", len(payload))
    sock.sendall(head + payload)


def ws_close(sock, code):
    try:
        ws_send_frame(sock, 0x8, struct.pack(">H", code))
    except OSError:
        pass


# ------------------------------------------------------------------ server
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "RadjuTauLive/2.0"

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} {fmt % args}", flush=True)

    def _send(self, code, body, content_type):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/":
            self._send(200, LISTENER_PAGE.format(station=STATION),
                       "text/html; charset=utf-8")
        elif path == "/studio":
            self._send(200, STUDIO_PAGE.format(station=STATION),
                       "text/html; charset=utf-8")
        elif path == "/health":
            self._send(200, "ok\n", "text/plain")
        elif path == "/now.json":
            with live_lock:
                is_live = live
            with listeners_lock:
                count = len(listeners)
            self._send(200, json.dumps({
                "station": STATION, "live": is_live, "listeners": count,
            }), "application/json")
        elif path == "/playlist.m3u":
            host = self.headers.get("Host", f"localhost:{PORT}")
            scheme = ("https" if self.headers.get("X-Forwarded-Proto") == "https"
                      else "http")
            self._send(200,
                       f"#EXTM3U\n#EXTINF:-1,{STATION}\n{scheme}://{host}/stream.mp3\n",
                       "audio/x-mpegurl")
        elif path in ("/stream", "/stream.mp3", "/live.mp3"):
            self._stream()
        elif path == "/live-ws":
            self._live_ws(parsed)
        elif path == "/admin/metadata":
            # Icecast metadata update from BroadcastSelf; accept and ignore.
            if self._source_authorised():
                self._send(200, "OK\n", "text/plain")
            else:
                self._send(401, "Unauthorized\n", "text/plain")
        else:
            self._send(404, "Not found\n", "text/plain")

    # ------------------------------------------- BroadcastSelf (Icecast)
    def _source_authorised(self):
        header = self.headers.get("Authorization", "")
        if not header.lower().startswith("basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:]).decode()
        except (ValueError, UnicodeDecodeError):
            return False
        user, _, password = decoded.partition(":")
        return user == "source" and hmac.compare_digest(password, PASSWORD)

    def do_PUT(self):
        self._icecast_source()

    def do_SOURCE(self):
        self._icecast_source()

    def _icecast_source(self):
        global live
        path = urlparse(self.path).path
        if path not in ("/live.mp3", "/live", "/source"):
            self._send(404, "Not found\n", "text/plain")
            return
        if not self._source_authorised():
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="RADJU TAU"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        with live_lock:
            if live:
                self._send(403, "Mountpoint in use\n", "text/plain")
                return
            live = True
        print("LIVE: BroadcastSelf source connected", flush=True)
        # Icecast answers the source handshake with 200, then the source
        # pushes MP3 frames on the same connection until it disconnects.
        self.send_response(200, "OK")
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.flush()
        self.close_connection = True
        try:
            if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                self._read_chunked()
            else:
                self._read_raw()
        except (ConnectionError, OSError, ValueError):
            pass
        finally:
            with live_lock:
                live = False
            print("LIVE: BroadcastSelf source disconnected", flush=True)

    def _read_chunked(self):
        while True:
            line = self.rfile.readline(64)
            if not line:
                return
            try:
                size = int(line.split(b";")[0].strip(), 16)
            except ValueError:
                return
            if size == 0:
                return
            remaining = size
            while remaining > 0:
                data = self.rfile.read(min(4096, remaining))
                if not data:
                    return
                broadcast(data)
                remaining -= len(data)
            self.rfile.readline(64)  # trailing CRLF after each chunk

    def _read_raw(self):
        self.connection.settimeout(30)
        while True:
            data = self.rfile.read1(4096) if hasattr(self.rfile, "read1") \
                else self.rfile.read(4096)
            if not data:
                return
            broadcast(data)

    # ------------------------------------------------------------ listener
    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Cache-Control", "no-store")
        self.send_header("icy-name", STATION)
        self.send_header("icy-br", "128")
        self.end_headers()
        if self.command == "HEAD":
            return
        q = queue.Queue(maxsize=300)
        with listeners_lock:
            listeners.add(q)
        try:
            with broadcast_lock:
                burst = bytes(recent)
            if burst:
                self.wfile.write(burst)
                self.wfile.flush()
            while True:
                try:
                    data = q.get(timeout=30)
                except queue.Empty:
                    continue
                self.wfile.write(data)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with listeners_lock:
                listeners.discard(q)

    # ------------------------------------------------------- phone (live)
    def _live_ws(self, parsed):
        global live
        key = parse_qs(parsed.query).get("key", [""])[0]
        ws_key = self.headers.get("Sec-WebSocket-Key")
        if not ws_key:
            self._send(400, "WebSocket only\n", "text/plain")
            return
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", ws_accept_key(ws_key))
        self.end_headers()
        sock = self.connection
        if not hmac.compare_digest(key, PASSWORD):
            ws_close(sock, 4401)
            return
        with live_lock:
            if live:
                ws_close(sock, 4409)
                return
            live = True
        print("LIVE: phone connected", flush=True)
        encoder = subprocess.Popen(
            ["ffmpeg", "-v", "error",
             "-f", "s16le", "-ar", str(VOICE_RATE), "-ac", "1", "-i", "pipe:0",
             "-codec:a", "libmp3lame", "-b:a", "128k", "-ar", "44100",
             "-f", "mp3", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)

        def pump_out():
            try:
                while True:
                    data = encoder.stdout.read(4096)
                    if not data:
                        break
                    broadcast(data)
            except (OSError, ValueError):
                pass

        threading.Thread(target=pump_out, daemon=True).start()
        try:
            while True:
                opcode, payload = ws_read_frame(self.rfile)
                if opcode == 0x8:               # close
                    break
                if opcode == 0x9:               # ping -> pong
                    ws_send_frame(sock, 0xA, payload)
                elif opcode == 0x2 and payload:  # binary voice only; text = ping
                    encoder.stdin.write(payload)
                    encoder.stdin.flush()
        except (ConnectionError, OSError, ValueError):
            pass
        finally:
            with live_lock:
                live = False
            print("LIVE: phone disconnected", flush=True)
            try:
                encoder.stdin.close()
            except OSError:
                pass
            try:
                encoder.wait(timeout=3)
            except subprocess.TimeoutExpired:
                encoder.kill()


if __name__ == "__main__":
    threading.Thread(target=silence_loop, daemon=True).start()
    print(f"{STATION} live voice server on port {PORT}", flush=True)
    if not os.environ.get("STUDIO_PASSWORD"):
        print(f"Studio password (generated): {PASSWORD}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
