#!/usr/bin/env python3
"""Watches on the speaker: the Jarvis app copies this file to the speaker and runs it with sudo.

Commands (each prints one JSON line):
  scan status|on|off   — the Bluetooth watch scanner (theengs-gateway.service)
  pair start           — the speaker shows up on the watch as the heart-rate monitor «Jarvis HR» for 10 minutes
  pair status          — what happens: waiting, connected, code needed, paired
  pair code 123456     — the code the watch shows
  pair finish          — the watch's key goes into the scanner, the pairing is removed, the window closes
  pair cancel          — close the window, keep nothing

The watch's key (IRK) never leaves the speaker: it is read from BlueZ and written into the scanner config.
"""
# HELPER_VERSION 1
import glob
import json
import os
import pwd
import re
import signal
import subprocess
import sys
import threading
import time

SERVICE = "theengs-gateway.service"
RUN = "/run/jarvis-watch"
STATE = os.path.join(RUN, "state.json")
LOG = os.path.join(RUN, "bluetoothctl.log")
CMD = os.path.join(RUN, "cmd")
PIDF = os.path.join(RUN, "pid")
WINDOW = 600
USER = os.environ.get("SUDO_USER") or "jarvis-salon"
HOME = pwd.getpwnam(USER).pw_dir
CONF = os.path.join(HOME, "theengs_gateway.conf")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\r")
MAC = r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}"


def out(obj):
    print(json.dumps(obj, ensure_ascii=False))


def sh(*args):
    return subprocess.run(list(args), capture_output=True, text=True, timeout=60)


def scan_state():
    active = sh("systemctl", "is-active", SERVICE).stdout.strip()
    enabled = sh("systemctl", "is-enabled", SERVICE).stdout.strip()
    return {"active": active == "active", "enabled": enabled == "enabled", "installed": enabled not in ("", "not-found")}


def bonds():
    """Paired devices that BlueZ keeps: identity address -> (has key, name)."""
    res = {}
    for info in glob.glob("/var/lib/bluetooth/*/*/info"):
        addr = os.path.basename(os.path.dirname(info))
        try:
            text = open(info, encoding="utf-8", errors="replace").read()
        except OSError:
            continue
        name = re.search(r"^Name=(.*)$", text, re.M)
        res[addr] = {"irk": "[IdentityResolvingKey]" in text, "name": name.group(1) if name else ""}
    return res


def irk_of(addr):
    for info in glob.glob(f"/var/lib/bluetooth/*/{addr}/info"):
        text = open(info, encoding="utf-8").read()
        m = re.search(r"\[IdentityResolvingKey\]\s*\nKey=([0-9A-Fa-f]{32})", text)
        if m:
            return m.group(1).lower()
    return None


def read_state():
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


def write_state(**kw):
    st = read_state()
    st.update(kw)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(st, fh)
    os.replace(tmp, STATE)
    return st


def alive():
    try:
        pid = int(open(PIDF).read())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------- the pairing window (daemon)

