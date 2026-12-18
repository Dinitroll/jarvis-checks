"""Джарвис — Home Assistant app: Jarvis's own settings, morning briefing, proactive hints
and the "think hard" bridge to a smarter AI task with web search.

Standard library only. Runs behind HA ingress; talks to HA over the Supervisor WebSocket.
"""

import base64
import copy
import hashlib
import datetime
import json
import logging
import os
import re
import shlex
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from core import Core
from tv import TV
from ha import HAClient

os.environ.setdefault("TZ", "Asia/Jerusalem")
time.tzset()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("jarvis")

DATA_DIR = os.environ.get("DATA_DIR", "/data")
MEDIA_ROOT = os.environ.get("MEDIA_DIR", "/media")
CONFIG_ROOT = os.environ.get("HA_CONFIG_DIR", "/homeassistant")
SHARED = os.path.join(MEDIA_ROOT, "jarvis", "shared.json")
PORT = int(os.environ.get("PORT", "8099"))
STATIC = os.path.join(os.path.dirname(__file__), "static")
AVATAR_LOCAL = "/local/jarvis/avatar.jpg"
# iPhone fetches notification pictures in the background, where the home (Tailscale) address may not open;
# the public copy in the app's own repository always does.
AVATAR_PUBLIC = os.environ.get("AVATAR_URL",
                               "https://raw.githubusercontent.com/Dinitroll/jarvis-checks/main/assistant/app/static/avatar.jpg")

HA = None
CORE = None
TV_SCREEN = None
_lock = threading.Lock()
_waiters = {}
_state = {"avatar_ok": None, "last": {}}

DEFAULT_SETTINGS = {
    "briefing": {
        "enabled": True, "time": "07:30", "days": [0, 1, 2, 3, 4, 5, 6], "channels": ["push"],
        "parts": {"weather": True, "menu": True, "defrost": True, "expiring": True, "papers": True,
                  "calendar": True, "shopping": True},
    },
    "hints": {
        "channels": ["push"],
        "defrost": {"enabled": True, "time": "20:00"},
        "expiring": {"enabled": True, "time": "18:00"},
    },
    "voice": {"tts": "", "speaker": "", "volume": 0.5, "quiet_from": "22:30", "quiet_to": "07:00",
              "listen_phrase": "Слушаю. | Я здесь. | Да? | На связи.", "listen_reply": True},
    "notify": {"phones": [], "avatar": True, "home": "all"},
    "smart": {"entity": "", "send_links": True, "home": "", "avoid": "Wolt", "prefer": ""},
    "weather": "",
    "fallback": {"enabled": True, "stt": "", "tts": ""},
    "tv": {"entity": "", "base_url": "", "shopping": "todo.shopping_list", "notify": "all"},
    "ssh": {"host": "jarvis-salon@192.168.68.114"},
    "sats": {},
    "watches": {},
}
DAY_NAMES = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
          "ноября", "декабря"]


# --------------------------------------------------------------------------
# Settings and small storage
# --------------------------------------------------------------------------

