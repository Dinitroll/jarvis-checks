#!/usr/bin/python3
"""Jarvis wake reply for Linux Voice Assistant.

LVA plays sounds/wake_word_triggered.flac when it hears the wake word. This keeps that path a
symlink: to a random spoken clip ("Слушаю", "Да, сэр"...) made by the Jarvis app in Home Assistant,
or to the original short signal, depending on the app's "Отвечать голосом" switch (mode.txt).
"""
import os
import random
import time
import urllib.request

BASE = os.environ.get("HA_URL", "http://homeassistant.local").rstrip("/") + "/local/jarvis/voice/"
HOME = os.path.expanduser("~")
DIR = os.path.join(HOME, "jarvis-sounds")
TARGET = os.path.join(HOME, "linux-voice-assistant", "sounds", "wake_word_triggered.flac")
DEFAULT = os.path.join(DIR, "default.flac")


def fetch(name, timeout=10):
    with urllib.request.urlopen(BASE + name, timeout=timeout) as resp:  # noqa: S310
        return resp.read()


def point(path):
    tmp = TARGET + ".tmp"
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(path, tmp)
    os.replace(tmp, TARGET)


def main():
    os.makedirs(DIR, exist_ok=True)
    if not os.path.exists(DEFAULT) and os.path.isfile(TARGET) and not os.path.islink(TARGET):
        with open(TARGET, "rb") as src, open(DEFAULT, "wb") as dst:
            dst.write(src.read())
    clips, mode, synced, stamp = [], "beep", 0, None
    while True:
        try:
            lines = fetch("mode.txt").decode().split() + ["voice", ""]
            mode, new_stamp = lines[0], lines[1]
            if new_stamp != stamp or time.time() - synced > 300:
                stamp = new_stamp
                names = [n.strip() for n in fetch("list.txt").decode().splitlines() if n.strip()]
                fresh = []
                for n in names:
                    data = fetch(n, 30)
                    if len(data) > 500:
                        path = os.path.join(DIR, n)
                        with open(path + ".tmp", "wb") as fh:
                            fh.write(data)
                        os.replace(path + ".tmp", path)
                        fresh.append(path)
                clips, synced = fresh, time.time()
        except Exception:  # pylint: disable=broad-except
            pass  # HA unreachable: keep what we have
        try:
            point(random.choice(clips) if mode == "voice" and clips else DEFAULT)
        except Exception:  # pylint: disable=broad-except
            pass
        time.sleep(5)


if __name__ == "__main__":
    main()
