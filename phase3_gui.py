"""
Phase 3 — 4-Channel Auto-Sync Audio Router
===========================================
Full Tkinter GUI with:
  • 10-ping auto-calibration via laptop mic
  • Cosine fade-enveloped beeps (no pops or Bluetooth codec distortion)
  • threading.Barrier-synchronized dual-output metronome playback
  • Zero-padding delay compensation (laptop waits for Bluetooth)
  • Manual ±150 ms trim slider for real-time tuning

Device IDs (WASAPI @ 48 kHz — confirmed by Phase 1 & 2):
  12 = Speaker (Realtek HD Audio)         → Front / laptop
  13 = Speakers (Soundcore Select 4 Go)  → Rear  / Bluetooth
  15 = Microphone Array (Realtek)        → Calibration mic

Run:  python phase3_gui.py
"""

import base64
import collections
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
from tkinter import ttk, messagebox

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
SR          = 48_000          # sample rate (hardware-locked)
PING_FREQ   = 2000            # Hz
PING_DUR    = 0.05            # 50 ms
MET_FREQ    = 1000            # Hz metronome tick
MET_DUR     = 0.08            # 80 ms
MET_INTERVAL= 0.60            # seconds between ticks (100 BPM)
FADE_MS     = 10              # envelope ramp
AMPLITUDE   = 0.80

LAPTOP_DEV  = 12
BT_DEV      = 13
MIC_DEV     = 15
EXT_DEV     = None

def resolve_sd_devices():
    """Find WASAPI device indices by name so BT reconnects never break IDs."""
    global LAPTOP_DEV, BT_DEV, MIC_DEV, EXT_DEV
    EXT_DEV = None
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

N_PINGS          = 10              # calibration pings
PRE_DELAY        = 0.35            # seconds of warm-up silence before pings
LISTEN_DUR       = 0.85            # seconds to listen after each ping
NOISE_FLOOR      = 0.01            # minimum peak to count as detected
SYSTEM_OFFSET_MS = 135.0           # Windows WASAPI mic-capture + write pipeline overhead
CONFIG_FILE      = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sync_config.json")

# ══════════════════════════════════════════════════════════════════════════════
# AUDIO HELPERS
# ══════════════════════════════════════════════════════════════════════════════
def make_tone(freq, duration, sr=SR, amp=AMPLITUDE, fade_ms=FADE_MS, channels=2):
    """Fade-enveloped stereo float32 sine burst."""
    n      = int(sr * duration)
    t      = np.linspace(0, duration, n, endpoint=False)
    wave   = (np.sin(2 * np.pi * freq * t) * amp).astype(np.float32)
    fn     = int(sr * fade_ms / 1000)
    ramp   = (0.5 - 0.5 * np.cos(np.linspace(0, np.pi, fn))).astype(np.float32)
    wave[:fn]  *= ramp
    wave[-fn:] *= ramp[::-1]
    if channels == 1:
        return wave.reshape(-1, 1)
    return np.column_stack([wave] * channels)

def silence(samples, channels=2):
    """Zero array of given sample count."""
    return np.zeros((int(samples), channels), dtype=np.float32)


# ══════════════════════════════════════════════════════════════════════════════
# CALIBRATION ENGINE
# ══════════════════════════════════════════════════════════════════════════════
class Calibrator:
    """
    Fires N pings to BT speaker, records mic, extracts latency.

    Uses explicit, independent sd.InputStream (callback) + sd.OutputStream
    with CoInitializeEx(COINIT_MULTITHREADED) on the worker thread so Windows
    WASAPI/WDM-KS never fails with PaErrorCode -9999 (WdmSyncIoctl).
    """

    def __init__(self, progress_cb, done_cb, log_cb):
        self.progress_cb = progress_cb
        self.done_cb     = done_cb
        self.log_cb      = log_cb
        self._stop       = False

    def stop(self):
        self._stop = True

    @staticmethod
    def _safe_peak(arr):
        """Peak of float32 array with NaN/Inf guard."""
        a = np.clip(arr[np.isfinite(arr)], -1.0, 1.0)
        return float(np.max(np.abs(a))) if len(a) else 0.0

    def run(self):
        """Call in a daemon thread."""
        ctypes.windll.ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        try:
            delays  = []
            ping_1d = make_tone(PING_FREQ, PING_DUR, channels=1)[:, 0]
            ping_st = np.column_stack([ping_1d, ping_1d])

            frames = []
            frames_lock = threading.Lock()

            def mic_cb(indata, frame_count, time_info, status):
                with frames_lock:
                    frames.append(indata.copy())

            try:
                with sd.InputStream(device=MIC_DEV, samplerate=SR,
                                    channels=2, dtype="float32",
                                    callback=mic_cb):
                    with sd.OutputStream(device=BT_DEV, samplerate=SR,
                                         channels=2, dtype="float32") as out:
                        # Warm up both streams so cold-start priming doesn't skew ping 1
                        out.write(silence(int(SR * PRE_DELAY)))

                        for i in range(N_PINGS):
                            if self._stop:
                                break

                            self.log_cb(f"Ping {i+1}/{N_PINGS} ...")
                            with frames_lock:
                                fire_sample = sum(len(f) for f in frames)

                            out.write(ping_st)
                            out.write(silence(int(SR * LISTEN_DUR)))
                            time.sleep(0.1)

                            with frames_lock:
                                mono = np.concatenate(frames, axis=0)[:, 0]

                            post_mono = mono[fire_sample:]
                            if len(post_mono) < len(ping_1d):
                                self.log_cb(f"  Ping {i+1}: short capture — skipped")
                                continue

                            peak = self._safe_peak(post_mono)
                            if peak < NOISE_FLOOR:
                                self.log_cb(f"  Ping {i+1}: below noise floor ({peak:.4f}) — skipped")
                                continue

                            clamped = np.clip(post_mono, -1.0, 1.0)
                            clamped[~np.isfinite(clamped)] = 0.0

                            # Matched filter finds the exact leading edge of the 50 ms ping
                            corr     = np.abs(np.correlate(clamped, ping_1d, mode="valid"))
                            peak_idx = int(np.argmax(corr))
                            raw_ms   = peak_idx / SR * 1000
                            net_ms   = max(0.0, raw_ms - SYSTEM_OFFSET_MS)

                            delays.append(net_ms)
                            self.log_cb(f"  Ping {i+1}: raw {raw_ms:.1f} ms → net {net_ms:.1f} ms  (amp {peak:.3f})")
                            self.progress_cb(i + 1, net_ms)

            except Exception as exc:
                self.log_cb(f"  Stream error: {exc}")

            if delays:
                med = float(np.median(delays))
                self.log_cb(f"\n✓ Calibration done.  Median BT delay: {med:.1f} ms  (N={len(delays)}, offset -{SYSTEM_OFFSET_MS:.0f} ms)")
                self.done_cb(med)
            else:
                self.log_cb("\n✗ Calibration failed — no valid pings detected.")
                self.done_cb(0.0)
        finally:
            ctypes.windll.ole32.CoUninitialize()