def _merge(base, extra):
    out = copy.deepcopy(base)
    for key, value in (extra or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def get_settings():
    return _merge(DEFAULT_SETTINGS, _read_json(os.path.join(DATA_DIR, "settings.json"), {}))


def save_settings(changes):
    with _lock:
        current = _read_json(os.path.join(DATA_DIR, "settings.json"), {})
        _write_json(os.path.join(DATA_DIR, "settings.json"), _merge(current, changes))
    write_shared()
    try:
        publish_notify()
    except Exception as exc:  # pylint: disable=broad-except
        log.info("publish notify: %s", exc)
    return get_settings()


def publish_notify():
    """sensor.jarvis_uvedomleniia: which phones get house events and at what level.
    The automation «следит за домом» reads it; if the sensor is missing it sends to every phone."""
    if HA is None or CORE is None:
        return
    settings = get_settings()
    phones = settings["notify"].get("phones") or [p["id"] for p in entities()["phones"]]
    CORE.rest("POST", "/states/sensor.jarvis_uvedomleniia", {
        "state": settings["notify"].get("home") or "all",
        "attributes": {"phones": phones, "friendly_name": "Джарвис: уведомления о доме", "icon": "mdi:bell-cog"}})


# --------------------------------------------------------------------------
# Dictionary: family words Jarvis should understand («мазган» — кондиционер)
# --------------------------------------------------------------------------
# Kept in /data/dictionary.json and published as sensor.jarvis_slovar, which the agent's
# instructions read. A REST-made state is gone after an HA restart, so the scheduler re-publishes it.

DICT_FILE = os.path.join(DATA_DIR, "dictionary.json")
PROMPT_ANCHOR = "Кто сейчас говорит:\n"
PROMPT_DICT = (
    "Словарь семьи — слова, которые в этом доме говорят по-своему (иврит, сленг, домашние названия). "
    "Понимай их так, и распознавание речи может писать их с ошибками, догадывайся по звучанию:\n"
    "{% for e in state_attr('sensor.jarvis_slovar', 'entries') or [] %}- {{ e }}\n"
    "{% else %}- пока пусто\n{% endfor %}"
    "Если тебе объясняют слово («мазган — это кондиционер», «запомни слово…», «когда я говорю X, это Y»), "
    "ОБЯЗАТЕЛЬНО вызови скрипт «Джарвис: добавить в словарь» (слово — как его произносят, значение — по-русски) "
    "и коротко подтверди: «Записал в словарь». Не записывай это в долгую память. Попросят убрать слово — "
    "тот же скрипт с ubrat=true. Если не понял незнакомое слово, спроси, что оно значит, вопросом в самом конце.\n\n"
)


def _norm_word(word):
    return re.sub(r"\s+", " ", str(word or "").strip().strip("«»\"'.,!?").lower())


def dictionary():
    items = _read_json(DICT_FILE, [])
    return [x for x in items if isinstance(x, dict) and x.get("word")]


def dictionary_set(word, meaning, source="app"):
    """Add or change a word; an empty meaning removes it. Returns the whole list."""
    word, meaning = _norm_word(word), str(meaning or "").strip().strip(".")
    if not word:
        raise ValueError("пустое слово")
    with _lock:
        items = [x for x in dictionary() if _norm_word(x["word"]) != word]
        if meaning:
            items.append({"word": word, "meaning": meaning, "source": source,
                          "at": datetime.datetime.now().isoformat(timespec="seconds")})
            items.sort(key=lambda x: x["word"])
        _write_json(DICT_FILE, items)
    try:
        publish_dictionary()
    except Exception as exc:  # pylint: disable=broad-except
        log.info("publish dictionary: %s", exc)
    return items


def publish_dictionary():
    if HA is None or CORE is None:
        return
    items = dictionary()
    CORE.rest("POST", "/states/sensor.jarvis_slovar", {
        "state": len(items),
        "attributes": {"entries": [f"«{x['word']}» — {x['meaning']}" for x in items],
                       "words": [x["word"] for x in items],
                       "friendly_name": "Джарвис: словарь", "icon": "mdi:book-alphabet"}})


def ensure_prompt_dictionary():
    """Put the dictionary section into the agent's instructions once (before «Кто сейчас говорит»)."""
    if meta().get("prompt_dictionary"):
        return
    step = CORE.flow_start("brain")
    prompt = next((f["value"] for f in step.get("fields", []) if f["name"] == "prompt"), "") or ""
    CORE.flow_abort(step.get("flow_id"))
    if "sensor.jarvis_slovar" not in prompt:
        CORE.prompt_replace(PROMPT_ANCHOR, PROMPT_DICT + PROMPT_ANCHOR)
        log.info("dictionary section added to the instructions")
    meta_set("prompt_dictionary", True)


def meta():
    return _read_json(os.path.join(DATA_DIR, "meta.json"), {})


def meta_set(key, value):
    with _lock:
        data = meta()
        data[key] = value
        _write_json(os.path.join(DATA_DIR, "meta.json"), data)


def history():
    return _read_json(os.path.join(DATA_DIR, "history.json"), [])


def add_history(kind, title, text, links=None):
    with _lock:
        items = _read_json(os.path.join(DATA_DIR, "history.json"), [])
        items.insert(0, {"id": uuid.uuid4().hex[:10], "kind": kind, "title": title, "text": text,
                         "links": links or [], "at": datetime.datetime.now().isoformat(timespec="seconds")})
        _write_json(os.path.join(DATA_DIR, "history.json"), items[:60])


def write_shared():
    """What the other apps («Еда», «Чеки») read: avatar for notifications and the slow AI entity."""
    settings = get_settings()
    smart = settings["smart"].get("entity") or "ai_task.dzharvis_dumaet"
    _write_json(SHARED, {
        "avatar_url": AVATAR_PUBLIC if settings["notify"].get("avatar") else "",
        "smart_entities": [smart],
        "phones": settings["notify"].get("phones") or [],
    })


# --------------------------------------------------------------------------
# Home Assistant helpers
# --------------------------------------------------------------------------

def ingress_url():
    slug = os.environ.get("APP_SLUG") or socket.gethostname().replace("-", "_", 1)
    return f"/{slug}"  # the sidebar panel


def open_url():
    """What a tapped notification opens: the iPhone app's own deep link (a plain path shows the last page instead)."""
    return "homeassistant://navigate" + ingress_url()


def need_ha():
    if HA is None or not HA.connected.is_set():
        raise RuntimeError("нет связи с Home Assistant")


def states():
    need_ha()
    return HA.request({"type": "get_states"})


def entities():
    """Everything the settings screen offers to pick from."""
    sts = states()
    by_domain = {}
    for st in sts:
        domain = st["entity_id"].split(".")[0]
        by_domain.setdefault(domain, []).append(
            {"id": st["entity_id"], "name": st["attributes"].get("friendly_name") or st["entity_id"], "state": st["state"]})
    try:
        services = HA.request({"type": "get_services"}).get("notify", {})
    except Exception:  # pylint: disable=broad-except
        services = {}
    phones = sorted(s for s in services if s.startswith("mobile_app_"))
    return {
        "phones": [{"id": p, "name": phone_name(p)} for p in phones],
        "speakers": by_domain.get("media_player", []),
        "tts": by_domain.get("tts", []),
        "stt": by_domain.get("stt", []),
        "weather": by_domain.get("weather", []),
        "calendars": by_domain.get("calendar", []),
        "ai": by_domain.get("ai_task", []),
    }


def phone_name(service):
    name = service.removeprefix("mobile_app_").replace("_", " ")
    return re.sub(r"\s+\d+$", "", name).strip().title()


def plain_ai_entity(sts=None):
    sts = sts or states()
    smart = get_settings()["smart"].get("entity") or "ai_task.dzharvis_dumaet"
    ids = sorted(s["entity_id"] for s in sts if s["entity_id"].startswith("ai_task.") and s["state"] != "unavailable")
    return ([e for e in ids if e != smart] or ids or [None])[0]


def smart_ai_entity(sts=None):
    sts = sts or states()
    wanted = get_settings()["smart"].get("entity")
    ids = [s["entity_id"] for s in sts if s["entity_id"].startswith("ai_task.") and s["state"] != "unavailable"]
    for candidate in (wanted, "ai_task.dzharvis_dumaet"):
        if candidate and candidate in ids:
            return candidate
    return plain_ai_entity(sts)


def ask_app(app, action, data=None, timeout=25):
    """Ask «Еда» (food) or «Чеки» (checks) over their Jarvis event bridge."""
    need_ha()
    request_id = "jv-" + uuid.uuid4().hex
    slot = {"event": threading.Event(), "result": None}
    _waiters[request_id] = slot
    try:
        HA.fire_event(f"jarvis_{app}_request", {"action": action, "request_id": request_id, **(data or {})})
        if not slot["event"].wait(timeout):
            return {"error": f"приложение «{'Еда' if app == 'food' else 'Чеки'}» не ответило"}
        return slot["result"]
    finally:
        _waiters.pop(request_id, None)


def generate(entity, task_name, instructions, timeout=240):
    resp = HA.call_service("ai_task", "generate_data",
                           {"task_name": task_name, "instructions": instructions, "entity_id": entity},
                           return_response=True, timeout=timeout)
    return (resp or {}).get("data")


def parse_json(raw):
    if isinstance(raw, dict):
        return raw
    text = str(raw or "")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except ValueError:
        return None


# --------------------------------------------------------------------------
# Delivery: phone push (with Jarvis's photo) and voice on a speaker
# --------------------------------------------------------------------------

def _minutes(hhmm):
    try:
        h, m = str(hhmm).split(":")
        return int(h) * 60 + int(m)
    except (ValueError, AttributeError):
        return None


def quiet_now(settings=None):
    voice = (settings or get_settings())["voice"]
    start, end = _minutes(voice.get("quiet_from")), _minutes(voice.get("quiet_to"))
    if start is None or end is None or start == end:
        return False
    now = datetime.datetime.now()
    cur = now.hour * 60 + now.minute
    return start <= cur or cur < end if start > end else start <= cur < end


def push(title, message, links=None, phones=None):
    settings = get_settings()
    targets = phones or settings["notify"].get("phones") or [p["id"] for p in entities()["phones"]]
    data = {"url": open_url(), "clickAction": ingress_url(), "group": "jarvis"}
    if settings["notify"].get("avatar"):
        data["image"] = AVATAR_PUBLIC
    if links:
        data["actions"] = [{"action": "URI", "title": (l.get("title") or "Открыть")[:40], "uri": l["url"]}
                           for l in links[:3] if str(l.get("url", "")).startswith("http")]
    sent = []
    for target in targets:
        try:
            HA.call_service("notify", target, {"title": title, "message": message, "data": data})
            sent.append(target)
        except Exception as exc:  # pylint: disable=broad-except
            log.warning("notify %s: %s", target, exc)
    return sent


def speak(message, force=False):
    settings = get_settings()
    voice = settings["voice"]
    speaker, tts = voice.get("speaker"), voice.get("tts")
    if not speaker:
        return "колонка не выбрана"
    if not force and quiet_now(settings):
        return "тихие часы"
    if not tts:
        tts = next((t["id"] for t in entities()["tts"]), None)
    if not tts:
        return "нет движка голоса (TTS)"
    try:
        if voice.get("volume") is not None:
            HA.call_service("media_player", "volume_set", {"volume_level": float(voice["volume"])},
                            {"entity_id": speaker})
        HA.call_service("tts", "speak", {"media_player_entity_id": speaker, "message": message, "cache": False},
                        {"entity_id": tts}, timeout=60)
        return "ok"
    except Exception as exc:  # pylint: disable=broad-except
        log.warning("speak: %s", exc)
        return f"ошибка: {exc}"


PRESENCE_SCRIPT = "dzharvis_chelovek_v_salone"
PRESENCE_SENSOR = "binary_sensor.doma_kto_to_est_kholon"


def person_in_salon():
    """One camera frame of the living room → AI: is someone there? None if it could not check."""
    res = HA.call_service("script", PRESENCE_SCRIPT, return_response=True, timeout=90) or {}
    return bool(res.get("chelovek")) if res.get("ok") else None


def speak_when_someone(text, what, minutes=90, every=60):
    """Say it aloud only once the living-room camera sees a person; give up after `minutes`,
    when nobody is home, or in quiet hours. Frames are not kept."""
    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        started = time.time()
        if quiet_now():
            log.info("%s: тихие часы, вслух не говорю", what)
            return "тихие часы"
        try:
            if CORE.rest("GET", f"/states/{PRESENCE_SENSOR}").get("state") == "off":
                log.info("%s: дома никого, вслух не говорю", what)
                return "дома никого"
        except Exception:  # pylint: disable=broad-except
            pass
        try:
            seen = person_in_salon()
        except Exception as exc:  # pylint: disable=broad-except
            log.info("%s: камера: %s", what, exc)
            seen = None
        if seen:
            res = speak(text)
            log.info("%s: человек в салоне, говорю: %s", what, res)
            _state["last"].setdefault("briefing", {})["voice"] = res
            return res
        time.sleep(max(5, every - (time.time() - started)))
    log.info("%s: за %d мин никого в салоне, вслух не говорю", what, minutes)
    return "никого не было"


def deliver(channels, title, message, voice_text=None, links=None):
    result = {}
    if "push" in channels:
        result["push"] = push(title, message, links)
    if "voice" in channels:
        result["voice"] = speak(voice_text or message)
    return result


# --------------------------------------------------------------------------
# Morning briefing
# --------------------------------------------------------------------------

def weather_info(sts):
    settings = get_settings()
    entity = settings.get("weather") or next((s["entity_id"] for s in sts if s["entity_id"].startswith("weather.")), None)
    if not entity:
        return None
    st = next((s for s in sts if s["entity_id"] == entity), None)
    out = {"now": st["state"] if st else None, "temp_now": (st or {}).get("attributes", {}).get("temperature")}
    try:
        resp = HA.call_service("weather", "get_forecasts", {"type": "daily"}, {"entity_id": entity},
                               return_response=True)
        day = ((resp or {}).get(entity, {}).get("forecast") or [None])[0]
        if day:
            out.update({"condition": day.get("condition"), "high": day.get("temperature"), "low": day.get("templow"),
                        "rain_chance": day.get("precipitation_probability"), "rain_mm": day.get("precipitation")})
    except Exception as exc:  # pylint: disable=broad-except
        log.info("forecast: %s", exc)
    return out


def calendar_info(sts):
    cals = [s["entity_id"] for s in sts if s["entity_id"].startswith("calendar.")]
    if not cals:
        return None
    start = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        resp = HA.call_service("calendar", "get_events",
                               {"start_date_time": start.isoformat(), "end_date_time": (start + datetime.timedelta(days=1)).isoformat()},
                               {"entity_id": cals}, return_response=True)
    except Exception as exc:  # pylint: disable=broad-except
        log.info("calendar: %s", exc)
        return None
    events = []
    for cal, body in (resp or {}).items():
        for ev in body.get("events", []):
            when = ev.get("start", "")
            events.append({"time": when[11:16] if "T" in when else "весь день", "what": ev.get("summary")})
    return sorted(events, key=lambda e: e["time"])


def collect(parts=None):
    """All the facts for a briefing or a "what do I need to do" answer."""
    parts = parts or DEFAULT_SETTINGS["briefing"]["parts"]
    sts = states()
    today = datetime.date.today()
    facts = {"date": f"{DAY_NAMES[today.weekday()]}, {today.day} {MONTHS[today.month - 1]}"}
    if parts.get("weather"):
        facts["weather"] = weather_info(sts)
    if parts.get("calendar"):
        facts["calendar"] = calendar_info(sts)
    if any(parts.get(k) for k in ("menu", "defrost", "expiring", "shopping")):
        food = ask_app("food", "briefing")
        if isinstance(food, dict) and not food.get("error"):
            if parts.get("menu"):
                facts["menu_today"] = food.get("today")
                facts["menu_plan"] = food.get("plan_status")
            if parts.get("defrost"):
                facts["defrost_for_today"] = food.get("defrost_today")
                facts["defrost_for_tomorrow"] = food.get("defrost_tomorrow")
            if parts.get("expiring"):
                facts["food_expiring"] = food.get("expiring")
            if parts.get("shopping"):
                facts["shopping_left"] = food.get("shopping_left")
                facts["shop_day"] = food.get("shop_day")
        else:
            facts["food_error"] = (food or {}).get("error")
    if parts.get("papers"):
        papers = ask_app("checks", "briefing")
        if isinstance(papers, dict) and not papers.get("error"):
            facts["to_pay_this_week"] = papers.get("due_this_week")
            facts["documents_expiring"] = papers.get("expiring_within_30_days")
        else:
            facts["papers_error"] = (papers or {}).get("error")
    return facts


BRIEF_PROMPT = """Ты — Джарвис, домашний помощник семьи (как дворецкий из фильмов: вежливый, тёплый, с лёгкой иронией).
Напиши утреннюю сводку по-русски по фактам ниже.
Правила:
- коротко: 4–8 строк, каждая строка — одна мысль, без markdown, без списков с маркерами, максимум 2 эмодзи;
- первая строка — приветствие и день недели;
- погода: температура и нужен ли зонт/куртка;
- меню на сегодня одной строкой;
- если что-то надо разморозить — скажи что и для какого блюда;
- если продукты портятся — предложи пустить их в дело;
- платежи и бумаги со сроком — что, сколько и до какого числа;
- пустые и отсутствующие пункты пропускай молча, ничего не выдумывай;
- не обращайся по имени — сводку читает вся семья.
Факты (JSON):
"""


def template_briefing(f):
    lines = [f"Доброе утро! Сегодня {f['date']}."]
    w = f.get("weather") or {}
    if w.get("high") is not None:
        rain = f", дождь {w['rain_chance']}%" if w.get("rain_chance") else ""
        lines.append(f"Погода: до {w['high']:g}°, ночью {w.get('low', '')}°{rain}.")
    if f.get("menu_today"):
        lines.append("Меню: " + "; ".join(f"{k.lower()} — {v}" for k, v in f["menu_today"].items()) + ".")
    for d in f.get("defrost_for_today") or []:
        lines.append(f"Разморозить {d['product']} — для «{d['dish']}».")
    if f.get("food_expiring"):
        lines.append("Скоро испортится: " + ", ".join(x["product"] for x in f["food_expiring"]) + ".")
    for p in f.get("to_pay_this_week") or []:
        lines.append(f"Оплатить: {p.get('title') or p.get('vendor')} — {p.get('total') or ''} ₪ до {p.get('due_date')}.")
    for d in f.get("documents_expiring") or []:
        lines.append(f"{d['title']} действует до {d['valid_until']}.")
    for e in f.get("calendar") or []:
        lines.append(f"{e['time']} — {e['what']}.")
    return "\n".join(lines)


def compose_briefing(facts):
    try:
        entity = plain_ai_entity()
        text = generate(entity, "jarvis morning briefing", BRIEF_PROMPT + json.dumps(facts, ensure_ascii=False), timeout=90)
        text = str(text or "").strip()
        if text:
            return text
    except Exception as exc:  # pylint: disable=broad-except
        log.warning("briefing AI: %s", exc)
    return template_briefing(facts)


def run_briefing(channels=None, force_voice=False):
    settings = get_settings()
    cfg = settings["briefing"]
    facts = collect(cfg["parts"])
    text = compose_briefing(facts)
    channels = channels or cfg.get("channels") or ["push"]
    result = {}
    if "push" in channels:
        result["push"] = push("Доброе утро", text)
    if "voice" in channels:
        if force_voice:
            result["voice"] = speak(text, force=True)
        else:
            threading.Thread(target=lambda: _safe(lambda: speak_when_someone(text, "утренняя сводка")), daemon=True).start()
            result["voice"] = "жду человека в салоне"
    add_history("briefing", "Утренняя сводка", text)
    _state["last"]["briefing"] = {"at": datetime.datetime.now().isoformat(timespec="seconds"), "result": result}
    return {"text": text, "sent": result, "facts": facts}


# --------------------------------------------------------------------------
# Proactive hints
# --------------------------------------------------------------------------

def hint_defrost(dry=False):
    food = ask_app("food", "briefing")
    items = (food or {}).get("defrost_tomorrow") or []
    if not items:
        return None
    parts = [f"{d['product']} — для «{d['dish']}» ({d['meal'].lower()})" for d in items]
    text = "Завтра по меню нужно из морозилки: " + "; ".join(parts) + ". Переложите в холодильник на ночь."
    if not dry:
        deliver(get_settings()["hints"].get("channels") or ["push"], "Разморозить к завтра", text)
        add_history("hint", "Разморозить к завтра", text)
    return text


def hint_expiring(dry=False):
    food = ask_app("food", "briefing")
    items = (food or {}).get("expiring") or []
    if not items:
        return None
    names = ", ".join(i["product"] for i in items)
    text = f"Скоро испортится: {names}. Скажите «Джарвис, что приготовить из того, что есть» — подберу рецепт."
    if not dry:
        deliver(get_settings()["hints"].get("channels") or ["push"], "Пора пустить в дело", text)
        add_history("hint", "Пора пустить в дело", text)
    return text


# --------------------------------------------------------------------------
# Think hard: the smarter model with web search
# --------------------------------------------------------------------------

THINK_PROMPT = """Ты — «мозг» голосового помощника Джарвис. Семья живёт в Израиле, говорит по-русски, сейчас {now}.
Где семья: {place}
Джарвис (быстрая модель) передал тебе задачу, которая требует поиска в интернете, сравнения или планирования:
заказ еды, ресторан и бронь столика, такси, билеты на самолёт, гостиницы, отпуск, концерты и стендап,
сравнение цен, сложные вопросы.

Сервисы, которыми семья НЕ пользуется — не предлагай их и не давай на них ссылки: {avoid}.
Сервисы, которые семья предпочитает: {prefer}.

Задача: {task}
Что уже обсудили с семьёй: {context}

Как работать:
- ищи в интернете и открывай страницы; цены, меню, адреса и время работы — только из найденного, не выдумывай;
- для заказов и брони ты НЕ заказываешь и НЕ платишь сам: найди варианты и дай прямые ссылки, где семья
  сама подтвердит и оплатит (сайт или приложение ресторана, Mishloha, 10bis, телефон; Ontopo или Tabit
  для столиков; Gett или Yango для такси; Booking, сайты авиакомпаний, Kiwi, Skyscanner, Eventim, Leaan для билетов);
- если для решения не хватает данных (город, дата, сколько человек, бюджет, какие роллы) — дай 2–4 варианта
  и сформулируй один короткий вопрос;
- если смотришь меню — назови 3–6 позиций с ценами, чтобы можно было выбрать голосом;
- адрес для доставки, такси или «рядом»: если в «что уже обсудили» адрес подтверждён — бери его. Иначе:
  спрашивающий дома — домашний адрес; спрашивающий НЕ дома — ищи рядом с тем, где он сейчас, и в question спроси:
  «Вы сейчас не дома — заказать на <текущий адрес>? Или куда?» (адрес назови словами: улица и город).

Ответь ТОЛЬКО JSON без пояснений:
{{"say": "что Джарвис скажет вслух: 1–4 коротких предложения по-русски, без ссылок и без markdown",
"details": "подробнее для экрана телефона: варианты, цены, адреса, до 900 знаков",
"links": [{{"title": "коротко, до 30 знаков", "url": "https://..."}}],
"question": "уточняющий вопрос или пустая строка"}}"""


_geo_cache = {}


def reverse_geocode(lat, lon):
    """Street address for coordinates (OpenStreetMap), cached; '' when offline."""
    key = (round(lat, 4), round(lon, 4))
    if key in _geo_cache:
        return _geo_cache[key]
    url = ("https://nominatim.openstreetmap.org/reverse?format=jsonv2&zoom=18&accept-language=ru,he"
           f"&lat={lat}&lon={lon}")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "jarvis-home-assistant-app/0.1"})
        with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310
            data = json.loads(resp.read())
        a = data.get("address") or {}
        street = " ".join(x for x in (a.get("road"), a.get("house_number")) if x)
        city = a.get("city") or a.get("town") or a.get("village") or a.get("municipality") or ""
        text = ", ".join(x for x in (street, city) if x) or data.get("display_name", "")
    except Exception as exc:  # pylint: disable=broad-except
        log.info("geocode: %s", exc)
        text = ""
    _geo_cache[key] = text
    return text


