"""
Multi-Channel Auto-Sync Audio Router — Guided Wizard
====================================================
Dynamic multi-device surround router for Windows 11:
  • Auto-discovers Windows WASAPI System & Bluetooth output devices
  • Supports unlimited named custom Wi-Fi devices (phones / tablets via browser)
  • Role-based 5.1 / 2.0 channel routing (Front L/R, Center, Rear L/R, Off)
  • Automated 10-ping mic calibration (Bluetooth + Wi-Fi devices)
  • Live per-device volume sliders, mute buttons, +/- typeable delay controls
  • Interactive 2D Room Speaker Visualizer & Disconnect/Reconnect chimes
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
from tkinter import simpledialog, ttk

import numpy as np
import sounddevice as sd
import qrcode

try:
    import pyaudiowpatch as pyaudio
    HAS_PYAUDIO = True
except ImportError:
    HAS_PYAUDIO = False

# ══════════════════════════════════════════════════════════════════════════════
# CONSTANTS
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
ROLES            = ["Front L/R", "Center", "Rear L/R", "Off"]
BT_KEYWORDS      = ("soundcore", "bluetooth", "tws", "airpods", "buds", "bth", "headset", "wh-", "wf-", "jbl", "bose", "sony")


# ══════════════════════════════════════════════════════════════════════════════
# DYNAMIC DEVICE DISCOVERY (SYSTEM + BLUETOOTH)
# ══════════════════════════════════════════════════════════════════════════════
def discover_system_outputs():
    """Return list of WASAPI output dicts: {'id','name','pa_idx','sd_idx','is_bt'}."""
    results = []
    # Map sounddevice WASAPI outputs by name
    sd_map = {}
    apis = sd.query_hostapis()
    sd_wasapi = next((i for i, a in enumerate(apis) if "wasapi" in a["name"].lower()), None)
    if sd_wasapi is not None:
        for i, d in enumerate(sd.query_devices()):
            if d["hostapi"] == sd_wasapi and d["max_output_channels"] >= 2:
                sd_map[d["name"].strip().lower()] = i

    if HAS_PYAUDIO:
        pa = pyaudio.PyAudio()
        try:
            pa_wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)["index"]
            for i in range(pa.get_device_count()):
                d = pa.get_device_info_by_index(i)
                if d["hostApi"] != pa_wasapi or d.get("isLoopbackDevice") or d["maxOutputChannels"] < 2:
                    continue
                nm = d["name"].strip()
                low = nm.lower()
                if "cable input" in low or "vb-audio" in low:
                    continue
                is_bt = any(k in low for k in BT_KEYWORDS)
                results.append({
                    "id":     f"sys::{nm}",
                    "name":   nm,
                    "pa_idx": i,
                    "sd_idx": sd_map.get(low),
                    "is_bt":  is_bt,
                })
        finally:
            pa.terminate()
    else:
        for low, idx in sd_map.items():
            if "cable input" in low or "vb-audio" in low:
                continue
            nm = sd.query_devices(idx)["name"].strip()
            results.append({
                "id":     f"sys::{nm}",
                "name":   nm,
                "pa_idx": None,
                "sd_idx": idx,
                "is_bt":  any(k in low for k in BT_KEYWORDS),
            })
    return results


def find_mic_sd_index():
    """Return WASAPI microphone index for sounddevice."""
    apis = sd.query_hostapis()
    sd_wasapi = next((i for i, a in enumerate(apis) if "wasapi" in a["name"].lower()), None)
    if sd_wasapi is None:
        return None
    fallback = None
    for i, d in enumerate(sd.query_devices()):
        if d["hostapi"] == sd_wasapi and d["max_input_channels"] > 0:
            nm = d["name"].lower()
            if "microphone array" in nm:
                return i
            if fallback is None and "cable" not in nm:
                fallback = i
    return fallback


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


def make_chime(kind="connect"):
    """Return short ascending ('connect') or descending ('disconnect') stereo chime."""
    freqs = (523, 784) if kind == "connect" else (660, 440)
    a = make_tone(freqs[0], 0.11, amp=0.45, fade_ms=12, channels=2)
    b = make_tone(freqs[1], 0.15, amp=0.45, fade_ms=12, channels=2)
    gap = silence(int(SR * 0.03), channels=2)
    return np.vstack([a, gap, b])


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
    """10-ping Bluetooth/Wireless output calibrator via WASAPI + matched filter."""

    def __init__(self, out_sd_idx, label, progress_cb, done_cb, log_cb):
        self.out_sd_idx  = out_sd_idx
        self.label       = label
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
            mic_idx = find_mic_sd_index()
            if self.out_sd_idx is None or mic_idx is None:
                self.log_cb(f"✗ {self.label} or Mic not available.")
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
                with sd.InputStream(device=mic_idx, samplerate=SR,
                                    channels=2, dtype="float32", callback=mic_cb):
                    with sd.OutputStream(device=self.out_sd_idx, samplerate=SR,
                                         channels=2, dtype="float32") as out:
                        out.write(silence(int(SR * PRE_DELAY)))
                        for i in range(N_PINGS):
                            if self._stop:
                                break
                            self.log_cb(f"{self.label} Ping {i+1}/{N_PINGS} ...")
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
                                self.log_cb(f"  Ping {i+1}: below noise floor — skipped")
                                continue
                            clamped = np.clip(post, -1.0, 1.0)
                            clamped[~np.isfinite(clamped)] = 0.0
                            corr     = np.abs(np.correlate(clamped, ping_1d, mode="valid"))
                            peak_idx = int(np.argmax(corr))
                            raw_ms   = peak_idx / SR * 1000
                            net_ms   = max(0.0, raw_ms - SYSTEM_OFFSET_MS)
                            delays.append(net_ms)
                            self.log_cb(f"  Ping {i+1}: raw {raw_ms:.1f} ms → net {net_ms:.1f} ms")
                            self.progress_cb(i + 1, net_ms)
            except Exception as exc:
                self.log_cb(f"  Stream error: {exc}")

            if delays:
                med = float(np.median(delays))
                self.log_cb(f"✓ {self.label} calibrated: {med:.1f} ms")
                self.done_cb(med)
            else:
                self.log_cb(f"✗ {self.label} calibration failed.")
                self.done_cb(0.0)
        finally:
            ctypes.windll.ole32.CoUninitialize()


class WifiCalibrator:
    """10-ping Wi-Fi speaker calibrator via WifiAudioServer + laptop mic."""

    def __init__(self, wifi_srv, dev_id, dev_name, progress_cb, done_cb, log_cb):
        self.wifi_srv    = wifi_srv
        self.dev_id      = dev_id
        self.dev_name    = dev_name
        self.progress_cb = progress_cb
        self.done_cb     = done_cb
        self.log_cb      = log_cb
        self._stop       = False

    def stop(self):
        self._stop = True

    def run(self):
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        try:
            mic_idx = find_mic_sd_index()
            if self.wifi_srv.client_count(self.dev_id) == 0 or mic_idx is None:
                self.log_cb(f"✗ {self.dev_name} not connected or Mic missing.")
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
                with sd.InputStream(device=mic_idx, samplerate=SR,
                                    channels=2, dtype="float32", callback=mic_cb):
                    time.sleep(PRE_DELAY)
                    for i in range(N_PINGS):
                        if self._stop or self.wifi_srv.client_count(self.dev_id) == 0:
                            break
                        self.log_cb(f"{self.dev_name} Ping {i+1}/{N_PINGS} ...")
                        with lock:
                            fire_sample = sum(len(f) for f in frames)
                        self.wifi_srv.push_pcm(self.dev_id, ping_st)
                        time.sleep(LISTEN_DUR + 0.15)
                        with lock:
                            mono = np.concatenate(frames, axis=0)[:, 0]
                        post = mono[fire_sample:]
                        if len(post) < len(ping_1d):
                            continue
                        peak = Calibrator._safe_peak(post)
                        if peak < NOISE_FLOOR:
                            self.log_cb(f"  {self.dev_name} Ping {i+1}: below noise floor — skipped")
                            continue
                        clamped = np.clip(post, -1.0, 1.0)
                        clamped[~np.isfinite(clamped)] = 0.0
                        corr     = np.abs(np.correlate(clamped, ping_1d, mode="valid"))
                        peak_idx = int(np.argmax(corr))
                        raw_ms   = peak_idx / SR * 1000
                        net_ms   = max(0.0, raw_ms - SYSTEM_OFFSET_MS)
                        delays.append(net_ms)
                        self.log_cb(f"  {self.dev_name} Ping {i+1}: raw {raw_ms:.1f} ms → net {net_ms:.1f} ms")
                        self.progress_cb(i + 1, net_ms)
            except Exception as exc:
                self.log_cb(f"  {self.dev_name} calibration error: {exc}")

            if delays:
                med = float(np.median(delays))
                self.log_cb(f"✓ {self.dev_name} calibrated: {med:.1f} ms")
                self.done_cb(med)
            else:
                self.log_cb(f"✗ {self.dev_name} calibration failed.")
                self.done_cb(0.0)
        finally:
            ctypes.windll.ole32.CoUninitialize()


# ══════════════════════════════════════════════════════════════════════════════
# ZERO-APP WI-FI RECEIVER (WEBSOCKET + NATIVE STREAM FALLBACK + MOBILE VOL)
# ══════════════════════════════════════════════════════════════════════════════
MOBILE_HTML = """<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Wi-Fi Surround Speaker</title>
<style>
  body { background:#11111b; color:#cdd6f4; font-family:system-ui,sans-serif;
         display:flex; flex-direction:column; align-items:center; justify-content:center;
         min-height:100vh; margin:0; padding:20px; box-sizing:border-box; text-align:center; }
  h2 { margin:0 0 12px; color:#cba6f7; }
  select, input[type=range] { width:260px; margin:8px 0; }
  select { background:#313244; color:#cdd6f4; border:none; border-radius:10px; padding:10px 14px; font-size:16px; }
  button { background:#89b4fa; color:#11111b; border:none; border-radius:16px;
           padding:18px 34px; font-size:20px; font-weight:700; cursor:pointer; margin-top:10px; }
  button.on { background:#a6e3a1; }
  .volbox { background:#181825; padding:14px 20px; border-radius:14px; margin-top:16px; }
  label { display:block; font-size:14px; color:#a6adc8; margin-top:8px; }
  #st { margin-top:14px; font-size:15px; color:#a6adc8; }
  #dbg { margin-top:6px; font-size:12px; color:#6c7086; }
</style>
</head>
<body>
  <h2 id="title">Wi-Fi Surround Speaker</h2>
  <select id="dev"></select>
  <select id="mode">
    <option value="ws">Low Latency (~50ms WebAudio)</option>
    <option value="native">Background-Safe (~1s delay, Native)</option>
  </select>
  <button id="btn" onclick="toggle()">Tap to Connect Speaker</button>

  <div class="volbox">
    <label for="vol">Browser Gain: <span id="volTxt">100%</span> (Use phone buttons for system vol)</label>
    <input id="vol" type="range" min="0" max="150" value="100" oninput="setVol(this.value)">
  </div>

  <div id="st">Idle — tap button to connect</div>
  <div id="dbg">Ready</div>
  <audio id="bgAudio" playsinline style="display:none"></audio>
<script>
const params = new URLSearchParams(location.search);
const devList = __DEV_LIST_JSON__;
const devSel = document.getElementById('dev');
const modeSel = document.getElementById('mode');
const audioEl = document.getElementById('bgAudio');

devList.forEach(d => {
  const opt = document.createElement('option');
  opt.value = d.id;
  opt.textContent = d.name;
  devSel.appendChild(opt);
});
if (params.get('id')) {
  devSel.value = params.get('id');
}
function updateTitle() {
  const opt = devSel.options[devSel.selectedIndex];
  if (opt) document.getElementById('title').textContent = opt.textContent;
}
devSel.addEventListener('change', updateTitle);
updateTitle();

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

let ctx = null, gainNode = null, keepOsc = null, ws = null, nextTime = 0, wantRun = false, pktCount = 0, reconnTimer = null;
let localVol = 1.0;

function setVol(v) {
  localVol = Number(v) / 100.0;
  document.getElementById('volTxt').textContent = v + '%';
  if (gainNode) gainNode.gain.value = localVol;
  if (modeSel.value === 'native') audioEl.volume = Math.min(1.0, localVol);
}

document.addEventListener('visibilitychange', () => {
  if (wantRun && ctx && ctx.state === 'suspended') ctx.resume();
  if (wantRun && audioEl.paused) audioEl.play().catch(()=>{});
});

function setupMediaSession(name) {
  if ('mediaSession' in navigator) {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: name,
      artist: 'Multi-Channel Auto-Sync Router',
    });
    navigator.mediaSession.playbackState = 'playing';
    navigator.mediaSession.setActionHandler('play', () => audioEl.play().catch(()=>{}));
    navigator.mediaSession.setActionHandler('pause', () => stop());
  }
}

function startNativeStream() {
  const id = devSel.value;
  audioEl.loop = false;
  audioEl.volume = Math.min(1.0, localVol);
  audioEl.src = '/stream.wav?id=' + encodeURIComponent(id) + '&t=' + Date.now();
  audioEl.play().then(() => {
    document.getElementById('btn').classList.add('on');
    document.getElementById('btn').textContent = 'Connected (Tap to Stop)';
    document.getElementById('st').textContent = 'Native Background Stream @ 48 kHz';
    document.getElementById('dbg').textContent = 'Screen-off protected via native Android MediaPlayer';
  }).catch(err => {
    document.getElementById('st').textContent = 'Stream error: ' + err;
  });
  audioEl.onended = () => { if (wantRun && modeSel.value === 'native') startNativeStream(); };
  audioEl.onerror = () => {
    if (wantRun && modeSel.value === 'native') {
      document.getElementById('st').textContent = 'Reconnecting stream ...';
      reconnTimer = setTimeout(startNativeStream, 600);
    }
  };
}

function connectWS() {
  if (!wantRun) return;
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  ws = new WebSocket(proto + '//' + location.host + '/ws?id=' + encodeURIComponent(devSel.value));
  ws.binaryType = 'arraybuffer';
  ws.onopen = () => {
    if (ctx) nextTime = ctx.currentTime + 0.05;
    document.getElementById('btn').classList.add('on');
    document.getElementById('btn').textContent = 'Connected (Tap to Stop)';
    document.getElementById('st').textContent = 'WebAudio Streaming @ 48 kHz';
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
    src.connect(gainNode);
    src.start(nextTime);
    nextTime += buf.duration;
  };
  ws.onclose = () => {
    if (wantRun && modeSel.value === 'ws') {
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
  modeSel.disabled = true;
  const opt = devSel.options[devSel.selectedIndex];
  setupMediaSession(opt ? opt.textContent : 'Wi-Fi Speaker');

  if (modeSel.value === 'native') {
    startNativeStream();
  } else {
    ctx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 48000 });
    if (ctx.state === 'suspended') ctx.resume();
    gainNode = ctx.createGain();
    gainNode.gain.value = localVol;
    gainNode.connect(ctx.destination);

    const kg = ctx.createGain();
    kg.gain.value = 0.00001;
    keepOsc = ctx.createOscillator();
    keepOsc.frequency.value = 1;
    keepOsc.connect(kg);
    kg.connect(ctx.destination);
    keepOsc.start();

    audioEl.loop = true;
    audioEl.src = SILENT_WAV;
    audioEl.volume = 0.01;
    audioEl.play().catch(()=>{});
    pktCount = 0;
    connectWS();
  }
}

function stop() {
  wantRun = false;
  devSel.disabled = false;
  modeSel.disabled = false;
  if (reconnTimer) { clearTimeout(reconnTimer); reconnTimer = null; }
  if (ws) { try { ws.close(); } catch(e){} ws = null; }
  if (keepOsc) { try { keepOsc.stop(); } catch(e){} keepOsc = null; }
  if (ctx) { try { ctx.close(); } catch(e){} ctx = null; gainNode = null; }
  audioEl.pause();
  audioEl.removeAttribute('src');
  audioEl.load();
  if ('mediaSession' in navigator) navigator.mediaSession.playbackState = 'none';
  document.getElementById('btn').classList.remove('on');
  document.getElementById('btn').textContent = 'Tap to Connect Speaker';
  document.getElementById('st').textContent = 'Disconnected';
}
</script>
</body>
</html>"""


class WifiAudioServer:
    """
    Serves the mobile web receiver (GET /), WebSocket PCM (GET /ws?id=...),
    and Background-Safe HTTP WAV Stream (GET /stream.wav?id=...) on one port.
    """
    WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, port=8765, devices_getter=None, log_cb=None, event_cb=None):
        self.port           = port
        self.devices_getter = devices_getter or (lambda: [])
        self.log_cb         = log_cb or (lambda _m: None)
        self.event_cb       = event_cb or (lambda _ev, _id: None)
        self._srv           = None
        self._running       = False
        self._clients       = []   # list of (kind: 'ws'|'wav', dev_id, conn, q)
        self._lock          = threading.Lock()

    def client_count(self, dev_id=None):
        with self._lock:
            if dev_id is None:
                return len(self._clients)
            return sum(1 for _k, d, _c, _q in self._clients if d == dev_id)

    def start(self):
        if self._running:
            return True
        try:
            self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._srv.bind(("0.0.0.0", self.port))
            self._srv.listen(8)
            self._srv.settimeout(1.0)
            self._running = True
            threading.Thread(target=self._accept_loop, daemon=True, name="WifiSrv").start()
            return True
        except Exception as exc:
            self.log_cb(f"✗ Wi-Fi server error: {exc}")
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
            for _k, _d, c, q in self._clients:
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

    @staticmethod
    def _parse_id(path):
        if "id=" in path:
            part = path.split("id=", 1)[1].split("&", 1)[0]
            return part.strip() or "wifi_1"
        return "wifi_1"

    @staticmethod
    def _wav_header_48k_stereo():
        # Streaming WAV header with max data size (0x7FFFFFF0) for infinite playback
        sr, ch, bps = SR, 2, 16
        byte_rate = sr * ch * bps // 8
        block_align = ch * bps // 8
        data_sz = 0x7FFF0000
        return struct.pack(
            "<4sI4s4sIHHIIHH4sI",
            b"RIFF", data_sz + 36, b"WAVE",
            b"fmt ", 16, 1, ch, sr, byte_rate, block_align, bps,
            b"data", data_sz,
        )

    def _handle_client(self, conn, addr):
        q = None
        dev_id = None
        try:
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(5.0)
            req = conn.recv(4096).decode("utf-8", errors="ignore")
            if not req:
                conn.close()
                return
            lines = req.split("\r\n")
            req_path = lines[0].split(" ")[1] if len(lines[0].split(" ")) > 1 else "/"
            headers = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if headers.get("upgrade", "").lower() == "websocket" and "sec-websocket-key" in headers:
                dev_id = self._parse_id(req_path)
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
                    prev = sum(1 for _k, d, _c, _q in self._clients if d == dev_id)
                    self._clients.append(("ws", dev_id, conn, q))
                if prev == 0:
                    self.event_cb("connected", dev_id)

                silent_ws = b"\x82" + struct.pack("!BH", 126, 960 * 4) + (b"\x00" * (960 * 4))

                def ws_sender():
                    while self._running:
                        try:
                            pcm = q.get(timeout=0.4)
                            if pcm is None:
                                break
                            n = len(pcm)
                            if n < 126:
                                hdr = struct.pack("!BB", 0x82, n)
                            elif n < 65536:
                                hdr = struct.pack("!BBH", 0x82, 126, n)
                            else:
                                hdr = struct.pack("!BBQ", 0x82, 127, n)
                            conn.sendall(hdr + pcm)
                        except queue.Empty:
                            try:
                                conn.sendall(silent_ws)
                            except Exception:
                                break
                        except Exception:
                            break

                threading.Thread(target=ws_sender, daemon=True).start()
                while self._running:
                    try:
                        data = conn.recv(1024)
                        if not data:
                            break
                        if (data[0] & 0x0F) == 0x08:
                            break
                    except socket.timeout:
                        continue

            elif req_path.startswith("/stream.wav"):
                dev_id = self._parse_id(req_path)
                hdr = (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: audio/wav\r\n"
                    "Cache-Control: no-store\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("utf-8") + self._wav_header_48k_stereo()
                conn.sendall(hdr)
                conn.settimeout(10.0)
                q = queue.Queue(maxsize=40)
                with self._lock:
                    prev = sum(1 for _k, d, _c, _q in self._clients if d == dev_id)
                    self._clients.append(("wav", dev_id, conn, q))
                if prev == 0:
                    self.event_cb("connected", dev_id)

                silent_pcm = b"\x00" * (960 * 4)  # 20 ms stereo int16 silence
                while self._running:
                    try:
                        pcm = q.get(timeout=0.05)
                        if pcm is None:
                            break
                        conn.sendall(pcm)
                    except queue.Empty:
                        try:
                            conn.sendall(silent_pcm)
                        except Exception:
                            break
                    except Exception:
                        break
            else:
                devs_json = json.dumps([{"id": d["id"], "name": d["name"]} for d in self.devices_getter()])
                body = MOBILE_HTML.replace("__DEV_LIST_JSON__", devs_json).encode("utf-8")
                resp = (
                    "HTTP/1.1 200 OK\r\n"
                    "Content-Type: text/html; charset=utf-8\r\n"
                    "Cache-Control: no-store\r\n"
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
            removed_id = None
            with self._lock:
                rem = [e for e in self._clients if e[2] is conn]
                for e in rem:
                    self._clients.remove(e)
                    removed_id = e[1]
                still_left = sum(1 for _k, d, _c, _q in self._clients if d == removed_id) if removed_id else 0
            if removed_id and still_left == 0:
                self.event_cb("disconnected", removed_id)
            try:
                conn.close()
            except Exception:
                pass

    def push_pcm(self, dev_id, stereo_float32):
        with self._lock:
            targets = [q for _k, d, _c, q in self._clients if d == dev_id]
        if not targets:
            return
        if stereo_float32.ndim == 1:
            stereo_float32 = np.column_stack([stereo_float32, stereo_float32])
        pcm = np.clip(stereo_float32 * 32767.0, -32768, 32767).astype(np.int16).tobytes()
        for q in targets:
            try:
                q.put_nowait(pcm)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(pcm)
                except Exception:
                    pass


# ══════════════════════════════════════════════════════════════════════════════
# PLAYBACK ENGINES (DYNAMIC MULTI-DEVICE METRONOME & ROLE ROUTER)
# ══════════════════════════════════════════════════════════════════════════════
class MetronomePlayer:
    """Continuous 20ms master-clock metronome across any number of dynamic devices."""
    CHUNK = 960

    def __init__(self, active_devs_getter, delay_getter, gains_getter, wifi_srv, log_cb):
        self.active_devs_getter = active_devs_getter  # list of device dicts
        self.delay_getter       = delay_getter        # (dev_id) -> ms
        self.gains_getter       = gains_getter        # (dev_id) -> float
        self.wifi_srv           = wifi_srv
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
        sys_devs = {d["id"]: d for d in discover_system_outputs()}
        active = self.active_devs_getter()

        outs = []      # (dev_id, pa_idx, is_bt)
        wifi_ids = []  # dev_id
        for d in active:
            if d["kind"] == "sys":
                live = sys_devs.get(d["id"])
                if live and live["pa_idx"] is not None:
                    outs.append((d["id"], live["pa_idx"], d["is_bt"]))
            elif d["kind"] == "wifi":
                if self.wifi_srv and self.wifi_srv.client_count(d["id"]) > 0:
                    wifi_ids.append(d["id"])

        if not outs and not wifi_ids:
            self.log_cb("✗ No active connected devices to play metronome.")
            self._pa.terminate(); self._pa = None
            return False

        bt_jitter = 1920
        self._bufs = {}
        for did, _p, _bt in outs:
            pad = int(SR * max(0.0, self.delay_getter(did)) / 1000)
            self._bufs[did] = np.zeros((pad + bt_jitter, 2), dtype=np.float32)
        for wid in wifi_ids:
            pad = int(SR * max(0.0, self.delay_getter(wid)) / 1000)
            self._bufs[wid] = np.zeros((pad + bt_jitter, 2), dtype=np.float32)

        self._running = True

        def make_out(did):
            def out_cb(_in, frame_count, _ti, _st):
                if not self._running:
                    return (np.zeros((frame_count, 2), np.float32).tobytes(), pyaudio.paComplete)
                with self._lock:
                    b = self._bufs[did]
                    if len(b) >= frame_count:
                        chunk = b[:frame_count]
                        self._bufs[did] = b[frame_count:]
                    else:
                        chunk = np.zeros((frame_count, 2), dtype=np.float32)
                return (chunk.astype(np.float32).tobytes(), pyaudio.paContinue)
            return out_cb

        try:
            self._streams = []
            for did, pa_idx, _bt in outs:
                s = self._pa.open(format=pyaudio.paFloat32, channels=2, rate=SR,
                                  output=True, output_device_index=pa_idx,
                                  frames_per_buffer=self.CHUNK, stream_callback=make_out(did))
                self._streams.append(s)
            for s in self._streams:
                s.start_stream()

            threading.Thread(target=self._pump, args=(outs, wifi_ids, bt_jitter), daemon=True).start()
            self.log_cb(f"▶ Metronome running on {len(outs) + len(wifi_ids)} device(s).")
            return True
        except Exception as exc:
            self.log_cb(f"✗ Metronome error: {exc}")
            self.stop()
            return False

    def _pump(self, outs, wifi_ids, bt_jitter):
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
                max_delay_s = max([self.delay_getter(d) for d, _, _ in outs] + [self.delay_getter(w) for w in wifi_ids] + [0.0]) / 1000.0
                cycle_samps = max(int(SR * MET_INTERVAL), int(SR * (max_delay_s + MET_DUR + 0.20)))

                chunk = np.zeros((self.CHUNK, 2), dtype=np.float32)
                for j in range(self.CHUNK):
                    p = (pos + j) % cycle_samps
                    if p < len(tick):
                        chunk[j] = tick[p]
                pos = (pos + self.CHUNK) % cycle_samps

                wifi_send = []
                with self._lock:
                    for did, _pa, _bt in outs:
                        pad = int(SR * max(0.0, self.delay_getter(did)) / 1000) + bt_jitter
                        self._bufs[did] = np.vstack([self._bufs[did], chunk * self.gains_getter(did)])
                        if len(self._bufs[did]) > pad + SR // 4:
                            self._bufs[did] = self._bufs[did][-(pad + self.CHUNK):]
                    for wid in wifi_ids:
                        pad = int(SR * max(0.0, self.delay_getter(wid)) / 1000) + bt_jitter
                        self._bufs[wid] = np.vstack([self._bufs[wid], chunk * self.gains_getter(wid)])
                        if len(self._bufs[wid]) >= self.CHUNK:
                            wc = self._bufs[wid][:self.CHUNK]
                            self._bufs[wid] = self._bufs[wid][self.CHUNK:]
                            if len(self._bufs[wid]) > pad + SR // 4:
                                self._bufs[wid] = self._bufs[wid][-(pad + self.CHUNK):]
                            wifi_send.append((wid, wc))

                for wid, wc in wifi_send:
                    self.wifi_srv.push_pcm(wid, wc)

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


STEREO_RULES = ["Upmix Center (L+R)/2", "Mirror All (L/R + Center)", "Strict (Front L/R Only)"]
QUAD_RULES   = ["Phantom Center (FL+FR)/2", "Strict (No Center)"]
INPUT_MODES  = ["Auto (Sticky Latch)", "Force 5.1 Discrete", "Force 4.0 Quad", "Force 2.0 Stereo"]


class RoleRouter:
    """Routes VB-Cable (6ch) or Loopback (2ch) with sticky channel latch & manual override."""

    def __init__(self, active_devs_getter, delay_getter, role_getter, gains_getter,
                 stereo_rule_getter, quad_rule_getter, input_mode_getter, input_cb, wifi_srv, log_cb):
        self.active_devs_getter = active_devs_getter
        self.delay_getter       = delay_getter
        self.role_getter        = role_getter
        self.gains_getter       = gains_getter
        self.stereo_rule_getter = stereo_rule_getter
        self.quad_rule_getter   = quad_rule_getter
        self.input_mode_getter  = input_mode_getter
        self.input_cb           = input_cb
        self.wifi_srv           = wifi_srv
        self.log_cb             = log_cb
        self._running           = False
        self._pa                = None
        self._streams           = []
        self._lock              = threading.Lock()
        self._bufs              = {}
        self._active            = False
        self._reset_latch_flag  = False

    def reset_latch(self):
        self._reset_latch_flag = True

    @staticmethod
    def _extract_role(arr, in_ch, role, fmt, stereo_rule, quad_rule):
        n = len(arr)
        if role == "Off":
            return np.zeros((n, 2), dtype=np.float32)
        fl = arr[:, 0]
        fr = arr[:, 1]

        # 2.0 Stereo behavior (either native 2ch or 6ch stream with only FL/FR active)
        if fmt == "2.0 Stereo" or in_ch < 6:
            if role == "Front L/R":
                return np.column_stack([fl, fr])
            if role == "Center":
                if stereo_rule in ("Upmix Center (L+R)/2", "Mirror All (L/R + Center)"):
                    m = 0.5 * (fl + fr)
                    return np.column_stack([m, m])
                return np.zeros((n, 2), dtype=np.float32)
            if role == "Rear L/R":
                if stereo_rule == "Mirror All (L/R + Center)":
                    return np.column_stack([fl, fr])
                return np.zeros((n, 2), dtype=np.float32)
            return np.zeros((n, 2), dtype=np.float32)

        # Multi-channel (6ch)
        fc, bl, br = arr[:, 2], arr[:, 4], arr[:, 5]
        if role == "Front L/R":
            return np.column_stack([fl, fr])
        if role == "Rear L/R":
            return np.column_stack([bl, br])
        if role == "Center":
            if fmt == "4.0 Quad" and quad_rule == "Phantom Center (FL+FR)/2":
                m = 0.5 * (fl + fr)
                return np.column_stack([m, m])
            return np.column_stack([fc, fc])
        return np.zeros((n, 2), dtype=np.float32)

    def start(self):
        if not HAS_PYAUDIO:
            self.log_cb("✗ pyaudiowpatch not installed.")
            return False

        self._pa = pyaudio.PyAudio()
        wasapi_idx = self._pa.get_host_api_info_by_type(pyaudio.paWASAPI)["index"]

        cable_in = bt_loop = None
        for d in self._pa.get_loopback_device_info_generator():
            nm = d["name"].lower()
            if "cable input" in nm and d["maxInputChannels"] >= 2:
                cable_in = d
            elif any(k in nm for k in BT_KEYWORDS) and d["maxInputChannels"] >= 2:
                bt_loop = d

        if cable_in is None:
            for i in range(self._pa.get_device_count()):
                d = self._pa.get_device_info_by_index(i)
                if d["hostApi"] == wasapi_idx and not d.get("isLoopbackDevice") and d["maxInputChannels"] >= 2 and "cable output" in d["name"].lower():
                    cable_in = d
                    break

        src_dev = cable_in if cable_in is not None else bt_loop
        if src_dev is None:
            self.log_cb("✗ No CABLE Input or Bluetooth Loopback source found.")
            self._pa.terminate(); self._pa = None
            return False

        is_cable = (cable_in is not None)
        in_ch = 6 if src_dev["maxInputChannels"] >= 6 else 2

        sys_devs = {d["id"]: d for d in discover_system_outputs()}
        active = self.active_devs_getter()

        outs = []
        wifi_ids = []
        for d in active:
            if d["kind"] == "sys":
                # Skip loopback target if running fallback loopback without VB-Cable
                if not is_cable and d["is_bt"]:
                    continue
                live = sys_devs.get(d["id"])
                if live and live["pa_idx"] is not None:
                    outs.append((d["id"], live["pa_idx"]))
            elif d["kind"] == "wifi":
                wifi_ids.append(d["id"])

        bt_jitter = 1920
        self._running = True
        self._active  = False
        self._bufs = {}
        for did, _pa_idx in outs:
            pad = int(SR * max(0.0, self.delay_getter(did)) / 1000)
            self._bufs[did] = np.zeros((pad + bt_jitter, 2), dtype=np.float32)
        for wid in wifi_ids:
            pad = int(SR * max(0.0, self.delay_getter(wid)) / 1000)
            self._bufs[wid] = np.zeros((pad, 2), dtype=np.float32)

        latched = {"fc": False, "rear": False, "lfe": False}
        last_any_audio = [time.perf_counter()]
        last_fmt = [None]

        def in_cb(in_data, frame_count, _ti, _st):
            if not self._running:
                return (None, pyaudio.paComplete)
            arr = np.frombuffer(in_data, dtype=np.float32).reshape(-1, in_ch)
            now = time.perf_counter()

            if self._reset_latch_flag:
                latched["fc"] = latched["rear"] = latched["lfe"] = False
                self._reset_latch_flag = False

            any_audio = float(np.max(np.abs(arr))) > 5e-4
            if any_audio:
                last_any_audio[0] = now
            elif (now - last_any_audio[0]) > 5.0:
                # Reset sticky latch only after 5s of full silence (between tracks/videos)
                latched["fc"] = latched["rear"] = latched["lfe"] = False

            mode = self.input_mode_getter()
            if mode == "Force 5.1 Discrete":
                fmt = "5.1 Surround (Locked)"
            elif mode == "Force 4.0 Quad":
                fmt = "4.0 Quad (Locked)"
            elif mode == "Force 2.0 Stereo":
                fmt = "2.0 Stereo (Locked)"
            elif in_ch >= 6:
                # Upgrade-only sticky latch: never drops 5.1 -> 2.0 during quiet scenes
                if float(np.max(np.abs(arr[:, 2]))) > 5e-4:
                    latched["fc"] = True
                if float(np.max(np.abs(arr[:, 3]))) > 5e-4:
                    latched["lfe"] = True
                if float(np.max(np.abs(arr[:, 4:6]))) > 5e-4:
                    latched["rear"] = True

                if (now - last_any_audio[0]) > 5.0:
                    fmt = "Silence"
                elif latched["fc"] and latched["rear"]:
                    fmt = "5.1 Surround" if latched["lfe"] else "5.0 Surround"
                elif latched["rear"]:
                    fmt = "4.0 Quad"
                elif latched["fc"]:
                    fmt = "3.1 Surround" if latched["lfe"] else "3.0 (L/R/C)"
                else:
                    fmt = "2.0 Stereo"
            else:
                fmt = "2.0 Stereo" if any_audio or (now - last_any_audio[0]) <= 5.0 else "Silence"

            if fmt != last_fmt[0]:
                last_fmt[0] = fmt
                self.input_cb(f"{in_ch}ch | {fmt}")

            s_rule = self.stereo_rule_getter()
            q_rule = self.quad_rule_getter()
            norm_fmt = fmt.replace(" (Locked)", "")
            sys_sigs  = {did: self._extract_role(arr, in_ch, self.role_getter(did), norm_fmt, s_rule, q_rule) * self.gains_getter(did) for did, _ in outs}
            wifi_sigs = {wid: self._extract_role(arr, in_ch, self.role_getter(wid), norm_fmt, s_rule, q_rule) * self.gains_getter(wid) for wid in wifi_ids}

            wifi_send = []
            with self._lock:
                if not self._active:
                    for did, _ in outs:
                        pad = int(SR * max(0.0, self.delay_getter(did)) / 1000)
                        self._bufs[did] = np.zeros((pad + bt_jitter, 2), dtype=np.float32)
                    for wid in wifi_ids:
                        pad = int(SR * max(0.0, self.delay_getter(wid)) / 1000)
                        self._bufs[wid] = np.zeros((pad, 2), dtype=np.float32)
                    self._active = True

                for did, sig in sys_sigs.items():
                    pad = int(SR * max(0.0, self.delay_getter(did)) / 1000) + bt_jitter
                    self._bufs[did] = np.vstack([self._bufs[did], sig])
                    if len(self._bufs[did]) > pad + 2400:
                        self._bufs[did] = self._bufs[did][-(pad + frame_count):]

                for wid, sig in wifi_sigs.items():
                    if self.wifi_srv and self.wifi_srv.client_count(wid) > 0:
                        pad = int(SR * max(0.0, self.delay_getter(wid)) / 1000)
                        self._bufs[wid] = np.vstack([self._bufs[wid], sig])
                        if len(self._bufs[wid]) >= pad + frame_count:
                            wc = self._bufs[wid][:frame_count]
                            self._bufs[wid] = self._bufs[wid][frame_count:]
                            wifi_send.append((wid, wc))
                        if len(self._bufs[wid]) > pad + 2400:
                            self._bufs[wid] = self._bufs[wid][-(pad + frame_count):]

            for wid, wc in wifi_send:
                self.wifi_srv.push_pcm(wid, wc)
            return (None, pyaudio.paContinue)

        def make_out(did):
            def out_cb(_in, frame_count, _ti, _st):
                if not self._running:
                    return (np.zeros((frame_count, 2), np.float32).tobytes(), pyaudio.paComplete)
                with self._lock:
                    b = self._bufs[did]
                    if len(b) >= frame_count:
                        chunk = b[:frame_count]
                        self._bufs[did] = b[frame_count:]
                    else:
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
            for did, pa_idx in outs:
                s_out = self._pa.open(format=pyaudio.paFloat32, channels=2, rate=SR,
                                      output=True, output_device_index=pa_idx,
                                      frames_per_buffer=960, stream_callback=make_out(did))
                self._streams.append(s_out)
            for s in self._streams:
                s.start_stream()

            mode_txt = f"{in_ch}ch CABLE Input" if is_cable else "Bluetooth Loopback"
            self.log_cb(f"✓ Audio Router started ({mode_txt} → {len(outs)} local + {len(wifi_ids)} Wi-Fi)")
            return True
        except Exception as exc:
            self.log_cb(f"✗ Audio Router error: {exc}")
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
        self.log_cb("■ Audio Router stopped.")


# ══════════════════════════════════════════════════════════════════════════════
# GUIDED WIZARD GUI
# ══════════════════════════════════════════════════════════════════════════════
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Multi-Channel Auto-Sync Audio Router")
        self.geometry("680x720")
        self.resizable(False, False)
        self.configure(bg="#1e1e2e")

        self._step = 0
        self._calibrator = None
        self._metronome  = None
        self._router     = None
        self._is_calibrating = False
        self._stereo_rule_var = tk.StringVar(value=STEREO_RULES[0])
        self._quad_rule_var   = tk.StringVar(value=QUAD_RULES[0])
        self._input_mode_var  = tk.StringVar(value=INPUT_MODES[0])

        # Dynamic device state: dev_id -> dict(id, name, kind, is_bt, enabled_var, role_var, vol_var, mute_var, delay_var)
        self._devices = {}
        self._wifi_counter = 0
        self._known_sys_ids = set()

        self._wifi_srv = WifiAudioServer(
            port=8765,
            devices_getter=lambda: [d for d in self._devices.values() if d["kind"] == "wifi"],
            log_cb=self._log_line,
            event_cb=self._on_wifi_event,
        )
        self._wifi_srv.start()

        self._build_shell()
        self._refresh_system_devices()
        self._load_config()
        if not any(d["kind"] == "wifi" for d in self._devices.values()):
            self._add_wifi_device("Wi-Fi Speaker 1", save=False)

        self._known_sys_ids = {d["id"] for d in discover_system_outputs()}
        self._show_step(0)
        self.after(2500, self._poll_sys_devices)

    def _build_shell(self):
        tk.Label(self, text="Multi-Channel Auto-Sync Audio Router",
                 font=("Consolas", 14, "bold"), bg="#1e1e2e", fg="#cba6f7").pack(pady=(12, 4))

        self._step_bar = tk.Frame(self, bg="#181825", pady=6)
        self._step_bar.pack(fill="x", padx=16, pady=(0, 8))
        self._step_labels = []
        for title in ("1. Devices", "2. Roles & Vol", "3. Auto-Sync", "4. Play & Mix"):
            lbl = tk.Label(self._step_bar, text=title, font=("Consolas", 10, "bold"),
                           bg="#181825", fg="#6c7086", padx=12)
            lbl.pack(side="left", expand=True)
            self._step_labels.append(lbl)

        self._body = tk.Frame(self, bg="#1e1e2e")
        self._body.pack(fill="both", expand=True, padx=16, pady=4)

        log_frame = tk.LabelFrame(self, text=" Log ", font=("Consolas", 10, "bold"),
                                  bg="#1e1e2e", fg="#89b4fa", bd=1, relief=tk.GROOVE)
        log_frame.pack(fill="x", padx=16, pady=(4, 10))
        self._log = tk.Text(log_frame, height=7, font=("Consolas", 9),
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

    # ── DEVICE MANAGEMENT & HOTPLUG ALERTS ─────────────────────────────────────
    def _refresh_system_devices(self):
        found = discover_system_outputs()
        for f in found:
            did = f["id"]
            if did not in self._devices:
                default_role = "Front L/R" if f["is_bt"] else "Center"
                default_del  = 0.0 if f["is_bt"] else 250.0
                self._devices[did] = {
                    "id":          did,
                    "name":        f["name"],
                    "kind":        "sys",
                    "is_bt":       f["is_bt"],
                    "enabled_var": tk.BooleanVar(value=True),
                    "role_var":    tk.StringVar(value=default_role),
                    "vol_var":     tk.DoubleVar(value=100.0),
                    "mute_var":    tk.BooleanVar(value=False),
                    "delay_var":   tk.DoubleVar(value=default_del),
                    "present":     True,
                }
            else:
                self._devices[did]["present"] = True
        found_ids = {f["id"] for f in found}
        for did, d in self._devices.items():
            if d["kind"] == "sys":
                d["present"] = did in found_ids

    def _add_wifi_device(self, custom_name=None, save=True):
        self._wifi_counter += 1
        wid = f"wifi_{self._wifi_counter}"
        while wid in self._devices:
            self._wifi_counter += 1
            wid = f"wifi_{self._wifi_counter}"
        name = custom_name or f"Wi-Fi Speaker {self._wifi_counter}"
        self._devices[wid] = {
            "id":          wid,
            "name":        name,
            "kind":        "wifi",
            "is_bt":       True,
            "enabled_var": tk.BooleanVar(value=True),
            "role_var":    tk.StringVar(value="Center"),
            "vol_var":     tk.DoubleVar(value=100.0),
            "mute_var":    tk.BooleanVar(value=False),
            "delay_var":   tk.DoubleVar(value=160.0),
            "present":     True,
        }
        if save:
            self._save_config()

    def _play_alert_chime(self, kind):
        """Play connect/disconnect chime across all currently active speakers."""
        if self._is_calibrating:
            return
        def _worker():
            ctypes.windll.ole32.CoInitializeEx(None, 0)
            try:
                chime = make_chime(kind)
                sys_map = {d["id"]: d for d in discover_system_outputs()}
                for d in self._active_devices():
                    g = self._get_gain(d["id"])
                    if g <= 0:
                        continue
                    if d["kind"] == "wifi":
                        if self._wifi_srv.client_count(d["id"]) > 0:
                            self._wifi_srv.push_pcm(d["id"], chime * g)
                    else:
                        live = sys_map.get(d["id"])
                        if live and live["sd_idx"] is not None:
                            try:
                                with sd.OutputStream(device=live["sd_idx"], samplerate=SR, channels=2, dtype="float32") as spk:
                                    spk.write(chime * g)
                            except Exception:
                                pass
            finally:
                ctypes.windll.ole32.CoUninitialize()
        threading.Thread(target=_worker, daemon=True).start()

    def _on_wifi_event(self, ev, dev_id):
        dev = self._devices.get(dev_id)
        name = dev["name"] if dev else dev_id
        if ev == "connected":
            self._log_line(f"📱 {name} connected!")
            self._play_alert_chime("connect")
        else:
            self._log_line(f"📱 {name} disconnected.")
            self._play_alert_chime("disconnect")
        self.after(0, self._update_wifi_badges)

    def _poll_sys_devices(self):
        cur = {d["id"] for d in discover_system_outputs()}
        added = cur - self._known_sys_ids
        removed = self._known_sys_ids - cur
        if added or removed:
            self._known_sys_ids = cur
            self._refresh_system_devices()
            for did in added:
                self._log_line(f"🔌 Connected: {self._devices[did]['name']}")
                self._play_alert_chime("connect")
            for did in removed:
                nm = self._devices[did]["name"] if did in self._devices else did
                self._log_line(f"⚠ Disconnected: {nm}")
                self._play_alert_chime("disconnect")
            if self._step == 0:
                self._show_step(0)
        self.after(2500, self._poll_sys_devices)

    def _update_wifi_badges(self):
        for did, lbl in getattr(self, "_wifi_badges", {}).items():
            if lbl.winfo_exists():
                cnt = self._wifi_srv.client_count(did)
                lbl.configure(
                    text=f"● Connected ({cnt})" if cnt else "○ Waiting",
                    fg="#a6e3a1" if cnt else "#f38ba8",
                )

    def _active_devices(self):
        return [d for d in self._devices.values() if d["enabled_var"].get() and (d["kind"] == "wifi" or d.get("present", True))]

    def _get_gain(self, did):
        d = self._devices.get(did)
        if not d or d["mute_var"].get():
            return 0.0
        return float(d["vol_var"].get()) / 100.0

    def _get_delay(self, did):
        d = self._devices.get(did)
        return float(d["delay_var"].get()) if d else 0.0

    def _get_role(self, did):
        d = self._devices.get(did)
        return d["role_var"].get() if d else "Off"

    def _show_step(self, step):
        self._step = step
        for i, lbl in enumerate(self._step_labels):
            lbl.configure(fg="#a6e3a1" if i == step else "#6c7086")
        for w in self._body.winfo_children():
            w.destroy()
        (self._build_step1, self._build_step2, self._build_step3, self._build_step4)[step]()

    # ── STEP 1: DYNAMIC DEVICE PICKER + CUSTOM WI-FI DEVICES ───────────────────
    def _build_step1(self):
        self._refresh_system_devices()
        F = ("Consolas", 10)
        HF = ("Consolas", 11, "bold")
        self._wifi_badges = {}

        top = tk.Frame(self._body, bg="#1e1e2e")
        top.pack(fill="x", pady=(2, 6))
        tk.Label(top, text="Select Audio Devices to Use", font=HF, bg="#1e1e2e", fg="#89b4fa").pack(side="left")
        tk.Button(top, text="↻ Refresh", font=F, bg="#313244", fg="#cdd6f4", relief=tk.FLAT,
                  padx=8, command=lambda: self._show_step(0)).pack(side="right")

        # System & Bluetooth devices
        sys_box = tk.LabelFrame(self._body, text=" System & Bluetooth Devices ", font=F,
                                bg="#1e1e2e", fg="#89b4fa", bd=1, relief=tk.GROOVE)
        sys_box.pack(fill="x", pady=4)
        sys_list = [d for d in self._devices.values() if d["kind"] == "sys" and d.get("present")]
        if not sys_list:
            tk.Label(sys_box, text="No WASAPI speakers detected.", font=F, bg="#1e1e2e", fg="#f38ba8").pack(padx=10, pady=6)
        for d in sys_list:
            row = tk.Frame(sys_box, bg="#1e1e2e")
            row.pack(fill="x", padx=8, pady=3)
            tag = "[BT/Wireless]" if d["is_bt"] else "[Wired]"
            tk.Checkbutton(row, text=f"{d['name'][:44]}  {tag}", variable=d["enabled_var"],
                           font=F, bg="#1e1e2e", fg="#cdd6f4", selectcolor="#313244",
                           activebackground="#1e1e2e", command=self._save_config).pack(side="left")

        # Custom Wi-Fi devices
        wifi_box = tk.LabelFrame(self._body, text=" Wi-Fi Devices (Phones / Tablets via Browser) ", font=F,
                                 bg="#1e1e2e", fg="#89b4fa", bd=1, relief=tk.GROOVE)
        wifi_box.pack(fill="x", pady=6)

        for d in [x for x in self._devices.values() if x["kind"] == "wifi"]:
            row = tk.Frame(wifi_box, bg="#1e1e2e")
            row.pack(fill="x", padx=8, pady=3)
            tk.Checkbutton(row, text=d["name"], variable=d["enabled_var"],
                           font=F, bg="#1e1e2e", fg="#cdd6f4", selectcolor="#313244",
                           activebackground="#1e1e2e", command=self._save_config).pack(side="left")

            cnt = self._wifi_srv.client_count(d["id"])
            badge = tk.Label(row, text=f"● Connected ({cnt})" if cnt else "○ Waiting",
                             font=F, bg="#1e1e2e", fg="#a6e3a1" if cnt else "#f38ba8")
            badge.pack(side="right", padx=(6, 0))
            self._wifi_badges[d["id"]] = badge

            tk.Button(row, text="✕", font=F, bg="#f38ba8", fg="#11111b", relief=tk.FLAT, padx=5,
                      command=lambda did=d["id"]: self._remove_wifi(did)).pack(side="right", padx=2)
            tk.Button(row, text="✏", font=F, bg="#313244", fg="#cdd6f4", relief=tk.FLAT, padx=5,
                      command=lambda did=d["id"]: self._rename_wifi(did)).pack(side="right", padx=2)
            tk.Button(row, text="📱 QR", font=F, bg="#89b4fa", fg="#11111b", relief=tk.FLAT, padx=6,
                      command=lambda dev=d: self._show_qr(dev)).pack(side="right", padx=2)

        add_row = tk.Frame(wifi_box, bg="#1e1e2e")
        add_row.pack(fill="x", padx=8, pady=(4, 6))
        tk.Button(add_row, text="+ Add Wi-Fi Device", font=F, bg="#94e2d5", fg="#11111b",
                  relief=tk.FLAT, padx=10, pady=3, command=self._prompt_add_wifi).pack(side="left")
        tk.Label(add_row, text=f"URL: http://{get_lan_ip()}:8765", font=F,
                 bg="#1e1e2e", fg="#a6adc8").pack(side="right")

        nav = tk.Frame(self._body, bg="#1e1e2e")
        nav.pack(side="bottom", fill="x", pady=8)
        tk.Button(nav, text="Next: Roles & Volume →", font=HF, bg="#a6e3a1", fg="#1e1e2e",
                  relief=tk.FLAT, padx=14, pady=6, command=lambda: self._show_step(1)).pack(side="right")

    def _prompt_add_wifi(self):
        name = simpledialog.askstring("Add Wi-Fi Device", "Enter a name for this speaker (e.g. Living Room Tab):", parent=self)
        if name and name.strip():
            self._add_wifi_device(name.strip())
            self._show_step(0)

    def _rename_wifi(self, did):
        cur = self._devices[did]["name"]
        name = simpledialog.askstring("Rename Device", "New name:", initialvalue=cur, parent=self)
        if name and name.strip():
            self._devices[did]["name"] = name.strip()
            self._save_config()
            self._show_step(0)

    def _remove_wifi(self, did):
        if did in self._devices:
            del self._devices[did]
            self._save_config()
            self._show_step(0)

    # ── STEP 2: ASSIGN ROLES & VOLUMES ─────────────────────────────────────────
    def _build_step2(self):
        F = ("Consolas", 10)
        HF = ("Consolas", 11, "bold")
        tk.Label(self._body, text="Assign Audio Role & Volume for Active Devices",
                 font=HF, bg="#1e1e2e", fg="#89b4fa").pack(anchor="w", pady=(4, 8))

        for d in self._active_devices():
            row = tk.Frame(self._body, bg="#181825", pady=5, padx=8)
            row.pack(fill="x", pady=3)
            tk.Label(row, text=f"{d['name'][:24]:<24}", font=F, bg="#181825", fg="#cdd6f4").pack(side="left")
            cmb = ttk.Combobox(row, textvariable=d["role_var"], values=ROLES, state="readonly", width=10)
            cmb.pack(side="left", padx=6)
            cmb.bind("<<ComboboxSelected>>", lambda _e: self._save_config())
            tk.Scale(row, variable=d["vol_var"], from_=0, to=150, resolution=5,
                     orient=tk.HORIZONTAL, length=120, showvalue=True,
                     bg="#313244", fg="#cdd6f4", troughcolor="#45475a",
                     highlightthickness=0, bd=0, command=lambda _v: self._save_config()).pack(side="right")
            tk.Label(row, text="Vol%", font=F, bg="#181825", fg="#a6adc8").pack(side="right", padx=2)

        btns = tk.Frame(self._body, bg="#1e1e2e")
        btns.pack(pady=10)
        tk.Button(btns, text="🔊 Test All Active", font=F, bg="#f9e2af", fg="#1e1e2e",
                  relief=tk.FLAT, padx=12, pady=5, command=self._test_volumes).pack(side="left", padx=6)
        tk.Button(btns, text="🗺 Room Visualizer", font=F, bg="#89b4fa", fg="#1e1e2e",
                  relief=tk.FLAT, padx=12, pady=5, command=self._show_visualizer).pack(side="left", padx=6)

        nav = tk.Frame(self._body, bg="#1e1e2e")
        nav.pack(side="bottom", fill="x", pady=8)
        tk.Button(nav, text="← Back", font=F, bg="#313244", fg="#cdd6f4",
                  relief=tk.FLAT, padx=12, pady=6, command=lambda: self._show_step(0)).pack(side="left")
        tk.Button(nav, text="Next: Auto-Sync →", font=HF, bg="#a6e3a1", fg="#1e1e2e",
                  relief=tk.FLAT, padx=14, pady=6, command=lambda: self._show_step(2)).pack(side="right")

    # ── STEP 3: SYNC OR SKIP ───────────────────────────────────────────────────
    def _build_step3(self):
        F = ("Consolas", 10)
        HF = ("Consolas", 11, "bold")
        tk.Label(self._body, text="Auto-Sync Calibration",
                 font=HF, bg="#1e1e2e", fg="#89b4fa").pack(anchor="w", pady=(4, 6))

        summary = "\n".join(f"• {d['name'][:30]}: {d['delay_var'].get():.1f} ms" for d in self._active_devices())
        tk.Label(self._body, text=f"Current delays:\n{summary}",
                 font=F, bg="#1e1e2e", fg="#cdd6f4", justify="left").pack(anchor="w", pady=(0, 10))

        self._ping_var = tk.IntVar(value=0)
        ttk.Progressbar(self._body, variable=self._ping_var, maximum=N_PINGS, length=480).pack(pady=6)
        self._cal_lbl = tk.Label(self._body, text="Ready", font=HF, bg="#1e1e2e", fg="#a6e3a1")
        self._cal_lbl.pack(pady=6)

        btns = tk.Frame(self._body, bg="#1e1e2e")
        btns.pack(pady=10)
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
        self._is_calibrating = True
        active = self._active_devices()
        sys_map = {d["id"]: d for d in discover_system_outputs()}

        bt_refs   = [d for d in active if d["kind"] == "sys" and d["is_bt"] and d["id"] in sys_map]
        wired     = [d for d in active if d["kind"] == "sys" and not d["is_bt"]]
        wifis     = [d for d in active if d["kind"] == "wifi" and self._wifi_srv.client_count(d["id"]) > 0]

        bt_ref_ms = [max([d["delay_var"].get() for d in wired] + [250.0])]

        def finish():
            self._is_calibrating = False
            self._save_config()
            self.after(0, lambda: (self._btn_auto_cal.configure(state="normal"), self._show_step(3)))

        def cal_next_wifi(idx):
            if idx >= len(wifis):
                finish()
                return
            wd = wifis[idx]
            self.after(0, lambda: (self._ping_var.set(0), self._cal_lbl.configure(text=f"Calibrating {wd['name']} ...")))
            def done_w(net_ms):
                if net_ms > 0:
                    wd["delay_var"].set(max(0.0, round(bt_ref_ms[0] - net_ms, 1)))
                cal_next_wifi(idx + 1)
            self._calibrator = WifiCalibrator(
                self._wifi_srv, wd["id"], wd["name"],
                lambda n, ms: self.after(0, lambda: (self._ping_var.set(n), self._cal_lbl.configure(text=f"{wd['name']} {n}/{N_PINGS}: {ms:.1f} ms"))),
                done_w, self._log_line,
            )
            threading.Thread(target=self._calibrator.run, daemon=True).start()

        if bt_refs:
            bd = bt_refs[0]
            sd_idx = sys_map[bd["id"]]["sd_idx"]
            self._cal_lbl.configure(text=f"Calibrating {bd['name'][:25]} ...")
            def done_bt(ms):
                if ms > 0:
                    bt_ref_ms[0] = round(ms, 1)
                    bd["delay_var"].set(0.0)
                    for wd in wired:
                        wd["delay_var"].set(bt_ref_ms[0])
                cal_next_wifi(0)
            self._calibrator = Calibrator(
                sd_idx, bd["name"][:25],
                lambda n, ms: self.after(0, lambda: (self._ping_var.set(n), self._cal_lbl.configure(text=f"BT {n}/{N_PINGS}: {ms:.1f} ms"))),
                done_bt, self._log_line,
            )
            threading.Thread(target=self._calibrator.run, daemon=True).start()
        else:
            cal_next_wifi(0)

    # ── STEP 4: LIVE MIXER (VOL + MUTE) & EXACT +/- TYPEABLE DELAYS ────────────
    def _build_step4(self):
        F = ("Consolas", 10)
        HF = ("Consolas", 11, "bold")
        tk.Label(self._body, text="Audio Router — Live Mixer & Exact Sync Delays",
                 font=HF, bg="#1e1e2e", fg="#89b4fa").pack(anchor="w", pady=(2, 4))

        # Live Input Format + Adaptive Rules bar
        in_box = tk.LabelFrame(self._body, text=" Live Input Detector & Adaptive Routing Rules ",
                               font=("Consolas", 9, "bold"), bg="#1e1e2e", fg="#94e2d5", bd=1, relief=tk.GROOVE)
        in_box.pack(fill="x", pady=(0, 4))

        r_in1 = tk.Frame(in_box, bg="#1e1e2e")
        r_in1.pack(fill="x", padx=8, pady=2)
        self._input_fmt_lbl = tk.Label(r_in1, text="Detected Input: Idle (Start Router to inspect)",
                                       font=("Consolas", 9, "bold"), bg="#1e1e2e", fg="#f9e2af")
        self._input_fmt_lbl.pack(side="left")
        tk.Button(r_in1, text="↻ Reset", font=("Consolas", 8), bg="#313244", fg="#cdd6f4",
                  relief=tk.FLAT, padx=6, command=self._reset_input_latch).pack(side="right", padx=(4, 0))
        c_im = ttk.Combobox(r_in1, textvariable=self._input_mode_var, values=INPUT_MODES, state="readonly", width=19)
        c_im.pack(side="right", padx=4)
        c_im.bind("<<ComboboxSelected>>", lambda _e: self._save_config())
        tk.Label(r_in1, text="Mode:", font=("Consolas", 9), bg="#1e1e2e", fg="#cdd6f4").pack(side="right")

        r_in2 = tk.Frame(in_box, bg="#1e1e2e")
        r_in2.pack(fill="x", padx=8, pady=(0, 4))
        tk.Label(r_in2, text="On 2.0:", font=("Consolas", 9), bg="#1e1e2e", fg="#cdd6f4").pack(side="left")
        c_st = ttk.Combobox(r_in2, textvariable=self._stereo_rule_var, values=STEREO_RULES, state="readonly", width=23)
        c_st.pack(side="left", padx=(4, 10))
        c_st.bind("<<ComboboxSelected>>", lambda _e: self._save_config())
        tk.Label(r_in2, text="On 4.0:", font=("Consolas", 9), bg="#1e1e2e", fg="#cdd6f4").pack(side="left")
        c_qd = ttk.Combobox(r_in2, textvariable=self._quad_rule_var, values=QUAD_RULES, state="readonly", width=23)
        c_qd.pack(side="left", padx=4)
        c_qd.bind("<<ComboboxSelected>>", lambda _e: self._save_config())

        # Scrollable/compact active device mixer + delay controls
        mix_box = tk.LabelFrame(self._body, text=" Active Speakers (Live Volume, Mute & Sync Delay ms) ",
                                font=F, bg="#1e1e2e", fg="#89b4fa", bd=1, relief=tk.GROOVE)
        mix_box.pack(fill="both", expand=True, pady=2)

        self._delay_entries = {}
        for d in self._active_devices():
            did = d["id"]
            card = tk.Frame(mix_box, bg="#181825", pady=4, padx=8)
            card.pack(fill="x", padx=6, pady=3)

            # Row A: Name + Role + Mute + Volume bar
            rA = tk.Frame(card, bg="#181825")
            rA.pack(fill="x")
            tk.Label(rA, text=f"{d['name'][:22]} [{d['role_var'].get()}]", font=F,
                     bg="#181825", fg="#cdd6f4", width=33, anchor="w").pack(side="left")

            mute_btn = tk.Button(rA, font=F, relief=tk.FLAT, width=7)
            def refresh_mute(btn=mute_btn, dv=d["mute_var"]):
                m = dv.get()
                btn.configure(text="🔇 Muted" if m else "🔊 Live",
                              bg="#f38ba8" if m else "#a6e3a1", fg="#11111b")
            def toggle_mute(dv=d["mute_var"], btn=mute_btn):
                dv.set(not dv.get())
                refresh_mute(btn, dv)
                self._save_config()
            mute_btn.configure(command=toggle_mute)
            refresh_mute()
            mute_btn.pack(side="right", padx=(6, 0))

            tk.Scale(rA, variable=d["vol_var"], from_=0, to=150, resolution=5,
                     orient=tk.HORIZONTAL, length=110, showvalue=True,
                     bg="#313244", fg="#cdd6f4", troughcolor="#45475a",
                     highlightthickness=0, bd=0, command=lambda _v: self._save_config()).pack(side="right")

            # Row B: Exact +/- Typeable Delay (for wired & Wi-Fi devices; BT ref = 0 ms)
            if not (d["kind"] == "sys" and d["is_bt"]):
                rB = tk.Frame(card, bg="#181825")
                rB.pack(fill="x", pady=(2, 0))
                tk.Label(rB, text="Delay (ms):", font=("Consolas", 9),
                         bg="#181825", fg="#a6adc8").pack(side="left")
                sv = tk.StringVar(value=f"{d['delay_var'].get():.1f}")
                self._delay_entries[did] = sv
                for delta in (-10, -1):
                    tk.Button(rB, text=f"{delta:+d}", font=("Consolas", 9), bg="#313244", fg="#cdd6f4",
                              relief=tk.FLAT, width=4, command=lambda k=did, dl=delta: self._nudge_delay(k, dl)).pack(side="left", padx=2)
                ent = tk.Entry(rB, textvariable=sv, font=("Consolas", 10, "bold"),
                               width=7, justify="center", bg="#11111b", fg="#a6e3a1",
                               insertbackground="#cdd6f4", relief=tk.FLAT)
                ent.pack(side="left", padx=4)
                ent.bind("<Return>", lambda _e, k=did: self._apply_delay(k))
                for delta in (1, 10):
                    tk.Button(rB, text=f"{delta:+d}", font=("Consolas", 9), bg="#313244", fg="#cdd6f4",
                              relief=tk.FLAT, width=4, command=lambda k=did, dl=delta: self._nudge_delay(k, dl)).pack(side="left", padx=2)
                tk.Button(rB, text="Set", font=("Consolas", 9), bg="#89b4fa", fg="#11111b",
                          relief=tk.FLAT, padx=6, command=lambda k=did: self._apply_delay(k)).pack(side="left", padx=4)

        # Action bar
        act = tk.Frame(self._body, bg="#1e1e2e")
        act.pack(fill="x", pady=6)
        self._btn_router = tk.Button(act, text="▶  Start Audio Router", font=HF,
                                     bg="#cba6f7", fg="#11111b", relief=tk.FLAT, padx=10, pady=5,
                                     command=self._start_router)
        self._btn_router.pack(side="left", padx=(0, 6))
        self._btn_stop_router = tk.Button(act, text="■  Stop Router", font=HF,
                                          bg="#f38ba8", fg="#11111b", relief=tk.FLAT, padx=10, pady=5,
                                          state="disabled", command=self._stop_router)
        self._btn_stop_router.pack(side="left", padx=(0, 10))
        self._btn_met = tk.Button(act, text="▶  Metronome", font=F,
                                  bg="#a6e3a1", fg="#11111b", relief=tk.FLAT, padx=8, pady=5,
                                  command=self._start_met)
        self._btn_met.pack(side="left", padx=(0, 4))
        self._btn_stop_met = tk.Button(act, text="■", font=F,
                                       bg="#f38ba8", fg="#11111b", relief=tk.FLAT, padx=8, pady=5,
                                       state="disabled", command=self._stop_met)
        self._btn_stop_met.pack(side="left", padx=(0, 8))
        tk.Button(act, text="🗺 Visualizer", font=F, bg="#89b4fa", fg="#11111b",
                  relief=tk.FLAT, padx=8, pady=5, command=self._show_visualizer).pack(side="right")

        nav = tk.Frame(self._body, bg="#1e1e2e")
        nav.pack(side="bottom", fill="x", pady=4)
        tk.Button(nav, text="← Back to Sync", font=F, bg="#313244", fg="#cdd6f4",
                  relief=tk.FLAT, padx=10, pady=4, command=lambda: self._show_step(2)).pack(side="left")

    def _nudge_delay(self, did, delta):
        d = self._devices[did]
        val = max(0.0, round(d["delay_var"].get() + delta, 1))
        d["delay_var"].set(val)
        if did in self._delay_entries:
            self._delay_entries[did].set(f"{val:.1f}")
        self._save_config()

    def _apply_delay(self, did):
        try:
            val = max(0.0, float(self._delay_entries[did].get()))
            self._devices[did]["delay_var"].set(val)
            self._delay_entries[did].set(f"{val:.1f}")
            self._save_config()
            self._log_line(f"Delay [{self._devices[did]['name'][:20]}] set to {val:.1f} ms")
        except ValueError:
            self._delay_entries[did].set(f"{self._devices[did]['delay_var'].get():.1f}")

    # ── ROUTER / METRONOME / SOLO / VISUALIZER / QR ────────────────────────────
    def _reset_input_latch(self):
        if self._router:
            self._router.reset_latch()
            self._log_line("Input latch reset — re-detecting live channels.")

    def _on_input_fmt(self, txt):
        def _do():
            if hasattr(self, "_input_fmt_lbl") and self._input_fmt_lbl.winfo_exists():
                self._input_fmt_lbl.configure(text=f"Detected Input: {txt}", fg="#a6e3a1")
        self.after(0, _do)

    def _start_router(self):
        self._stop_met()
        self._stop_router()
        self._router = RoleRouter(
            active_devs_getter = self._active_devices,
            delay_getter       = self._get_delay,
            role_getter        = self._get_role,
            gains_getter       = self._get_gain,
            stereo_rule_getter = lambda: self._stereo_rule_var.get(),
            quad_rule_getter   = lambda: self._quad_rule_var.get(),
            input_mode_getter  = lambda: self._input_mode_var.get(),
            input_cb           = self._on_input_fmt,
            wifi_srv           = self._wifi_srv,
            log_cb             = self._log_line,
        )
        if self._router.start():
            self._btn_router.configure(state="disabled")
            self._btn_stop_router.configure(state="normal")
        else:
            self._router = None

    def _stop_router(self):
        if self._router:
            self._router.stop()
            self._router = None
        if hasattr(self, "_btn_router") and self._btn_router.winfo_exists():
            self._btn_router.configure(state="normal")
            self._btn_stop_router.configure(state="disabled")

    def _start_met(self):
        self._stop_router()
        self._stop_met()
        self._metronome = MetronomePlayer(
            active_devs_getter = self._active_devices,
            delay_getter       = self._get_delay,
            gains_getter       = self._get_gain,
            wifi_srv           = self._wifi_srv,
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

    def _play_single_device(self, did, channel="LR", on_done=None):
        def _worker():
            ctypes.windll.ole32.CoInitializeEx(None, 0)
            try:
                d = self._devices.get(did)
                if not d:
                    return
                tone = make_tone(880, 0.40, amp=0.55)
                if channel == "L":
                    tone[:, 1] = 0.0
                elif channel == "R":
                    tone[:, 0] = 0.0
                # Append silent tail so Bluetooth codec flushes cleanly without popping/distorting
                tone_padded = np.vstack([tone, silence(int(SR * 0.25), channels=2)])
                gain = float(d["vol_var"].get()) / 100.0
                if d["kind"] == "wifi":
                    if self._wifi_srv.client_count(did) > 0:
                        self._log_line(f"🔊 Solo: {d['name']} [{channel}] ({int(gain*100)}%)")
                        self._wifi_srv.push_pcm(did, tone_padded * gain)
                        time.sleep(0.5)
                    else:
                        self._log_line(f"✗ {d['name']} is not connected.")
                else:
                    sys_map = {x["id"]: x for x in discover_system_outputs()}
                    live = sys_map.get(did)
                    if live and live["sd_idx"] is not None:
                        self._log_line(f"🔊 Solo: {d['name'][:24]} [{channel}] ({int(gain*100)}%)")
                        with sd.OutputStream(device=live["sd_idx"], samplerate=SR, channels=2, dtype="float32") as spk:
                            spk.write(tone_padded * gain)
                            time.sleep(0.15)
            except Exception as exc:
                self._log_line(f"  Solo test error: {exc}")
            finally:
                ctypes.windll.ole32.CoUninitialize()
                if on_done:
                    self.after(0, on_done)
        threading.Thread(target=_worker, daemon=True).start()

    def _test_volumes(self):
        def _worker():
            ctypes.windll.ole32.CoInitializeEx(None, 0)
            try:
                tone = make_tone(880, 0.35, amp=0.6)
                sys_map = {x["id"]: x for x in discover_system_outputs()}
                for d in self._active_devices():
                    gain = self._get_gain(d["id"])
                    self._log_line(f"🔊 {d['name'][:26]} ({int(gain*100)}%)")
                    if d["kind"] == "wifi":
                        if self._wifi_srv.client_count(d["id"]) > 0:
                            self._wifi_srv.push_pcm(d["id"], tone * gain)
                            time.sleep(0.45)
                    else:
                        live = sys_map.get(d["id"])
                        if live and live["sd_idx"] is not None:
                            try:
                                with sd.OutputStream(device=live["sd_idx"], samplerate=SR, channels=2, dtype="float32") as spk:
                                    spk.write(tone * gain)
                            except Exception as exc:
                                self._log_line(f"  Error: {exc}")
                            time.sleep(0.15)
            finally:
                ctypes.windll.ole32.CoUninitialize()
        threading.Thread(target=_worker, daemon=True).start()

    def _show_visualizer(self):
        win = tk.Toplevel(self)
        win.title("Room Speaker Visualizer — Click a Speaker to Test")
        win.configure(bg="#11111b")
        win.resizable(False, False)

        W, H = 560, 440
        top = tk.Frame(win, bg="#11111b")
        top.pack(fill="x", padx=14, pady=(10, 4))
        tk.Label(top, text="Click any speaker to test, or run Auto-Sweep",
                 font=("Consolas", 10, "bold"), bg="#11111b", fg="#cba6f7").pack(side="left")

        sweep_stop = [False]
        sweep_btn = tk.Button(top, text="▶ Auto-Test All", font=("Consolas", 9, "bold"),
                              bg="#f9e2af", fg="#11111b", relief=tk.FLAT, padx=10, pady=3)
        sweep_btn.pack(side="right")

        canvas = tk.Canvas(win, width=W, height=H, bg="#181825", highlightthickness=0)
        canvas.pack(padx=14, pady=(4, 12))

        canvas.create_rectangle(150, 16, 410, 44, fill="#313244", outline="#89b4fa", width=2)
        canvas.create_text(280, 30, text="SCREEN / DISPLAY", fill="#cdd6f4", font=("Consolas", 10, "bold"))
        canvas.create_oval(255, 205, 305, 255, fill="#313244", outline="#f9e2af", width=2)
        canvas.create_text(280, 230, text="YOU", fill="#f9e2af", font=("Consolas", 10, "bold"))

        role_slots = {
            "Front L/R": [(100, 125), (460, 125)],
            "Center":    [(280, 95), (280, 155)],
            "Rear L/R":  [(110, 350), (450, 350)],
            "Off":       [(280, 395)],
        }
        used = {r: 0 for r in role_slots}
        cards = []  # (role_order, did, ch, highlight_fn, reset_fn)

        def make_card(cx, cy, did, title, sub, ch="LR", order=0):
            w, h = 156, 54
            rect = canvas.create_rectangle(cx - w//2, cy - h//2, cx + w//2, cy + h//2,
                                           fill="#313244", outline="#89b4fa", width=2)
            t1 = canvas.create_text(cx, cy - 10, text=title, fill="#cdd6f4", font=("Consolas", 9, "bold"))
            t2 = canvas.create_text(cx, cy + 10, text=sub, fill="#a6adc8", font=("Consolas", 8))

            def _hl():
                if canvas.winfo_exists():
                    canvas.itemconfig(rect, fill="#a6e3a1", outline="#ffffff")
                    canvas.itemconfig(t1, fill="#11111b"); canvas.itemconfig(t2, fill="#11111b")

            def _rst():
                if canvas.winfo_exists():
                    canvas.itemconfig(rect, fill="#313244", outline="#89b4fa")
                    canvas.itemconfig(t1, fill="#cdd6f4"); canvas.itemconfig(t2, fill="#a6adc8")

            def on_click(_e):
                _hl()
                self._play_single_device(did, channel=ch, on_done=_rst)

            for item in (rect, t1, t2):
                canvas.tag_bind(item, "<Button-1>", on_click)
            cards.append((order, did, ch, _hl, _rst))

        order_map = {"Front L/R": 0, "Center": 1, "Rear L/R": 2, "Off": 3}
        for d in self._active_devices():
            role = d["role_var"].get()
            pct = int(d["vol_var"].get())
            nm = d["name"][:18]
            base_ord = order_map.get(role, 3) * 10
            if role in ("Front L/R", "Rear L/R") and used[role] == 0:
                for idx_s, ((cx, cy), s) in enumerate(zip(role_slots[role], ("L", "R"))):
                    make_card(cx, cy, d["id"], f"{nm} ({s})", f"{role} | {pct}%", ch=s, order=base_ord + idx_s)
                used[role] += 1
            else:
                pts = role_slots.get(role, [(280, 395)])
                cx, cy = pts[min(used[role], len(pts) - 1)]
                make_card(cx, cy, d["id"], nm, f"{role} | {pct}%", ch="LR", order=base_ord + used[role])
                used[role] += 1

        cards.sort(key=lambda x: x[0])

        def run_sweep():
            if sweep_btn.cget("text").startswith("■"):
                sweep_stop[0] = True
                return
            sweep_stop[0] = False
            sweep_btn.configure(text="■ Stop Sweep", bg="#f38ba8")

            def _step(idx):
                if sweep_stop[0] or not win.winfo_exists() or idx >= len(cards):
                    if win.winfo_exists():
                        sweep_btn.configure(text="▶ Auto-Test All", bg="#f9e2af")
                    return
                _ord, did, ch, hl_fn, rst_fn = cards[idx]
                hl_fn()
                def _next():
                    rst_fn()
                    if win.winfo_exists() and not sweep_stop[0]:
                        win.after(200, lambda: _step(idx + 1))
                    elif win.winfo_exists():
                        sweep_btn.configure(text="▶ Auto-Test All", bg="#f9e2af")
                self._play_single_device(did, channel=ch, on_done=_next)

            _step(0)

        sweep_btn.configure(command=run_sweep)
        win.protocol("WM_DELETE_WINDOW", lambda: (sweep_stop.__setitem__(0, True), win.destroy()))

    def _show_qr(self, dev):
        url = f"http://{get_lan_ip()}:8765/?id={dev['id']}"
        qr = qrcode.QRCode(border=2, box_size=8)
        qr.add_data(url)
        qr.make(fit=True)
        matrix = qr.get_matrix()
        cell = 7
        size = len(matrix) * cell

        win = tk.Toplevel(self)
        win.title(f"Scan for {dev['name']}")
        win.configure(bg="#1e1e2e")
        win.resizable(False, False)
        tk.Label(win, text=f"Scan to Connect: {dev['name']}",
                 font=("Consolas", 11, "bold"), bg="#1e1e2e", fg="#cba6f7").pack(pady=(12, 6))
        canvas = tk.Canvas(win, width=size, height=size, bg="#ffffff", highlightthickness=0)
        canvas.pack(padx=16, pady=6)
        for r, row in enumerate(matrix):
            for c, val in enumerate(row):
                if val:
                    canvas.create_rectangle(c * cell, r * cell, (c + 1) * cell, (r + 1) * cell, fill="#11111b", outline="")
        tk.Label(win, text=url, font=("Consolas", 9), bg="#1e1e2e", fg="#94e2d5").pack(pady=(4, 12))

    # ── CONFIG PERSISTENCE ─────────────────────────────────────────────────────
    def _load_config(self):
        if not os.path.exists(CONFIG_FILE):
            return
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            for wd in cfg.get("wifi_devices", []):
                wid = wd["id"]
                self._devices[wid] = {
                    "id":          wid,
                    "name":        wd.get("name", wid),
                    "kind":        "wifi",
                    "is_bt":       True,
                    "enabled_var": tk.BooleanVar(value=wd.get("enabled", True)),
                    "role_var":    tk.StringVar(value=wd.get("role", "Center")),
                    "vol_var":     tk.DoubleVar(value=float(wd.get("vol", 100.0))),
                    "mute_var":    tk.BooleanVar(value=bool(wd.get("muted", False))),
                    "delay_var":   tk.DoubleVar(value=float(wd.get("delay_ms", 160.0))),
                    "present":     True,
                }
            for sd_id, scfg in cfg.get("sys_devices", {}).items():
                if sd_id in self._devices:
                    d = self._devices[sd_id]
                    d["enabled_var"].set(bool(scfg.get("enabled", True)))
                    d["role_var"].set(scfg.get("role", d["role_var"].get()))
                    d["vol_var"].set(float(scfg.get("vol", 100.0)))
                    d["mute_var"].set(bool(scfg.get("muted", False)))
                    d["delay_var"].set(float(scfg.get("delay_ms", d["delay_var"].get())))
            if "stereo_rule" in cfg:
                self._stereo_rule_var.set(cfg["stereo_rule"])
            if "quad_rule" in cfg:
                self._quad_rule_var.set(cfg["quad_rule"])
            if "input_mode" in cfg:
                self._input_mode_var.set(cfg["input_mode"])
        except Exception:
            pass

    def _save_config(self):
        try:
            wifi_list = []
            sys_dict = {}
            for d in self._devices.values():
                entry = {
                    "id":       d["id"],
                    "name":     d["name"],
                    "enabled":  bool(d["enabled_var"].get()),
                    "role":     d["role_var"].get(),
                    "vol":      float(d["vol_var"].get()),
                    "muted":    bool(d["mute_var"].get()),
                    "delay_ms": float(d["delay_var"].get()),
                }
                if d["kind"] == "wifi":
                    wifi_list.append(entry)
                else:
                    sys_dict[d["id"]] = entry
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump({
                    "wifi_devices": wifi_list,
                    "sys_devices": sys_dict,
                    "stereo_rule": self._stereo_rule_var.get(),
                    "quad_rule":   self._quad_rule_var.get(),
                    "input_mode":  self._input_mode_var.get(),
                }, f, indent=2)
        except Exception:
            pass

    def on_close(self):
        self._stop_met()
        self._stop_router()
        if self._calibrator:
            self._calibrator.stop()
        self._wifi_srv.stop()
        self.destroy()


if __name__ == "__main__":
    app = App()
    app.protocol("WM_DELETE_WINDOW", app.on_close)
    app.mainloop()