class TabletCalibrator:
    """
    Fires N pings to the connected Wi-Fi Tab S7 FE browser via TabletCenterServer,
    records with the laptop mic, and measures Wi-Fi + WebAudio round-trip latency.
    """

    def __init__(self, tab_srv, progress_cb, done_cb, log_cb):
        self.tab_srv     = tab_srv
        self.progress_cb = progress_cb
        self.done_cb     = done_cb
        self.log_cb      = log_cb
        self._stop       = False

    def stop(self):
        self._stop = True

    def run(self):
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        try:
            if self.tab_srv.client_count() == 0:
                self.log_cb("✗ No tablet connected. Open Tab S7 FE URL and tap Connect first.")
                self.done_cb(0.0)
                return

            delays  = []
            ping_1d = make_tone(PING_FREQ, PING_DUR, channels=1)[:, 0]
            frames  = []
            lock    = threading.Lock()

            def mic_cb(indata, frame_count, time_info, status):
                with lock:
                    frames.append(indata.copy())

            try:
                with sd.InputStream(device=MIC_DEV, samplerate=SR,
                                    channels=2, dtype="float32",
                                    callback=mic_cb):
                    time.sleep(PRE_DELAY)
                    for i in range(N_PINGS):
                        if self._stop or self.tab_srv.client_count() == 0:
                            break
                        self.log_cb(f"Wi-Fi Ping {i+1}/{N_PINGS} ...")
                        with lock:
                            fire_sample = sum(len(f) for f in frames)

                        # Send 50 ms ping to tablet browser
                        self.tab_srv.push_pcm(ping_1d)
                        time.sleep(LISTEN_DUR + 0.15)

                        with lock:
                            mono = np.concatenate(frames, axis=0)[:, 0]

                        post = mono[fire_sample:]
                        if len(post) < len(ping_1d):
                            continue
                        peak = Calibrator._safe_peak(post)
                        if peak < NOISE_FLOOR:
                            self.log_cb(f"  Wi-Fi Ping {i+1}: below noise floor ({peak:.4f}) — skipped")
                            continue

                        clamped = np.clip(post, -1.0, 1.0)
                        clamped[~np.isfinite(clamped)] = 0.0
                        corr     = np.abs(np.correlate(clamped, ping_1d, mode="valid"))
                        peak_idx = int(np.argmax(corr))
                        raw_ms   = peak_idx / SR * 1000
                        net_ms   = max(0.0, raw_ms - SYSTEM_OFFSET_MS)

                        delays.append(net_ms)
                        self.log_cb(f"  Wi-Fi Ping {i+1}: raw {raw_ms:.1f} ms → net {net_ms:.1f} ms (amp {peak:.3f})")
                        self.progress_cb(i + 1, net_ms)

            except Exception as exc:
                self.log_cb(f"  Wi-Fi calibration error: {exc}")

            if delays:
                med = float(np.median(delays))
                self.log_cb(f"\n✓ Wi-Fi Tab calibration done. Median Tab latency: {med:.1f} ms (N={len(delays)})")
                self.done_cb(med)
            else:
                self.log_cb("\n✗ Wi-Fi Tab calibration failed — no valid pings detected.")
                self.done_cb(0.0)
        finally:
            ctypes.windll.ole32.CoUninitialize()


# ══════════════════════════════════════════════════════════════════════════════
# SYNCHRONISED METRONOME PLAYBACK ENGINE
# ══════════════════════════════════════════════════════════════════════════════
class MetronomePlayer:
    """
    2 or 3 output threads (BT, Laptop, and Ext if plugged in) locked by a Barrier.
    BT plays immediately; Laptop and Ext prepend zero-padding equal to BT latency
    so all speakers fire at the same wall-clock instant.
    """

    def __init__(self, bt_delay_ms, trim_ms_getter, bt_gain_getter, lp_gain_getter, ext_gain_getter, log_cb, tab_srv=None, tab_delay_getter=None):
        self.bt_delay_ms      = bt_delay_ms
        self.trim_ms_getter   = trim_ms_getter
        self.bt_gain_getter   = bt_gain_getter
        self.lp_gain_getter   = lp_gain_getter
        self.ext_gain_getter  = ext_gain_getter
        self.log_cb           = log_cb
        self.tab_srv          = tab_srv
        self.tab_delay_getter = tab_delay_getter or (lambda: 160.0)
        self._running         = False
        self._barrier         = None
        self._threads         = []

    def start(self):
        resolve_sd_devices()
        self._running = True
        targets = [
            ("BT-out",     BT_DEV,     False, self.bt_gain_getter),
            ("Laptop-out", LAPTOP_DEV, True,  self.lp_gain_getter),
        ]
        if EXT_DEV is not None:
            targets.append(("Ext-out", EXT_DEV, True, self.ext_gain_getter))

        use_tab = self.tab_srv is not None and self.tab_srv.client_count() > 0
        self._barrier = threading.Barrier(len(targets) + (1 if use_tab else 0))
        self._threads = []
        for name, dev, is_delayed, gain_fn in targets:
            t = threading.Thread(
                target=self._loop, args=(name, dev, is_delayed, gain_fn),
                daemon=True, name=name,
            )
            self._threads.append(t)
            t.start()
        if use_tab:
            t_tab = threading.Thread(target=self._tab_loop, daemon=True, name="Tab-out")
            self._threads.append(t_tab)
            t_tab.start()
        self.log_cb(f"Metronome started on {len(targets) + (1 if use_tab else 0)} devices. Use slider to trim sync.")

    def stop(self):
        self._running = False
        if self._barrier is not None:
            try:
                self._barrier.abort()
            except Exception:
                pass
        self.log_cb("Metronome stopped.")

    def _total_delay_samples(self):
        total_ms = max(0.0, self.bt_delay_ms + self.trim_ms_getter())
        return int(SR * total_ms / 1000)

    def _loop(self, label, dev, is_delayed, gain_getter):
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        base_tick = make_tone(MET_FREQ, MET_DUR)
        try:
            with sd.OutputStream(device=dev, samplerate=SR,
                                 channels=2, dtype="float32") as spk:
                while self._running:
                    total_delay = self._total_delay_samples()
                    delay_samps = total_delay if is_delayed else 0
                    tick = base_tick * gain_getter()
                    cycle_samps = max(int(SR * MET_INTERVAL), total_delay + len(tick) + int(SR * 0.15))
                    self._barrier.wait()
                    if delay_samps:
                        spk.write(silence(delay_samps))
                    spk.write(tick)
                    gap = max(0, cycle_samps - len(tick) - delay_samps)
                    if gap:
                        spk.write(silence(gap))
        except threading.BrokenBarrierError:
            pass
        except Exception as exc:
            self.log_cb(f"{label} stream error: {exc}")
        finally:
            ctypes.windll.ole32.CoUninitialize()

    def _tab_loop(self):
        base_tick = make_tone(MET_FREQ, MET_DUR, channels=1)[:, 0]
        try:
            while self._running:
                total_delay = self._total_delay_samples()
                tab_delay_s = max(0.0, self.tab_delay_getter()) / 1000.0
                cycle_s     = max(MET_INTERVAL, (total_delay / SR) + MET_DUR + 0.15)
                self._barrier.wait()
                t0 = time.perf_counter()
                if tab_delay_s > 0:
                    time.sleep(tab_delay_s)
                if not self._running:
                    break
                self.tab_srv.push_pcm(base_tick * self.ext_gain_getter())
                rem = cycle_s - (time.perf_counter() - t0)
                if rem > 0:
                    time.sleep(rem)
        except threading.BrokenBarrierError:
            pass