def _distance_km(a_lat, a_lon, b_lat, b_lon):
    import math  # pylint: disable=import-outside-toplevel
    dlat, dlon = math.radians(b_lat - a_lat), math.radians(b_lon - a_lon)
    h = math.sin(dlat / 2) ** 2 + math.cos(math.radians(a_lat)) * math.cos(math.radians(b_lat)) * math.sin(dlon / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def whereabouts(user_id):
    """Who is asking and where they are now: from their person entity and the phone's geocoded location."""
    sts = {s["entity_id"]: s for s in states()}
    home = sts.get("zone.home", {}).get("attributes", {})
    person = next((s for s in sts.values() if s["entity_id"].startswith("person.")
                   and user_id and s["attributes"].get("user_id") == user_id), None)
    out = {"home_lat": home.get("latitude"), "home_lon": home.get("longitude")}
    if not person:
        out["who"] = None
        return out
    attrs = person["attributes"]
    out.update(who=attrs.get("friendly_name"), at_home=person["state"] == "home", zone=person["state"])
    lat, lon = attrs.get("latitude"), attrs.get("longitude")
    if lat is not None and lon is not None:
        out["lat"], out["lon"] = lat, lon
        if out["home_lat"] is not None:
            out["km_from_home"] = round(_distance_km(out["home_lat"], out["home_lon"], lat, lon), 1)
        src = (attrs.get("source") or "").split(".", 1)[-1]
        geo = sts.get(f"sensor.{src}_geocoded_location", {}).get("state")
        out["address"] = geo if geo and geo not in ("unknown", "unavailable") else reverse_geocode(lat, lon)
    return out


def place_text(settings, where):
    home = settings["smart"].get("home")
    if not home and where.get("home_lat") is not None:
        home = reverse_geocode(where["home_lat"], where["home_lon"]) or \
            f"координаты {where['home_lat']:.4f}, {where['home_lon']:.4f}"
    lines = [f"Дом: {home or 'неизвестно — спроси'}."]
    if where.get("who"):
        if where.get("at_home"):
            lines.append(f"Спрашивает {where['who']}, сейчас дома.")
        elif where.get("lat") is not None:
            lines.append(f"Спрашивает {where['who']}, сейчас НЕ дома: {where.get('address') or ''} "
                         f"(координаты {where['lat']:.4f}, {where['lon']:.4f}, ~{where.get('km_from_home', '?')} км от дома).")
        else:
            lines.append(f"Спрашивает {where['who']}, где он сейчас — неизвестно.")
    else:
        lines.append("Кто спрашивает — неизвестно (домашняя колонка) — считай, что из дома.")
    return " ".join(lines)


def asker_phones(user_id):
    """The phone of whoever asked (so Yana's sushi links don't wake the other phone); None — the default list."""
    if not user_id:
        return None
    person = next((s for s in states() if s["entity_id"].startswith("person.")
                   and s["attributes"].get("user_id") == user_id), None)
    trackers = (person or {}).get("attributes", {}).get("device_trackers") or []
    phones = {p["id"] for p in entities()["phones"]}
    mine = [f"mobile_app_{t.split('.', 1)[1]}" for t in trackers if f"mobile_app_{t.split('.', 1)[1]}" in phones]
    return mine or None


def think(task, context="", send_links=None, user_id=None):
    need_ha()
    settings = get_settings()
    entity = smart_ai_entity()
    now = datetime.datetime.now()
    try:
        where = whereabouts(user_id)
    except Exception as exc:  # pylint: disable=broad-except
        log.info("whereabouts: %s", exc)
        where = {}
    prompt = THINK_PROMPT.format(place=place_text(settings, where), avoid=settings["smart"].get("avoid") or "нет",
                                 prefer=settings["smart"].get("prefer") or "любые", now=f"{DAY_NAMES[now.weekday()]} {now:%d.%m.%Y %H:%M}", task=task,
                                 context=context or "ничего")
    started = time.time()
    raw = generate(entity, "jarvis think", prompt, timeout=280)
    data = parse_json(raw) or {"say": str(raw or "")[:500], "details": "", "links": []}
    links = [l for l in (data.get("links") or []) if isinstance(l, dict) and str(l.get("url", "")).startswith("http")]
    send = settings["smart"].get("send_links", True) if send_links is None else send_links
    sent = []
    if links and send:
        phones = asker_phones(user_id)
        sent = push("Джарвис нашёл", (data.get("details") or data.get("say") or "")[:900], links, phones)
    add_history("think", task[:80], data.get("details") or data.get("say") or "", links)
    log.info("think: %.0fs via %s, %d links", time.time() - started, entity, len(links))
    return {"say": data.get("say"), "question": data.get("question") or "", "details": data.get("details"),
            "links": links, "links_sent_to_phone": bool(sent),
            "note": "Ссылки отправлены на телефон — заказ и оплату семья подтверждает сама." if sent else ""}


# --------------------------------------------------------------------------
# Jarvis bridge
# --------------------------------------------------------------------------

def jarvis_action(action, data):
    if action == "think":
        return think(data.get("task") or "", data.get("context") or "", data.get("send_links"), data.get("user_id"))
    if action == "todo":
        facts = collect({**DEFAULT_SETTINGS["briefing"]["parts"], "weather": False})
        return {"facts": facts, "hint": "ответь коротко: что сделать сегодня и на этой неделе; пустое пропусти"}
    if action == "briefing":
        if data.get("send"):
            return run_briefing(force_voice=True)
        facts = collect(get_settings()["briefing"]["parts"])
        return {"text": compose_briefing(facts)}
    if action == "say":
        res = speak(data.get("message") or "", force=str(data.get("force")).lower() in ("true", "1"))
        return {"result": res, "hint": "ok — сказал на колонке; иначе объясни причину"}
    if action == "settings":
        return get_settings()
    if action == "dictionary":
        word = _norm_word(data.get("slovo") or data.get("word") or "")
        meaning = str(data.get("znachenie") or data.get("meaning") or "").strip()
        remove = str(data.get("ubrat")).lower() in ("true", "1")
        if not word or (not meaning and not remove):
            found = [x for x in dictionary() if not word or _norm_word(x["word"]) == word]
            return {"words": [f"{x['word']} — {x['meaning']}" for x in found],
                    "hint": "это просмотр словаря, ничего не изменено"}
        items = dictionary_set(word, "" if remove else meaning, source="voice")
        return {"ok": True, "removed": remove, "count": len(items),
                "hint": "скажи коротко: «Убрал из словаря»" if remove else "скажи коротко: «Записал в словарь»"}
    if action == "tv":
        return TV_SCREEN.show(data.get("chto") or data.get("kind"), data.get("zagolovok") or "", data.get("tekst") or "",
                              data.get("zapros") or "", data.get("kamera") or "",
                              dry=str(data.get("dry")).lower() in ("true", "1"))
    return {"error": f"неизвестное действие {action}"}


# Phone notifications mirrored to the TV as a pop-up, by level:
# all — everything; important — critical and time-sensitive; critical — alarms only; off.
TV_LEVELS = {"all": 0, "important": 1, "critical": 2}
_tv_seen = {}


def tv_mirror(data):
    if data.get("domain") != "notify" or not str(data.get("service", "")).startswith("mobile_app_"):
        return
    mode = (get_settings().get("tv") or {}).get("notify", "all")
    if mode not in TV_LEVELS:
        return
    sd = data.get("service_data") or {}
    message = str(sd.get("message") or "").strip()
    if not message or message.startswith(("clear_notification", "request_location_update", "command_")):
        return
    push_opts = ((sd.get("data") or {}).get("push") or {})
    level = str(push_opts.get("interruption-level") or "").lower()
    rank = 2 if level == "critical" else 1 if level == "time-sensitive" else 0
    if rank < TV_LEVELS[mode]:
        return
    now = time.time()
    for key, ts in list(_tv_seen.items()):
        if now - ts > 30:
            _tv_seen.pop(key, None)
    if message in _tv_seen:  # the same text to several phones: show once
        return
    _tv_seen[message] = now
    try:
        tv = TV_SCREEN.player()
        if CORE.rest("GET", f"/states/{tv}").get("state") in ("off", "unavailable", "unknown", None):
            return  # never wake the TV for a notification
        services = HA.request({"type": "get_services"}).get("notify", {})
        target = next((n for n in services if n.startswith("lg_webos")), None)
        if not target:
            return
        title = str(sd.get("title") or "").strip()
        text = (title + ": " if title and title not in message else "") + message
        HA.call_service("notify", target, {"message": text[:220]})
    except Exception as exc:  # pylint: disable=broad-except
        log.info("tv mirror: %s", exc)


def on_event(event_type, data):
    if event_type == "call_service":
        if data.get("domain") == "notify":
            tv_mirror(data)
        return
    if event_type == "jarvis_button":
        threading.Thread(target=on_button, args=(data,), daemon=True).start()
        return
    if event_type in ("jarvis_food_response", "jarvis_checks_response"):
        slot = _waiters.get(data.get("request_id"))
        if slot:
            slot["result"] = data.get("result")
            slot["event"].set()
        return
    if event_type != "jarvis_request":
        return
    time.sleep(0.15)  # let the calling script reach its wait_for_trigger
    try:
        result = jarvis_action(data.get("action"), data)
    except Exception as exc:  # pylint: disable=broad-except
        log.exception("jarvis action failed")
        result = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        HA.fire_event("jarvis_response", {"request_id": data.get("request_id"), "result": result})
    except Exception:  # pylint: disable=broad-except
        log.exception("could not answer Jarvis")


# --------------------------------------------------------------------------
# Voice clips for the satellites ("Слушаю." after the wake word)
# --------------------------------------------------------------------------
# Saved to /config/www/jarvis/voice/, which Home Assistant serves without a login at
# http://<ha>:8123/local/jarvis/voice/<name>.mp3, so satellites can fetch them.

VOICE_DIR = os.path.join(CONFIG_ROOT, "www", "jarvis", "voice")


def _pipeline_voice():
    """TTS engine and voice of the preferred Assist pipeline, so clips sound like Jarvis's answers."""
    try:
        res = HA.request({"type": "assist_pipeline/pipeline/list"})
        pid = res.get("preferred_pipeline")
        for p in res.get("pipelines", []):
            if p.get("id") == pid:
                return p.get("tts_engine"), p.get("tts_voice"), p.get("tts_language") or "ru"
    except Exception as exc:  # pylint: disable=broad-except
        log.warning("pipeline voice: %s", exc)
    return None, None, "ru"


def make_voice_clip(name, text):
    engine, voice, lang = _pipeline_voice()
    engine = engine or get_settings()["voice"].get("tts") or next((t["id"] for t in entities()["tts"]), None)
    if not engine:
        raise RuntimeError("нет движка озвучки")
    query = {"message": text, "language": lang}
    if voice:
        query["voice"] = voice
    res = HA.request({"type": "media_source/resolve_media",
                      "media_content_id": f"media-source://tts/{engine}?" + urllib.parse.urlencode(query)}, timeout=60)
    url = res["url"]
    data, errors = None, []
    token = getattr(HA, "token", "") or os.environ.get("SUPERVISOR_TOKEN", "")
    for base, headers in (("http://homeassistant:8123", {}), ("http://supervisor/core", {"Authorization": f"Bearer {token}"})):
        try:
            with urllib.request.urlopen(urllib.request.Request(base + url, headers=headers), timeout=60) as resp:  # noqa: S310
                data = resp.read()
                break
        except Exception as exc:  # pylint: disable=broad-except
            errors.append(f"{base}: {exc}")
    if data is None:
        raise RuntimeError("; ".join(errors))
    if len(data) < 500:
        raise RuntimeError("озвучка пустая")
    os.makedirs(VOICE_DIR, exist_ok=True)
    ext = os.path.splitext(urllib.parse.urlparse(url).path)[1] or ".mp3"
    target = os.path.join(VOICE_DIR, name + ext)
    with open(target + ".tmp", "wb") as fh:
        fh.write(data)
    os.replace(target + ".tmp", target)
    with open(os.path.join(VOICE_DIR, name + ".txt"), "w", encoding="utf-8") as fh:
        fh.write(text)
    log.info("voice clip %s: %s (%d bytes)", name, text, len(data))
    return "/local/jarvis/voice/" + name + ext


def _safe(fn):
    try:
        fn()
    except Exception as exc:  # pylint: disable=broad-except
        log.warning("%s: %s", getattr(fn, "__name__", "task"), exc)


def ensure_voice_clips(force=False):
    """Phrases Jarvis says after the wake word: several, separated by | in settings; one is picked at random."""
    raw = get_settings()["voice"].get("listen_phrase") or ""
    phrases = [p.strip() for p in re.split(r"[|\n]", raw) if p.strip()] or ["Слушаю."]
    phrases = phrases[:8]
    names, changed = [], False
    for i, text in enumerate(phrases, 1):
        name = f"listen_{i}"
        try:
            with open(os.path.join(VOICE_DIR, name + ".txt"), encoding="utf-8") as fh:
                same = fh.read() == text
        except OSError:
            same = False
        if force or not same or not os.path.exists(os.path.join(VOICE_DIR, name + ".mp3")):
            make_voice_clip(name, text)
            changed = True
        names.append(name + ".mp3")
    os.makedirs(VOICE_DIR, exist_ok=True)
    with open(os.path.join(VOICE_DIR, "list.txt"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(names) + "\n")
    # The satellite reads this to choose: a spoken reply after the wake word, or just a short signal.
    # Line 2 changes whenever the clips are re-made, so the satellite fetches them at once.
    mode_path = os.path.join(VOICE_DIR, "mode.txt")
    stamp = ""
    try:
        with open(mode_path, encoding="utf-8") as fh:
            stamp = (fh.read().splitlines() + ["", ""])[1]
    except OSError:
        pass
    if changed or not stamp:
        stamp = str(int(time.time()))
    with open(mode_path, "w", encoding="utf-8") as fh:
        fh.write(("voice" if get_settings()["voice"].get("listen_reply", True) else "beep") + "\n" + stamp + "\n")
    return ["/local/jarvis/voice/" + n for n in names]


# --------------------------------------------------------------------------
# Avatar for notifications and the scheduler
# --------------------------------------------------------------------------

def install_avatar():
    """Copy Jarvis's photo to /config/www so notifications can show it (/local/jarvis/avatar.jpg)."""
    try:
        target = os.path.join(CONFIG_ROOT, "www", "jarvis", "avatar.jpg")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(os.path.join(STATIC, "avatar.jpg"), "rb") as src, open(target, "wb") as dst:
            dst.write(src.read())
    except OSError as exc:
        log.warning("avatar copy: %s", exc)
    _state["avatar_ok"] = check_avatar()
    write_shared()


def check_avatar():
    errors = []
    for base in ("http://homeassistant:8123", "http://homeassistant", "http://172.30.32.1", "https://homeassistant:8123"):
        try:
            import ssl  # pylint: disable=import-outside-toplevel
            ctx = ssl._create_unverified_context() if base.startswith("https") else None  # noqa: S323
            with urllib.request.urlopen(base + AVATAR_LOCAL, timeout=5, context=ctx) as resp:  # noqa: S310
                if resp.status == 200:
                    _state["avatar_error"] = ""
                    return True
        except Exception as exc:  # pylint: disable=broad-except
            errors.append(f"{base}: {exc}")
    _state["avatar_error"] = "; ".join(errors)
    log.info("avatar check: %s", _state["avatar_error"])
    return False


def due(job_key, hhmm, today, now):
    start = _minutes(hhmm)
    if start is None:
        return False
    cur = now.hour * 60 + now.minute
    return meta().get(job_key) != today.isoformat() and start <= cur < start + 120


# --------------------------------------------------------------------------
# Fallback when ElevenLabs stops working (out of credits, key revoked...)
# --------------------------------------------------------------------------

FALLBACK_CODES = ("stt-stream-failed", "tts-failed")
FALLBACK_WORDS = re.compile(r"quota|credit|payment|insufficient|unauthori|401|402|429|limit", re.I)


def _pick(kind, chosen):
    if chosen:
        return chosen
    return next((e["id"] for e in entities()[kind] if "elevenlabs" not in e["id"]), None)


def fallback_on(reason="", notify=True):
    """Move the voice pipeline to the backup engines and remember the originals."""
    pipe = CORE.pipeline() or {}
    fb = get_settings()["fallback"]
    stt_main, tts_main = pipe.get("stt_engine") or "", pipe.get("tts_engine") or ""
    stt = _pick("stt", fb.get("stt")) if "elevenlabs" in stt_main else None
    tts = _pick("tts", fb.get("tts")) if "elevenlabs" in tts_main else None
    if not stt and not tts:
        return {"ok": False, "error": "основной вариант уже не ElevenLabs"}
    meta_set("fallback_active", {"stt_engine": stt_main, "tts_engine": tts_main, "tts_voice": pipe.get("tts_voice"),
                                 "since": time.time(), "reason": reason})
    meta_set("fallback_probe", time.time())
    CORE.set_engines(stt=stt, tts=tts, voice=None)
    if notify:
            push("Джарвис: запасной голос",
             "ElevenLabs не отвечает" + (f" ({reason[:80]})" if reason else "") +
             ". Переключился на запасное распознавание и голос. Пополните ElevenLabs — верну основной сам.")
    return {"ok": True}


def fallback_off(notify=True):
    active = meta().get("fallback_active")
    if not active:
        return {"ok": False, "error": "запасной вариант не включён"}
    CORE.set_engines(stt=active["stt_engine"], tts=active["tts_engine"], voice=active.get("tts_voice"))
    meta_set("fallback_active", None)
    if notify:
        push("Джарвис", "ElevenLabs снова работает — вернул основной голос и распознавание.")
    return {"ok": True}


def fallback_tick():
    m = meta()
    active = m.get("fallback_active")
    if active:
        # Every 3 hours try ElevenLabs with a tiny phrase (a few characters of credit)
        if time.time() - (m.get("fallback_probe") or 0) > 3 * 3600:
            meta_set("fallback_probe", time.time())
            if CORE.tts_ok(active["tts_engine"]):
                fallback_off()
        return
    if not get_settings()["fallback"].get("enabled"):
        return
    since = m.get("fallback_seen") or time.time() - 600
    errors = CORE.pipeline_errors(since)
    meta_set("fallback_seen", time.time())
    bad = [e for e in errors if e[1] in FALLBACK_CODES or FALLBACK_WORDS.search(e[2])]
    if not bad:
        return
    pipe = CORE.pipeline() or {}
    tts_main = pipe.get("tts_engine") or ""
    # A one-off network hiccup is not a reason to switch: confirm ElevenLabs really fails
    if "elevenlabs" in tts_main and CORE.tts_ok(tts_main):
        log.info("fallback: errors %s, but ElevenLabs answers; staying", bad)
        return
    fallback_on(bad[-1][2] or bad[-1][1])


def scheduler():
    time.sleep(20)
    checked = 0
    while True:
        try:
            if HA is not None and HA.connected.is_set():
                if time.time() - checked > 3600:
                    checked = time.time()
                    install_avatar()
                    try:
                        ensure_voice_clips()
                    except Exception as exc:  # pylint: disable=broad-except
                        log.warning("voice clips: %s", exc)
                if time.time() - _state.get("fallback_tick", 0) > 120:
                    _state["fallback_tick"] = time.time()
                    try:
                        publish_notify()
                    except Exception as exc:  # pylint: disable=broad-except
                        log.info("publish notify: %s", exc)
                    try:
                        publish_dictionary()
                        ensure_prompt_dictionary()
                    except Exception as exc:  # pylint: disable=broad-except
                        log.info("dictionary: %s", exc)
                    try:
                        fallback_tick()
                    except Exception as exc:  # pylint: disable=broad-except
                        log.warning("fallback: %s", exc)
                settings = get_settings()
                now = datetime.datetime.now()
                today = now.date()
                brief = settings["briefing"]
                if brief.get("enabled") and today.weekday() in (brief.get("days") or []) and due("sent_briefing", brief.get("time"), today, now):
                    meta_set("sent_briefing", today.isoformat())
                    run_briefing()
                hints = settings["hints"]
                if hints["defrost"].get("enabled") and due("sent_defrost", hints["defrost"].get("time"), today, now):
                    meta_set("sent_defrost", today.isoformat())
                    hint_defrost()
                if hints["expiring"].get("enabled") and due("sent_expiring", hints["expiring"].get("time"), today, now):
                    meta_set("sent_expiring", today.isoformat())
                    hint_expiring()
        except Exception:  # pylint: disable=broad-except
            log.exception("scheduler")
        time.sleep(30)


# --------------------------------------------------------------------------
# Автоохрана: the two automations made in HA (arm when everyone left, disarm when one of us comes)
# --------------------------------------------------------------------------

GUARD = {"stavit": ("automation.avtookhrana_stavit_na_okhranu_kogda_doma_nikogo", "avtookhrana_postavit"),
         "snimaet": ("automation.avtookhrana_snimaet_s_okhrany_kogda_prikhodit_svoi", None)}
GUARD_PANEL = "alarm_control_panel.home_2"
ALARM_RU = {"disarmed": "снята", "armed_away": "на охране", "armed_home": "на охране (дома)", "arming": "ставится",
            "pending": "вход, ждёт кода", "triggered": "ТРЕВОГА", "armed_night": "ночной режим"}


def _guard_cfg():
    return CORE.rest("GET", f"/config/automation/config/{GUARD['stavit'][1]}")


def guard_info():
    need_ha()
    def st(eid):
        try:
            return CORE.rest("GET", f"/states/{eid}")
        except Exception:  # pylint: disable=broad-except
            return {}
    out = {}
    for key, (eid, _) in GUARD.items():
        x = st(eid)
        out[key] = {"on": x.get("state") == "on", "exists": bool(x), "last": (x.get("attributes") or {}).get("last_triggered")}
    panel = st(GUARD_PANEL).get("state")
    out["panel"] = ALARM_RU.get(panel, panel or "неизвестно")
    out["home"] = st(PRESENCE_SENSOR).get("state") == "on"
    try:
        trig = next(t for t in _guard_cfg().get("triggers", []) if t.get("id") == "ushli")
        out["minutes"] = int((trig.get("for") or {}).get("minutes", 5))
    except Exception:  # pylint: disable=broad-except
        out["minutes"] = None
    return out


def guard_set(body):
    need_ha()
    for key, (eid, _) in GUARD.items():
        if key in body:
            HA.call_service("automation", "turn_on" if body[key] else "turn_off", None, {"entity_id": eid})
    if body.get("minutes") is not None:
        minutes = max(1, min(int(body["minutes"]), 60))
        cfg = _guard_cfg()
        for t in cfg.get("triggers", []):
            if t.get("id") == "ushli":
                t["for"] = {"minutes": minutes}
        for c in cfg.get("conditions", []):
            if c.get("entity_id") == PRESENCE_SENSOR and c.get("for"):
                c["for"] = {"minutes": minutes}
        CORE.rest("POST", f"/config/automation/config/{GUARD['stavit'][1]}", cfg)
    return guard_info()


# --------------------------------------------------------------------------
# SSH to the satellites: the app keeps its own key; its public half goes once into
# ~/.ssh/authorized_keys on the speaker. Only reachable through ingress (HA admin login).
# --------------------------------------------------------------------------

SSH_DIR = os.path.join(DATA_DIR, "ssh")
SSH_KEY = os.path.join(SSH_DIR, "id_ed25519")
INGRESS_IPS = ("172.30.32.2", "127.0.0.1")


def ssh_key():
    if not os.path.exists(SSH_KEY):
        os.makedirs(SSH_DIR, exist_ok=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "jarvis-app", "-f", SSH_KEY],
                       check=True, capture_output=True, timeout=30)
    with open(SSH_KEY + ".pub", encoding="utf-8") as fh:
        return fh.read().strip()


def ssh_info():
    pub = ssh_key()
    host = get_settings()["ssh"].get("host") or ""
    return {"host": host, "pubkey": pub,
            "install": "mkdir -p ~/.ssh && chmod 700 ~/.ssh && grep -qF " + shlex.quote(pub) +
                       " ~/.ssh/authorized_keys 2>/dev/null || echo " + shlex.quote(pub) +
                       " >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"}


def ssh_run(cmd, host=None, timeout=60, device=None):
    ssh_key()
    if not host and device:
        host = sat_cfg(device).get("ssh")
    host = host or get_settings()["ssh"].get("host")
    if not host or not re.fullmatch(r"[\w.-]+@[\w.-]+", host):
        raise ValueError("адрес вида user@192.168.68.114")
    timeout = max(5, min(int(timeout or 60), 600))
    args = ["ssh", "-i", SSH_KEY, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=" + os.path.join(SSH_DIR, "known_hosts"),
            "-o", "ServerAliveInterval=15", host, cmd]
    started = time.time()
    try:
        res = subprocess.run(args, capture_output=True, timeout=timeout)
        rc, out, err = res.returncode, res.stdout, res.stderr
    except subprocess.TimeoutExpired as exc:
        rc, out, err = -1, exc.stdout or b"", (exc.stderr or b"") + f"\nтаймаут {timeout} с".encode()
    cut = lambda b: b.decode("utf-8", "replace")[-60000:]
    log.info("ssh %s rc=%s %.1fs: %.80s", host, rc, time.time() - started, cmd)
    return {"rc": rc, "stdout": cut(out), "stderr": cut(err), "seconds": round(time.time() - started, 1)}


# --------------------------------------------------------------------------
# Watches: the salon speaker hears Apple Watches over Bluetooth (Theengs Gateway with each watch's key).
# Every watch is an MQTT sensor «<name> — сигнал в салоне»; the helper on the speaker does the Bluetooth part,
# and the watch's key never leaves the speaker.
# --------------------------------------------------------------------------

WATCH_HELPER = os.path.join(os.path.dirname(__file__), "watch_helper.py")
WATCH_PREFIX = "jarvis_watch_"
WATCH_SUFFIX = " — сигнал в салоне"
WATCH_DEVICE = {"identifiers": ["jarvis_salon_ble"], "name": "Колонка Салон — Bluetooth",
                "manufacturer": "Theengs", "model": "Theengs Gateway on Pi 4"}
_TRANSLIT = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                     ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "i", "k", "l", "m", "n", "o", "p", "r", "s", "t",
                      "u", "f", "kh", "ts", "ch", "sh", "shch", "", "y", "", "e", "iu", "ia"]))


