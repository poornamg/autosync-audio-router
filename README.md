# Multi-Channel Auto-Sync Audio Router

A lightweight Windows 11 desktop application that combines **Bluetooth speakers**, **built-in laptop speakers**, **wired external speakers**, and **phones/tablets over Wi-Fi** into a synchronized multi-channel surround sound system—using automated microphone-based latency calibration.

## Screenshots

| Step 1 — Devices & Wi-Fi QR | Step 4 — Live Mixer & Delays | 2D Room Speaker Visualizer |
|---|---|---|
| ![Step 1 Devices](assets/step1_devices.png) | ![Step 4 Live Mixer](assets/step4_mixer.png) | ![Room Visualizer](assets/room_visualizer.png) |

## Features

- **4-Step Guided Setup Wizard:**
  1. **Devices:** Dynamically discovers all Windows WASAPI System & Bluetooth output devices and lets you add unlimited named **Wi-Fi Speakers** with per-device **QR codes**.
  2. **Roles & Volume:** Assign any speaker to **Front L/R**, **Center**, **Rear L/R**, or **Off**, balance volumes (`0%–150%`), and verify placement using the **Interactive 2D Room Speaker Visualizer** (click any speaker or run **Auto-Test All**).
  3. **Auto-Sync Calibration:** Runs automated **10-ping matched-filter mic calibration** for Bluetooth and Wi-Fi devices (or skip to use saved delays).
  4. **Live Mixer & Audio Router:** Per-device **Volume sliders**, **Mute toggles**, exact **`-10 / -1 / +1 / +10` + typeable millisecond delay controls**, **Master-Clock Metronome**, and **Live Input Detector** (`2.0` / `3.0` / `4.0` / `5.1`) with adaptive routing rules.
- **Zero-App Wi-Fi Speaker Receiver:**
  - Built-in HTTP + WebSocket server (`48 kHz` stereo PCM) with local browser gain slider, auto-reconnect, and optional background-safe HTTP WAV stream.
- **Hotplug & Connection Chimes:**
  - Plays distinct connect/disconnect audio chimes across active speakers whenever a device joins or drops.

## How It Works

```text
Windows Default Audio (4ch / 5.1) ──▶ CABLE Input (VB-Audio Virtual Cable @ 48 kHz)
                                              │
                                              ▼  [WASAPI Loopback 6ch]
                                      audio_router.py (RoleRouter)
                                        ├─ Bluetooth Speakers     (+40 ms jitter cushion)
                                        ├─ Wired / Laptop         (+Calibrated BT Delay ms)
                                        └─ Wi-Fi Phones / Tablets (+Calibrated Wi-Fi Offset ms)
```

> **How Live Input Detection works with 6ch VB-Cable:** Even though `CABLE Input [Loopback]` always exposes a 6-channel container, `RoleRouter` monitors real-time audio energy on every channel (`FL/FR`, `Center`, `LFE`, `Rear L/R` with a 3-second hold). So a stereo YouTube video is still detected as `6ch | 2.0 Stereo` (triggering your `On 2.0` rule), a 4-channel stream is detected as `6ch | 4.0 Quad`, and a 5.1 movie is detected as `6ch | 5.1 Surround`.

## Requirements

- **OS:** Windows 11 (48,000 Hz WASAPI endpoints)
- **Python:** 3.10+
- **Virtual Audio Driver:** [VB-Audio Virtual Cable](https://vb-audio.com/Cable/) *(recommended for discrete 4ch/5.1 channel separation; falls back to Bluetooth Loopback if not installed)*
- **Python packages:**
  ```powershell
  pip install -r requirements.txt
  ```

## Setup & Usage

1. **Configure VB-Cable for 4-Channel or 5.1 Output (1-time):**
   - Install **VB-Cable** and open `mmsys.cpl` (`Win + R` → `mmsys.cpl`).
   - Under **Playback**, select **CABLE Input** → **Configure** → choose **5.1 Surround** (or **Quadraphonic (4ch)**) → **Properties → Advanced → 24-bit, 48000 Hz**.
2. **Set `CABLE Input` as your Main Windows Audio Output:**
   - Click the **Speaker icon** in your Windows taskbar (bottom-right) and select **`CABLE Input (VB-Audio Virtual Cable)`** as your main Windows output device.
   - All apps (browsers, VLC, games, media players) will now route through it automatically—no per-player device configuration needed! *(Note: in players that default to 2.0 Stereo downmixing like PotPlayer, set `Speakers` to **4.0** or **5.1 Channels** once so surround tracks aren't collapsed to stereo before reaching Windows.)*
3. **Run the Audio Router:**
   ```powershell
   python audio_router.py
   ```
4. **Sync Audio with Video (Lip-Sync in Your Media Player):**
   - Look at the calibrated **Sync Delay (`ms`)** on **Step 4 (Live Mixer)** of `audio_router.py` (for example, `250.0 ms`).
   - Add that exact amount as a **negative audio delay** (e.g., **`-250 ms`**) inside your media player so audio fires earlier and matches the video on screen:
     - **PotPlayer:** Press `Shift + ,` / `Shift + .` (or `F5 → Audio → Sync`) and set **`-250 ms`**.
     - **VLC:** Press `J` / `K` (or **Tools → Track Synchronization → Audio track synchronization**) and set **`-0.250 s`**.
5. *(Optional)* Generate the 24-second 5.1 surround test video (`surround_test_5.1.mkv`):
   ```powershell
   python generate_test_video.py
   ```

## Branches

- `main`: Stable Multi-Channel Auto-Sync Audio Router (`audio_router.py`, `generate_test_video.py`).
- `feature/mobile-screenoff-keepalive`: Experimental `18 Hz` sub-bass `MediaSession` keep-alive for Android screen-off WebAudio.

## License

MIT License — see [LICENSE](LICENSE).
