#!/usr/bin/env python3
"""Кнопки Lenovo Go → действия Джарвиса.

Читает /dev/hidraw (нужен root), узнаёт кнопки и жесты (одно, двойное, долгое нажатие).
Что делать — в ~/.jarvis-buttons.json (его пишет приложение «Джарвис» в Home Assistant):
  {"webhook": "http://<ha>/api/webhook/<id>", "device": "<device_id>",
   "map": {"hook": {"single": "listen", "double": "", "long": ""}, "teams": {...}}}
listen / stop / mic выполняются тут же через peripheral API колонки (ws://127.0.0.1:6055/v1),
остальное уходит в Home Assistant вебхуком, и его выполняет приложение. Каждое нажатие
тоже уходит вебхуком, чтобы в приложении было видно «последнее нажатие».
"""
import asyncio
import glob
import json
import os
import time
import urllib.request

CONF = os.environ.get("JARVIS_BUTTONS_CONF", "/home/jarvis-salon/.jarvis-buttons.json")
LONG = 0.8      # с: дольше — долгое нажатие
DOUBLE = 0.45   # с: второе нажатие в этом окне — двойное
# HID report id → кнопка (первый байт: id, второй: 1 нажата / 0 отпущена)
BUTTONS = {0x05: "hook", 0x9B: "teams"}
LOCAL = {"listen": "start_listening", "stop": "stop_pipeline"}

conf = {"map": {}}
conf_mtime = 0.0
muted = False


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def load_conf():
    global conf, conf_mtime  # noqa: PLW0603
    try:
        m = os.path.getmtime(CONF)
        if m != conf_mtime:
            with open(CONF, encoding="utf-8") as fh:
                conf = json.load(fh)
            conf_mtime = m
            log("настройки:", json.dumps(conf.get("map"), ensure_ascii=False))
    except (OSError, ValueError) as exc:
        if conf_mtime:
            log("настройки не читаются:", exc)


def post(payload):
    url = conf.get("webhook")
    if not url:
        return
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=5).read()  # noqa: S310
    except Exception as exc:  # pylint: disable=broad-except
        log("вебхук:", exc)


async def peripheral(command):
    import websockets  # из окружения LVA
    try:
        async with websockets.connect("ws://127.0.0.1:6055/v1", open_timeout=3) as ws:
            await ws.send(json.dumps({"command": command}))
            await asyncio.sleep(0.2)
    except Exception as exc:  # pylint: disable=broad-except
        log("колонка:", exc)


async def gesture(button, kind):
    global muted  # noqa: PLW0603
    load_conf()
    action = ((conf.get("map") or {}).get(button) or {}).get(kind) or ""
    log(button, kind, "→", action or "—")
    done = False
    if action in LOCAL:
        await peripheral(LOCAL[action]); done = True
    elif action == "mic":
        muted = not muted
        await peripheral("mute_mic" if muted else "unmute_mic"); done = True
    await asyncio.get_running_loop().run_in_executor(None, post, {
        "device": conf.get("device"), "button": button, "gesture": kind, "action": action, "done": done})


class Tracker:
    def __init__(self, button):
        self.button, self.down_at, self.pending, self.task = button, None, False, None

    def wants_double(self):
        return bool(((conf.get("map") or {}).get(self.button) or {}).get("double"))

    async def _single_later(self):
        await asyncio.sleep(DOUBLE)
        self.pending = False
        await gesture(self.button, "single")

    def press(self):
        self.down_at = time.monotonic()

    def release(self):
        if self.down_at is None:
            return
        held, self.down_at = time.monotonic() - self.down_at, None
        if held >= LONG:
            asyncio.ensure_future(gesture(self.button, "long"))
        elif self.pending:
            self.pending = False
            if self.task:
                self.task.cancel()
            asyncio.ensure_future(gesture(self.button, "double"))
        elif self.wants_double():
            self.pending = True
            self.task = asyncio.ensure_future(self._single_later())
        else:
            asyncio.ensure_future(gesture(self.button, "single"))


async def main():
    load_conf()
    trackers = {b: Tracker(b) for b in BUTTONS.values()}
    loop = asyncio.get_running_loop()
    while True:
        paths = sorted(glob.glob("/dev/hidraw*"))
        fds = []
        for p in paths:
            try:
                fds.append(os.open(p, os.O_RDONLY | os.O_NONBLOCK))
            except OSError:
                pass
        if not fds:
            await asyncio.sleep(5)
            continue
        queue = asyncio.Queue()

        def reader(fd):
            try:
                queue.put_nowait(os.read(fd, 64))
            except BlockingIOError:
                pass
            except OSError:
                queue.put_nowait(None)

        for fd in fds:
            loop.add_reader(fd, reader, fd)
        log("слушаю кнопки:", paths)
        try:
            while True:
                data = await queue.get()
                if data is None:
                    break
                if len(data) < 2:
                    continue
                button = BUTTONS.get(data[0])
                if not button:
                    log("неизвестный сигнал:", data.hex())
                    continue
                (trackers[button].press if data[1] else trackers[button].release)()
        finally:
            for fd in fds:
                loop.remove_reader(fd)
                os.close(fd)
        await asyncio.sleep(2)  # колонку переподключили


if __name__ == "__main__":
    asyncio.run(main())