def _watch_host():
    """The scanner runs on the salon speaker."""
    try:
        for x in sat_list():
            if "salon" in x["satellite"] and x.get("ssh"):
                return x["ssh"]
    except Exception:  # pylint: disable=broad-except
        pass
    return None


def watch_helper(args, timeout=60):
    """Copy the helper to the speaker when it changed, run it with sudo, return its JSON answer."""
    with open(WATCH_HELPER, "rb") as fh:
        code = fh.read()
    digest = hashlib.sha1(code).hexdigest()[:12]
    cmd = ("f=~/.jarvis-watch.py; grep -qx " + digest + " $f.sha 2>/dev/null || { echo " +
           base64.b64encode(code).decode() + " | base64 -d > $f && chmod 700 $f && echo " + digest +
           " > $f.sha; }; sudo -n python3 $f " + args)
    res = ssh_run(cmd, _watch_host(), timeout)
    lines = [x for x in res["stdout"].strip().splitlines() if x.startswith("{")]
    if res["rc"] != 0 or not lines:
        raise RuntimeError("колонка не ответила: " + (res["stderr"].strip().splitlines() or [str(res["rc"])])[-1][:200])
    data = json.loads(lines[-1])
    if data.get("error") and set(data) == {"error"}:
        raise RuntimeError(data["error"])
    return data


