# Multi-Channel Auto-Sync Audio Router

A user-friendly Windows 11 desktop application that turns any combination of **Bluetooth speakers**, **built-in laptop speakers**, **wired external speakers**, and **Wi-Fi tablet/phone browsers** (e.g., Galaxy Tab S7 FE) into a synchronized multi-channel surround system using automated microphone-based latency calibration.

## Key Features
- **4-Step Guided Setup Wizard:**
  1. **Select Devices:** Choose 2, 3, or 4+ speakers (Bluetooth, Laptop, Wired External, Wi-Fi Tablet) with live detection and a scannable **QR code**.
  2. **Assign Roles & Volumes:** Map any speaker to **Front L/R**, **Center**, **Rear L/R**, or **Off**, adjust individual volumes (`0%–150%`), and test each speaker.
  3. **Auto-Sync or Skip:** Run automated **10-ping matched-filter mic calibration** for both **Bluetooth** and **Wi-Fi Tablet** devices, or skip to use saved delays.
  4. **Live Playback & Exact Delay Controls:** Fine-tune **Wired** and **Wi-Fi Tab** delays by typing exact millisecond values or nudging with **`-10` / `-1` / `+1` / `+10`** buttons—persisted automatically to `sync_config.json`.
- **5.1 Discrete Channel Routing (via VB-Cable):**
  - Captures 6-channel audio from `CABLE Input [Loopback]` @ 48,000 Hz (`WASAPI`).
  - Automatically falls back to driverless **WASAPI Loopback** when VB-Cable is not installed.
- **Zero-App Wi-Fi Speaker Receiver:**
  - Built-in HTTP + WebSocket PCM server (`48 kHz`) with **QR code** pairing, **auto-reconnect**, and **screen-off playback** (`MediaSession`).

## Requirements
- Windows 11 (Python 3.10+)
- [VB-Audio Virtual Cable](https://vb-audio.com/Cable/) *(recommended for discrete 5.1 Center/Front/Rear separation)*
- Python packages:
  ```powershell
  pip install -r requirements.txt
  ```

## Quick Start
1. *(Optional, for discrete 5.1 routing)* Install **VB-Cable** and set **CABLE Input** to **5.1 Surround @ 48,000 Hz** in `mmsys.cpl`.
2. Point your media player (or Windows default audio) to **`CABLE Input (VB-Audio Virtual Cable)`**:
   - **PotPlayer:** **Audio → Audio Renderer → `DirectSound: CABLE Input`**, **Speakers → `3.0` or `5.1 Channels`**
   - **VLC:** **Audio → Audio Device → `CABLE Input`**
   - **MPC-HC / Kodi / Browsers:** Select **`CABLE Input`** as the output device
3. Launch the wizard:
   ```powershell
   python phase3_gui.py
   ```
4. *(Optional)* Generate the 5.1 multi-channel test video (`surround_test_4ch.mkv`):
   ```powershell
   python generate_test_video.py
   ```
