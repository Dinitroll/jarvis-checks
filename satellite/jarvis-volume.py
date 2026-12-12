#!/usr/bin/env python3
"""Колесо громкости Lenovo Go -> ALSA PCM. Без зависимостей."""
import os, re, select, struct, subprocess, time

CARD = "Speaker"
STEP = "5%"
STATE = os.path.expanduser("~/.jarvis-volume")
EV = struct.Struct("llHHi")
EV_KEY, VOL_DOWN, VOL_UP, MUTE = 1, 114, 115, 113


def devices():
    txt = open("/proc/bus/input/devices").read()
    out = []
    for block in txt.split("\n\n"):
        if "Lenovo Go" in block:
            m = re.search(r"Handlers=.*?(event\d+)", block)
            if m:
                out.append("/dev/input/" + m.group(1))
    return out


def amixer(*args):
    r = subprocess.run(["amixer", "-c", CARD, *args], capture_output=True, text=True)
    return r.stdout


def save():
    m = re.search(r"Playback (\d+) \[", amixer("sget", "PCM"))
    if m:
        open(STATE, "w").write(m.group(1))


def main():
    if os.path.exists(STATE):
        amixer("sset", "PCM", open(STATE).read().strip())
    while True:
        fds = []
        for p in devices():
            try:
                fds.append(os.open(p, os.O_RDONLY))
            except OSError:
                pass
        if not fds:
            time.sleep(5)
            continue
        try:
            while True:
                for fd in select.select(fds, [], [])[0]:
                    data = os.read(fd, EV.size * 64)
                    for i in range(0, len(data) - EV.size + 1, EV.size):
                        _, _, typ, code, val = EV.unpack_from(data, i)
                        if typ != EV_KEY or val == 0:
                            continue
                        if code == VOL_UP:
                            amixer("sset", "PCM", STEP + "+", "unmute"); save()
                        elif code == VOL_DOWN:
                            amixer("sset", "PCM", STEP + "-"); save()
                        elif code == MUTE:
                            amixer("sset", "PCM", "toggle")
        except OSError:
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            time.sleep(2)


if __name__ == "__main__":
    main()