def _watch_entities():
    reg = HA.request({"type": "config/entity_registry/list"})
    return [e for e in reg if e.get("platform") == "mqtt" and str(e.get("unique_id") or "").startswith(WATCH_PREFIX)]


def _slug(text):
    s = "".join(_TRANSLIT.get(c, c) for c in (text or "").lower())
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_") or "watch"


def watches_info(with_speaker=True):
    need_ha()
    sts = {s["entity_id"]: s for s in states()}
    meta = get_settings().get("watches") or {}
    watches = []
    for e in _watch_entities():
        st = sts.get(e["entity_id"]) or {}
        name = (e.get("name") or e.get("original_name") or e["entity_id"]).replace(WATCH_SUFFIX, "")
        state = st.get("state")
        heard = state not in (None, "unavailable", "unknown")
        watches.append({"unique_id": e["unique_id"], "entity_id": e["entity_id"], "name": name,
                        "owner": (meta.get(e["unique_id"]) or {}).get("owner", ""),
                        "rssi": int(float(state)) if heard else None, "heard": heard,
                        "changed": st.get("last_changed"), "disabled": bool(e.get("disabled_by"))})
    people = [{"id": s["entity_id"], "name": s["attributes"].get("friendly_name") or s["entity_id"]}
              for s in sts.values() if s["entity_id"].startswith("person.")]
    out = {"watches": watches, "people": sorted(people, key=lambda x: x["name"])}
    if with_speaker:
        try:
            out.update(watch_helper("info", timeout=30))
        except Exception as exc:  # pylint: disable=broad-except
            out["speaker_error"] = str(exc)
    return out


