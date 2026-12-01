"""
Multi-Channel Auto-Sync Audio Router — Guided Wizard Edition
============================================================
4-step guided setup:
  1. Select how many & which devices are connected (2 / 3 / 4 devices)
  2. Assign roles (Front L/R, Center, Rear L/R, Off) & per-device volumes
  3. Run automated 10-ping mic calibration (BT + Wi-Fi Tab) or Skip
  4. Play synced PotPlayer 5.1 / Metronome with typeable +/- ms delay controls
"""

import base64
import ctypes
import hashlib
import json
import os
import queue
import socket
import struct
import threading
import time
import tkinter as tk
from tkinter import ttk

import numpy as np
import sounddevice as sd
import qrcode

try:
    import pyaudiowpatch as pyaudio
    HAS_PYAUDIO = True
except ImportError:
    HAS_PYAUDIO = False

# ══════════════════════════════════════════════════════════════════════════════
# CONSTANTS & DEVICE DISCOVERY
# ══════════════════════════════════════════════════════════════════════════════
SR               = 48_000
PING_FREQ        = 2000
PING_DUR         = 0.05
MET_FREQ         = 1000
MET_DUR          = 0.08
MET_INTERVAL     = 0.60
FADE_MS          = 10
AMPLITUDE        = 0.80

N_PINGS          = 10
PRE_DELAY        = 0.35
LISTEN_DUR       = 0.85
NOISE_FLOOR      = 0.01
SYSTEM_OFFSET_MS = 135.0
CONFIG_FILE      = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sync_config.json")

LAPTOP_DEV = None
BT_DEV     = None
MIC_DEV    = None
EXT_DEV    = None


def resolve_sd_devices():
    """Find WASAPI device indices by name so reconnects never break IDs."""
    global LAPTOP_DEV, BT_DEV, MIC_DEV, EXT_DEV
    LAPTOP_DEV = BT_DEV = MIC_DEV = EXT_DEV = None
    apis = sd.query_hostapis()
    wasapi_id = next((i for i, a in enumerate(apis) if "wasapi" in a["name"].lower()), None)
    if wasapi_id is None:
        return
    for i, d in enumerate(sd.query_devices()):
        if d["hostapi"] != wasapi_id:
            continue
        name = d["name"].lower()
        if d["max_output_channels"] > 0 and "realtek" in name and "speaker" in name:
            LAPTOP_DEV = i
        elif d["max_output_channels"] > 0 and "realtek" in name and "headphone" in name:
            EXT_DEV = i
        elif d["max_output_channels"] > 0 and "soundcore" in name:
            BT_DEV = i
        elif d["max_input_channels"] > 0 and "realtek" in name and "microphone array" in name:
            MIC_DEV = i


resolve_sd_devices()