# ══════════════════════════════════════════════════════════════════════════════
# LIVE POTPLAYER LOOPBACK BRIDGE (NO VB-CABLE REQUIRED)
# ══════════════════════════════════════════════════════════════════════════════
class LiveBridge:
    """
    Captures Windows WASAPI Loopback from Soundcore Bluetooth speakers
    (before BT radio/codec delay), buffers it in a real-time delay line
    matching (bt_delay_ms + trim_ms), and plays it on the Laptop speakers.

    PotPlayer -> Soundcore (BT) -> [WASAPI Loopback] -> Delay Buffer -> Laptop
    """

    def __init__(self, bt_delay_ms, trim_ms_getter, mode_getter, gain_getter, log_cb):
        self.bt_delay_ms    = bt_delay_ms
        self.trim_ms_getter = trim_ms_getter
        self.mode_getter    = mode_getter
        self.gain_getter    = gain_getter
        self.log_cb         = log_cb
        self._running       = False
        self._pa            = None
        self._in_stream     = None
        self._out_stream    = None
        self._lock          = threading.Lock()
        self._buf           = np.zeros((0, 2), dtype=np.float32)
        self._active        = False

    def _target_delay_frames(self):
        ms = max(0.0, self.bt_delay_ms + self.trim_ms_getter())
        return int(SR * ms / 1000)

    def start(self):
        if not HAS_PYAUDIO:
            self.log_cb("✗ pyaudiowpatch not installed. Run: pip install pyaudiowpatch")
            return False

        self._pa = pyaudio.PyAudio()
        wasapi_idx = self._pa.get_host_api_info_by_type(pyaudio.paWASAPI)["index"]

        bt_loop = next(
            (d for d in self._pa.get_loopback_device_info_generator()
             if "soundcore" in d["name"].lower()),
            None,
        )
        laptop_out = None
        for i in range(self._pa.get_device_count()):
            d = self._pa.get_device_info_by_index(i)
            if (d["hostApi"] == wasapi_idx
                    and not d.get("isLoopbackDevice")
                    and d["maxOutputChannels"] > 0
                    and "realtek" in d["name"].lower()
                    and "speaker" in d["name"].lower()):
                laptop_out = d
                break

        if bt_loop is None:
            self.log_cb("✗ Soundcore loopback device not found. Is Soundcore connected?")
            self._pa.terminate()
            self._pa = None
            return False
        if laptop_out is None:
            self.log_cb("✗ Realtek laptop speaker not found.")
            self._pa.terminate()
            self._pa = None
            return False

        self._running = True
        self._active  = False
        delay_frames  = self._target_delay_frames()
        self._buf     = np.zeros((delay_frames, 2), dtype=np.float32)

        def in_cb(in_data, frame_count, time_info, status):
            if not self._running:
                return (None, pyaudio.paComplete)
            arr = np.frombuffer(in_data, dtype=np.float32).reshape(-1, 2).copy()
            mode = self.mode_getter()
            if mode == "Center / Mono ((L+R)/2)":
                m = 0.5 * (arr[:, 0] + arr[:, 1])
                arr[:, 0] = m
                arr[:, 1] = m
            elif mode == "Center Boost (Mid)":
                m = 0.5 * (arr[:, 0] + arr[:, 1])
                s = 0.5 * (arr[:, 0] - arr[:, 1])
                arr[:, 0] = m + 0.35 * s
                arr[:, 1] = m - 0.35 * s
            gain = self.gain_getter()
            if gain != 1.0:
                arr *= gain

            with self._lock:
                if not self._active:
                    # Re-prime delay pad whenever stream wakes from idle/pause
                    pad = self._target_delay_frames()
                    self._buf = np.zeros((pad, 2), dtype=np.float32)
                    self._active = True
                self._buf = np.vstack([self._buf, arr])
                # Live trim adjustment: keep buffer near target delay
                target = self._target_delay_frames()
                max_buf = target + SR // 2
                if len(self._buf) > max_buf:
                    self._buf = self._buf[-(target + frame_count):]
            return (None, pyaudio.paContinue)

        def out_cb(in_data, frame_count, time_info, status):
            if not self._running:
                return (np.zeros((frame_count, 2), dtype=np.float32).tobytes(), pyaudio.paComplete)
            with self._lock:
                if len(self._buf) >= frame_count:
                    chunk = self._buf[:frame_count]
                    self._buf = self._buf[frame_count:]
                else:
                    self._active = False
                    chunk = np.zeros((frame_count, 2), dtype=np.float32)
            return (chunk.astype(np.float32).tobytes(), pyaudio.paContinue)

        try:
            self._in_stream = self._pa.open(
                format=pyaudio.paFloat32,
                channels=2,
                rate=SR,
                input=True,
                input_device_index=bt_loop["index"],
                frames_per_buffer=960,
                stream_callback=in_cb,
            )
            self._out_stream = self._pa.open(
                format=pyaudio.paFloat32,
                channels=2,
                rate=SR,
                output=True,
                output_device_index=laptop_out["index"],
                frames_per_buffer=960,
                stream_callback=out_cb,
            )
            self._in_stream.start_stream()
            self._out_stream.start_stream()
            self.log_cb(f"✓ PotPlayer Live Bridge started (delay={self._target_delay_frames()/SR*1000:.1f} ms)")
            self.log_cb("  In PotPlayer: set Audio Output → Speakers (soundcore Select 4 Go)")
            return True
        except Exception as exc:
            self.log_cb(f"✗ Live Bridge error: {exc}")
            self.stop()
            return False

    def stop(self):
        self._running = False
        for s in (self._in_stream, self._out_stream):
            if s is not None:
                try:
                    s.stop_stream()
                    s.close()
                except Exception:
                    pass
        self._in_stream = None
        self._out_stream = None
        if self._pa is not None:
            try:
                self._pa.terminate()
            except Exception:
                pass
            self._pa = None
        self.log_cb("Live Bridge stopped.")


# ══════════════════════════════════════════════════════════════════════════════
# ZERO-APP TABLET CENTER STREAMER (HTTP + RFC-6455 WEBSOCKET @ 48 KHZ)
# ══════════════════════════════════════════════════════════════════════════════
TABLET_HTML = """<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Tab Center Speaker</title>
<style>
  body { background:#11111b; color:#cdd6f4; font-family:system-ui,sans-serif;
         display:flex; flex-direction:column; align-items:center; justify-content:center;
         height:100vh; margin:0; text-align:center; }
  button { background:#89b4fa; color:#11111b; border:none; border-radius:16px;
           padding:22px 40px; font-size:22px; font-weight:700; cursor:pointer; }
  button.on { background:#a6e3a1; }
  #st { margin-top:18px; font-size:16px; color:#a6adc8; }
  #dbg { margin-top:10px; font-size:13px; color:#6c7086; }
</style>
</head>
<body>
  <h2>Center Channel Receiver (48 kHz)</h2>
  <button id="btn" onclick="toggle()">Tap to Connect Center Speaker</button>
  <div id="st">Idle — tap button to start</div>
  <div id="dbg">Packets: 0</div>
  <audio id="bgAudio" loop playsinline style="display:none"></audio>
<script>
// Tiny 0.5s silent WAV keep-alive for Android screen-off MediaSession
const SILENT_WAV = "data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA";
let ctx = null, ws = null, nextTime = 0, wantRun = false, pktCount = 0, reconnTimer = null;
const audioEl = document.getElementById('bgAudio');

document.addEventListener('visibilitychange', () => {
  if (wantRun && ctx && ctx.state === 'suspended') ctx.resume();
  if (wantRun && audioEl.paused) audioEl.play().catch(()=>{});
});

function connectWS() {
  if (!wantRun) return;
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  ws = new WebSocket(proto + '//' + location.host + '/ws');
  ws.binaryType = 'arraybuffer';
  ws.onopen = () => {
    if (ctx) nextTime = ctx.currentTime + 0.05;
    document.getElementById('btn').classList.add('on');
    document.getElementById('btn').textContent = 'Connected (Tap to Stop)';
    document.getElementById('st').textContent = 'Streaming Center @ 48 kHz';
  };
  ws.onmessage = (ev) => {
    if (!ctx || !wantRun) return;
    if (ctx.state === 'suspended') ctx.resume();
    pktCount++;
    const i16 = new Int16Array(ev.data);
    const buf = ctx.createBuffer(1, i16.length, 48000);
    const ch = buf.getChannelData(0);
    let peak = 0;
    for (let i = 0; i < i16.length; i++) {
      const v = i16[i] / 32768.0;
      ch[i] = v;
      if (Math.abs(v) > peak) peak = Math.abs(v);
    }
    if (pktCount % 15 === 1) {
      document.getElementById('dbg').textContent = `Packets: ${pktCount} | Level: ${(peak*100).toFixed(0)}%`;
    }
    const now = ctx.currentTime;
    if (nextTime < now + 0.01) nextTime = now + 0.05;
    if (nextTime > now + 0.30) return;
    const src = ctx.createBufferSource();
    src.buffer = buf;
    src.connect(ctx.destination);
    src.start(nextTime);
    nextTime += buf.duration;
  };
  ws.onclose = () => {
    if (wantRun) {
      document.getElementById('st').textContent = 'Reconnecting ...';
      reconnTimer = setTimeout(connectWS, 500);
    }
  };
  ws.onerror = () => { try { ws.close(); } catch(e){} };
}

function toggle() {
  if (wantRun) { stop(); return; }
  wantRun = true;
  ctx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 48000 });
  if (ctx.state === 'suspended') ctx.resume();

  audioEl.src = SILENT_WAV;
  audioEl.volume = 0.01;
  audioEl.play().catch(()=>{});

  if ('mediaSession' in navigator) {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: 'Center Channel Speaker',
      artist: '4-Channel Auto-Sync Router',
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
  if (reconnTimer) { clearTimeout(reconnTimer); reconnTimer = null; }
  if (ws) { try { ws.close(); } catch(e){} ws = null; }
  if (ctx) { try { ctx.close(); } catch(e){} ctx = null; }
  audioEl.pause();
  if ('mediaSession' in navigator) navigator.mediaSession.playbackState = 'none';
  document.getElementById('btn').classList.remove('on');
  document.getElementById('btn').textContent = 'Tap to Connect Center Speaker';
  document.getElementById('st').textContent = 'Disconnected';
}
</script>
</body>
</html>"""