def watch_set(body):
    uid = str(body.get("unique_id") or "")
    if not uid.startswith(WATCH_PREFIX):
        raise ValueError("какие часы?")
    meta = dict(get_settings().get("watches") or {})
    meta[uid] = {**meta.get(uid, {}), "owner": str(body.get("owner") or "")}
    save_settings({"watches": meta})
    return watches_info(with_speaker=False)


def watch_scan(on):
    need_ha()
    return {"scan": watch_helper("scan on" if on else "scan off")}


def _known_watch_topics():
    topics = {}
    devices = {e.get("device_id") for e in _watch_entities() if e.get("device_id")}
    for dev in devices:
        try:
            info = HA.request({"type": "mqtt/device/debug_info", "device_id": dev})
        except Exception:  # pylint: disable=broad-except
            continue
        for ent in info.get("entities", []):
            topic = ((ent.get("discovery_data") or {}).get("payload") or {}).get("state_topic")
            if topic:
                topics[topic] = ent.get("entity_id")
    return topics


def watch_pair(body):
    need_ha()
    action = body.get("action")
    if action == "start":
        return watch_helper("pair start", timeout=40)
    if action == "status":
        return watch_helper("pair status", timeout=30)
    if action == "cancel":
        return watch_helper("pair cancel", timeout=60)
    if action == "code":
        code = re.sub(r"\D", "", str(body.get("code") or ""))
        if not 4 <= len(code) <= 6:
            raise ValueError("код — это цифры с часов")
        return watch_helper("pair code " + code, timeout=30)
    if action != "finish":
        raise ValueError("неизвестный шаг")
    name = str(body.get("name") or "").strip()[:40]
    owner = str(body.get("owner") or "")
    if not name:
        raise ValueError("как назвать часы?")
    res = watch_helper("pair finish", timeout=90)
    if not res.get("ok"):
        raise RuntimeError(res.get("error") or "не получилось")
    topic = "home/TheengsGateway/BTtoMQTT/" + res["id"]
    known = _known_watch_topics()
    if topic in known:
        return {"ok": True, "existing": known[topic], "info": watches_info(with_speaker=False)}
    used = {e["unique_id"] for e in _watch_entities()}
    base = _slug(owner.split(".", 1)[1] if owner.startswith("person.") else name)
    slug, n = base, 2
    while f"{WATCH_PREFIX}{slug}_rssi_salon" in used:
        slug, n = f"{base}_{n}", n + 1
    uid = f"{WATCH_PREFIX}{slug}_rssi_salon"
    cfg = {"name": name + WATCH_SUFFIX, "unique_id": uid, "object_id": f"chasy_{slug}_signal_salon",
           "state_topic": topic, "value_template": "{{ value_json.rssi }}", "unit_of_measurement": "dBm",
           "device_class": "signal_strength", "state_class": "measurement", "expire_after": 90, "icon": "mdi:watch",
           "device": WATCH_DEVICE}
    HA.call_service("mqtt", "publish", {"topic": f"homeassistant/sensor/{uid}/config",
                                        "payload": json.dumps(cfg, ensure_ascii=False), "retain": True})
    meta = dict(get_settings().get("watches") or {})
    meta[uid] = {"owner": owner}
    save_settings({"watches": meta})
    time.sleep(2)
    return {"ok": True, "added": uid, "info": watches_info(with_speaker=False)}


# --------------------------------------------------------------------------
# Per-satellite settings: SSH address, TV in the same room and whether to mute it while listening
# --------------------------------------------------------------------------

TV_MUTE_ID = "dzharvis_glushit_televizor"
TV_MUTE_AUTOMATION = "automation.dzharvis_glushit_televizor_poka_slushaet"
SAT_DEFAULT = {"ssh": "", "tv": "", "tv_mute": False,
               "buttons": {"hook": {"single": "listen", "double": "", "long": ""},
                           "teams": {"single": "stop", "double": "todo", "long": ""}}}


def sat_list():
    """Satellites from HA with their settings. The first time, the old single-speaker settings
    (SSH address, the living-room TV and its mute automation) go to the satellite that has them."""
    need_ha()
    devices = CORE.devices()
    stored = get_settings().get("sats") or {}
    if not stored and devices:
        old_host = get_settings()["ssh"].get("host") or ""
        try:
            muted = CORE.rest("GET", f"/states/{TV_MUTE_AUTOMATION}").get("state") == "on"
        except Exception:  # pylint: disable=broad-except
            muted = False
        first = next((d for d in devices if "salon" in d["satellite"]), devices[0])
        stored = {first["device_id"]: {"ssh": old_host, "tv": "media_player.televizor", "tv_mute": muted}}
        save_settings({"sats": stored})
    return [{**d, **{**SAT_DEFAULT, **stored.get(d["device_id"], {})}} for d in devices]