# ══════════════════════════════════════════════════════════════════════════════
# AUDIO HELPERS
# ══════════════════════════════════════════════════════════════════════════════
def make_tone(freq, duration, sr=SR, amp=AMPLITUDE, fade_ms=FADE_MS, channels=2):
    n = int(sr * duration)
    t = np.linspace(0, duration, n, endpoint=False)
    wave = (np.sin(2 * np.pi * freq * t) * amp).astype(np.float32)
    fn = min(n // 2, int(sr * fade_ms / 1000))
    if fn > 0:
        ramp = (0.5 - 0.5 * np.cos(np.linspace(0, np.pi, fn))).astype(np.float32)
        wave[:fn]  *= ramp
        wave[-fn:] *= ramp[::-1]
    if channels == 1:
        return wave.reshape(-1, 1)
    return np.column_stack([wave] * channels)


def silence(samples, channels=2):
    return np.zeros((int(samples), channels), dtype=np.float32)


def get_lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


# ══════════════════════════════════════════════════════════════════════════════
# CALIBRATION ENGINES
# ══════════════════════════════════════════════════════════════════════════════
class Calibrator:
    """10-ping Bluetooth latency calibrator using WASAPI + matched filter."""

    def __init__(self, progress_cb, done_cb, log_cb):
        self.progress_cb = progress_cb
        self.done_cb     = done_cb
        self.log_cb      = log_cb
        self._stop       = False

    def stop(self):
        self._stop = True

    @staticmethod
    def _safe_peak(arr):
        a = np.clip(arr[np.isfinite(arr)], -1.0, 1.0)
        return float(np.max(np.abs(a))) if len(a) else 0.0

    def run(self):
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        try:
            resolve_sd_devices()
            if BT_DEV is None or MIC_DEV is None:
                self.log_cb("✗ Bluetooth or Mic device not found.")
                self.done_cb(0.0)
                return

            delays  = []
            ping_1d = make_tone(PING_FREQ, PING_DUR, channels=1)[:, 0]
            ping_st = np.column_stack([ping_1d, ping_1d])
            frames  = []
            lock    = threading.Lock()

            def mic_cb(indata, frame_count, time_info, status):
                with lock:
                    frames.append(indata.copy())

            try:
                with sd.InputStream(device=MIC_DEV, samplerate=SR,
                                    channels=2, dtype="float32", callback=mic_cb):
                    with sd.OutputStream(device=BT_DEV, samplerate=SR,
                                         channels=2, dtype="float32") as out:
                        out.write(silence(int(SR * PRE_DELAY)))
                        for i in range(N_PINGS):
                            if self._stop:
                                break
                            self.log_cb(f"BT Ping {i+1}/{N_PINGS} ...")
                            with lock:
                                fire_sample = sum(len(f) for f in frames)
                            out.write(ping_st)
                            out.write(silence(int(SR * LISTEN_DUR)))
                            time.sleep(0.1)
                            with lock:
                                mono = np.concatenate(frames, axis=0)[:, 0]
                            post = mono[fire_sample:]
                            if len(post) < len(ping_1d):
                                continue
                            peak = self._safe_peak(post)
                            if peak < NOISE_FLOOR:
                                self.log_cb(f"  BT Ping {i+1}: below noise floor — skipped")
                                continue
                            clamped = np.clip(post, -1.0, 1.0)
                            clamped[~np.isfinite(clamped)] = 0.0
                            corr     = np.abs(np.correlate(clamped, ping_1d, mode="valid"))
                            peak_idx = int(np.argmax(corr))
                            raw_ms   = peak_idx / SR * 1000
                            net_ms   = max(0.0, raw_ms - SYSTEM_OFFSET_MS)
                            delays.append(net_ms)
                            self.log_cb(f"  BT Ping {i+1}: raw {raw_ms:.1f} ms → net {net_ms:.1f} ms")
                            self.progress_cb(i + 1, net_ms)
            except Exception as exc:
                self.log_cb(f"  BT stream error: {exc}")

            if delays:
                med = float(np.median(delays))
                self.log_cb(f"✓ BT Calibration done: {med:.1f} ms")
                self.done_cb(med)
            else:
                self.log_cb("✗ BT Calibration failed.")
                self.done_cb(0.0)
        finally:
            ctypes.windll.ole32.CoUninitialize()


class TabletCalibrator:
    """10-ping Wi-Fi calibrator for a specific wireless device ('tab' or 'phone')."""

    def __init__(self, tab_srv, dev_id, progress_cb, done_cb, log_cb):
        self.tab_srv     = tab_srv
        self.dev_id      = dev_id
        self.progress_cb = progress_cb
        self.done_cb     = done_cb
        self.log_cb      = log_cb
        self._stop       = False

    def stop(self):
        self._stop = True

    def run(self):
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        try:
            resolve_sd_devices()
            if self.tab_srv.client_count(self.dev_id) == 0 or MIC_DEV is None:
                self.log_cb(f"✗ {self.dev_id.title()} not connected or Mic missing.")
                self.done_cb(0.0)
                return

            delays  = []
            ping_1d = make_tone(PING_FREQ, PING_DUR, channels=1)[:, 0]
            ping_st = np.column_stack([ping_1d, ping_1d])
            frames  = []
            lock    = threading.Lock()

            def mic_cb(indata, frame_count, time_info, status):
                with lock:
                    frames.append(indata.copy())

            try:
                with sd.InputStream(device=MIC_DEV, samplerate=SR,
                                    channels=2, dtype="float32", callback=mic_cb):
                    time.sleep(PRE_DELAY)
                    for i in range(N_PINGS):
                        if self._stop or self.tab_srv.client_count(self.dev_id) == 0:
                            break
                        self.log_cb(f"{self.dev_id.title()} Ping {i+1}/{N_PINGS} ...")
                        with lock:
                            fire_sample = sum(len(f) for f in frames)
                        self.tab_srv.push_pcm(self.dev_id, ping_st)
                        time.sleep(LISTEN_DUR + 0.15)
                        with lock:
                            mono = np.concatenate(frames, axis=0)[:, 0]
                        post = mono[fire_sample:]
                        if len(post) < len(ping_1d):
                            continue
                        peak = Calibrator._safe_peak(post)
                        if peak < NOISE_FLOOR:
                            self.log_cb(f"  {self.dev_id.title()} Ping {i+1}: below noise floor — skipped")
                            continue
                        clamped = np.clip(post, -1.0, 1.0)
                        clamped[~np.isfinite(clamped)] = 0.0
                        corr     = np.abs(np.correlate(clamped, ping_1d, mode="valid"))
                        peak_idx = int(np.argmax(corr))
                        raw_ms   = peak_idx / SR * 1000
                        net_ms   = max(0.0, raw_ms - SYSTEM_OFFSET_MS)
                        delays.append(net_ms)
                        self.log_cb(f"  {self.dev_id.title()} Ping {i+1}: raw {raw_ms:.1f} ms → net {net_ms:.1f} ms")
                        self.progress_cb(i + 1, net_ms)
            except Exception as exc:
                self.log_cb(f"  {self.dev_id.title()} calibration error: {exc}")

            if delays:
                med = float(np.median(delays))
                self.log_cb(f"✓ Wi-Fi {self.dev_id.title()} Calibration done: {med:.1f} ms")
                self.done_cb(med)
            else:
                self.log_cb(f"✗ Wi-Fi {self.dev_id.title()} Calibration failed.")
                self.done_cb(0.0)
        finally:
            ctypes.windll.ole32.CoUninitialize()


# ══════════════════════════════════════════════════════════════════════════════
# ZERO-APP TABLET CENTER STREAMER (HTTP + WEBSOCKET @ 48 KHZ)
# ══════════════════════════════════════════════════════════════════════════════
TABLET_HTML = """<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Wi-Fi Surround Speaker</title>
<style>
  body { background:#11111b; color:#cdd6f4; font-family:system-ui,sans-serif;
         display:flex; flex-direction:column; align-items:center; justify-content:center;
         height:100vh; margin:0; text-align:center; }
  select { background:#313244; color:#cdd6f4; border:none; border-radius:10px;
           padding:12px 20px; font-size:18px; margin-bottom:18px; }
  button { background:#89b4fa; color:#11111b; border:none; border-radius:16px;
           padding:22px 40px; font-size:22px; font-weight:700; cursor:pointer; }
  button.on { background:#a6e3a1; }
  #st { margin-top:18px; font-size:16px; color:#a6adc8; }
  #dbg { margin-top:10px; font-size:13px; color:#6c7086; }
</style>
</head>
<body>
  <h2>Wi-Fi Stereo Receiver (48 kHz)</h2>
  <select id="dev">
    <option value="tab">Device: Tablet (Tab S7 FE)</option>
    <option value="phone">Device: Phone (S24 FE)</option>
  </select>
  <button id="btn" onclick="toggle()">Tap to Connect Speaker</button>
  <div id="st">Idle — pick device & tap connect</div>
  <div id="dbg">Packets: 0</div>
  <audio id="bgAudio" loop playsinline style="display:none"></audio>
<script>
// Generate a valid 1.0s silent WAV Blob so Android keeps MediaSession alive when screen is off
function makeSilentWavUrl() {
  const sr = 8000, n = sr, buf = new ArrayBuffer(44 + n * 2), v = new DataView(buf);
  const w = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
  w(0,'RIFF'); v.setUint32(4, 36 + n * 2, true); w(8,'WAVE'); w(12,'fmt ');
  v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, sr, true); v.setUint32(28, sr * 2, true); v.setUint16(32, 2, true);
  v.setUint16(34, 16, true); w(36,'data'); v.setUint32(40, n * 2, true);
  return URL.createObjectURL(new Blob([buf], { type: 'audio/wav' }));
}
const SILENT_WAV = makeSilentWavUrl();
let ctx = null, keepOsc = null, ws = null, nextTime = 0, wantRun = false, pktCount = 0, reconnTimer = null;
const audioEl = document.getElementById('bgAudio');
const devSel = document.getElementById('dev');

document.addEventListener('visibilitychange', () => {
  if (wantRun && ctx && ctx.state === 'suspended') ctx.resume();
  if (wantRun && audioEl.paused) audioEl.play().catch(()=>{});
});

function connectWS() {
  if (!wantRun) return;
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  ws = new WebSocket(proto + '//' + location.host + '/ws?dev=' + devSel.value);
  ws.binaryType = 'arraybuffer';
  ws.onopen = () => {
    if (ctx) nextTime = ctx.currentTime + 0.05;
    document.getElementById('btn').classList.add('on');
    document.getElementById('btn').textContent = 'Connected (Tap to Stop)';
    document.getElementById('st').textContent = 'Streaming [' + devSel.value.toUpperCase() + '] @ 48 kHz';
  };
  ws.onmessage = (ev) => {
    if (!ctx || !wantRun) return;
    if (ctx.state === 'suspended') ctx.resume();
    pktCount++;
    const i16 = new Int16Array(ev.data);
    const frames = i16.length / 2;
    if (frames === 0) return;
    const buf = ctx.createBuffer(2, frames, 48000);
    const chL = buf.getChannelData(0);
    const chR = buf.getChannelData(1);
    let peak = 0;
    for (let i = 0; i < frames; i++) {
      const l = i16[i * 2] / 32768.0;
      const r = i16[i * 2 + 1] / 32768.0;
      chL[i] = l; chR[i] = r;
      if (Math.abs(l) > peak) peak = Math.abs(l);
      if (Math.abs(r) > peak) peak = Math.abs(r);
    }
    if (pktCount % 15 === 1) {
      document.getElementById('dbg').textContent = `Packets: ${pktCount} | Level: ${(peak*100).toFixed(0)}%`;
    }
    const now = ctx.currentTime;
    if (nextTime < now + 0.005) nextTime = now + 0.04;
    if (nextTime > now + 0.25) return;
    const src = ctx.createBufferSource();
    src.buffer = buf;
    src.connect(ctx.destination);
    src.start(nextTime);
    nextTime += buf.duration;
  };
  ws.onclose = () => {
    if (wantRun) {
      document.getElementById('st').textContent = 'Reconnecting ...';
      reconnTimer = setTimeout(connectWS, 350);
    }
  };
  ws.onerror = () => { try { ws.close(); } catch(e){} };
}

function toggle() {
  if (wantRun) { stop(); return; }
  wantRun = true;
  devSel.disabled = true;
  ctx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 48000 });
  if (ctx.state === 'suspended') ctx.resume();

  // Inaudible -100 dB oscillator keeps Android Chrome audio thread awake when screen is off
  const kg = ctx.createGain();
  kg.gain.value = 0.00001;
  keepOsc = ctx.createOscillator();
  keepOsc.frequency.value = 1;
  keepOsc.connect(kg);
  kg.connect(ctx.destination);
  keepOsc.start();

  audioEl.src = SILENT_WAV;
  audioEl.volume = 0.01;
  audioEl.play().catch(()=>{});
  if ('mediaSession' in navigator) {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: 'Wi-Fi Surround Speaker (' + devSel.value.toUpperCase() + ')',
      artist: 'Multi-Channel Auto-Sync Router',
    });
    navigator.mediaSession.playbackState = 'playing';
    navigator.mediaSession.setActionHandler('play', () => audioEl.play().catch(()=>{}));
    navigator.mediaSession.setActionHandler('pause', () => stop());
  }
  pktCount = 0;
  connectWS();
}
function stop() {
  wantRun = false;
  devSel.disabled = false;
  if (reconnTimer) { clearTimeout(reconnTimer); reconnTimer = null; }
  if (ws) { try { ws.close(); } catch(e){} ws = null; }
  if (keepOsc) { try { keepOsc.stop(); } catch(e){} keepOsc = null; }
  if (ctx) { try { ctx.close(); } catch(e){} ctx = null; }
  audioEl.pause();
  if ('mediaSession' in navigator) navigator.mediaSession.playbackState = 'none';
  document.getElementById('btn').classList.remove('on');
  document.getElementById('btn').textContent = 'Tap to Connect Speaker';
  document.getElementById('st').textContent = 'Disconnected';
}
</script>
</body>
</html>"""


class TabletCenterServer:
    WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, port=8765, log_cb=None, status_cb=None):
        self.port      = port
        self.log_cb    = log_cb or (lambda _m: None)
        self.status_cb = status_cb or (lambda _n: None)
        self._srv      = None
        self._running  = False
        self._clients  = []
        self._lock     = threading.Lock()

    def client_count(self, dev_id=None):
        with self._lock:
            if dev_id is None:
                return len(self._clients)
            return sum(1 for d, _c, _q in self._clients if d == dev_id)

    def start(self):
        if self._running:
            return True
        try:
            self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._srv.bind(("0.0.0.0", self.port))
            self._srv.listen(4)
            self._srv.settimeout(1.0)
            self._running = True
            threading.Thread(target=self._accept_loop, daemon=True, name="TabSrv").start()
            return True
        except Exception as exc:
            self.log_cb(f"✗ Tablet server error: {exc}")
            return False

    def stop(self):
        self._running = False
        if self._srv:
            try:
                self._srv.close()
            except Exception:
                pass
            self._srv = None
        with self._lock:
            for _d, c, q in self._clients:
                try:
                    q.put_nowait(None)
                    c.close()
                except Exception:
                    pass
            self._clients.clear()

    def _accept_loop(self):
        while self._running and self._srv:
            try:
                conn, addr = self._srv.accept()
                threading.Thread(target=self._handle_client, args=(conn, addr), daemon=True).start()
            except socket.timeout:
                continue
            except Exception:
                break

    def _handle_client(self, conn, addr):
        q = None
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(5.0)
            req = conn.recv(4096).decode("utf-8", errors="ignore")
            if not req:
                conn.close()
                return
            lines = req.split("\r\n")
            headers = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if headers.get("upgrade", "").lower() == "websocket" and "sec-websocket-key" in headers:
                req_path = lines[0].split(" ")[1] if len(lines[0].split(" ")) > 1 else ""
                dev_id = "phone" if "dev=phone" in req_path else "tab"
                key = headers["sec-websocket-key"]
                accept = base64.b64encode(
                    hashlib.sha1((key + self.WS_GUID).encode("utf-8")).digest()
                ).decode("utf-8")
                resp = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                )
                conn.sendall(resp.encode("utf-8"))
                conn.settimeout(10.0)
                q = queue.Queue(maxsize=40)
                with self._lock:
                    self._clients.append((dev_id, conn, q))
                    cnt = len(self._clients)
                self.log_cb(f"📱 {dev_id.upper()} connected from {addr[0]}")
                self.status_cb(cnt)

                def sender():
                    while self._running:
                        try:
                            frame = q.get(timeout=2.0)
                            if frame is None:
                                break
                            conn.sendall(frame)
                        except queue.Empty:
                            try:
                                conn.sendall(b"\x89\x00")  # WebSocket PING keepalive
                            except Exception:
                                break
                        except Exception:
                            break

                threading.Thread(target=sender, daemon=True).start()

                while self._running:
                    try:
                        data = conn.recv(1024)
                        if not data:
                            break
                        if (data[0] & 0x0F) == 0x09:
                            try:
                                q.put_nowait(b"\x8a\x00")
                            except queue.Full:
                                pass
                        elif (data[0] & 0x0F) == 0x08:
                            break
                    except socket.timeout:
                        continue
            else:
                body = TABLET_HTML.encode("utf-8")
                resp = (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: text/html; charset=utf-8\r\n"
                    f"Content-Length: {len(body)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("utf-8") + body
                conn.sendall(resp)
                conn.close()
        except Exception:
            pass
        finally:
            if q is not None:
                try:
                    q.put_nowait(None)
                except Exception:
                    pass
            with self._lock:
                removed = [e for e in self._clients if e[1] is conn]
                for e in removed:
                    self._clients.remove(e)
                cnt = len(self._clients)
            if removed:
                self.log_cb(f"📱 {removed[0][0].upper()} disconnected.")
                self.status_cb(cnt)
            try:
                conn.close()
            except Exception:
                pass

    def push_pcm(self, dev_id, stereo_float32):
        with self._lock:
            targets = [q for d, _c, q in self._clients if d == dev_id]
        if not targets:
            return
        if stereo_float32.ndim == 1:
            stereo_float32 = np.column_stack([stereo_float32, stereo_float32])
        pcm = np.clip(stereo_float32 * 32767.0, -32768, 32767).astype(np.int16).tobytes()
        n = len(pcm)
        if n < 126:
            header = struct.pack("!BB", 0x82, n)
        elif n < 65536:
            header = struct.pack("!BBH", 0x82, 126, n)
        else:
            header = struct.pack("!BBQ", 0x82, 127, n)
        frame = header + pcm
        for q in targets:
            try:
                q.put_nowait(frame)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(frame)
                except Exception:
                    pass


# ══════════════════════════════════════════════════════════════════════════════
# PLAYBACK ENGINES (METRONOME & ROLE-BASED 5.1 ROUTER)
# ══════════════════════════════════════════════════════════════════════════════
class MetronomePlayer:
    """
    Continuous 20ms master-clock metronome across all selected active devices.
    Eliminates Windows 15.6ms sleep jitter, WASAPI barrier drift, and browser
    nextTime re-anchoring so sync stays rock-solid beat after beat.
    """

    CHUNK = 960  # 20 ms @ 48 kHz

    def __init__(self, delay_getter, tab_delay_getter, phone_delay_getter, gains_getter, enabled_getter, tab_srv, log_cb):
        self.delay_getter       = delay_getter
        self.tab_delay_getter   = tab_delay_getter
        self.phone_delay_getter = phone_delay_getter
        self.gains_getter       = gains_getter
        self.enabled_getter     = enabled_getter
        self.tab_srv            = tab_srv
        self.log_cb             = log_cb
        self._running           = False
        self._pa                = None
        self._streams           = []
        self._lock              = threading.Lock()
        self._bufs              = {}

    def start(self):
        if not HAS_PYAUDIO:
            self.log_cb("✗ pyaudiowpatch not installed.")
            return False

        self._pa = pyaudio.PyAudio()
        wasapi_idx = self._pa.get_host_api_info_by_type(pyaudio.paWASAPI)["index"]
        enabled = self.enabled_getter()

        bt_out = lp_out = ext_out = None
        for i in range(self._pa.get_device_count()):
            d = self._pa.get_device_info_by_index(i)
            if d["hostApi"] != wasapi_idx or d.get("isLoopbackDevice") or d["maxOutputChannels"] < 2:
                continue
            nm = d["name"].lower()
            if "soundcore" in nm:
                bt_out = d
            elif "realtek" in nm and "speaker" in nm:
                lp_out = d
            elif "realtek" in nm and "headphone" in nm:
                ext_out = d

        outs = []
        if enabled.get("bt") and bt_out:
            outs.append(("bt", bt_out, False))
        if enabled.get("lp") and lp_out:
            outs.append(("lp", lp_out, True))
        if enabled.get("ext") and ext_out:
            outs.append(("ext", ext_out, True))

        wifi_devs = []
        if enabled.get("tab") and self.tab_srv and self.tab_srv.client_count("tab") > 0:
            wifi_devs.append("tab")
        if enabled.get("phone") and self.tab_srv and self.tab_srv.client_count("phone") > 0:
            wifi_devs.append("phone")

        if not outs and not wifi_devs:
            self.log_cb("✗ No active playback devices selected.")
            self._pa.terminate(); self._pa = None
            return False

        bt_jitter = 1920  # 40 ms jitter cushion
        wired_pad = int(SR * max(0.0, self.delay_getter()) / 1000)
        tab_pad   = int(SR * max(0.0, self.tab_delay_getter()) / 1000)
        phone_pad = int(SR * max(0.0, self.phone_delay_getter()) / 1000)

        self._bufs = {
            "bt":    np.zeros((bt_jitter, 2), dtype=np.float32),
            "lp":    np.zeros((wired_pad + bt_jitter, 2), dtype=np.float32),
            "ext":   np.zeros((wired_pad + bt_jitter, 2), dtype=np.float32),
            "tab":   np.zeros((tab_pad + bt_jitter, 2), dtype=np.float32),
            "phone": np.zeros((phone_pad + bt_jitter, 2), dtype=np.float32),
        }

        self._running = True

        def make_out(key):
            def out_cb(_in, frame_count, _ti, _st):
                if not self._running:
                    return (np.zeros((frame_count, 2), np.float32).tobytes(), pyaudio.paComplete)
                with self._lock:
                    b = self._bufs[key]
                    if len(b) >= frame_count:
                        chunk = b[:frame_count]
                        self._bufs[key] = b[frame_count:]
                    else:
                        chunk = np.zeros((frame_count, 2), dtype=np.float32)
                return (chunk.astype(np.float32).tobytes(), pyaudio.paContinue)
            return out_cb

        try:
            self._streams = []
            for key, dev, _del in outs:
                s = self._pa.open(format=pyaudio.paFloat32, channels=2, rate=SR,
                                  output=True, output_device_index=dev["index"],
                                  frames_per_buffer=self.CHUNK, stream_callback=make_out(key))
                self._streams.append(s)
            for s in self._streams:
                s.start_stream()

            threading.Thread(target=self._master_pump, args=(outs, wifi_devs, bt_jitter), daemon=True).start()
            self.log_cb(f"▶ Master-clock Metronome running on {len(outs) + len(wifi_devs)} device(s).")
            return True
        except Exception as exc:
            self.log_cb(f"✗ Metronome error: {exc}")
            self.stop()
            return False

    def _master_pump(self, outs, wifi_devs, bt_jitter):
        try:
            ctypes.windll.winmm.timeBeginPeriod(1)
        except Exception:
            pass
        tick = make_tone(MET_FREQ, MET_DUR, channels=2)
        pos = 0
        t_next = time.perf_counter()
        chunk_s = self.CHUNK / SR
        try:
            while self._running:
                total_delay_s = max(0.0, self.delay_getter()) / 1000.0
                cycle_samps = max(int(SR * MET_INTERVAL), int(SR * (total_delay_s + MET_DUR + 0.20)))

                # Generate 20ms master chunk on sample grid
                chunk = np.zeros((self.CHUNK, 2), dtype=np.float32)
                for j in range(self.CHUNK):
                    p = (pos + j) % cycle_samps
                    if p < len(tick):
                        chunk[j] = tick[p]
                pos = (pos + self.CHUNK) % cycle_samps

                gains = self.gains_getter()
                wired_pad = int(SR * max(0.0, self.delay_getter()) / 1000)
                pads = {
                    "bt":    bt_jitter,
                    "lp":    wired_pad + bt_jitter,
                    "ext":   wired_pad + bt_jitter,
                    "tab":   int(SR * max(0.0, self.tab_delay_getter()) / 1000) + bt_jitter,
                    "phone": int(SR * max(0.0, self.phone_delay_getter()) / 1000) + bt_jitter,
                }

                wifi_send = []
                with self._lock:
                    for key, _dev, _del in outs:
                        self._bufs[key] = np.vstack([self._bufs[key], chunk * gains[key]])
                        if len(self._bufs[key]) > pads[key] + SR // 4:
                            self._bufs[key] = self._bufs[key][-(pads[key] + self.CHUNK):]
                    for wk in wifi_devs:
                        self._bufs[wk] = np.vstack([self._bufs[wk], chunk * gains[wk]])
                        if len(self._bufs[wk]) >= self.CHUNK:
                            wchunk = self._bufs[wk][:self.CHUNK]
                            self._bufs[wk] = self._bufs[wk][self.CHUNK:]
                            if len(self._bufs[wk]) > pads[wk] + SR // 4:
                                self._bufs[wk] = self._bufs[wk][-(pads[wk] + self.CHUNK):]
                            wifi_send.append((wk, wchunk))

                for wk, wchunk in wifi_send:
                    self.tab_srv.push_pcm(wk, wchunk)

                t_next += chunk_s
                dt = t_next - time.perf_counter()
                if dt > 0:
                    time.sleep(dt)
                elif dt < -0.1:
                    t_next = time.perf_counter()
        finally:
            try:
                ctypes.windll.winmm.timeEndPeriod(1)
            except Exception:
                pass

    def stop(self):
        self._running = False
        for s in self._streams:
            try:
                s.stop_stream(); s.close()
            except Exception:
                pass
        self._streams = []
        if self._pa:
            try:
                self._pa.terminate()
            except Exception:
                pass
            self._pa = None
        self.log_cb("■ Metronome stopped.")


class RoleRouter:
    """
    Flexible 5.1 / 2.0 router: reads VB-Cable (preferred) or Soundcore loopback,
    splits channels by each device's assigned role ('Front L/R', 'Center', 'Rear L/R', 'Off'),
    and applies exact wired / tablet delay buffers.
    """

    def __init__(self, delay_getter, tab_delay_getter, phone_delay_getter, roles_getter, gains_getter, enabled_getter, tab_srv, log_cb):
        self.delay_getter       = delay_getter
        self.tab_delay_getter   = tab_delay_getter
        self.phone_delay_getter = phone_delay_getter
        self.roles_getter       = roles_getter
        self.gains_getter       = gains_getter
        self.enabled_getter     = enabled_getter
        self.tab_srv            = tab_srv
        self.log_cb             = log_cb
        self._running           = False
        self._pa                = None
        self._streams           = []
        self._lock              = threading.Lock()
        self._bufs              = {"bt": np.zeros((0, 2), np.float32), "lp": np.zeros((0, 2), np.float32), "ext": np.zeros((0, 2), np.float32)}
        self._wifi_bufs         = {"tab": np.zeros((0, 2), np.float32), "phone": np.zeros((0, 2), np.float32)}
        self._active            = False

    @staticmethod
    def _extract_role(arr, in_ch, role):
        n = len(arr)
        if role == "Off":
            return np.zeros((n, 2), dtype=np.float32)
        if in_ch >= 6:
            fl, fr, fc, _lfe, bl, br = arr[:, 0], arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4], arr[:, 5]
            if role == "Front L/R":
                return np.column_stack([fl, fr])
            if role == "Center":
                return np.column_stack([fc, fc])
            if role == "Rear L/R":
                return np.column_stack([bl, br])
        else:
            if role == "Center":
                m = 0.5 * (arr[:, 0] + arr[:, 1])
                return np.column_stack([m, m])
            return arr[:, :2].copy()
        return np.zeros((n, 2), dtype=np.float32)

    def start(self):
        if not HAS_PYAUDIO:
            self.log_cb("✗ pyaudiowpatch not installed.")
            return False

        self._pa = pyaudio.PyAudio()
        wasapi_idx = self._pa.get_host_api_info_by_type(pyaudio.paWASAPI)["index"]
        enabled = self.enabled_getter()

        cable_in = bt_out = lp_out = ext_out = bt_loop = None
        for d in self._pa.get_loopback_device_info_generator():
            nm = d["name"].lower()
            if "cable input" in nm and d["maxInputChannels"] >= 2:
                cable_in = d
            elif "soundcore" in nm and d["maxInputChannels"] >= 2:
                bt_loop = d

        for i in range(self._pa.get_device_count()):
            d = self._pa.get_device_info_by_index(i)
            if d["hostApi"] != wasapi_idx or d.get("isLoopbackDevice"):
                continue
            nm = d["name"].lower()
            if cable_in is None and d["maxInputChannels"] >= 2 and "cable output" in nm:
                cable_in = d
            elif d["maxOutputChannels"] >= 2 and "soundcore" in nm:
                bt_out = d
            elif d["maxOutputChannels"] >= 2 and "realtek" in nm and "speaker" in nm:
                lp_out = d
            elif d["maxOutputChannels"] >= 2 and "realtek" in nm and "headphone" in nm:
                ext_out = d

        src_dev = cable_in if cable_in is not None else bt_loop
        if src_dev is None:
            self.log_cb("✗ No CABLE or Soundcore Loopback input found.")
            self._pa.terminate(); self._pa = None
            return False

        in_ch = 6 if src_dev["maxInputChannels"] >= 6 else 2
        is_cable = (cable_in is not None)
        bt_jitter = 1920
        delay_f = int(SR * max(0.0, self.delay_getter()) / 1000)

        self._running = True
        self._active  = False
        self._bufs = {
            "bt":  np.zeros((bt_jitter, 2), dtype=np.float32),
            "lp":  np.zeros((delay_f + bt_jitter, 2), dtype=np.float32),
            "ext": np.zeros((delay_f + bt_jitter, 2), dtype=np.float32),
        }
        self._wifi_bufs = {
            "tab":   np.zeros((int(SR * max(0.0, self.tab_delay_getter()) / 1000), 2), dtype=np.float32),
            "phone": np.zeros((int(SR * max(0.0, self.phone_delay_getter()) / 1000), 2), dtype=np.float32),
        }

        def in_cb(in_data, frame_count, time_info, status):
            if not self._running:
                return (None, pyaudio.paComplete)
            arr = np.frombuffer(in_data, dtype=np.float32).reshape(-1, in_ch)
            roles = self.roles_getter()
            gains = self.gains_getter()

            bt_sig    = self._extract_role(arr, in_ch, roles["bt"])    * gains["bt"]
            lp_sig    = self._extract_role(arr, in_ch, roles["lp"])    * gains["lp"]
            ext_sig   = self._extract_role(arr, in_ch, roles["ext"])   * gains["ext"]
            tab_sig   = self._extract_role(arr, in_ch, roles["tab"])   * gains["tab"]
            phone_sig = self._extract_role(arr, in_ch, roles["phone"]) * gains["phone"]

            wifi_chunks = {}
            with self._lock:
                target = int(SR * max(0.0, self.delay_getter()) / 1000)
                w_pads = {
                    "tab":   int(SR * max(0.0, self.tab_delay_getter()) / 1000),
                    "phone": int(SR * max(0.0, self.phone_delay_getter()) / 1000),
                }
                if not self._active:
                    self._bufs["bt"]  = np.zeros((bt_jitter, 2), dtype=np.float32)
                    self._bufs["lp"]  = np.zeros((target + bt_jitter, 2), dtype=np.float32)
                    self._bufs["ext"] = np.zeros((target + bt_jitter, 2), dtype=np.float32)
                    for wk in ("tab", "phone"):
                        self._wifi_bufs[wk] = np.zeros((w_pads[wk], 2), dtype=np.float32)
                    self._active = True

                self._bufs["bt"]  = np.vstack([self._bufs["bt"], bt_sig])
                self._bufs["lp"]  = np.vstack([self._bufs["lp"], lp_sig])
                self._bufs["ext"] = np.vstack([self._bufs["ext"], ext_sig])

                if len(self._bufs["bt"]) > bt_jitter + 2400:
                    self._bufs["bt"] = self._bufs["bt"][-(bt_jitter + frame_count):]
                for k in ("lp", "ext"):
                    if len(self._bufs[k]) > target + bt_jitter + 2400:
                        self._bufs[k] = self._bufs[k][-(target + bt_jitter + frame_count):]

                for wk, wsig in (("tab", tab_sig), ("phone", phone_sig)):
                    if enabled.get(wk) and self.tab_srv and self.tab_srv.client_count(wk) > 0:
                        self._wifi_bufs[wk] = np.vstack([self._wifi_bufs[wk], wsig])
                        pad = w_pads[wk]
                        if len(self._wifi_bufs[wk]) >= pad + frame_count:
                            wifi_chunks[wk] = self._wifi_bufs[wk][:frame_count]
                            self._wifi_bufs[wk] = self._wifi_bufs[wk][frame_count:]
                        if len(self._wifi_bufs[wk]) > pad + 2400:
                            self._wifi_bufs[wk] = self._wifi_bufs[wk][-(pad + frame_count):]

            for wk, chunk in wifi_chunks.items():
                self.tab_srv.push_pcm(wk, chunk)
            return (None, pyaudio.paContinue)

        def make_out(key):
            def out_cb(in_data, frame_count, time_info, status):
                if not self._running:
                    return (np.zeros((frame_count, 2), np.float32).tobytes(), pyaudio.paComplete)
                with self._lock:
                    b = self._bufs[key]
                    if len(b) >= frame_count:
                        chunk = b[:frame_count]
                        self._bufs[key] = b[frame_count:]
                    else:
                        if key == "lp":
                            self._active = False
                        chunk = np.zeros((frame_count, 2), dtype=np.float32)
                return (chunk.astype(np.float32).tobytes(), pyaudio.paContinue)
            return out_cb

        try:
            self._streams = []
            s_in = self._pa.open(format=pyaudio.paFloat32, channels=in_ch, rate=SR,
                                 input=True, input_device_index=src_dev["index"],
                                 frames_per_buffer=960, stream_callback=in_cb)
            self._streams.append(s_in)

            out_map = []
            if is_cable and enabled.get("bt") and bt_out:
                out_map.append(("bt", bt_out))
            if enabled.get("lp") and lp_out:
                out_map.append(("lp", lp_out))
            if enabled.get("ext") and ext_out:
                out_map.append(("ext", ext_out))

            for key, dev in out_map:
                s_out = self._pa.open(format=pyaudio.paFloat32, channels=2, rate=SR,
                                      output=True, output_device_index=dev["index"],
                                      frames_per_buffer=960, stream_callback=make_out(key))
                self._streams.append(s_out)

            for s in self._streams:
                s.start_stream()
            mode_txt = f"{in_ch}ch CABLE" if is_cable else "Soundcore Loopback"
            self.log_cb(f"✓ PotPlayer Bridge started ({mode_txt}, delay={self.delay_getter():.1f} ms)")
            return True
        except Exception as exc:
            self.log_cb(f"✗ Bridge error: {exc}")
            self.stop()
            return False

    def stop(self):
        self._running = False
        for s in self._streams:
            try:
                s.stop_stream(); s.close()
            except Exception:
                pass
        self._streams = []
        if self._pa:
            try:
                self._pa.terminate()
            except Exception:
                pass
            self._pa = None
        self.log_cb("■ PotPlayer Bridge stopped.")


