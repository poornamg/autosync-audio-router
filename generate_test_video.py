"""
Generate Surround Test Video (Left, Right, Center + Sync)
=========================================================
Creates `surround_test_L_R_C.mkv` (1280x720 @ 30fps, 16 seconds) with a
48,000 Hz 5.1-channel PCM audio track:
  • 0s –  4s : LEFT channel only   (330 Hz warm pulse)
  • 4s –  8s : RIGHT channel only  (554 Hz bright chime)
  • 8s – 12s : CENTER channel only (880/1046 Hz double-beep)
  • 12s – 16s: ALL 3 TOGETHER      (1000 Hz sharp sync click every 0.5s)
"""

import os
import subprocess
import wave
import cv2
import numpy as np
import imageio_ffmpeg

OUT_DIR  = os.path.dirname(os.path.abspath(__file__))
TMP_VID  = os.path.join(OUT_DIR, "_tmp_video.mp4")
TMP_WAV  = os.path.join(OUT_DIR, "_tmp_audio.wav")
OUT_MKV  = os.path.join(OUT_DIR, "surround_test_L_R_C.mkv")

SR       = 48_000
FPS      = 30
W, H     = 1280, 720
SEG_SEC  = 4.0
TOTAL_S  = int(SEG_SEC * 4)   # 16s


def make_burst(freqs, dur, amp=0.7, fade_ms=10):
    n = int(SR * dur)
    t = np.linspace(0, dur, n, endpoint=False)
    w = sum(np.sin(2 * np.pi * f * t) for f in freqs) / len(freqs)
    w = (w * amp).astype(np.float32)
    fn = min(n // 2, int(SR * fade_ms / 1000))
    if fn > 0:
        r = (0.5 - 0.5 * np.cos(np.linspace(0, np.pi, fn))).astype(np.float32)
        w[:fn]  *= r
        w[-fn:] *= r[::-1]
    return w


def build_audio():
    # 5.1 layout: 0=FL, 1=FR, 2=FC, 3=LFE, 4=BL, 5=BR
    n_total = int(SR * TOTAL_S)
    audio = np.zeros((n_total, 6), dtype=np.float32)

    # 0-4s: LEFT (warm 330+660 Hz pulse every 0.5s)
    left_burst = make_burst([330, 660], 0.20, amp=0.75)
    for k in range(8):
        s = int((0.2 + k * 0.5) * SR)
        audio[s:s + len(left_burst), 0] = left_burst

    # 4-8s: RIGHT (bright 554+1108 Hz chime every 0.5s)
    right_burst = make_burst([554, 1108], 0.20, amp=0.75)
    for k in range(8):
        s = int((4.2 + k * 0.5) * SR)
        audio[s:s + len(right_burst), 1] = right_burst

    # 8-12s: CENTER (crisp 880->1046 Hz double-beep every 1.0s)
    c1 = make_burst([880], 0.12, amp=0.80)
    c2 = make_burst([1046], 0.14, amp=0.80)
    for k in range(4):
        s1 = int((8.2 + k * 1.0) * SR)
        s2 = s1 + int(0.18 * SR)
        audio[s1:s1 + len(c1), 2] = c1
        audio[s2:s2 + len(c2), 2] = c2

    # 12-16s: ALL TOGETHER (sharp 1000 Hz sync click every 0.5s on FL, FR, FC)
    sync_click = make_burst([1000], 0.06, amp=0.75, fade_ms=6)
    for k in range(8):
        s = int((12.2 + k * 0.5) * SR)
        for ch in (0, 1, 2):
            audio[s:s + len(sync_click), ch] = sync_click

    pcm16 = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
    with wave.open(TMP_WAV, "wb") as wf:
        wf.setnchannels(6)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(pcm16.tobytes())


def build_video():
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    vw = cv2.VideoWriter(TMP_VID, fourcc, FPS, (W, H))

    segments = [
        ("LEFT CHANNEL",   (120, 220, 255), 0),
        ("RIGHT CHANNEL",  (130, 255, 160), 1),
        ("CENTER CHANNEL", (255, 200, 120), 2),
        ("ALL TOGETHER (SYNC)", (230, 150, 255), 3),
    ]

    for idx in range(TOTAL_S * FPS):
        t = idx / FPS
        seg_i = min(3, int(t // SEG_SEC))
        label, color, active = segments[seg_i]

        frame = np.full((H, W, 3), (24, 24, 36), dtype=np.uint8)

        # Draw 3 speaker boxes: Left, Center, Right
        boxes = [
            (100, 220, 380, 480, "L",      active in (0, 3)),
            (500, 220, 780, 480, "CENTER", active in (2, 3)),
            (900, 220, 1180, 480, "R",     active in (1, 3)),
        ]
        for x1, y1, x2, y2, name, is_on in boxes:
            fill = color if is_on else (45, 45, 65)
            txt_c = (20, 20, 30) if is_on else (130, 130, 155)
            cv2.rectangle(frame, (x1, y1), (x2, y2), fill, -1)
            cv2.rectangle(frame, (x1, y1), (x2, y2), (200, 200, 220), 2)
            sz, _ = cv2.getTextSize(name, cv2.FONT_HERSHEY_SIMPLEX, 1.4, 3)
            tx = x1 + (x2 - x1 - sz[0]) // 2
            ty = y1 + (y2 - y1 + sz[1]) // 2
            cv2.putText(frame, name, (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, 1.4, txt_c, 3, cv2.LINE_AA)

        # Top title
        cv2.putText(frame, label, (100, 120), cv2.FONT_HERSHEY_SIMPLEX, 1.6, color, 3, cv2.LINE_AA)
        cv2.putText(frame, f"Time: {t:04.1f}s / {TOTAL_S}.0s  |  5.1ch (L / R / Center) @ 48 kHz",
                    (100, 620), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (180, 180, 200), 2, cv2.LINE_AA)

        vw.write(frame)
    vw.release()


def mux():
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    cmd = [
        ffmpeg, "-y",
        "-i", TMP_VID,
        "-i", TMP_WAV,
        "-c:v", "copy",
        "-c:a", "pcm_s16le",
        "-channel_layout", "5.1",
        OUT_MKV,
    ]
    subprocess.run(cmd, check=True)
    for f in (TMP_VID, TMP_WAV):
        if os.path.exists(f):
            os.remove(f)
    print(f"Created: {OUT_MKV}")


if __name__ == "__main__":
    build_audio()
    build_video()
    mux()
