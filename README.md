# Multi-Channel Auto-Sync Audio Router

A lightweight Windows 11 desktop application that combines **Bluetooth speakers**, **built-in laptop speakers**, **wired external speakers**, and **phones/tablets over Wi-Fi** into a synchronized multi-channel surround sound system—using automated microphone-based latency calibration.

## Features

- **4-Step Guided Setup Wizard:**
  1. **Devices:** Dynamically discovers all Windows WASAPI System & Bluetooth output devices (no hardcoded names) and lets you add unlimited named **Wi-Fi Speakers** with per-device **QR codes**.
  2. **Roles & Volume:** Assign any speaker to **Front L/R**, **Center**, **Rear L/R**, or **Off**, balance volumes (`0%–150%`), and verify placement using the **Interactive 2D Room Speaker Visualizer** (click any speaker or run **Auto-Test All**).
  3. **Auto-Sync Calibration:** Runs automated **10-ping matched-filter mic calibration** for Bluetooth and Wi-Fi devices (or skip to use saved delays).
  4. **Live Mixer & Audio Router:** Per-device **Volume sliders**, **Mute toggles**, exact **`-10 / -1 / +1 / +10` + typeable millisecond delay controls**, **Master-Clock Metronome**, and **Live Input Detector** (`2.0` / `3.0` / `4.0` / `5.1`) with adaptive routing rules.
- **Zero-App Wi-Fi Speaker Receiver:**
  - Built-in HTTP + WebSocket server (`48 kHz` stereo PCM) with local browser gain slider, auto-reconnect, and optional background-safe HTTP WAV stream.
- **Hotplug & Connection Chimes:**
  - Plays distinct connect/disconnect audio chimes across active speakers whenever a device joins or drops.

## Architecture

```text
Media Player (PotPlayer / VLC / Browser / Any App)
        │
        ▼
CABLE Input (VB-Audio Virtual Cable, 6ch @ 48 kHz)
        │
        ▼  [WASAPI Loopback 6ch]
audio_router.py (RoleRouter)
  ├─ Bluetooth Speakers     (+40 ms jitter cushion)
  ├─ Wired / Laptop         (+Calibrated BT Delay ms)
  └─ Wi-Fi Phones / Tablets (+Calibrated Wi-Fi Offset ms via WebSocket)
```

## Requirements

- **OS:** Windows 11 (48,000 Hz WASAPI endpoints)
- **Python:** 3.10+
- **Virtual Audio Driver:** [VB-Audio Virtual Cable](https://vb-audio.com/Cable/) *(recommended for discrete 5.1 channel separation; falls back to Bluetooth Loopback if not installed)*
- **Python packages:**
  ```powershell
  pip install -r requirements.txt
  ```

## Setup & Usage

1. **Configure VB-Cable (1-time, for discrete 5.1):**
   - Install **VB-Cable** and open `mmsys.cpl` (`Win + R` → `mmsys.cpl`).
   - Under **Playback**, select **CABLE Input** → **Configure** → **5.1 Surround** → **Properties → Advanced → 24-bit, 48000 Hz**.
2. **Route your Media Player to `CABLE Input`:**
   - **PotPlayer:** Right-click → **Audio → Audio Renderer → `DirectSound: CABLE Input`**, and in `F5 → Audio → Speakers` choose **`3.0` or `5.1 Channels`**.
   - **VLC:** **Audio → Audio Device → `CABLE Input`**.
   - **Any Browser / System Audio:** Set **CABLE Input** as your Windows default output device.
3. **Run the Audio Router:**
   ```powershell
   python audio_router.py
   ```
4. *(Optional)* Generate the 24-second 5.1 surround test video (`surround_test_5.1.mkv`):
   ```powershell
   python generate_test_video.py
   ```

## Branches

- `main`: Stable Multi-Channel Auto-Sync Audio Router (`audio_router.py`, `generate_test_video.py`).
- `feature/mobile-screenoff-keepalive`: Experimental `18 Hz` sub-bass `MediaSession` keep-alive for Android screen-off WebAudio.

## License

MIT License — see [LICENSE](LICENSE).