def sat_cfg(device):
    return {**SAT_DEFAULT, **(get_settings().get("sats") or {}).get(device, {})}


def sat_set(device, body):
    if not device:
        raise ValueError("какая колонка?")
    cfg = sat_cfg(device)
    for key in ("ssh", "tv"):
        if key in body:
            cfg[key] = str(body[key] or "").strip()
    if "tv_mute" in body:
        cfg["tv_mute"] = bool(body["tv_mute"])
    if isinstance(body.get("buttons"), dict):
        btns = {b: dict(g) for b, g in (cfg.get("buttons") or {}).items()}
        for b, g in body["buttons"].items():
            if b in BUTTON_NAMES and isinstance(g, dict):
                btns.setdefault(b, {}).update({k: str(v or "") for k, v in g.items() if k in GESTURE_NAMES})
        cfg["buttons"] = btns
    if cfg["ssh"] and not re.fullmatch(r"[\w.-]+@[\w.-]+", cfg["ssh"]):
        raise ValueError("адрес вида user@192.168.68.114")
    sats = dict(get_settings().get("sats") or {})
    sats[device] = cfg
    save_settings({"sats": sats})
    publish_tv_mute()
    if "buttons" in body or "ssh" in body:
        try:
            publish_buttons(device)
        except Exception as exc:  # pylint: disable=broad-except
            log.warning("buttons: %s", exc)
    return next((x for x in sat_list() if x["device_id"] == device), cfg)


def publish_tv_mute():
    """One automation for every satellite: while it listens, mute the TV of its room, then unmute."""
    tvmap = {x["satellite"]: x["tv"] for x in sat_list() if x["tv_mute"] and x["tv"]}
    cfg = {
        "alias": "Джарвис — глушит телевизор, пока слушает",
        "description": "Создаётся приложением «Джарвис» (Голос → колонка → Телевизор рядом), правьте там. Когда колонка "
                       "начинает слушать, выключает звук телевизора в её комнате и включает обратно через 2 секунды "
                       "после конца разговора. Если звук был выключен заранее, не трогает.",
        "mode": "parallel", "max": 5, "max_exceeded": "silent",
        "triggers": [{"trigger": "state", "entity_id": sorted(tvmap) or ["assist_satellite.none"], "to": "listening"}],
        "variables": {"tvmap": tvmap, "tv": "{{ tvmap.get(trigger.entity_id, '') }}", "sat": "{{ trigger.entity_id }}"},
        "conditions": [{"condition": "template",
                        "value_template": "{{ tv != '' and is_state(tv, 'on') and not is_state_attr(tv, 'is_volume_muted', true) }}"}],
        "actions": [
            {"action": "media_player.volume_mute", "target": {"entity_id": "{{ tv }}"}, "data": {"is_volume_muted": True},
             "continue_on_error": True},
            {"repeat": {"sequence": [{"delay": {"seconds": 1}}],
                        "until": [{"condition": "template", "value_template":
                                   "{{ repeat.index > 300 or (is_state(sat, 'idle') and (now() - states[sat].last_changed).total_seconds() >= 2) }}"}]}},
            {"action": "media_player.volume_mute", "target": {"entity_id": "{{ tv }}"}, "data": {"is_volume_muted": False},
             "continue_on_error": True},
        ],
    }
    CORE.rest("POST", f"/config/automation/config/{TV_MUTE_ID}", cfg)
    time.sleep(1)
    HA.call_service("automation", "turn_on" if tvmap else "turn_off", None, {"entity_id": TV_MUTE_AUTOMATION})


def tv_options():
    out = []
    for st in states():
        if st["entity_id"].startswith("media_player.") and (st["attributes"].get("device_class") == "tv"
                                                             or "televizor" in st["entity_id"] or "tv" in st["entity_id"]):
            out.append({"id": st["entity_id"], "name": st["attributes"].get("friendly_name") or st["entity_id"]})
    return out


# --------------------------------------------------------------------------
# Buttons on the speakerphone: jarvis-buttons.py on the satellite reads them and posts every press
# to an HA webhook; the webhook automation fires `jarvis_button`, and the app runs the action.
# listen / stop / mic are done on the satellite itself (fast), the rest here.
# --------------------------------------------------------------------------

BUTTON_NAMES = {"hook": "Поднять трубку", "teams": "Teams"}
GESTURE_NAMES = {"single": "Нажать", "double": "Два раза", "long": "Подержать"}
BUTTONS_WEBHOOK_AUTOMATION = "dzharvis_knopki_kolonok"
BUTTON_ACTIONS = [
    ("", "Ничего"),
    ("listen", "Слушать (без «Джарвис»)"),
    ("stop", "Замолчать, прервать ответ"),
    ("mic", "Микрофон: выключить / включить"),
    ("todo", "Что надо сделать — вслух"),
    ("briefing", "Утренняя сводка — вслух"),
    ("ask:Какая сейчас погода и что обещают на сегодня?", "Погода — вслух"),
    ("ask:Что в списке покупок?", "Список покупок — вслух"),
    ("ask:Который час?", "Сколько времени"),
    ("ask:Всё ли в порядке дома? Коротко.", "Всё ли в порядке дома"),
    ("tv_power", "Телевизор: включить / выключить"),
    ("tv_mute", "Телевизор: звук выкл / вкл"),
    ("ask:", "Спросить Джарвиса… (свой текст)"),
]
_last_press = {}


def button_actions():
    """Fixed actions plus every script and scene, for the action pickers."""
    out = [{"id": a, "name": n} for a, n in BUTTON_ACTIONS]
    for st in sorted(states(), key=lambda x: x["attributes"].get("friendly_name") or x["entity_id"]):
        eid = st["entity_id"]
        if eid.startswith("script.") and not eid.startswith("script.dzharvis_"):
            out.append({"id": "script:" + eid, "name": "Сценарий: " + (st["attributes"].get("friendly_name") or eid)})
        elif eid.startswith("scene."):
            out.append({"id": "scene:" + eid, "name": "Сцена: " + (st["attributes"].get("friendly_name") or eid)})
    return out


def _webhook_id():
    wid = get_settings().get("buttons_webhook")
    if not wid:
        wid = "jarvis_btn_" + uuid.uuid4().hex
        save_settings({"buttons_webhook": wid})
    return wid


def ensure_button_webhook():
    wid = _webhook_id()
    cfg = {"alias": "Джарвис — кнопки колонок",
           "description": "Создаётся приложением «Джарвис». Кнопки на колонках шлют сюда нажатия, отсюда они идут "
                          "в приложение (событие jarvis_button). Что делает каждая кнопка — в приложении: Голос → колонка → Кнопки.",
           "mode": "parallel", "max": 10,
           "triggers": [{"trigger": "webhook", "webhook_id": wid, "allowed_methods": ["POST"], "local_only": True}],
           "actions": [{"event": "jarvis_button", "event_data": {
               "device": "{{ trigger.json.device }}", "button": "{{ trigger.json.button }}",
               "gesture": "{{ trigger.json.gesture }}", "action": "{{ trigger.json.action }}",
               "done": "{{ trigger.json.done }}"}}]}
    CORE.rest("POST", f"/config/automation/config/{BUTTONS_WEBHOOK_AUTOMATION}", cfg)
    return wid


def publish_buttons(device):
    """Write the button map of one satellite to the satellite (the daemon re-reads it on change)."""
    cfg = sat_cfg(device)
    if not cfg.get("ssh"):
        return
    wid = ensure_button_webhook()
    data = {"webhook": f"{TV_SCREEN.base_url()}/api/webhook/{wid}", "device": device,
            "map": {b: {g: (a if a in ("listen", "stop", "mic") else (a or "")) for g, a in gs.items()}
                    for b, gs in (cfg.get("buttons") or {}).items()}}
    blob = json.dumps(data, ensure_ascii=False)
    user = cfg["ssh"].split("@", 1)[0]
    res = ssh_run(f"printf %s {shlex.quote(blob)} > /home/{user}/.jarvis-buttons.json", timeout=20, device=device)
    if res["rc"] != 0:
        raise RuntimeError(res["stderr"].strip()[-200:])


def _announce(device, text):
    sat = next((x["satellite"] for x in CORE.devices() if x["device_id"] == device), None)
    if not sat or not text:
        return
    HA.call_service("assist_satellite", "announce", {"message": text[:900]}, {"entity_id": sat}, timeout=120)


def _ask_jarvis(text):
    agent = (CORE.pipeline() or {}).get("conversation_engine") or "conversation.claude_conversation"
    res = HA.call_service("conversation", "process", {"agent_id": agent, "text": text}, return_response=True, timeout=120) or {}
    return (((res.get("response") or {}).get("speech") or {}).get("plain") or {}).get("speech", "")


def run_button_action(device, action):
    cfg = sat_cfg(device)
    tv = cfg.get("tv")
    if action == "todo":
        facts = collect({**DEFAULT_SETTINGS["briefing"]["parts"], "weather": False})
        _announce(device, _ask_jarvis("Служебное сообщение от кнопки на колонке. Коротко скажи вслух, что семье надо "
                                      "сделать сегодня и на этой неделе, по этим данным, пустое пропусти, без вопроса в конце: "
                                      + json.dumps(facts, ensure_ascii=False)[:6000]))
    elif action == "briefing":
        _announce(device, compose_briefing(collect(get_settings()["briefing"]["parts"])))
    elif action.startswith("ask:") and action[4:].strip():
        _announce(device, _ask_jarvis(action[4:].strip()))
    elif action == "tv_power" and tv:
        HA.call_service("media_player", "toggle", None, {"entity_id": tv})
    elif action == "tv_mute" and tv:
        muted = (CORE.rest("GET", f"/states/{tv}").get("attributes") or {}).get("is_volume_muted")
        HA.call_service("media_player", "volume_mute", {"is_volume_muted": not muted}, {"entity_id": tv})
    elif action.startswith("script:"):
        HA.call_service("script", "turn_on", None, {"entity_id": action[7:]})
    elif action.startswith("scene:"):
        HA.call_service("scene", "turn_on", None, {"entity_id": action[6:]})


