# 4-Channel Auto-Sync Audio Router

A Windows 11 Python application that routes multi-channel audio simultaneously across **Bluetooth speakers**, **built-in laptop speakers**, **wired external speakers**, and a **Wi-Fi tablet browser** (e.g., Galaxy Tab S7 FE), using automated microphone-based latency calibration so all outputs fire in sync.

## Features
- **Dual Auto-Calibration (10-Ping + Matched Filter):**
  - **Bluetooth Calibration:** Measures Soundcore / Bluetooth A2DP round-trip latency via the laptop mic (`WASAPI @ 48,000 Hz`).
  - **Wi-Fi Tab Calibration:** Measures browser WebAudio latency and auto-computes the tablet delay offset.
- **5.1 Discrete Surround Router (via VB-Cable):**
  - Captures 6-channel audio from `CABLE Input [Loopback]` @ 48 kHz.
  - Routes **Left + Right** to Bluetooth speakers and **Center** to Laptop / External / Tablet speakers with real-time delay compensation.
  - Falls back to driverless **WASAPI Loopback** when VB-Cable is not installed.
- **Zero-App Tablet Center Receiver:**
  - Built-in HTTP + WebSocket PCM server (`48 kHz`) with **QR code** connection, **auto-reconnect**, and **screen-off playback** (`MediaSession`).
- **Per-Device Volume & Sync Controls:**
  - Individual `BT Vol`, `Laptop Vol`, and `Ext Vol` sliders (`0%–150%`), **Test Volumes** button, **3-device Barrier-locked Metronome**, and live **Manual Trim (`-150 ms … +150 ms`)** persisted to `sync_config.json`.

## Requirements
- Windows 11 (Python 3.10+)
- [VB-Audio Virtual Cable](https://vb-audio.com/Cable/) (for discrete 5.1 Center separation in PotPlayer)
- Python packages:
  ```powershell
  pip install -r requirements.txt
  ```

## Quick Start
1. Install **VB-Cable** and configure **CABLE Input** to **5.1 Surround @ 48,000 Hz** in `mmsys.cpl`.
2. In **PotPlayer**:
   - **Audio → Audio Renderer:** `DirectSound: CABLE Input (VB-Audio Virtual Cable)`
   - **Preferences (`F5`) → Audio → Speakers:** `3/0/2+LFE - 5.1 Channels`
3. Run the app:
   ```powershell
   python phase3_gui.py
   ```
4. *(Optional)* Generate a 5.1 L/R/Center test video:
   ```powershell
   python generate_test_video.py
   ```
