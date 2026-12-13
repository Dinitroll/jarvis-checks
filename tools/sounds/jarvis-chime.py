#!/usr/bin/env python3
"""Append the rising "listen" chime to every voice reply listen_N.mp3 on the satellite.

The result is written back under the same name (WAV inside; mpv plays it by content),
so the wake-sound rotation keeps working. Files already processed start with RIFF and are skipped,
so it is safe to run again after jarvis-sounds.py downloads fresh clips.
"""
import glob
import os
import subprocess
import wave

D = "/home/jarvis-salon/jarvis-sounds"
with wave.open(os.path.join(D, "listen.wav")) as c:
    rate, chime = c.getframerate(), c.readframes(c.getnframes())

for f in sorted(glob.glob(os.path.join(D, "listen_*.mp3"))):
    with open(f, "rb") as h:
        if h.read(4) == b"RIFF":
            continue
    tmp = f + ".tmp.wav"
    subprocess.run(["mpg123", "-q", "-r", str(rate), "-m", "-e", "s16", "-w", tmp, f], check=True)
    with wave.open(tmp) as w:
        voice = w.readframes(w.getnframes())
    with wave.open(f + ".new", "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(voice + b"\0\0" * int(rate * 0.12) + chime)
    os.replace(f + ".new", f)
    os.remove(tmp)
    print("chime added:", os.path.basename(f))