# ══════════════════════════════════════════════════════════════════════════════
# GUIDED WIZARD GUI
# ══════════════════════════════════════════════════════════════════════════════
ROLES = ["Front L/R", "Center", "Rear L/R", "Off"]


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Multi-Channel Auto-Sync Audio Router")
        self.geometry("620x660")
        self.resizable(False, False)
        self.configure(bg="#1e1e2e")

        self._step = 0
        self._calibrator = None
        self._metronome  = None
        self._bridge     = None

        self._delay_ms       = 250.0
        self._tab_delay_ms   = 160.0
        self._phone_delay_ms = 160.0

        self._dev_count_var = tk.IntVar(value=3)
        self._use_vars = {
            "bt":    tk.BooleanVar(value=True),
            "lp":    tk.BooleanVar(value=True),
            "ext":   tk.BooleanVar(value=False),
            "tab":   tk.BooleanVar(value=True),
            "phone": tk.BooleanVar(value=False),
        }
        self._role_vars = {
            "bt":    tk.StringVar(value="Front L/R"),
            "lp":    tk.StringVar(value="Off"),
            "ext":   tk.StringVar(value="Center"),
            "tab":   tk.StringVar(value="Rear L/R"),
            "phone": tk.StringVar(value="Center"),
        }
        self._gain_vars = {
            "bt":    tk.DoubleVar(value=100.0),
            "lp":    tk.DoubleVar(value=100.0),
            "ext":   tk.DoubleVar(value=100.0),
            "tab":   tk.DoubleVar(value=100.0),
            "phone": tk.DoubleVar(value=100.0),
        }

        self._tab_srv = TabletCenterServer(
            port=8765, log_cb=self._log_line, status_cb=self._on_tab_status
        )
        self._tab_srv.start()

        self._build_shell()
        self._load_config()
        self._show_step(0)

    def _build_shell(self):
        tk.Label(self, text="Multi-Channel Auto-Sync Audio Router",
                 font=("Consolas", 14, "bold"), bg="#1e1e2e", fg="#cba6f7").pack(pady=(12, 4))

        # Step indicator bar
        self._step_bar = tk.Frame(self, bg="#181825", pady=6)
        self._step_bar.pack(fill="x", padx=16, pady=(0, 8))
        self._step_labels = []
        for idx, title in enumerate(["1. Devices", "2. Roles & Vol", "3. Auto-Sync", "4. Play"]):
            lbl = tk.Label(self._step_bar, text=title, font=("Consolas", 10, "bold"),
                           bg="#181825", fg="#6c7086", padx=12)
            lbl.pack(side="left", expand=True)
            self._step_labels.append(lbl)

        # Dynamic step container
        self._body = tk.Frame(self, bg="#1e1e2e")
        self._body.pack(fill="both", expand=True, padx=16, pady=4)

        # Log area
        log_frame = tk.LabelFrame(self, text=" Log ", font=("Consolas", 10, "bold"),
                                  bg="#1e1e2e", fg="#89b4fa", bd=1, relief=tk.GROOVE)
        log_frame.pack(fill="x", padx=16, pady=(4, 10))
        self._log = tk.Text(log_frame, height=8, font=("Consolas", 9),
                            bg="#181825", fg="#cdd6f4", relief=tk.FLAT, state="disabled")
        sb = tk.Scrollbar(log_frame, command=self._log.yview)
        self._log.configure(yscrollcommand=sb.set)
        self._log.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)
        sb.pack(side="right", fill="y", pady=4)

    def _log_line(self, msg):
        def _do():
            self._log.configure(state="normal")
            self._log.insert("end", msg + "\n")
            self._log.see("end")
            self._log.configure(state="disabled")
        self.after(0, _do)

    def _on_tab_status(self, _count):
        def _do():
            for key, lbl_attr in (("tab", "_tab_status_lbl"), ("phone", "_phone_status_lbl")):
                lbl = getattr(self, lbl_attr, None)
                if lbl is not None and lbl.winfo_exists():
                    c = self._tab_srv.client_count(key)
                    lbl.configure(
                        text=f"● Connected ({c})" if c else "○ Not connected",
                        fg="#a6e3a1" if c else "#f38ba8",
                    )
        self.after(0, _do)

    def _show_step(self, step):
        self._step = step
        for i, lbl in enumerate(self._step_labels):
            lbl.configure(fg="#a6e3a1" if i == step else "#6c7086")
        for w in self._body.winfo_children():
            w.destroy()

        if step == 0:
            self._build_step1()
        elif step == 1:
            self._build_step2()
        elif step == 2:
            self._build_step3()
        elif step == 3:
            self._build_step4()

    # ── STEP 1: SELECT HOW MANY & WHICH DEVICES ────────────────────────────────
    def _build_step1(self):
        resolve_sd_devices()
        F = ("Consolas", 10)
        HF = ("Consolas", 11, "bold")

        tk.Label(self._body, text="How many speakers are you connecting?",
                 font=HF, bg="#1e1e2e", fg="#89b4fa").pack(anchor="w", pady=(4, 6))

        cnt_row = tk.Frame(self._body, bg="#1e1e2e")
        cnt_row.pack(fill="x", pady=(0, 10))
        for n in (2, 3, 4):
            tk.Radiobutton(
                cnt_row, text=f"{n} Devices", variable=self._dev_count_var, value=n,
                font=F, bg="#1e1e2e", fg="#cdd6f4", selectcolor="#313244",
                activebackground="#1e1e2e", command=self._apply_device_count
            ).pack(side="left", padx=(0, 16))

        dev_box = tk.LabelFrame(self._body, text=" Select Active Devices ", font=HF,
                                bg="#1e1e2e", fg="#89b4fa", bd=1, relief=tk.GROOVE)
        dev_box.pack(fill="x", pady=4)

        items = [
            ("bt",    "Soundcore Bluetooth", BT_DEV is not None),
            ("lp",    "Laptop Speakers",     LAPTOP_DEV is not None),
            ("ext",   "Ext Wired (3.5mm)",   EXT_DEV is not None),
            ("tab",   "Wi-Fi Tab (S7 FE)",   True),
            ("phone", "Wi-Fi Phone (S24 FE)",True),
        ]
        for key, label, avail in items:
            row = tk.Frame(dev_box, bg="#1e1e2e")
            row.pack(fill="x", padx=10, pady=3)
            tk.Checkbutton(
                row, text=label, variable=self._use_vars[key],
                font=F, bg="#1e1e2e", fg="#cdd6f4", selectcolor="#313244",
                activebackground="#1e1e2e"
            ).pack(side="left")
            if key in ("tab", "phone"):
                cnt = self._tab_srv.client_count(key)
                lbl = tk.Label(
                    row, text=f"● Connected ({cnt})" if cnt else "○ Not connected",
                    font=F, bg="#1e1e2e", fg="#a6e3a1" if cnt else "#f38ba8"
                )
                lbl.pack(side="right")
                if key == "tab":
                    self._tab_status_lbl = lbl
                else:
                    self._phone_status_lbl = lbl
            else:
                tk.Label(
                    row, text="✓ Ready" if avail else "○ Not detected",
                    font=F, bg="#1e1e2e", fg="#a6e3a1" if avail else "#6c7086"
                ).pack(side="right")

        # Tablet QR & URL helper
        tab_row = tk.Frame(self._body, bg="#1e1e2e")
        tab_row.pack(fill="x", pady=(10, 4))
        tk.Label(tab_row, text=f"Tab URL: http://{get_lan_ip()}:8765",
                 font=F, bg="#1e1e2e", fg="#94e2d5").pack(side="left")
        tk.Button(tab_row, text="📱 Show QR Code", font=F, bg="#89b4fa", fg="#1e1e2e",
                  relief=tk.FLAT, padx=10, pady=3, command=self._show_qr).pack(side="right")

        nav = tk.Frame(self._body, bg="#1e1e2e")
        nav.pack(side="bottom", fill="x", pady=8)
        tk.Button(nav, text="Next: Roles & Volume →", font=HF, bg="#a6e3a1", fg="#1e1e2e",
                  relief=tk.FLAT, padx=14, pady=6, command=lambda: self._show_step(1)).pack(side="right")

    def _apply_device_count(self):
        n = self._dev_count_var.get()
        if n == 2:
            self._use_vars["bt"].set(True)
            self._use_vars["lp"].set(True)
            self._use_vars["ext"].set(False)
            self._use_vars["tab"].set(False)
        elif n == 3:
            self._use_vars["bt"].set(True)
            self._use_vars["lp"].set(EXT_DEV is None)
            self._use_vars["ext"].set(EXT_DEV is not None)
            self._use_vars["tab"].set(True)
        else:
            for k in self._use_vars:
                self._use_vars[k].set(True)

    # ── STEP 2: ASSIGN ROLES & VOLUMES ─────────────────────────────────────────
    def _build_step2(self):
        F = ("Consolas", 10)
        HF = ("Consolas", 11, "bold")
        tk.Label(self._body, text="Assign Audio Role & Volume for Each Device",
                 font=HF, bg="#1e1e2e", fg="#89b4fa").pack(anchor="w", pady=(4, 8))

        names = {
            "bt": "Soundcore BT", "lp": "Laptop Speaker",
            "ext": "Ext Wired", "tab": "Wi-Fi Tab (S7 FE)", "phone": "Wi-Fi Phone (S24 FE)",
        }
        for key in ("bt", "lp", "ext", "tab", "phone"):
            if not self._use_vars[key].get():
                continue
            row = tk.Frame(self._body, bg="#181825", pady=6, padx=8)
            row.pack(fill="x", pady=4)
            tk.Label(row, text=f"{names[key]:<16}", font=F, bg="#181825", fg="#cdd6f4").pack(side="left")
            ttk.Combobox(row, textvariable=self._role_vars[key], values=ROLES,
                         state="readonly", width=11).pack(side="left", padx=8)
            tk.Scale(row, variable=self._gain_vars[key], from_=0, to=150, resolution=5,
                     orient=tk.HORIZONTAL, length=130, showvalue=True,
                     bg="#313244", fg="#cdd6f4", troughcolor="#45475a",
                     highlightthickness=0, bd=0,
                     command=lambda _v: self._save_config()).pack(side="right")
            tk.Label(row, text="Vol%", font=F, bg="#181825", fg="#a6adc8").pack(side="right", padx=(0, 4))

        btn_row2 = tk.Frame(self._body, bg="#1e1e2e")
        btn_row2.pack(pady=10)
        tk.Button(btn_row2, text="🔊 Test Active Speakers", font=F, bg="#f9e2af", fg="#1e1e2e",
                  relief=tk.FLAT, padx=12, pady=5, command=self._test_volumes).pack(side="left", padx=6)
        tk.Button(btn_row2, text="🗺 Room Visualizer", font=F, bg="#89b4fa", fg="#1e1e2e",
                  relief=tk.FLAT, padx=12, pady=5, command=self._show_visualizer).pack(side="left", padx=6)

        nav = tk.Frame(self._body, bg="#1e1e2e")
        nav.pack(side="bottom", fill="x", pady=8)
        tk.Button(nav, text="← Back", font=F, bg="#313244", fg="#cdd6f4",
                  relief=tk.FLAT, padx=12, pady=6, command=lambda: self._show_step(0)).pack(side="left")
        tk.Button(nav, text="Next: Sync Calibration →", font=HF, bg="#a6e3a1", fg="#1e1e2e",
                  relief=tk.FLAT, padx=14, pady=6, command=lambda: self._show_step(2)).pack(side="right")

    # ── STEP 3: SYNC OR SKIP ───────────────────────────────────────────────────
    def _build_step3(self):
        F = ("Consolas", 10)
        HF = ("Consolas", 11, "bold")
        tk.Label(self._body, text="Auto-Sync Calibration",
                 font=HF, bg="#1e1e2e", fg="#89b4fa").pack(anchor="w", pady=(4, 6))
        tk.Label(self._body,
                 text=f"Saved delays: BT = {self._delay_ms:.1f} ms | Tab = {self._tab_delay_ms:.1f} ms\n"
                      "Run 10-ping mic calibration now, or Skip to use saved values.",
                 font=F, bg="#1e1e2e", fg="#cdd6f4", justify="left").pack(anchor="w", pady=(0, 12))

        self._ping_var = tk.IntVar(value=0)
        ttk.Progressbar(self._body, variable=self._ping_var, maximum=N_PINGS, length=460).pack(pady=6)
        self._cal_lbl = tk.Label(self._body, text="Ready", font=HF, bg="#1e1e2e", fg="#a6e3a1")
        self._cal_lbl.pack(pady=6)

        btns = tk.Frame(self._body, bg="#1e1e2e")
        btns.pack(pady=12)
        self._btn_auto_cal = tk.Button(btns, text="▶  Run Auto-Sync Now", font=HF,
                                       bg="#89b4fa", fg="#1e1e2e", relief=tk.FLAT,
                                       padx=14, pady=8, command=self._run_auto_sync)
        self._btn_auto_cal.pack(side="left", padx=8)
        tk.Button(btns, text="⏭  Skip (Use Saved)", font=HF,
                  bg="#cba6f7", fg="#1e1e2e", relief=tk.FLAT,
                  padx=14, pady=8, command=lambda: self._show_step(3)).pack(side="left", padx=8)

        nav = tk.Frame(self._body, bg="#1e1e2e")
        nav.pack(side="bottom", fill="x", pady=8)
        tk.Button(nav, text="← Back", font=F, bg="#313244", fg="#cdd6f4",
                  relief=tk.FLAT, padx=12, pady=6, command=lambda: self._show_step(1)).pack(side="left")

    def _run_auto_sync(self):
        self._btn_auto_cal.configure(state="disabled")
        self._ping_var.set(0)

        def _after_phone(ph_ms):
            def _ui():
                if ph_ms > 0:
                    self._phone_delay_ms = max(0.0, round(self._delay_ms - ph_ms, 1))
                    self._save_config()
                self._btn_auto_cal.configure(state="normal")
                self._show_step(3)
            self.after(0, _ui)

        def _run_phone():
            if self._use_vars["phone"].get() and self._tab_srv.client_count("phone") > 0:
                self._ping_var.set(0)
                self._cal_lbl.configure(text="Calibrating Wi-Fi Phone ...")
                self._calibrator = TabletCalibrator(
                    self._tab_srv, "phone",
                    lambda n, d: self.after(0, lambda: (self._ping_var.set(n), self._cal_lbl.configure(text=f"Phone Ping {n}/{N_PINGS}: {d:.1f} ms"))),
                    _after_phone, self._log_line,
                )
                threading.Thread(target=self._calibrator.run, daemon=True).start()
            else:
                self._btn_auto_cal.configure(state="normal")
                self._show_step(3)

        def _after_tab(tab_net_ms):
            def _ui():
                if tab_net_ms > 0:
                    self._tab_delay_ms = max(0.0, round(self._delay_ms - tab_net_ms, 1))
                    self._save_config()
                _run_phone()
            self.after(0, _ui)

        def _after_bt(bt_ms):
            def _ui():
                if bt_ms > 0:
                    self._delay_ms = round(bt_ms, 1)
                    self._save_config()
                if self._use_vars["tab"].get() and self._tab_srv.client_count("tab") > 0:
                    self._ping_var.set(0)
                    self._cal_lbl.configure(text="Calibrating Wi-Fi Tab ...")
                    self._calibrator = TabletCalibrator(
                        self._tab_srv, "tab",
                        lambda n, d: self.after(0, lambda: (self._ping_var.set(n), self._cal_lbl.configure(text=f"Tab Ping {n}/{N_PINGS}: {d:.1f} ms"))),
                        _after_tab, self._log_line,
                    )
                    threading.Thread(target=self._calibrator.run, daemon=True).start()
                else:
                    _run_phone()
            self.after(0, _ui)

        if self._use_vars["bt"].get():
            self._cal_lbl.configure(text="Calibrating Bluetooth ...")
            self._calibrator = Calibrator(
                lambda n, d: self.after(0, lambda: (self._ping_var.set(n), self._cal_lbl.configure(text=f"BT Ping {n}/{N_PINGS}: {d:.1f} ms"))),
                _after_bt, self._log_line,
            )
            threading.Thread(target=self._calibrator.run, daemon=True).start()
        else:
            _after_bt(0.0)

    # ── STEP 4: PLAYBACK & +/- TYPEABLE DELAY CONTROLS (NO SLIDER) ─────────────
    def _build_step4(self):
        F = ("Consolas", 10)
        HF = ("Consolas", 11, "bold")
        tk.Label(self._body, text="Live Synced Playback & Exact Delay Controls",
                 font=HF, bg="#1e1e2e", fg="#89b4fa").pack(anchor="w", pady=(4, 8))

        self._bt_delay_entry_var    = tk.StringVar(value=f"{self._delay_ms:.1f}")
        self._tab_delay_entry_var   = tk.StringVar(value=f"{self._tab_delay_ms:.1f}")
        self._phone_delay_entry_var = tk.StringVar(value=f"{self._phone_delay_ms:.1f}")

        self._make_delay_row("Wired Sync Delay (ms):", self._bt_delay_entry_var, self._nudge_bt_delay, self._apply_bt_delay)
        if self._use_vars["tab"].get():
            self._make_delay_row("Wi-Fi Tab Delay (ms):", self._tab_delay_entry_var, self._nudge_tab_delay, self._apply_tab_delay)
        if self._use_vars["phone"].get():
            self._make_delay_row("Wi-Fi Phone Delay (ms):", self._phone_delay_entry_var, self._nudge_phone_delay, self._apply_phone_delay)

        # Playback buttons
        row1 = tk.Frame(self._body, bg="#1e1e2e")
        row1.pack(fill="x", pady=(14, 6))
        self._btn_bridge = tk.Button(row1, text="▶  Start PotPlayer Bridge", font=HF,
                                     bg="#cba6f7", fg="#1e1e2e", relief=tk.FLAT,
                                     padx=12, pady=6, command=self._start_bridge)
        self._btn_bridge.pack(side="left", padx=(0, 8))
        self._btn_stop_bridge = tk.Button(row1, text="■  Stop Bridge", font=HF,
                                          bg="#f38ba8", fg="#1e1e2e", relief=tk.FLAT,
                                          padx=12, pady=6, state="disabled", command=self._stop_bridge)
        self._btn_stop_bridge.pack(side="left")

        row2 = tk.Frame(self._body, bg="#1e1e2e")
        row2.pack(fill="x", pady=6)
        self._btn_met = tk.Button(row2, text="▶  Start Metronome", font=F,
                                  bg="#a6e3a1", fg="#1e1e2e", relief=tk.FLAT,
                                  padx=12, pady=5, command=self._start_met)
        self._btn_met.pack(side="left", padx=(0, 8))
        self._btn_stop_met = tk.Button(row2, text="■  Stop Metronome", font=F,
                                       bg="#f38ba8", fg="#1e1e2e", relief=tk.FLAT,
                                       padx=12, pady=5, state="disabled", command=self._stop_met)
        self._btn_stop_met.pack(side="left", padx=(0, 8))
        tk.Button(row2, text="🗺 Room Visualizer", font=F, bg="#89b4fa", fg="#1e1e2e",
                  relief=tk.FLAT, padx=12, pady=5, command=self._show_visualizer).pack(side="left")

        nav = tk.Frame(self._body, bg="#1e1e2e")
        nav.pack(side="bottom", fill="x", pady=8)
        tk.Button(nav, text="← Back to Sync", font=F, bg="#313244", fg="#cdd6f4",
                  relief=tk.FLAT, padx=12, pady=6, command=lambda: self._show_step(2)).pack(side="left")

    def _make_delay_row(self, title, str_var, nudge_fn, apply_fn):
        F = ("Consolas", 10)
        row = tk.Frame(self._body, bg="#181825", pady=8, padx=10)
        row.pack(fill="x", pady=4)
        tk.Label(row, text=title, font=F, bg="#181825", fg="#cdd6f4", width=22, anchor="w").pack(side="left")
        for delta in (-10, -1):
            tk.Button(row, text=f"{delta:+d}", font=F, bg="#313244", fg="#cdd6f4",
                      relief=tk.FLAT, width=4, command=lambda d=delta: nudge_fn(d)).pack(side="left", padx=2)
        entry = tk.Entry(row, textvariable=str_var, font=("Consolas", 11, "bold"),
                         width=8, justify="center", bg="#11111b", fg="#a6e3a1",
                         insertbackground="#cdd6f4", relief=tk.FLAT)
        entry.pack(side="left", padx=6)
        entry.bind("<Return>", lambda _e: apply_fn())
        for delta in (1, 10):
            tk.Button(row, text=f"{delta:+d}", font=F, bg="#313244", fg="#cdd6f4",
                      relief=tk.FLAT, width=4, command=lambda d=delta: nudge_fn(d)).pack(side="left", padx=2)
        tk.Button(row, text="Set", font=F, bg="#89b4fa", fg="#1e1e2e",
                  relief=tk.FLAT, padx=8, command=apply_fn).pack(side="right")

    def _nudge_bt_delay(self, delta):
        self._delay_ms = max(0.0, round(self._delay_ms + delta, 1))
        self._bt_delay_entry_var.set(f"{self._delay_ms:.1f}")
        self._save_config()

    def _apply_bt_delay(self):
        try:
            self._delay_ms = max(0.0, float(self._bt_delay_entry_var.get()))
            self._bt_delay_entry_var.set(f"{self._delay_ms:.1f}")
            self._save_config()
            self._log_line(f"Wired delay set to {self._delay_ms:.1f} ms")
        except ValueError:
            self._bt_delay_entry_var.set(f"{self._delay_ms:.1f}")

    def _nudge_tab_delay(self, delta):
        self._tab_delay_ms = max(0.0, round(self._tab_delay_ms + delta, 1))
        self._tab_delay_entry_var.set(f"{self._tab_delay_ms:.1f}")
        self._save_config()

    def _apply_tab_delay(self):
        try:
            self._tab_delay_ms = max(0.0, float(self._tab_delay_entry_var.get()))
            self._tab_delay_entry_var.set(f"{self._tab_delay_ms:.1f}")
            self._save_config()
            self._log_line(f"Wi-Fi Tab delay set to {self._tab_delay_ms:.1f} ms")
        except ValueError:
            self._tab_delay_entry_var.set(f"{self._tab_delay_ms:.1f}")

    def _nudge_phone_delay(self, delta):
        self._phone_delay_ms = max(0.0, round(self._phone_delay_ms + delta, 1))
        self._phone_delay_entry_var.set(f"{self._phone_delay_ms:.1f}")
        self._save_config()

    def _apply_phone_delay(self):
        try:
            self._phone_delay_ms = max(0.0, float(self._phone_delay_entry_var.get()))
            self._phone_delay_entry_var.set(f"{self._phone_delay_ms:.1f}")
            self._save_config()
            self._log_line(f"Wi-Fi Phone delay set to {self._phone_delay_ms:.1f} ms")
        except ValueError:
            self._phone_delay_entry_var.set(f"{self._phone_delay_ms:.1f}")

    # ── HELPERS & ACTIONS ──────────────────────────────────────────────────────
    def _gains_dict(self):
        return {k: float(v.get()) / 100.0 for k, v in self._gain_vars.items()}

    def _roles_dict(self):
        return {k: v.get() for k, v in self._role_vars.items()}

    def _enabled_dict(self):
        return {k: bool(v.get()) for k, v in self._use_vars.items()}

    def _start_bridge(self):
        self._stop_met()
        self._stop_bridge()
        self._bridge = RoleRouter(
            delay_getter       = lambda: self._delay_ms,
            tab_delay_getter   = lambda: self._tab_delay_ms,
            phone_delay_getter = lambda: self._phone_delay_ms,
            roles_getter       = self._roles_dict,
            gains_getter       = self._gains_dict,
            enabled_getter     = self._enabled_dict,
            tab_srv            = self._tab_srv,
            log_cb             = self._log_line,
        )
        if self._bridge.start():
            self._btn_bridge.configure(state="disabled")
            self._btn_stop_bridge.configure(state="normal")
        else:
            self._bridge = None

    def _stop_bridge(self):
        if self._bridge:
            self._bridge.stop()
            self._bridge = None
        if hasattr(self, "_btn_bridge") and self._btn_bridge.winfo_exists():
            self._btn_bridge.configure(state="normal")
            self._btn_stop_bridge.configure(state="disabled")

    def _start_met(self):
        self._stop_bridge()
        self._stop_met()
        self._metronome = MetronomePlayer(
            delay_getter       = lambda: self._delay_ms,
            tab_delay_getter   = lambda: self._tab_delay_ms,
            phone_delay_getter = lambda: self._phone_delay_ms,
            gains_getter       = self._gains_dict,
            enabled_getter     = self._enabled_dict,
            tab_srv            = self._tab_srv,
            log_cb             = self._log_line,
        )
        if self._metronome.start():
            self._btn_met.configure(state="disabled")
            self._btn_stop_met.configure(state="normal")
        else:
            self._metronome = None

    def _stop_met(self):
        if self._metronome:
            self._metronome.stop()
            self._metronome = None
        if hasattr(self, "_btn_met") and self._btn_met.winfo_exists():
            self._btn_met.configure(state="normal")
            self._btn_stop_met.configure(state="disabled")

    def _play_single_device(self, key, channel="LR", on_done=None):
        """Play a 0.45s 880 Hz tone ONLY on the specified device and channel ('L','R','LR')."""
        def _worker():
            ctypes.windll.ole32.CoInitializeEx(None, 0)
            try:
                resolve_sd_devices()
                tone = make_tone(880, 0.45, amp=0.65)
                if channel == "L":
                    tone[:, 1] = 0.0
                elif channel == "R":
                    tone[:, 0] = 0.0
                gain = self._gains_dict()[key]
                if key in ("tab", "phone"):
                    if self._tab_srv.client_count(key) > 0:
                        self._log_line(f"🔊 Solo test: {key.upper()} [{channel}] ({int(gain*100)}%)")
                        self._tab_srv.push_pcm(key, tone * gain)
                        time.sleep(0.5)
                    else:
                        self._log_line(f"✗ {key.upper()} is not connected.")
                else:
                    dev_map = {"bt": BT_DEV, "lp": LAPTOP_DEV, "ext": EXT_DEV}
                    dev = dev_map.get(key)
                    if dev is not None:
                        self._log_line(f"🔊 Solo test: {key.upper()} [{channel}] ({int(gain*100)}%)")
                        with sd.OutputStream(device=dev, samplerate=SR, channels=2, dtype="float32") as spk:
                            spk.write(tone * gain)
                    else:
                        self._log_line(f"✗ {key.upper()} device not detected.")
            except Exception as exc:
                self._log_line(f"  Solo test error ({key}): {exc}")
            finally:
                ctypes.windll.ole32.CoUninitialize()
                if on_done:
                    self.after(0, on_done)

        threading.Thread(target=_worker, daemon=True).start()

    def _show_visualizer(self):
        """Interactive 2D room layout: click any speaker to solo-test its volume."""
        win = tk.Toplevel(self)
        win.title("Room Speaker Visualizer — Click a Speaker to Test")
        win.configure(bg="#11111b")
        win.resizable(False, False)

        W, H = 540, 430
        tk.Label(win, text="Click any speaker below to test ONLY that speaker",
                 font=("Consolas", 10, "bold"), bg="#11111b", fg="#cba6f7").pack(pady=(10, 4))

        canvas = tk.Canvas(win, width=W, height=H, bg="#181825", highlightthickness=0)
        canvas.pack(padx=14, pady=(4, 12))

        # Screen & Listener landmarks
        canvas.create_rectangle(140, 18, 400, 46, fill="#313244", outline="#89b4fa", width=2)
        canvas.create_text(270, 32, text="SCREEN / DISPLAY", fill="#cdd6f4", font=("Consolas", 10, "bold"))

        canvas.create_oval(245, 200, 295, 250, fill="#313244", outline="#f9e2af", width=2)
        canvas.create_text(270, 225, text="YOU", fill="#f9e2af", font=("Consolas", 10, "bold"))

        names = {
            "bt": "Soundcore BT", "lp": "Laptop",
            "ext": "Ext Wired", "tab": "Tab S7 FE", "phone": "Phone S24 FE",
        }
        roles = self._roles_dict()
        gains = self._gains_dict()
        enabled = self._enabled_dict()

        # Map each role to physical room coordinates (cx, cy)
        role_slots = {
            "Front L/R": [(95, 130), (445, 130)],
            "Center":    [(270, 100), (270, 155)],
            "Rear L/R":  [(110, 345), (430, 345)],
            "Off":       [(270, 385)],
        }
        # Track how many devices share a role to offset neatly
        used_count = {r: 0 for r in role_slots}

        def make_card(cx, cy, key, title, sub, channel="LR"):
            w, h = 148, 56
            x1, y1, x2, y2 = cx - w // 2, cy - h // 2, cx + w // 2, cy + h // 2
            rect = canvas.create_rectangle(x1, y1, x2, y2, fill="#313244", outline="#89b4fa", width=2)
            t1 = canvas.create_text(cx, cy - 10, text=title, fill="#cdd6f4", font=("Consolas", 9, "bold"))
            t2 = canvas.create_text(cx, cy + 10, text=sub, fill="#a6adc8", font=("Consolas", 8))

            def on_click(_e, k=key, ch=channel, r=rect, lbl1=t1, lbl2=t2):
                canvas.itemconfig(r, fill="#a6e3a1", outline="#ffffff")
                canvas.itemconfig(lbl1, fill="#11111b")
                canvas.itemconfig(lbl2, fill="#11111b")
                def _reset():
                    if canvas.winfo_exists():
                        canvas.itemconfig(r, fill="#313244", outline="#89b4fa")
                        canvas.itemconfig(lbl1, fill="#cdd6f4")
                        canvas.itemconfig(lbl2, fill="#a6adc8")
                self._play_single_device(k, channel=ch, on_done=_reset)

            for item in (rect, t1, t2):
                canvas.tag_bind(item, "<Button-1>", on_click)

        for key in ("bt", "lp", "ext", "tab", "phone"):
            if not enabled[key]:
                continue
            role = roles[key]
            pct = int(gains[key] * 100)
            if role in ("Front L/R", "Rear L/R") and used_count[role] == 0:
                pts = role_slots[role]
                side_lbls = ("L", "R")
                for (cx, cy), s_lbl in zip(pts, side_lbls):
                    make_card(cx, cy, key, f"{names[key]} ({s_lbl})", f"{role} | {pct}%", channel=s_lbl)
                used_count[role] += 1
            else:
                pts = role_slots.get(role, [(270, 385)])
                idx = min(used_count[role], len(pts) - 1)
                cx, cy = pts[idx]
                make_card(cx, cy, key, names[key], f"{role} | {pct}%", channel="LR")
                used_count[role] += 1

    def _test_volumes(self):
        def _worker():
            ctypes.windll.ole32.CoInitializeEx(None, 0)
            try:
                resolve_sd_devices()
                tone = make_tone(880, 0.35, amp=0.6)
                gains = self._gains_dict()
                enabled = self._enabled_dict()
                for name, key, dev in [
                    ("Soundcore BT", "bt", BT_DEV),
                    ("Laptop Speaker", "lp", LAPTOP_DEV),
                    ("Ext Wired", "ext", EXT_DEV),
                ]:
                    if enabled[key] and dev is not None:
                        self._log_line(f"🔊 {name} ({int(gains[key]*100)}%)")
                        try:
                            with sd.OutputStream(device=dev, samplerate=SR, channels=2, dtype="float32") as spk:
                                spk.write(tone * gains[key])
                        except Exception as exc:
                            self._log_line(f"  Error: {exc}")
                        time.sleep(0.15)
                for wk, wname in (("tab", "Tab S7 FE"), ("phone", "Phone S24 FE")):
                    if enabled[wk] and self._tab_srv.client_count(wk) > 0:
                        self._log_line(f"🔊 {wname} ({int(gains[wk]*100)}%)")
                        self._tab_srv.push_pcm(wk, tone * gains[wk])
                        time.sleep(0.45)
            finally:
                ctypes.windll.ole32.CoUninitialize()
        threading.Thread(target=_worker, daemon=True).start()

    def _show_qr(self):
        url = f"http://{get_lan_ip()}:8765"
        qr = qrcode.QRCode(border=2, box_size=8)
        qr.add_data(url)
        qr.make(fit=True)
        matrix = qr.get_matrix()
        cell = 7
        size = len(matrix) * cell

        win = tk.Toplevel(self)
        win.title("Scan with Tab S7 FE")
        win.configure(bg="#1e1e2e")
        win.resizable(False, False)
        tk.Label(win, text="Scan to Connect Tab S7 FE",
                 font=("Consolas", 11, "bold"), bg="#1e1e2e", fg="#cba6f7").pack(pady=(12, 6))
        canvas = tk.Canvas(win, width=size, height=size, bg="#ffffff", highlightthickness=0)
        canvas.pack(padx=16, pady=6)
        for r, row in enumerate(matrix):
            for c, val in enumerate(row):
                if val:
                    canvas.create_rectangle(c * cell, r * cell, (c + 1) * cell, (r + 1) * cell, fill="#11111b", outline="")
        tk.Label(win, text=url, font=("Consolas", 9), bg="#1e1e2e", fg="#94e2d5").pack(pady=(4, 12))

    def _load_config(self):
        if not os.path.exists(CONFIG_FILE):
            return
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            self._delay_ms       = float(cfg.get("cal_delay_ms", 250.0))
            self._tab_delay_ms   = float(cfg.get("tab_delay_ms", 160.0))
            self._phone_delay_ms = float(cfg.get("phone_delay_ms", 160.0))
            for k in self._gain_vars:
                if f"{k}_vol" in cfg:
                    self._gain_vars[k].set(float(cfg[f"{k}_vol"]))
            for k in self._role_vars:
                if f"{k}_role" in cfg:
                    self._role_vars[k].set(cfg[f"{k}_role"])
        except Exception:
            pass

    def _save_config(self):
        try:
            data = {
                "cal_delay_ms": round(self._delay_ms, 2),
                "tab_delay_ms": round(self._tab_delay_ms, 2),
                "phone_delay_ms": round(self._phone_delay_ms, 2),
            }
            for k, v in self._gain_vars.items():
                data[f"{k}_vol"] = float(v.get())
            for k, v in self._role_vars.items():
                data[f"{k}_role"] = v.get()
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception:
            pass

    def on_close(self):
        self._stop_met()
        self._stop_bridge()
        if self._calibrator:
            self._calibrator.stop()
        self._tab_srv.stop()
        self.destroy()


if __name__ == "__main__":
    app = App()
    app.protocol("WM_DELETE_WINDOW", app.on_close)
    app.mainloop()