def get_lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


class TabletCenterServer:
    """Zero-dependency HTTP + WebSocket server streaming 48 kHz mono PCM to a tablet browser."""

    WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

    def __init__(self, port=8765, log_cb=None):
        self.port     = port
        self.log_cb   = log_cb or (lambda _m: None)
        self._srv     = None
        self._running = False
        self._clients = []
        self._lock    = threading.Lock()

    def client_count(self):
        with self._lock:
            return len(self._clients)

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
            self.log_cb(f"📱 Tablet Center URL: http://{get_lan_ip()}:{self.port}")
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
            for c, q in self._clients:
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
                conn.settimeout(3.0)
                q = queue.Queue(maxsize=40)
                entry = (conn, q)
                with self._lock:
                    self._clients.append(entry)
                self.log_cb(f"📱 Tablet connected from {addr[0]}!")

                def sender():
                    while self._running:
                        try:
                            frame = q.get(timeout=3.0)
                            if frame is None:
                                break
                            conn.sendall(frame)
                        except queue.Empty:
                            # Send WebSocket PONG heartbeat so Android Wi-Fi doesn't sleep
                            try:
                                conn.sendall(b"\x8a\x00")
                            except Exception:
                                break
                        except Exception:
                            break

                t_send = threading.Thread(target=sender, daemon=True)
                t_send.start()

                while self._running:
                    try:
                        data = conn.recv(1024)
                        if not data:
                            break
                        # Reply to WebSocket PING (0x89) with PONG (0x8A)
                        if (data[0] & 0x0F) == 0x09:
                            try:
                                q.put_nowait(b"\x8a\x00")
                            except queue.Full:
                                pass
                        elif (data[0] & 0x0F) == 0x08:  # CLOSE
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
                removed = [e for e in self._clients if e[0] is conn]
                for e in removed:
                    self._clients.remove(e)
                if removed:
                    self.log_cb("📱 Tablet disconnected.")
            try:
                conn.close()
            except Exception:
                pass

    def push_pcm(self, mono_float32):
        with self._lock:
            if not self._clients:
                return
            clients = list(self._clients)
        pcm = np.clip(mono_float32 * 32767.0, -32768, 32767).astype(np.int16).tobytes()
        n = len(pcm)
        if n < 126:
            header = struct.pack("!BB", 0x82, n)
        elif n < 65536:
            header = struct.pack("!BBH", 0x82, 126, n)
        else:
            header = struct.pack("!BBQ", 0x82, 127, n)
        frame = header + pcm
        for _conn, q in clients:
            try:
                q.put_nowait(frame)
            except queue.Full:
                try:
                    q.get_nowait()  # drop oldest packet if Wi-Fi lagged
                    q.put_nowait(frame)
                except Exception:
                    pass