def daemon():
    os.setsid()
    with open(PIDF, "w") as fh:
        fh.write(str(os.getpid()))
    bt = subprocess.Popen(["bluetoothctl"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, bufsize=1)
    lock = threading.Lock()

    def send(line, pause=1.0):
        with lock:
            try:
                bt.stdin.write(line + "\n")
                bt.stdin.flush()
            except (BrokenPipeError, ValueError):
                pass
        time.sleep(pause)

    baseline = set(read_state().get("baseline") or [])
    tried = {}
    ready = threading.Event()  # set once the setup lines are in, so their own prompts get no extra «yes»

    def reader():
        with open(LOG, "a", encoding="utf-8") as log:
            for raw in bt.stdout:
                line = ANSI.sub("", raw)
                if "RSSI" in line or "ManufacturerData" in line or "Discovering" in line:
                    continue
                log.write(line if line.endswith("\n") else line + "\n")
                log.flush()
                if ready.is_set() and re.search(r"Confirm passkey|Request confirmation|Authorize service|\(yes/no\)", line):
                    threading.Thread(target=send, args=("yes", 0.2), daemon=True).start()
                if re.search(r"Enter passkey|Request passkey|Enter PIN|Request PIN", line, re.I):
                    write_state(phase="code", code_at=time.time())
                m = re.search(rf"Device ({MAC}) Connected: yes", line)
                if m and m.group(1) not in baseline:
                    addr = m.group(1)
                    write_state(phase="connected", device=addr)
                    if time.time() - tried.get(addr, 0) > 20:
                        tried[addr] = time.time()
                        threading.Thread(target=lambda a=addr: (time.sleep(2), send("pair " + a)), daemon=True).start()
                if re.search(r"Pairing successful|Paired: yes|Bonded: yes", line):
                    write_state(phase="paired")
                if re.search(r"Failed to pair", line):
                    write_state(phase="failed", error=line.strip()[-120:])

    threading.Thread(target=reader, daemon=True).start()
    time.sleep(1)
    # The same steps that paired Sergey's watch on 17.12: a heart-rate monitor the watch lists under Health devices.
    for line in ("agent DisplayYesNo", "default-agent", "pairable on", "discoverable-timeout 0", "discoverable on",
                 "menu gatt", "register-service 0x180D", "yes", "register-characteristic 0x2A37 read,notify,encrypt-read",
                 "0x00 0x48"):
        send(line)
    send("register-application", 2)
    for line in ("back", "menu advertise", "uuids 0x180D", "name Jarvis HR", "appearance 832", "back", "advertise on"):
        send(line)
    ready.set()
    write_state(phase="waiting", opened=True)
    until = read_state().get("until") or time.time() + WINDOW
    action = "timeout"
    while time.time() < until and bt.poll() is None:
        if os.path.exists(CMD):
            try:
                cmd = open(CMD).read().strip()
            finally:
                os.remove(CMD)
            if cmd.startswith("code "):
                send(cmd[5:], 0.5)
                write_state(phase="connected", code_sent=time.time())
            elif cmd.startswith("remove "):
                send(cmd, 1)
            elif cmd in ("stop", "finish", "cancel"):
                action = cmd
                break
        time.sleep(0.3)
    for line in ("advertise off", "discoverable off", "pairable off"):
        send(line)
    if action != "finish":  # nothing to keep: drop anything paired in this window
        for addr, b in bonds().items():
            if addr not in baseline:
                send("remove " + addr)
    send("quit", 1)
    try:
        bt.terminate()
    except OSError:
        pass
    st = read_state()
    if st.get("scan_was_active") and not scan_state()["active"]:
        sh("systemctl", "start", SERVICE)
    write_state(phase="closed" if action != "timeout" else "timeout", opened=False)
    try:
        os.remove(PIDF)
    except OSError:
        pass


# ---------------------------------------------------------------- commands

def pair_status():
    st = read_state()
    pid = alive()
    new = {a: b for a, b in bonds().items() if a not in set(st.get("baseline") or [])}
    found = [{"name": b["name"], "key": b["irk"]} for b in new.values()]
    phase = st.get("phase") or "idle"
    if any(f["key"] for f in found):
        phase = "ready"
    if not pid and phase not in ("ready",):
        phase = st.get("phase") if st.get("phase") in ("closed", "timeout", "saved", "failed") else "idle"
    left = max(0, int((st.get("until") or 0) - time.time())) if pid else 0
    return {"phase": phase, "open": bool(pid), "left": left, "found": found, "error": st.get("error") if phase == "failed" else None}


def pair_start():
    os.makedirs(RUN, exist_ok=True)
    if alive():
        return pair_status()
    for f in (CMD, LOG):
        if os.path.exists(f):
            os.remove(f)
    sh("pkill", "-x", "bluetoothctl")
    scan = scan_state()
    with open(STATE, "w") as fh:
        json.dump({"phase": "opening", "baseline": sorted(bonds()), "until": time.time() + WINDOW,
                   "scan_was_active": scan["active"], "started": time.time()}, fh)
    if scan["active"]:  # the scanner keeps the radio busy; it comes back when the window closes
        sh("systemctl", "stop", SERVICE)
    if os.fork() == 0:
        try:
            devnull = os.open(os.devnull, os.O_RDWR)
            for fd in (0, 1, 2):
                os.dup2(devnull, fd)
            daemon()
        finally:
            os._exit(0)
    time.sleep(1.5)
    return pair_status()


def pair_cmd(text):
    if not alive():
        return False
    with open(CMD, "w") as fh:
        fh.write(text)
    return True


def wait_closed(seconds=25):
    end = time.time() + seconds
    while alive() and time.time() < end:
        time.sleep(0.5)


def pair_finish():
    st = read_state()
    baseline = set(st.get("baseline") or [])
    new = [a for a, b in bonds().items() if a not in baseline and b["irk"]]
    if not new:
        return {"ok": False, "error": "часы ещё не сопряглись: ключа нет"}
    addr = new[-1]
    key = irk_of(addr)
    if not key:
        return {"ok": False, "error": "ключ не найден"}
    conf = json.load(open(CONF))
    ids = conf.get("identities") or {}
    existed = addr in ids
    ids[addr] = key
    conf["identities"] = ids
    tmp = CONF + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(conf, fh, indent=1)
    pw = pwd.getpwnam(USER)
    os.chown(tmp, pw.pw_uid, pw.pw_gid)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONF)
    # the key is in the scanner now: the pairing itself is not needed and the watch would keep connecting
    if alive():
        pair_cmd("remove " + addr)
        time.sleep(2.5)
        pair_cmd("finish")
        wait_closed()
    sh("bluetoothctl", "remove", addr)
    write_state(phase="saved")
    if st.get("scan_was_active"):
        sh("systemctl", "restart", SERVICE)
    return {"ok": True, "id": addr.replace(":", ""), "existed": existed, "name": bonds().get(addr, {}).get("name", "")}


def main(argv):
    if os.geteuid() != 0:
        return out({"error": "нужен sudo"})
    if argv[:1] == ["info"]:
        return out({"scan": scan_state(), "pair": pair_status()})
    if argv[:2] == ["scan", "status"]:
        return out(scan_state())
    if argv[:2] == ["scan", "on"]:
        sh("systemctl", "enable", "--now", SERVICE)
        return out(scan_state())
    if argv[:2] == ["scan", "off"]:
        sh("systemctl", "disable", "--now", SERVICE)
        return out(scan_state())
    if argv[:2] == ["pair", "start"]:
        return out(pair_start())
    if argv[:2] == ["pair", "status"]:
        return out(pair_status())
    if argv[:2] == ["pair", "code"] and len(argv) == 3 and re.fullmatch(r"\d{4,6}", argv[2]):
        ok = pair_cmd("code " + argv[2])
        time.sleep(4)
        return out({**pair_status(), "sent": ok})
    if argv[:2] == ["pair", "finish"]:
        return out(pair_finish())
    if argv[:2] == ["pair", "cancel"]:
        if pair_cmd("cancel"):
            wait_closed()
        return out(pair_status())
    return out({"error": "неизвестная команда"})


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    main(sys.argv[1:])
