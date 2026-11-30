"""
Generate 4-Channel Surround Test Video (Front L, Front R, Center, Rear L, Rear R + Sync)
=======================================================================================
Creates `surround_test_4ch.mkv` (1280x720 @ 30fps, 24 seconds) with a
48,000 Hz 5.1-channel PCM audio track:
  •  0s –  4s : FRONT LEFT  (FL, ch0) — 330+660 Hz pulse
  •  4s –  8s : FRONT RIGHT (FR, ch1) — 554+1108 Hz chime
  •  8s – 12s : CENTER      (FC, ch2) — 880/1046 Hz double-beep
  • 12s – 16s : REAR LEFT   (BL, ch4) — 220+440 Hz pulse
  • 16s – 20s : REAR RIGHT  (BR, ch5) — 659+1318 Hz ping
  • 20s – 24s : ALL TOGETHER          — 1000 Hz sync click across FL/FR/FC/BL/BR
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
OUT_MKV  = os.path.join(OUT_DIR, "surround_test_4ch.mkv")

SR       = 48_000
FPS      = 30
W, H     = 1280, 720
SEG_SEC  = 4.0
TOTAL_S  = int(SEG_SEC * 6)   # 24s


def make_burst(freqs, dur, amp=0.75, fade_ms=10):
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

    # 0-4s: FRONT LEFT (ch0)
    fl_b = make_burst([330, 660], 0.20)
    for k in range(8):
        s = int((0.2 + k * 0.5) * SR)
        audio[s:s + len(fl_b), 0] = fl_b

    # 4-8s: FRONT RIGHT (ch1)
    fr_b = make_burst([554, 1108], 0.20)
    for k in range(8):
        s = int((4.2 + k * 0.5) * SR)
        audio[s:s + len(fr_b), 1] = fr_b

    # 8-12s: CENTER (ch2)
    c1 = make_burst([880], 0.12, amp=0.80)
    c2 = make_burst([1046], 0.14, amp=0.80)
    for k in range(4):
        s1 = int((8.2 + k * 1.0) * SR)
        s2 = s1 + int(0.18 * SR)
        audio[s1:s1 + len(c1), 2] = c1
        audio[s2:s2 + len(c2), 2] = c2

    # 12-16s: REAR LEFT (ch4)
    bl_b = make_burst([220, 440], 0.22)
    for k in range(8):
        s = int((12.2 + k * 0.5) * SR)
        audio[s:s + len(bl_b), 4] = bl_b

    # 16-20s: REAR RIGHT (ch5)
    br_b = make_burst([659, 1318], 0.20)
    for k in range(8):
        s = int((16.2 + k * 0.5) * SR)
        audio[s:s + len(br_b), 5] = br_b

    # 20-24s: ALL TOGETHER (FL, FR, FC, BL, BR)
    sync_click = make_burst([1000], 0.06, amp=0.75, fade_ms=6)
    for k in range(8):
        s = int((20.2 + k * 0.5) * SR)
        for ch in (0, 1, 2, 4, 5):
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
        ("FRONT LEFT",          (120, 220, 255), 0),
        ("FRONT RIGHT",         (130, 255, 160), 1),
        ("CENTER",              (255, 200, 120), 2),
        ("REAR LEFT",           (255, 140, 160), 3),
        ("REAR RIGHT",          (180, 160, 255), 4),
        ("ALL TOGETHER (SYNC)", (230, 150, 255), 5),
    ]

    for idx in range(TOTAL_S * FPS):
        t = idx / FPS
        seg_i = min(5, int(t // SEG_SEC))
        label, color, active = segments[seg_i]

        frame = np.full((H, W, 3), (24, 24, 36), dtype=np.uint8)

        # 5 speaker boxes: FL, CENTER, FR on top; RL, RR on bottom
        boxes = [
            (100, 170, 380, 340, "FRONT L", active in (0, 5)),
            (500, 170, 780, 340, "CENTER",  active in (2, 5)),
            (900, 170, 1180, 340, "FRONT R", active in (1, 5)),
            (220, 410, 520, 580, "REAR L",  active in (3, 5)),
            (760, 410, 1060, 580, "REAR R", active in (4, 5)),
        ]
        for x1, y1, x2, y2, name, is_on in boxes:
            fill = color if is_on else (45, 45, 65)
            txt_c = (20, 20, 30) if is_on else (130, 130, 155)
            cv2.rectangle(frame, (x1, y1), (x2, y2), fill, -1)
            cv2.rectangle(frame, (x1, y1), (x2, y2), (200, 200, 220), 2)
            sz, _ = cv2.getTextSize(name, cv2.FONT_HERSHEY_SIMPLEX, 1.1, 3)
            tx = x1 + (x2 - x1 - sz[0]) // 2
            ty = y1 + (y2 - y1 + sz[1]) // 2
            cv2.putText(frame, name, (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, 1.1, txt_c, 3, cv2.LINE_AA)

        cv2.putText(frame, label, (100, 100), cv2.FONT_HERSHEY_SIMPLEX, 1.5, color, 3, cv2.LINE_AA)
        cv2.putText(frame, f"Time: {t:04.1f}s / {TOTAL_S}.0s  |  5.1ch (FL/FR/C/RL/RR) @ 48 kHz",
                    (100, 660), cv2.FONT_HERSHEY_SIMPLEX, 0.85, (180, 180, 200), 2, cv2.LINE_AA)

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