# ══════════════════════════════════════════════════════════════════════════════
# 5.1 DISCRETE SURROUND ROUTER (VB-CABLE → BT L/R + DELAYED LAPTOP CENTER)
# ══════════════════════════════════════════════════════════════════════════════
class Discrete51Router:
    """
    Reads 6-channel (5.1) or 2-channel audio from 'CABLE Output (VB-Audio Virtual Cable)':
      • Front L + Front R (+ Rear L/R) → Soundcore Bluetooth (immediate, NO Center)
      • Center (ch2) → Laptop speakers (delayed by bt_delay_ms + trim_ms)
    """

    def __init__(self, bt_delay_ms, trim_ms_getter, bt_gain_getter, lp_gain_getter, ext_gain_getter, routing_getter, log_cb, tab_srv=None, tab_delay_getter=None):
        self.bt_delay_ms      = bt_delay_ms
        self.trim_ms_getter   = trim_ms_getter
        self.bt_gain_getter   = bt_gain_getter
        self.lp_gain_getter   = lp_gain_getter
        self.ext_gain_getter  = ext_gain_getter
        self.routing_getter   = routing_getter
        self.log_cb           = log_cb
        self.tab_srv          = tab_srv
        self.tab_delay_getter = tab_delay_getter or (lambda: 160.0)
        self._running         = False
        self._pa              = None
        self._in_stream       = None
        self._bt_stream       = None
        self._lp_stream       = None
        self._hp_stream       = None
        self._lock            = threading.Lock()
        self._bt_buf          = np.zeros((0, 2), dtype=np.float32)
        self._lp_buf          = np.zeros((0, 2), dtype=np.float32)
        self._hp_buf          = np.zeros((0, 2), dtype=np.float32)
        self._tab_buf         = np.zeros(0, dtype=np.float32)
        self._active          = False

    @staticmethod
    def find_cable_output():
        """Return pyaudio device dict for 6ch CABLE Input [Loopback] or CABLE Output."""
        if not HAS_PYAUDIO:
            return None
        pa = pyaudio.PyAudio()
        try:
            # Prefer 6ch CABLE Input [Loopback] (captures full 5.1 directly)
            for d in pa.get_loopback_device_info_generator():
                if "cable input" in d["name"].lower() and d["maxInputChannels"] >= 2:
                    return d
            wasapi_idx = pa.get_host_api_info_by_type(pyaudio.paWASAPI)["index"]
            for i in range(pa.get_device_count()):
                d = pa.get_device_info_by_index(i)
                if (d["hostApi"] == wasapi_idx
                        and not d.get("isLoopbackDevice")
                        and d["maxInputChannels"] >= 2
                        and "cable output" in d["name"].lower()):
                    return d
        finally:
            pa.terminate()
        return None

    def _target_delay_frames(self):
        ms = max(0.0, self.bt_delay_ms + self.trim_ms_getter())
        return int(SR * ms / 1000)

    def start(self):
        if not HAS_PYAUDIO:
            self.log_cb("✗ pyaudiowpatch not installed.")
            return False

        self._pa = pyaudio.PyAudio()
        wasapi_idx = self._pa.get_host_api_info_by_type(pyaudio.paWASAPI)["index"]

        cable_in = bt_out = lp_out = hp_out = None
        # Prefer 6ch CABLE Input [Loopback] so we get all 6 discrete channels
        for d in self._pa.get_loopback_device_info_generator():
            if "cable input" in d["name"].lower() and d["maxInputChannels"] >= 2:
                cable_in = d
                break

        for i in range(self._pa.get_device_count()):
            d = self._pa.get_device_info_by_index(i)
            if d["hostApi"] != wasapi_idx or d.get("isLoopbackDevice"):
                continue
            name = d["name"].lower()
            if cable_in is None and d["maxInputChannels"] >= 2 and "cable output" in name:
                cable_in = d
            elif d["maxOutputChannels"] >= 2 and "soundcore" in name:
                bt_out = d
            elif d["maxOutputChannels"] >= 2 and "realtek" in name and "speaker" in name:
                lp_out = d
            elif d["maxOutputChannels"] >= 2 and "realtek" in name and "headphone" in name:
                hp_out = d

        if not cable_in:
            self.log_cb("✗ CABLE Output not found. Install VB-Cable first.")
            self._pa.terminate(); self._pa = None
            return False
        if not bt_out:
            self.log_cb("✗ Soundcore BT output not found. Connect Soundcore first.")
            self._pa.terminate(); self._pa = None
            return False
        if not lp_out:
            self.log_cb("✗ Realtek laptop speaker not found.")
            self._pa.terminate(); self._pa = None
            return False

        in_ch = 6 if cable_in["maxInputChannels"] >= 6 else 2
        if in_ch == 2:
            self.log_cb("⚠ CABLE Output is 2ch. Set CABLE Input & Output to 5.1 (6ch) in mmsys.cpl for discrete Center.")

        self._running = True
        self._active  = False
        delay_frames  = self._target_delay_frames()
        bt_jitter     = 1920  # 40 ms jitter cushion so BT out_cb never underruns
        self._bt_buf  = np.zeros((bt_jitter, 2), dtype=np.float32)
        self._lp_buf  = np.zeros((delay_frames + bt_jitter, 2), dtype=np.float32)
        self._hp_buf  = np.zeros((delay_frames + bt_jitter, 2), dtype=np.float32)
        tab_delay_f   = int(SR * max(0.0, self.tab_delay_getter()) / 1000)
        self._tab_buf = np.zeros(tab_delay_f, dtype=np.float32)

        def in_cb(in_data, frame_count, time_info, status):
            if not self._running:
                return (None, pyaudio.paComplete)
            arr = np.frombuffer(in_data, dtype=np.float32).reshape(-1, in_ch)
            bt_g  = self.bt_gain_getter()
            lp_g  = self.lp_gain_getter()
            ext_g = self.ext_gain_getter()
            route = self.routing_getter()

            if in_ch >= 6:
                fl, fr, fc, lfe, bl, br = arr[:, 0], arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4], arr[:, 5]
                front_lr  = np.column_stack([fl, fr])
                rear_lr   = np.column_stack([bl, br])
                center_st = np.column_stack([fc, fc])
            else:
                front_lr  = arr[:, :2].copy()
                rear_lr   = front_lr
                m         = 0.5 * (arr[:, 0] + arr[:, 1])
                center_st = np.column_stack([m, m])

            zeros = np.zeros((len(arr), 2), dtype=np.float32)
            if route == "BT=Rear | Ext=Front L/R | Laptop=Center":
                bt_sig = rear_lr * bt_g
                hp_sig = front_lr * ext_g
                lp_sig = center_st * lp_g
            elif route == "BT=L/R | Ext=Center | Laptop=Off":
                bt_sig = (front_lr + 0.5 * rear_lr if in_ch >= 6 else front_lr) * bt_g
                hp_sig = center_st * ext_g
                lp_sig = zeros
            else:  # "BT=L/R | Ext=Center | Laptop=Center"
                bt_sig = (front_lr + 0.5 * rear_lr if in_ch >= 6 else front_lr) * bt_g
                hp_sig = center_st * ext_g
                lp_sig = center_st * lp_g

            with self._lock:
                if not self._active:
                    pad = self._target_delay_frames()
                    self._lp_buf = np.zeros((pad + bt_jitter, 2), dtype=np.float32)
                    self._hp_buf = np.zeros((pad + bt_jitter, 2), dtype=np.float32)
                    self._bt_buf = np.zeros((bt_jitter, 2), dtype=np.float32)
                    tab_pad = int(SR * max(0.0, self.tab_delay_getter()) / 1000)
                    self._tab_buf = np.zeros(tab_pad, dtype=np.float32)
                    self._active = True
                self._bt_buf = np.vstack([self._bt_buf, bt_sig])
                self._lp_buf = np.vstack([self._lp_buf, lp_sig])
                if hp_out is not None:
                    self._hp_buf = np.vstack([self._hp_buf, hp_sig])

                tab_chunk = None
                if self.tab_srv is not None and self.tab_srv.client_count() > 0:
                    c_mono = center_st[:, 0] * ext_g
                    self._tab_buf = np.concatenate([self._tab_buf, c_mono])
                    tab_pad = int(SR * max(0.0, self.tab_delay_getter()) / 1000)
                    if len(self._tab_buf) >= tab_pad + frame_count:
                        tab_chunk = self._tab_buf[:frame_count]
                        self._tab_buf = self._tab_buf[frame_count:]
                    if len(self._tab_buf) > tab_pad + SR // 2:
                        self._tab_buf = self._tab_buf[-(tab_pad + frame_count):]

                target = self._target_delay_frames()
                if len(self._bt_buf) > SR // 2:
                    self._bt_buf = self._bt_buf[-(frame_count * 2):]
                if len(self._lp_buf) > target + SR // 2:
                    self._lp_buf = self._lp_buf[-(target + frame_count):]
                if len(self._hp_buf) > target + SR // 2:
                    self._hp_buf = self._hp_buf[-(target + frame_count):]
            if tab_chunk is not None:
                self.tab_srv.push_pcm(tab_chunk)
            return (None, pyaudio.paContinue)

        def make_out_cb(buf_attr):
            def out_cb(in_data, frame_count, time_info, status):
                if not self._running:
                    return (np.zeros((frame_count, 2), dtype=np.float32).tobytes(), pyaudio.paComplete)
                with self._lock:
                    buf = getattr(self, buf_attr)
                    if len(buf) >= frame_count:
                        chunk = buf[:frame_count]
                        setattr(self, buf_attr, buf[frame_count:])
                    else:
                        if buf_attr == "_lp_buf":
                            self._active = False
                        chunk = np.zeros((frame_count, 2), dtype=np.float32)
                return (chunk.astype(np.float32).tobytes(), pyaudio.paContinue)
            return out_cb

        try:
            self._in_stream = self._pa.open(
                format=pyaudio.paFloat32, channels=in_ch, rate=SR,
                input=True, input_device_index=cable_in["index"],
                frames_per_buffer=960, stream_callback=in_cb,
            )
            self._bt_stream = self._pa.open(
                format=pyaudio.paFloat32, channels=2, rate=SR,
                output=True, output_device_index=bt_out["index"],
                frames_per_buffer=960, stream_callback=make_out_cb("_bt_buf"),
            )
            self._lp_stream = self._pa.open(
                format=pyaudio.paFloat32, channels=2, rate=SR,
                output=True, output_device_index=lp_out["index"],
                frames_per_buffer=960, stream_callback=make_out_cb("_lp_buf"),
            )
            if hp_out is not None:
                self._hp_stream = self._pa.open(
                    format=pyaudio.paFloat32, channels=2, rate=SR,
                    output=True, output_device_index=hp_out["index"],
                    frames_per_buffer=960, stream_callback=make_out_cb("_hp_buf"),
                )
            self._in_stream.start_stream()
            self._bt_stream.start_stream()
            self._lp_stream.start_stream()
            if self._hp_stream is not None:
                self._hp_stream.start_stream()
            ext_txt = " + Ext(Headphone)" if hp_out is not None else ""
            self.log_cb(f"✓ 5.1 Discrete Router started ({in_ch}ch CABLE → BT + Laptop{ext_txt} @ {self._target_delay_frames()/SR*1000:.1f} ms)")
            self.log_cb("  In PotPlayer: Audio Renderer → DirectSound: CABLE Input, Speakers → 5.1")
            return True
        except Exception as exc:
            self.log_cb(f"✗ 5.1 Router error: {exc}")
            self.stop()
            return False

    def stop(self):
        self._running = False
        for s in (self._in_stream, self._bt_stream, self._lp_stream, self._hp_stream):
            if s is not None:
                try:
                    s.stop_stream(); s.close()
                except Exception:
                    pass
        self._in_stream = self._bt_stream = self._lp_stream = self._hp_stream = None
        if self._pa is not None:
            try:
                self._pa.terminate()
            except Exception:
                pass
            self._pa = None
        self.log_cb("5.1 Discrete Router stopped.")