def on_button(data):
    device = data.get("device") or ""
    _last_press[device] = {"button": data.get("button"), "gesture": data.get("gesture"), "action": data.get("action"),
                           "at": datetime.datetime.now().isoformat(timespec="seconds")}
    action = data.get("action") or ""
    if str(data.get("done")).lower() in ("true", "1") or action in ("", "listen", "stop", "mic"):
        return
    try:
        run_button_action(device, action)
    except Exception:  # pylint: disable=broad-except
        log.exception("button action %s", action)


# --------------------------------------------------------------------------
# Speaker timing: pause before the follow-up beep, the beep itself, end-of-speech detection
# --------------------------------------------------------------------------

TIMING_CONF = "/etc/systemd/system/linux-voice-assistant.service.d/timing.conf"
TIMING_DEFAULTS = {"delay": 1.5, "beep": True}  # what the Jarvis patch of LVA uses when nothing is set


def _vad_entity(device):
    for x in CORE.satellites():
        if x["device_id"] == device and x["domain"] == "select" and set(x.get("options") or []) >= {"default", "relaxed"}:
            return x["entity_id"]
    return None


def timing_info(device):
    res = ssh_run("systemctl show linux-voice-assistant -p Environment --value", timeout=15, device=device)
    if res["rc"] != 0:
        raise RuntimeError("колонка не отвечает: " + (res["stderr"].strip().splitlines() or ["?"])[-1])
    env = dict(x.split("=", 1) for x in shlex.split(res["stdout"]) if "=" in x)
    out = {"delay": float(env.get("CONTINUE_CONVERSATION_DELAY", TIMING_DEFAULTS["delay"])),
           "beep": env.get("ENABLE_CONTINUE_CONVERSATION_SOUND", "1") != "0"}
    try:
        vad = CORE.rest("GET", f"/states/{_vad_entity(device)}")
        out["vad"] = vad.get("state")
        out["vad_options"] = (vad.get("attributes") or {}).get("options") or []
    except Exception:  # pylint: disable=broad-except
        out["vad"], out["vad_options"] = None, []
    return out


def timing_set(device, body):
    need_ha()
    if "vad" in body and body["vad"]:
        HA.call_service("select", "select_option", {"option": body["vad"]}, {"entity_id": _vad_entity(device)})
    if "delay" in body or "beep" in body:
        cur = timing_info(device)
        delay = round(max(0.0, min(float(body.get("delay", cur["delay"])), 5.0)), 2)
        beep = bool(body.get("beep", cur["beep"]))
        conf = ("[Service]\n# Задаётся из приложения «Джарвис» → Голос → Паузы колонки\n"
                f"Environment=CONTINUE_CONVERSATION_DELAY={delay}\n"
                f"Environment=ENABLE_CONTINUE_CONVERSATION_SOUND={1 if beep else 0}\n")
        cmd = (f"printf %s {shlex.quote(conf)} | sudo tee {TIMING_CONF} >/dev/null && sudo systemctl daemon-reload "
               "&& sudo systemctl restart linux-voice-assistant && sleep 3 && systemctl is-active linux-voice-assistant")
        res = ssh_run(cmd, timeout=60, device=device)
        if res["rc"] != 0:
            raise RuntimeError("не сохранилось на колонке: " + (res["stderr"].strip() or res["stdout"].strip())[-200:])
    return timing_info(device)


# --------------------------------------------------------------------------
# HTTP (ingress UI)
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "Jarvis/0.1"

    def log_message(self, fmt, *args):
        log.debug(fmt, *args)

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw or b"{}")

    def do_GET(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                with open(os.path.join(STATIC, "index.html"), "rb") as fh:
                    return self._send(200, fh.read(), "text/html; charset=utf-8")
            if path in ("/avatar.jpg", "/avatar_round.png"):
                with open(os.path.join(STATIC, path.lstrip("/")), "rb") as fh:
                    return self._send(200, fh.read(), "image/jpeg" if path.endswith("jpg") else "image/png")
            if path == "/api/settings":
                return self._send(200, get_settings())
            if path == "/api/options":
                return self._send(200, entities())
            if path == "/api/status":
                sts = states()
                smart = smart_ai_entity(sts)
                return self._send(200, {"avatar_ok": _state.get("avatar_ok"), "avatar_error": _state.get("avatar_error"),
                                        "www": os.path.exists(os.path.join(CONFIG_ROOT, "www", "jarvis", "avatar.jpg")), "smart": smart,
                                        "smart_ok": smart != plain_ai_entity(sts), "plain": plain_ai_entity(sts),
                                        "quiet": quiet_now(), "last": _state["last"], "sent": meta()})
            if path == "/api/history":
                return self._send(200, history())
            if path == "/api/dictionary":
                return self._send(200, dictionary())
            if path == "/api/ssh":
                return self._send(200, ssh_info())
            if path == "/api/guard":
                return self._send(200, guard_info())
            if path == "/api/watches":
                return self._send(200, watches_info())
            if path == "/api/sats":
                return self._send(200, {"sats": sat_list(), "tvs": tv_options(), "actions": button_actions(),
                                        "buttons": BUTTON_NAMES, "gestures": GESTURE_NAMES, "last_press": _last_press})
            if path == "/api/core":
                need_ha()
                return self._send(200, CORE.overview())
            return self._send(404, {"error": "not found"})
        except Exception as exc:  # pylint: disable=broad-except
            log.exception("GET %s", path)
            return self._send(500, {"error": str(exc)})

    def do_POST(self):  # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        try:
            body = self._body()
            if path == "/api/settings":
                saved = save_settings(body)
                threading.Thread(target=lambda: _safe(ensure_voice_clips), daemon=True).start()
                return self._send(200, saved)
            if path == "/api/guard":
                return self._send(200, guard_set(body))
            if path == "/api/watches":
                return self._send(200, watch_set(body))
            if path == "/api/watches/scan":
                return self._send(200, watch_scan(bool(body.get("on"))))
            if path == "/api/watches/pair":
                return self._send(200, watch_pair(body))
            if path == "/api/timing":
                if body.get("read"):
                    return self._send(200, timing_info(body.get("device")))
                return self._send(200, timing_set(body.get("device"), body))
            if path == "/api/sats":
                return self._send(200, sat_set(body.get("device"), body))
            if path == "/api/ssh/run":
                if self.client_address[0] not in INGRESS_IPS:
                    return self._send(403, {"error": "только через Home Assistant"})
                return self._send(200, ssh_run(body.get("cmd") or "true", body.get("host"), body.get("timeout"), body.get("device")))
            if path == "/api/dictionary":
                return self._send(200, dictionary_set(body.get("word"), body.get("meaning")))
            if path == "/api/voice/clips":
                return self._send(200, {"listen": ensure_voice_clips(force=True)})
            if path == "/api/test/briefing":
                return self._send(200, run_briefing(body.get("channels"), force_voice=True))
            if path == "/api/test/voice":
                return self._send(200, {"result": speak(body.get("text") or "Добрый вечер. Джарвис на связи.", force=True)})
            if path == "/api/test/push":
                return self._send(200, {"sent": push("Джарвис", body.get("text") or "Проверка связи. Всё работает.")})
            if path == "/api/test/hints":
                return self._send(200, {"defrost": hint_defrost(dry=True), "expiring": hint_expiring(dry=True)})
            if path == "/api/think":
                return self._send(200, think(body.get("task") or "", body.get("context") or "", body.get("send_links"),
                                             body.get("user_id")))
            if path == "/api/avatar/check":
                install_avatar()
                return self._send(200, {"ok": _state["avatar_ok"], "error": _state.get("avatar_error")})
            if path == "/api/where":
                where = whereabouts(body.get("user_id"))
                return self._send(200, {"where": where, "text": place_text(get_settings(), where)})
            if path.startswith("/api/core/"):
                need_ha()
                if path == "/api/core/fallback":
                    if body.get("on") is True:
                        return self._send(200, fallback_on("включено вручную", notify=False))
                    if body.get("on") is False:
                        return self._send(200, fallback_off(notify=False))
                    return self._send(200, {"active": meta().get("fallback_active")})
                if path == "/api/core/stt":
                    return self._send(200, CORE.set_stt(body.get("engine")))
                if path == "/api/core/entity":
                    return self._send(200, CORE.set_entity(body.get("entity_id"), body.get("value")))
                if path == "/api/core/flow/start":
                    return self._send(200, CORE.flow_start(body.get("kind")))
                if path == "/api/core/flow/step":
                    return self._send(200, CORE.flow_step(body.get("flow_id"), body.get("data")))
                if path == "/api/core/preview":
                    data, ctype = CORE.preview(body.get("voice"), body.get("model"), body.get("text"))
                    return self._send(200, data, ctype)
                if path == "/api/core/voice/sync":
                    return self._send(200, {"voice": CORE.sync_pipeline_voice()})
                if path == "/api/core/prompt/replace":
                    return self._send(200, CORE.prompt_replace(body.get("old") or "", body.get("new") or ""))
                if path == "/api/core/flow/abort":
                    return self._send(200, CORE.flow_abort(body.get("flow_id")))
            if path == "/api/history/clear":
                _write_json(os.path.join(DATA_DIR, "history.json"), [])
                return self._send(200, {"ok": True})
            return self._send(404, {"error": "not found"})
        except Exception as exc:  # pylint: disable=broad-except
            log.exception("POST %s", path)
            return self._send(500, {"error": str(exc)})


def main():
    global HA, CORE, TV_SCREEN  # pylint: disable=global-statement
    os.makedirs(DATA_DIR, exist_ok=True)
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        try:
            with open("/run/s6/container_environment/SUPERVISOR_TOKEN", encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError:
            token = None
    if token:
        HA = HAClient(token, on_event=on_event,
                      event_type=["jarvis_request", "jarvis_food_response", "jarvis_checks_response", "call_service", "jarvis_button"])
        CORE = Core(HA, on_voice_change=lambda: threading.Thread(
            target=lambda: _safe(lambda: ensure_voice_clips(force=True)), daemon=True).start())
        TV_SCREEN = TV(HA, CONFIG_ROOT, MEDIA_ROOT, ask_app, get_settings)
        threading.Thread(target=HA.run_forever, daemon=True).start()
        threading.Thread(target=scheduler, daemon=True).start()
    else:
        log.warning("No SUPERVISOR_TOKEN: Jarvis is offline")
    try:
        write_shared()
    except OSError as exc:
        log.warning("shared: %s", exc)
    log.info("Jarvis on port %d", PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