# ══════════════════════════════════════════════════════════════════════════════
# TKINTER GUI
# ══════════════════════════════════════════════════════════════════════════════
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("4-Channel Auto-Sync Audio Router")
        self.resizable(False, False)
        self.configure(bg="#1e1e2e")

        self._cal_delay_ms  = 0.0
        self._calibrator    = None
        self._metronome     = None
        self._bridge        = None
        self._cal_thread    = None
        self._tab_srv       = TabletCenterServer(port=8765, log_cb=self._log_line)

        self._build_ui()
        self._tab_srv.start()

    # ── UI construction ────────────────────────────────────────────────────────
    def _build_ui(self):
        PAD   = dict(padx=12, pady=6)
        CLR   = {"bg": "#1e1e2e", "fg": "#cdd6f4"}
        FONT  = ("Consolas", 10)
        HFONT = ("Consolas", 12, "bold")

        # Header
        tk.Label(self, text="4-Channel Auto-Sync Audio Router",
                 font=("Consolas", 14, "bold"), bg="#1e1e2e", fg="#cba6f7"
                 ).pack(pady=(14, 2))
        tk.Label(self, text=f"WASAPI @ {SR//1000} kHz  |  Laptop dev:{LAPTOP_DEV}  BT dev:{BT_DEV}  Mic dev:{MIC_DEV}",
                 font=FONT, bg="#1e1e2e", fg="#6c7086").pack(pady=(0, 10))

        # ── Calibration frame ──────────────────────────────────────────────────
        cal_frame = tk.LabelFrame(self, text=" Calibration ", font=HFONT,
                                  bg="#1e1e2e", fg="#89b4fa",
                                  bd=1, relief=tk.GROOVE)
        cal_frame.pack(fill="x", padx=16, pady=6)

        btn_row = tk.Frame(cal_frame, bg="#1e1e2e")
        btn_row.pack(fill="x", padx=8, pady=6)

        self._btn_cal = tk.Button(btn_row, text="▶  Calibrate Bluetooth",
                                  font=FONT, bg="#89b4fa", fg="#1e1e2e",
                                  activebackground="#b4befe",
                                  command=self._start_calibration,
                                  relief=tk.FLAT, padx=10, pady=4)
        self._btn_cal.pack(side="left", padx=(0, 8))

        self._btn_cal_tab = tk.Button(btn_row, text="▶  Calibrate Wi-Fi Tab",
                                      font=FONT, bg="#94e2d5", fg="#1e1e2e",
                                      activebackground="#a6e3a1",
                                      command=self._start_tab_calibration,
                                      relief=tk.FLAT, padx=10, pady=4)
        self._btn_cal_tab.pack(side="left", padx=(0, 8))

        self._btn_stop_cal = tk.Button(btn_row, text="■  Stop",
                                       font=FONT, bg="#f38ba8", fg="#1e1e2e",
                                       activebackground="#fab387",
                                       command=self._stop_calibration,
                                       relief=tk.FLAT, padx=10, pady=4,
                                       state="disabled")
        self._btn_stop_cal.pack(side="left")

        # Ping progress bar
        self._ping_var = tk.IntVar(value=0)
        self._progress = ttk.Progressbar(cal_frame, variable=self._ping_var,
                                         maximum=N_PINGS, length=400,
                                         style="green.Horizontal.TProgressbar")
        self._progress.pack(padx=8, pady=(0, 4))

        self._delay_label = tk.Label(cal_frame,
                                     text="Measured BT delay: —",
                                     font=HFONT, bg="#1e1e2e", fg="#a6e3a1")
        self._delay_label.pack(pady=(0, 6))

        # ── Playback frame ─────────────────────────────────────────────────────
        play_frame = tk.LabelFrame(self, text=" Synchronized Playback ", font=HFONT,
                                   bg="#1e1e2e", fg="#89b4fa",
                                   bd=1, relief=tk.GROOVE)
        play_frame.pack(fill="x", padx=16, pady=6)

        btn_row2 = tk.Frame(play_frame, bg="#1e1e2e")
        btn_row2.pack(fill="x", padx=8, pady=6)

        self._btn_play = tk.Button(btn_row2, text="▶  Start Metronome",
                                   font=FONT, bg="#a6e3a1", fg="#1e1e2e",
                                   activebackground="#94e2d5",
                                   command=self._start_playback,
                                   relief=tk.FLAT, padx=10, pady=4,
                                   state="disabled")
        self._btn_play.pack(side="left", padx=(0, 8))

        self._btn_stop_play = tk.Button(btn_row2, text="■  Stop Metronome",
                                        font=FONT, bg="#f38ba8", fg="#1e1e2e",
                                        activebackground="#fab387",
                                        command=self._stop_playback,
                                        relief=tk.FLAT, padx=10, pady=4,
                                        state="disabled")
        self._btn_stop_play.pack(side="left", padx=(0, 8))

        self._btn_test_vol = tk.Button(btn_row2, text="🔊 Test Volumes",
                                       font=FONT, bg="#f9e2af", fg="#1e1e2e",
                                       activebackground="#fab387",
                                       command=self._test_volumes,
                                       relief=tk.FLAT, padx=10, pady=4)
        self._btn_test_vol.pack(side="left")

        # PotPlayer Live Bridge row
        btn_row3 = tk.Frame(play_frame, bg="#1e1e2e")
        btn_row3.pack(fill="x", padx=8, pady=(4, 6))

        self._btn_bridge = tk.Button(btn_row3, text="▶  Start PotPlayer Bridge",
                                     font=FONT, bg="#cba6f7", fg="#1e1e2e",
                                     activebackground="#f5c2e7",
                                     command=self._start_bridge,
                                     relief=tk.FLAT, padx=10, pady=4,
                                     state="disabled")
        self._btn_bridge.pack(side="left", padx=(0, 8))

        self._btn_stop_bridge = tk.Button(btn_row3, text="■  Stop Bridge",
                                          font=FONT, bg="#f38ba8", fg="#1e1e2e",
                                          activebackground="#fab387",
                                          command=self._stop_bridge,
                                          relief=tk.FLAT, padx=10, pady=4,
                                          state="disabled")
        self._btn_stop_bridge.pack(side="left")

        # Laptop channel mode (for fallback loopback)
        opt_row = tk.Frame(play_frame, bg="#1e1e2e")
        opt_row.pack(fill="x", padx=8, pady=(2, 4))

        tk.Label(opt_row, text="Loopback:", font=FONT,
                 bg="#1e1e2e", fg="#cdd6f4").pack(side="left", padx=(0, 6))
        self._mode_var = tk.StringVar(value="Center / Mono ((L+R)/2)")
        mode_menu = ttk.Combobox(
            opt_row, textvariable=self._mode_var, state="readonly", width=24,
            values=["Center / Mono ((L+R)/2)", "Center Boost (Mid)", "Stereo (L + R)"]
        )
        mode_menu.pack(side="left")

        # Individual volume sliders for all 3 devices
        vol_frame = tk.Frame(play_frame, bg="#1e1e2e")
        vol_frame.pack(fill="x", padx=8, pady=(4, 4))

        self._bt_gain_var  = tk.DoubleVar(value=100.0)
        self._lp_gain_var  = tk.DoubleVar(value=100.0)
        self._ext_gain_var = tk.DoubleVar(value=100.0)

        for lbl_txt, var in [
            ("BT Vol:",     self._bt_gain_var),
            ("Laptop Vol:", self._lp_gain_var),
            ("Ext Vol:",    self._ext_gain_var),
        ]:
            col = tk.Frame(vol_frame, bg="#1e1e2e")
            col.pack(side="left", expand=True, fill="x", padx=4)
            tk.Label(col, text=lbl_txt, font=FONT, bg="#1e1e2e", fg="#cdd6f4").pack(anchor="w")
            tk.Scale(col, variable=var, from_=0, to=150, resolution=5,
                     orient=tk.HORIZONTAL, length=120, showvalue=True,
                     bg="#313244", fg="#cdd6f4", troughcolor="#45475a",
                     highlightthickness=0, bd=0,
                     command=lambda _v: self._save_config()).pack(fill="x")

        # 5.1 Surround routing preset (when external speaker is plugged in)
        route_row = tk.Frame(play_frame, bg="#1e1e2e")
        route_row.pack(fill="x", padx=8, pady=(2, 4))
        tk.Label(route_row, text="5.1 Map:", font=FONT,
                 bg="#1e1e2e", fg="#cdd6f4").pack(side="left", padx=(0, 6))
        self._route_var = tk.StringVar(value="BT=L/R | Ext=Center | Laptop=Center")
        ttk.Combobox(
            route_row, textvariable=self._route_var, state="readonly", width=36,
            values=[
                "BT=L/R | Ext=Center | Laptop=Center",
                "BT=Rear | Ext=Front L/R | Laptop=Center",
                "BT=L/R | Ext=Center | Laptop=Off",
            ],
        ).pack(side="left")

        # Tablet Center Speaker row (Zero-App Browser Stream)
        tab_row = tk.Frame(play_frame, bg="#1e1e2e")
        tab_row.pack(fill="x", padx=8, pady=(2, 4))
        tk.Label(tab_row, text=f"Tab URL: http://{get_lan_ip()}:8765",
                 font=FONT, bg="#1e1e2e", fg="#94e2d5").pack(side="left", padx=(0, 8))
        tk.Button(tab_row, text="📱 QR", font=FONT, bg="#89b4fa", fg="#1e1e2e",
                  activebackground="#b4befe", command=self._show_qr,
                  relief=tk.FLAT, padx=8, pady=2).pack(side="left", padx=(0, 10))
        tk.Label(tab_row, text="Tab Delay:", font=FONT,
                 bg="#1e1e2e", fg="#cdd6f4").pack(side="left", padx=(0, 4))
        self._tab_delay_var = tk.DoubleVar(value=160.0)
        tk.Scale(tab_row, variable=self._tab_delay_var, from_=0, to=400, resolution=5,
                 orient=tk.HORIZONTAL, length=100, showvalue=True,
                 bg="#313244", fg="#cdd6f4", troughcolor="#45475a",
                 highlightthickness=0, bd=0,
                 command=lambda _v: self._save_config()).pack(side="left")

        # Manual trim slider
        tk.Label(play_frame, text="Manual Trim  (−150 ms … +150 ms)",
                 font=FONT, bg="#1e1e2e", fg="#cdd6f4").pack(pady=(6, 2))

        self._trim_var = tk.DoubleVar(value=0.0)
        slider = tk.Scale(play_frame, variable=self._trim_var,
                          from_=-150, to=150, resolution=1,
                          orient=tk.HORIZONTAL, length=400,
                          bg="#313244", fg="#cdd6f4", troughcolor="#45475a",
                          highlightthickness=0, bd=0,
                          command=self._on_trim)
        slider.pack(padx=8, pady=(0, 2))

        self._trim_label = tk.Label(play_frame, text="Trim: 0 ms",
                                    font=FONT, bg="#1e1e2e", fg="#f9e2af")
        self._trim_label.pack(pady=(0, 6))

        # ── Log frame ──────────────────────────────────────────────────────────
        log_frame = tk.LabelFrame(self, text=" Log ", font=HFONT,
                                  bg="#1e1e2e", fg="#89b4fa",
                                  bd=1, relief=tk.GROOVE)
        log_frame.pack(fill="both", expand=True, padx=16, pady=6)

        self._log = tk.Text(log_frame, height=14, width=68,
                            font=("Consolas", 9),
                            bg="#181825", fg="#cdd6f4",
                            insertbackground="#cdd6f4",
                            relief=tk.FLAT, state="disabled")
        sb = tk.Scrollbar(log_frame, command=self._log.yview)
        self._log.configure(yscrollcommand=sb.set)
        self._log.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=4)
        sb.pack(side="right", fill="y", pady=4)

        # progress bar style
        style = ttk.Style()
        style.theme_use("default")
        style.configure("green.Horizontal.TProgressbar",
                        troughcolor="#313244", background="#a6e3a1",
                        thickness=12)

        self._log_line("Ready. Run calibration first, then start playback.")
        self._load_config()

    # ── Config persistence ─────────────────────────────────────────────────────
    def _load_config(self):
        if not os.path.exists(CONFIG_FILE):
            return
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            cal_ms  = float(cfg.get("cal_delay_ms", 0.0))
            trim_ms = float(cfg.get("trim_ms", 0.0))
            self._bt_gain_var.set(float(cfg.get("bt_vol", 100.0)))
            self._lp_gain_var.set(float(cfg.get("lp_vol", 100.0)))
            self._ext_gain_var.set(float(cfg.get("ext_vol", 100.0)))
            self._tab_delay_var.set(float(cfg.get("tab_delay_ms", 160.0)))
            if cal_ms > 0:
                self._cal_delay_ms = cal_ms
                self._trim_var.set(trim_ms)
                self._delay_label.configure(
                    text=f"✓ BT delay: {cal_ms:.1f} ms  (saved — ready to play)")
                self._btn_play.configure(state="normal")
                self._btn_bridge.configure(state="normal")
                self._on_trim(trim_ms)
                self._log_line(f"Loaded saved sync: BT={cal_ms:.1f} ms, trim={trim_ms:+.0f} ms")
        except Exception:
            pass

    def _save_config(self):
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump({
                    "cal_delay_ms": round(self._cal_delay_ms, 2),
                    "trim_ms": float(self._trim_var.get()),
                    "bt_vol": float(self._bt_gain_var.get()),
                    "lp_vol": float(self._lp_gain_var.get()),
                    "ext_vol": float(self._ext_gain_var.get()),
                    "tab_delay_ms": float(self._tab_delay_var.get()),
                }, f, indent=2)
        except Exception:
            pass

    # ── Logging ────────────────────────────────────────────────────────────────
    def _log_line(self, msg):
        """Thread-safe log append."""
        def _do():
            self._log.configure(state="normal")
            self._log.insert("end", msg + "\n")
            self._log.see("end")
            self._log.configure(state="disabled")
        self.after(0, _do)

    # ── Calibration callbacks ──────────────────────────────────────────────────
    def _start_calibration(self):
        self._btn_cal.configure(state="disabled")
        self._btn_cal_tab.configure(state="disabled")
        self._btn_stop_cal.configure(state="normal")
        self._btn_play.configure(state="disabled")
        self._ping_var.set(0)
        self._delay_label.configure(text="Measuring Bluetooth …")

        self._calibrator = Calibrator(
            progress_cb = self._on_ping_progress,
            done_cb     = self._on_cal_done,
            log_cb      = self._log_line,
        )
        self._cal_thread = threading.Thread(target=self._calibrator.run,
                                            daemon=True, name="Calibrator")
        self._cal_thread.start()

    def _start_tab_calibration(self):
        self._btn_cal.configure(state="disabled")
        self._btn_cal_tab.configure(state="disabled")
        self._btn_stop_cal.configure(state="normal")
        self._ping_var.set(0)
        self._delay_label.configure(text="Measuring Wi-Fi Tab …")

        self._calibrator = TabletCalibrator(
            tab_srv     = self._tab_srv,
            progress_cb = self._on_ping_progress,
            done_cb     = self._on_tab_cal_done,
            log_cb      = self._log_line,
        )
        self._cal_thread = threading.Thread(target=self._calibrator.run,
                                            daemon=True, name="TabCalibrator")
        self._cal_thread.start()

    def _stop_calibration(self):
        if self._calibrator:
            self._calibrator.stop()
        self._btn_stop_cal.configure(state="disabled")
        self._btn_cal.configure(state="normal")
        self._btn_cal_tab.configure(state="normal")

    def _on_ping_progress(self, ping_num, delay_ms):
        def _do():
            self._ping_var.set(ping_num)
            self._delay_label.configure(
                text=f"Ping {ping_num}/{N_PINGS} — {delay_ms:.1f} ms")
        self.after(0, _do)

    def _on_cal_done(self, avg_ms):
        def _do():
            self._cal_delay_ms = avg_ms
            self._btn_cal.configure(state="normal")
            self._btn_cal_tab.configure(state="normal")
            self._btn_stop_cal.configure(state="disabled")
            self._ping_var.set(N_PINGS)
            if avg_ms > 0:
                self._delay_label.configure(
                    text=f"✓ BT delay: {avg_ms:.1f} ms  (ready to play)")
                self._btn_play.configure(state="normal")
                self._btn_bridge.configure(state="normal")
                self._on_trim(self._trim_var.get())
                self._save_config()
            else:
                self._delay_label.configure(text="✗ Calibration failed — retry")
        self.after(0, _do)

    def _on_tab_cal_done(self, tab_net_ms):
        def _do():
            self._btn_cal.configure(state="normal")
            self._btn_cal_tab.configure(state="normal")
            self._btn_stop_cal.configure(state="disabled")
            self._ping_var.set(N_PINGS)
            if tab_net_ms > 0:
                bt_eff = max(0.0, self._cal_delay_ms + float(self._trim_var.get()))
                auto_delay = max(0.0, round((bt_eff - tab_net_ms) / 5.0) * 5.0)
                self._tab_delay_var.set(auto_delay)
                self._save_config()
                self._delay_label.configure(
                    text=f"✓ Tab net: {tab_net_ms:.1f} ms → Tab Delay set to {auto_delay:.0f} ms")
                self._log_line(f"Auto-set Tab Delay = {bt_eff:.1f} (BT) - {tab_net_ms:.1f} (Tab) = {auto_delay:.0f} ms")
            else:
                self._delay_label.configure(text="✗ Wi-Fi Tab calibration failed")
        self.after(0, _do)

    # ── Playback callbacks ─────────────────────────────────────────────────────
    def _start_playback(self):
        if self._metronome:
            self._metronome.stop()

        self._metronome = MetronomePlayer(
            bt_delay_ms      = self._cal_delay_ms,
            trim_ms_getter   = lambda: float(self._trim_var.get()),
            bt_gain_getter   = lambda: float(self._bt_gain_var.get()) / 100.0,
            lp_gain_getter   = lambda: float(self._lp_gain_var.get()) / 100.0,
            ext_gain_getter  = lambda: float(self._ext_gain_var.get()) / 100.0,
            log_cb           = self._log_line,
            tab_srv          = self._tab_srv,
            tab_delay_getter = lambda: float(self._tab_delay_var.get()),
        )
        self._metronome.start()
        self._btn_play.configure(state="disabled")
        self._btn_stop_play.configure(state="normal")

    def _stop_playback(self):
        if self._metronome:
            self._metronome.stop()
            self._metronome = None
        self._btn_play.configure(state="normal")
        self._btn_stop_play.configure(state="disabled")

    def _show_qr(self):
        """Open a popup window with a scannable QR code for the Tablet URL."""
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
                    canvas.create_rectangle(
                        c * cell, r * cell, (c + 1) * cell, (r + 1) * cell,
                        fill="#11111b", outline=""
                    )
        tk.Label(win, text=url, font=("Consolas", 9),
                 bg="#1e1e2e", fg="#94e2d5").pack(pady=(4, 12))

    def _test_volumes(self):
        """Play a short test beep sequentially on BT, Laptop, and Ext at current volumes."""
        def _worker():
            ctypes.windll.ole32.CoInitializeEx(None, 0)
            try:
                resolve_sd_devices()
                tone = make_tone(880, 0.35, amp=0.6)
                tests = [
                    ("Soundcore BT",     BT_DEV,     float(self._bt_gain_var.get()) / 100.0),
                    ("Laptop Speaker",   LAPTOP_DEV, float(self._lp_gain_var.get()) / 100.0),
                ]
                if EXT_DEV is not None:
                    tests.append(("Ext (Headphone)", EXT_DEV, float(self._ext_gain_var.get()) / 100.0))

                self._log_line("🔊 Testing speaker volumes ...")
                for name, dev, gain in tests:
                    self._log_line(f"  → {name} ({int(gain*100)}%)")
                    try:
                        with sd.OutputStream(device=dev, samplerate=SR, channels=2, dtype="float32") as spk:
                            spk.write(tone * gain)
                    except Exception as exc:
                        self._log_line(f"    Error on {name}: {exc}")
                    time.sleep(0.15)
                if self._tab_srv and self._tab_srv.client_count() > 0:
                    tab_g = float(self._ext_gain_var.get()) / 100.0
                    self._log_line(f"  → Tab S7 FE ({int(tab_g*100)}%)")
                    self._tab_srv.push_pcm(tone[:, 0] * tab_g)
                    time.sleep(0.45)
                self._log_line("✓ Volume test complete.")
            finally:
                ctypes.windll.ole32.CoUninitialize()

        threading.Thread(target=_worker, daemon=True, name="VolTest").start()

    def _start_bridge(self):
        if self._metronome:
            self._stop_playback()
        if self._bridge:
            self._bridge.stop()

        if Discrete51Router.find_cable_output() is not None:
            self._bridge = Discrete51Router(
                bt_delay_ms      = self._cal_delay_ms,
                trim_ms_getter   = lambda: float(self._trim_var.get()),
                bt_gain_getter   = lambda: float(self._bt_gain_var.get()) / 100.0,
                lp_gain_getter   = lambda: float(self._lp_gain_var.get()) / 100.0,
                ext_gain_getter  = lambda: float(self._ext_gain_var.get()) / 100.0,
                routing_getter   = lambda: self._route_var.get(),
                log_cb           = self._log_line,
                tab_srv          = self._tab_srv,
                tab_delay_getter = lambda: float(self._tab_delay_var.get()),
            )
        else:
            self._bridge = LiveBridge(
                bt_delay_ms    = self._cal_delay_ms,
                trim_ms_getter = lambda: float(self._trim_var.get()),
                mode_getter    = lambda: self._mode_var.get(),
                gain_getter    = lambda: float(self._lp_gain_var.get()) / 100.0,
                log_cb         = self._log_line,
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
        self._btn_bridge.configure(state="normal")
        self._btn_stop_bridge.configure(state="disabled")

    def _on_trim(self, val):
        ms = float(val)
        total = max(0.0, self._cal_delay_ms + ms)
        self._trim_label.configure(
            text=f"Trim: {ms:+.0f} ms  |  Effective delay: {total:.1f} ms")
        self._save_config()

    # ── Window close ──────────────────────────────────────────────────────────
    def on_close(self):
        if self._metronome:
            self._metronome.stop()
        if self._bridge:
            self._bridge.stop()
        if self._calibrator:
            self._calibrator.stop()
        if self._tab_srv:
            self._tab_srv.stop()
        self.destroy()


# ══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    app = App()
    app.protocol("WM_DELETE_WINDOW", app.on_close)
    app.mainloop()
