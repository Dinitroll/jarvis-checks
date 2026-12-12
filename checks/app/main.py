"""Чеки — Home Assistant app: receipts, bills, warranties and medical papers.

Standard library only. Runs behind HA ingress; talks to HA over the Supervisor
WebSocket (AI task for recognition, notifications, Jarvis voice bridge).
"""

import csv
import datetime
import hashlib
import io
import json
import logging
import os
import re
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ha import HAClient
from reader import Reader, add_months, to_float, iso_date
from store import Store, KINDS, CATEGORIES, BILL_TYPES, DOC_TYPES

os.environ.setdefault("TZ", "Asia/Jerusalem")
time.tzset()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("checks")

DATA_DIR = os.environ.get("DATA_DIR", "/data")
MEDIA_ROOT = os.environ.get("MEDIA_DIR", "/media")
FILES = os.path.join(MEDIA_ROOT, "jarvis_checks")
PORT = int(os.environ.get("PORT", "8098"))
STATIC = os.path.join(os.path.dirname(__file__), "static")

STORE = None
HA = None
READER = None
TOKEN = None

DEFAULT_SETTINGS = {"food_forward": True, "warranty_days_before": 30, "notify": True}


def get_settings():
    return {**DEFAULT_SETTINGS, **(STORE.meta_get("settings", {}) or {})}


def now_iso():
    return datetime.datetime.now().isoformat(timespec="seconds")


def ai_task_entity():
    entity = os.environ.get("AI_TASK_ENTITY")
    if entity:
        return entity
    states = HA.request({"type": "get_states"})
    ids = sorted(st["entity_id"] for st in states
                 if st["entity_id"].startswith("ai_task.") and st["state"] != "unavailable")
    smart = set(jarvis_shared().get("smart_entities") or ["ai_task.dzharvis_dumaet"])
    entity = ([e for e in ids if e not in smart] or ids or [None])[0]
    if not entity:
        raise RuntimeError("в Home Assistant нет ИИ-задач (AI Task) — добавь её в интеграции Anthropic")
    return entity


def jarvis_shared():
    """Settings the «Джарвис» app shares with the other apps (avatar for notifications etc.)."""
    try:
        with open(os.path.join(MEDIA_ROOT, "jarvis", "shared.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def need_ha():
    if HA is None or not HA.connected.is_set():
        raise RuntimeError("нет связи с Home Assistant")


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------

def save_file(content, ext, when=None):
    when = when or datetime.date.today()
    folder = os.path.join(FILES, f"{when:%Y}", f"{when:%m}")
    os.makedirs(folder, exist_ok=True)
    name = f"{datetime.datetime.now():%Y%m%d-%H%M%S}-{hashlib.sha1(content).hexdigest()[:6]}.{ext}"
    path = os.path.join(folder, name)
    with open(path, "wb") as fh:
        fh.write(content)
    return os.path.relpath(path, MEDIA_ROOT)  # jarvis_checks/2026/12/....jpg


MIME = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "pdf": "application/pdf",
        "webp": "image/webp", "heic": "image/heic", "txt": "text/plain; charset=utf-8",
        "json": "application/json", "html": "text/html; charset=utf-8"}


def attachment_for(rel):
    ext = rel.rsplit(".", 1)[-1].lower()
    return {"media_content_id": "media-source://media_source/local/" + rel, "media_content_type": MIME.get(ext, "image/jpeg")}


def ext_for(content, content_type="", filename=""):
    if content[:4] == b"%PDF" or "pdf" in content_type:
        return "pdf"
    if content[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if content[:3] == b"\xff\xd8\xff":
        return "jpg"
    if content[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1"):
        return "heic"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "webp"
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "").lower()
    return ext if ext in MIME else "jpg"


# --------------------------------------------------------------------------
# Import
# --------------------------------------------------------------------------

def import_file(content, content_type="", filename="", source="загрузка", source_ref=None):
    need_ha()
    digest = hashlib.sha256(content).hexdigest()
    dup = STORE.find_duplicate(file_hash=digest)
    if dup:
        return {"duplicate": True, "doc": STORE.get(dup)}
    ext = ext_for(content, content_type, filename)
    if ext == "heic":
        raise ValueError("формат HEIC не читается — пришли как JPEG (на iPhone: Настройки → Камера → Форматы → Наиболее совместимый)")
    rel = save_file(content, ext)
    parsed = READER.recognize(attachment=attachment_for(rel))
    return save_parsed(parsed, rel, digest, source, source_ref)


def import_link(url, source="ссылка"):
    need_ha()
    dup = next((d for d in STORE.list(limit=2000)[0] if d.get("source_ref") == url.strip()), None)
    if dup:
        return {"duplicate": True, "doc": STORE.get(dup["id"])}
    parsed, original, ext = READER.from_link(url)
    digest = hashlib.sha256(original).hexdigest()
    found = STORE.find_duplicate(file_hash=digest)
    if found:
        return {"duplicate": True, "doc": STORE.get(found)}
    rel = save_file(original, ext)
    if parsed is None:  # a PDF or a picture behind the link
        parsed = READER.recognize(attachment=attachment_for(rel))
    return save_parsed(parsed, rel, digest, source, url.strip())


def import_text(text, source, source_ref=None):
    need_ha()
    digest = hashlib.sha256(text.encode()).hexdigest()
    found = STORE.find_duplicate(file_hash=digest)
    if found:
        return {"duplicate": True, "doc": STORE.get(found)}
    rel = save_file(text.encode(), "txt")
    parsed = READER.recognize(text=text)
    return save_parsed(parsed, rel, digest, source, source_ref)


def _digits(v):
    return re.sub(r"\D", "", str(v or ""))


def match_payment(pay):
    """Find the open document or bill a payment confirmation belongs to."""
    ref, amount = _digits(pay.get("ref")), to_float(pay.get("amount"))
    best, score = None, 0
    for d in STORE.open_items():
        sc = 0
        if ref and len(ref) >= 4 and _digits(d.get("ref_number")) and (ref in _digits(d["ref_number"]) or _digits(d["ref_number"]) in ref):
            sc += 3
        if amount and d.get("total") and abs(d["total"] - amount) < 0.01:
            sc += 2
        to = (pay.get("paid_to") or "").lower()
        if to and any(w in to for w in re.findall(r"\w{4,}", f"{d.get('vendor') or ''} {d.get('title') or ''}".lower())):
            sc += 1
        if sc > score:
            best, score = d, sc
    return best if score >= 2 else None


def mark_paid(doc_id, rel=None, paid_date=None):
    if rel:
        STORE.add_attachment(doc_id, rel, "payment", "Подтверждение оплаты")
    STORE.update(doc_id, {"status": "paid", "paid_date": paid_date or datetime.date.today().isoformat()})


def save_parsed(p, rel, digest, source, source_ref):
    if p["kind"] == "payment":
        pay = p.get("payment") or {}
        target = match_payment({**pay, "amount": pay.get("amount") or p.get("total")})
        if target:
            mark_paid(target["id"], rel, iso_date(pay.get("date")) or p.get("date"))
            return {"doc": STORE.get(target["id"]), "paid": True}
        p["kind"], p["document"] = "document", {"type": "Другое", "title": f"Оплата: {pay.get('paid_to') or p.get('vendor') or ''}".strip(),
                                                "summary": f"Подтверждение оплаты {pay.get('amount') or p.get('total') or ''} ₪"
                                                           f"{' за ' + str(pay.get('ref')) if pay.get('ref') else ''}. Не нашёл, к какому документу его приложить.",
                                                "ref": pay.get("ref")}
        p["unmatched_payment"] = True
    bill, warranty, medical = p.get("bill") or {}, p.get("warranty") or {}, p.get("medical") or {}
    document = p.get("document") or {}
    date = p.get("date") or datetime.date.today().isoformat()
    doc = {"kind": p["kind"], "vendor": p.get("vendor") or p.get("vendor_he") or "?", "vendor_he": p.get("vendor_he"),
           "category": p.get("category"), "doc_date": date, "total": p.get("total"), "currency": "ILS",
           "bill_type": bill.get("type") if bill else None,
           "period_from": iso_date(bill.get("period_from")), "period_to": iso_date(bill.get("period_to")),
           "due_date": iso_date(bill.get("due_date")), "consumption": to_float(bill.get("consumption")),
           "consumption_unit": bill.get("unit"),
           "product": warranty.get("product") or None,
           "reimburse": "to_submit" if medical.get("reimbursable") else None, "person": medical.get("person"),
           "file": rel, "file_hash": digest, "source": source, "source_ref": source_ref,
           "raw": json.dumps(p, ensure_ascii=False), "notes": p.get("note"),
           "title": document.get("title"), "summary": document.get("summary"),
           "doc_type": document.get("type") if document.get("type") in DOC_TYPES else ("Другое" if document else None),
           "valid_until": iso_date(document.get("valid_until")), "ref_number": document.get("ref"),
           "status": "open" if (document.get("action_needed") or (p["kind"] == "bill" and bill.get("due_date") and not bill.get("autopay"))) else None}
    if document:
        doc["due_date"] = iso_date(document.get("due_date")) or doc["due_date"]
        doc["total"] = doc["total"] if doc["total"] is not None else to_float(document.get("amount"))
        doc["category"] = None if p["kind"] == "document" else doc["category"]
        if document.get("issuer") and (not p.get("vendor") or p["kind"] == "document"):
            doc["vendor"] = document["issuer"]
    if p["kind"] == "medical" and medical.get("provider") and not p.get("vendor"):
        doc["vendor"] = medical["provider"]
    maybe_dup = STORE.find_duplicate(vendor=doc["vendor"], doc_date=date, total=doc["total"])
    doc_id = STORE.add(doc, p.get("items") or [])
    if warranty.get("months"):
        until = add_months(date, warranty["months"])
        item = next((i for i in STORE.get(doc_id)["items"] if i.get("tech")), None)
        STORE.add_warranty(doc_id, warranty.get("product") or (item or {}).get("name_ru") or doc["vendor"], until,
                           (item or {}).get("id"), (item or {}).get("price") or doc["total"])
    result = {"doc": STORE.get(doc_id), "possible_duplicate": maybe_dup, "unmatched_payment": p.get("unmatched_payment")}
    result["tech"] = [i["name_ru"] or i["name_he"] for i in result["doc"]["items"] if i.get("tech") and not i.get("warranty_id")]
    if should_forward(result["doc"]):
        result["food"] = forward_to_food(doc_id)
    return result


# --------------------------------------------------------------------------
# «Еда»: grocery receipts go to its stock and shopping list
# --------------------------------------------------------------------------

def should_forward(doc):
    if not get_settings().get("food_forward") or doc.get("food_sent"):
        return False
    if doc.get("kind") != "receipt" or doc.get("category") != "Продукты" or not doc.get("items"):
        return False
    try:
        return (datetime.date.today() - datetime.date.fromisoformat(doc["doc_date"])).days <= 3
    except (TypeError, ValueError):
        return False


def forward_to_food(doc_id):
    doc = STORE.get(doc_id)
    receipt = {"id": f"checks-{doc_id}", "store": doc["vendor"], "date": doc["doc_date"], "total": doc["total"],
               "items": [{"he": i["name_he"], "ru": i["name_ru"], "qty": i["qty"], "price": i["price"], "code": i["code"],
                          "unit": i["unit"] or "шт"} for i in doc["items"] if i.get("food") != 0]}
    try:
        HA.fire_event("jarvis_food_request", {"action": "import_receipt", "request_id": f"checks-{doc_id}",
                                              "receipt": receipt})
        STORE.update(doc_id, {"food_sent": 1})
        return "sent"
    except Exception as exc:  # pylint: disable=broad-except
        log.warning("food forward: %s", exc)
        return f"error: {exc}"


# --------------------------------------------------------------------------
# Notifications and background jobs
# --------------------------------------------------------------------------

def ingress_url():
    slug = os.environ.get("APP_SLUG") or socket.gethostname().replace("-", "_", 1)
    return f"/{slug}"  # the sidebar panel


def open_url():
    """What a tapped notification opens: the iPhone app's own deep link (a plain path shows the last page instead)."""
    return "homeassistant://navigate" + ingress_url()


def notify(message, title="Чеки"):
    if HA is None or not get_settings().get("notify"):
        return
    try:
        services = HA.request({"type": "get_services"}).get("notify", {})
    except Exception:  # pylint: disable=broad-except
        return
    for target in [s for s in services if s.startswith("mobile_app_")]:
        try:
            extra = {"url": open_url(), "clickAction": ingress_url(), "group": "jarvis-checks"}
            if jarvis_shared().get("avatar_url"):
                extra["image"] = jarvis_shared()["avatar_url"]
            HA.call_service("notify", target, {"title": title, "message": message, "data": extra})
        except Exception as exc:  # pylint: disable=broad-except
            log.warning("notify %s: %s", target, exc)


def warranty_check():
    days = int(get_settings().get("warranty_days_before") or 30)
    today = datetime.date.today()
    for w in STORE.warranties():
        try:
            until = datetime.date.fromisoformat(w["until"])
        except (TypeError, ValueError):
            continue
        left = (until - today).days
        if 0 <= left <= days and not w["notified"]:
            notify(f"Через {left} дн. заканчивается гарантия: {w['product']} ({w['vendor']}, куплено {w['doc_date']}).")
            STORE.mark_warranty_notified(w["id"])


def due_reminders():
    """Fines and bills: 7 days, 2 days and the day itself. Licences and insurance: 30 and 7 days before."""
    today = datetime.date.today()
    for d in STORE.open_items():
        try:
            left = (datetime.date.fromisoformat(d["due_date"]) - today).days
        except (TypeError, ValueError):
            continue
        done = set((d.get("reminded") or "").split(","))
        mark = next((m for m in ("0", "2", "7") if left <= int(m) and m not in done), None)
        if mark is None or left < -1:
            continue
        what = d.get("title") or d.get("bill_type") or d.get("vendor")
        when = "сегодня" if left <= 0 else ("завтра" if left == 1 else f"через {left} дн.")
        notify(f"{what}: срок {when} ({d['due_date']}){' · ' + str(d['total']) + ' ₪' if d.get('total') else ''}. "
               "Когда оплатишь — пришли подтверждение, отмечу.", "Не забудь оплатить")
        STORE.update(d["id"], {"reminded": ",".join(sorted(done | {m for m in ("0", "2", "7") if int(m) >= int(mark)} - {""}))})
    for d in STORE.valid_items():
        try:
            left = (datetime.date.fromisoformat(d["valid_until"]) - today).days
        except (TypeError, ValueError):
            continue
        done = set((d.get("reminded") or "").split(","))
        mark = next((m for m in ("v7", "v30") if left <= int(m[1:]) and m not in done), None)
        if mark is None or left < 0:
            continue
        notify(f"{d.get('title') or d.get('doc_type')}: действует до {d['valid_until']} — осталось {left} дн. Пора продлевать.",
               "Скоро заканчивается")
        STORE.update(d["id"], {"reminded": ",".join(sorted(done | {m for m in ("v7", "v30") if int(m[1:]) >= int(mark[1:])} - {""}))})


def background():
    last_day, share_done = None, False
    while True:
        try:
            if HA is not None and HA.connected.is_set():
                if not share_done:
                    share_done = True
                    try:
                        ensure_share_automation()
                    except Exception as exc:  # pylint: disable=broad-except
                        log.warning("share automation: %s", exc)
                        STORE.meta_set("share_state", {"ok": False, "error": str(exc), "checked": now_iso()})
                today = datetime.date.today()
                if today != last_day and datetime.datetime.now().hour >= 10:
                    last_day = today
                    warranty_check()
                    due_reminders()
        except Exception:  # pylint: disable=broad-except
            log.exception("background")
        time.sleep(30)


# --------------------------------------------------------------------------
# Summaries (UI and Jarvis)
# --------------------------------------------------------------------------

def period_bounds(period, date_from=None, date_to=None):
    """'2026-12' -> month, '2026' -> year, 'month'/'year'/'last_month'/'today'/'week' -> relative,
    or an explicit range date_from..date_to (inclusive). Returns (label, start, end_exclusive)."""
    today = datetime.date.today()
    if date_from or date_to:
        start = datetime.date.fromisoformat(date_from) if date_from else datetime.date(2000, 1, 1)
        last = datetime.date.fromisoformat(date_to) if date_to else today
        return f"{start.isoformat()}..{last.isoformat()}", start.isoformat(), (last + datetime.timedelta(days=1)).isoformat()
    if period in ("today", "day"):
        return today.isoformat(), today.isoformat(), (today + datetime.timedelta(days=1)).isoformat()
    if period == "yesterday":
        y = today - datetime.timedelta(days=1)
        return y.isoformat(), y.isoformat(), today.isoformat()
    if period in ("week", "last_week"):
        start = today - datetime.timedelta(days=(today.weekday() + 1) % 7)  # Sunday
        if period == "last_week":
            start -= datetime.timedelta(days=7)
        end = start + datetime.timedelta(days=7)
        return f"{start.isoformat()}..{(end - datetime.timedelta(days=1)).isoformat()}", start.isoformat(), end.isoformat()
    if period and re.fullmatch(r"\d{4}-\d\d-\d\d", period):
        d = datetime.date.fromisoformat(period)
        return period, period, (d + datetime.timedelta(days=1)).isoformat()
    if period in (None, "", "month"):
        period = f"{today:%Y-%m}"
    elif period == "last_month":
        prev = today.replace(day=1) - datetime.timedelta(days=1)
        period = f"{prev:%Y-%m}"
    elif period == "year":
        period = f"{today:%Y}"
    if re.fullmatch(r"\d{4}-\d\d", period):
        y, m = map(int, period.split("-"))
        start = datetime.date(y, m, 1)
        end = datetime.date(y + (m == 12), m % 12 + 1, 1)
    elif re.fullmatch(r"\d{4}", period):
        start, end = datetime.date(int(period), 1, 1), datetime.date(int(period) + 1, 1, 1)
    else:
        raise ValueError("период: YYYY-MM или YYYY")
    return period, start.isoformat(), end.isoformat()


def stats(period=None, date_from=None, date_to=None, items=False):
    period, start, end = period_bounds(period, date_from, date_to)
    cats = STORE.spending(start, end)
    res = {"period": period, "from": start, "to": (datetime.date.fromisoformat(end) - datetime.timedelta(days=1)).isoformat(),
           "total": round(sum(c["total"] or 0 for c in cats), 2), "categories": cats, "months": STORE.months(12),
           "docs": sum(c["n"] for c in cats)}
    if items:
        res["items"] = STORE.items_summary(start, end)
        res["vendors"] = STORE.vendors(start, end)
    return res


def doc_short(d, items=None):
    return {k: d.get(k) for k in ("id", "kind", "vendor", "category", "doc_date", "total", "bill_type", "period_from",
                                  "period_to", "consumption", "consumption_unit", "product", "warranty_until",
                                  "reimburse", "person")} | ({"items": items} if items else {})


SHARE_AUTOMATION = "jarvis_checks_share"


def share_webhook_id():
    wid = STORE.meta_get("share_webhook")
    if not wid:
        wid = "checks-" + hashlib.sha256(os.urandom(32)).hexdigest()[:32]
        STORE.meta_set("share_webhook", wid)
    return wid


def ensure_share_automation():
    """The phone's share sheet posts to an HA webhook; this automation hands the file to the app."""
    import urllib.request  # pylint: disable=import-outside-toplevel
    wid = share_webhook_id()
    fields = ("file", "name", "url", "text", "type")
    config = {
        "id": SHARE_AUTOMATION, "alias": "Чеки: приём с телефона (Поделиться)",
        "description": "Создано приложением «Чеки». Ярлык iPhone «Чек в Джарвис» шлёт сюда фото, PDF или ссылку.",
        "mode": "queued", "max": 10, "trace": {"stored_traces": 1},
        "triggers": [{"trigger": "webhook", "webhook_id": wid, "allowed_methods": ["POST"], "local_only": False}],
        "actions": [{"event": "jarvis_checks_request", "event_data": {
            "action": "upload", **{f: "{{ trigger.json.%s | default('') }}" % f for f in fields}}}],
    }
    req = urllib.request.Request(f"http://supervisor/core/api/config/automation/config/{SHARE_AUTOMATION}",
                                 data=json.dumps(config).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()
    STORE.meta_set("share_state", {"ok": True, "checked": now_iso()})


def share_url():
    try:
        cfg = HA.request({"type": "get_config"})
    except Exception:  # pylint: disable=broad-except
        cfg = {}
    base = (cfg.get("external_url") or cfg.get("internal_url") or "").rstrip("/")
    return {"url": f"{base or 'https://ТВОЙ-АДРЕС-HA'}/api/webhook/{share_webhook_id()}",
            "external": bool(cfg.get("external_url"))}


def import_shared(data):
    """Something shared from the phone: a link, text, a picture or a PDF (base64)."""
    import base64  # pylint: disable=import-outside-toplevel
    try:
        url = (data.get("url") or "").strip()
        found = re.search(r"https?://\S+", url)
        url = found.group(0) if found else ""
        text = (data.get("text") or "").strip()
        raw = (data.get("file") or "").strip()
        content = base64.b64decode(raw + "=" * (-len(raw) % 4)) if raw else b""
        if content and content[:8].lower().startswith((b"http://", b"https://")):
            url, content = content.decode("utf-8", "replace").strip(), b""
        if not url and re.match(r"https?://", text):
            url, text = text, ""
        if url:
            res = import_link(url, "с телефона")
        elif content:
            res = import_file(content, data.get("type") or "", data.get("name") or "", "с телефона")
        elif text:
            res = import_text(text, "с телефона")
        else:
            raise ValueError("пустая посылка — ярлык ничего не передал")
        d = res["doc"]
        msg = (f"Уже есть: {d['vendor']} {d['total'] or ''} ₪" if res.get("duplicate") else
               f"{KINDS.get(d['kind'], '')}: {d['vendor']} · {d['total'] or '?'} ₪ · {d['doc_date']}"
               + (" · ушло в «Еду»" if res.get("food") == "sent" else "")
               + (f" · техника: {', '.join(res['tech'][:3])} — поставить на гарантию? Вкладка «Гарантии»" if res.get("tech") else ""))
        notify(msg, "Чек сохранён")
    except Exception as exc:  # pylint: disable=broad-except
        log.exception("shared import")
        notify(f"Не получилось: {exc}", "Чеки")


def import_from_food(data):
    """A receipt confirmed in «Еда»: keep it here too, with its original, without asking Claude again."""
    import shutil  # pylint: disable=import-outside-toplevel
    ref = data.get("receipt_id")
    if not ref:
        return {"skipped": "нет id"}
    refs = {r for r in (ref, data.get("url")) if r}
    existing = next((d for d in STORE.list(limit=5000)[0] if d.get("source_ref") in refs), None)
    total = to_float(data.get("total"))
    date = iso_date(data.get("date")) or datetime.date.today().isoformat()
    store = (data.get("store") or "").strip() or "Магазин"
    if existing or STORE.find_duplicate(vendor=store, doc_date=date, total=total):
        return {"skipped": "уже есть"}
    rel, digest = None, None
    src = os.path.join(MEDIA_ROOT, data["file"]) if data.get("file") else None
    if src and os.path.isfile(src) and os.path.realpath(src).startswith(os.path.realpath(MEDIA_ROOT)):
        with open(src, "rb") as fh:
            content = fh.read()
        digest = hashlib.sha256(content).hexdigest()
        if STORE.find_duplicate(file_hash=digest):
            return {"skipped": "уже есть"}
        rel = save_file(content, src.rsplit(".", 1)[-1].lower())
    elif data.get("url"):
        try:
            from reader import pairzon_doc, http_get  # pylint: disable=import-outside-toplevel
            _b, _c, final = http_get(data["url"])
            doc = pairzon_doc(final)
            if doc is not None:
                raw = json.dumps(doc, ensure_ascii=False).encode()
                digest = hashlib.sha256(raw).hexdigest()
                rel = save_file(raw, "json")
        except Exception as exc:  # pylint: disable=broad-except
            log.info("food receipt original: %s", exc)
    items = [{"he": i.get("he"), "ru": i.get("ru"), "qty": i.get("qty"), "unit": i.get("unit"), "price": i.get("price"),
              "code": i.get("code"), "food": i.get("food"), "tech": 0} for i in data.get("items") or []]
    doc_id = STORE.add({"kind": "receipt", "vendor": store, "category": "Продукты", "doc_date": date, "total": total,
                        "currency": "ILS", "file": rel, "file_hash": digest, "source": "из «Еды»",
                        "source_ref": data.get("url") or ref, "food_sent": 1}, items)
    return {"doc_id": doc_id}


def doc_brief(d):
    return {k: d.get(k) for k in ("id", "kind", "title", "vendor", "doc_type", "bill_type", "doc_date", "due_date",
                                  "valid_until", "total", "status", "paid_date", "summary", "ref_number")}


def jarvis_action(action, data):
    if action == "papers":
        q = (data.get("query") or "").strip()
        if q:
            docs, _ = STORE.list(q=q, limit=10)
            docs = [d for d in docs if d["kind"] in ("document", "bill")] or docs
        else:
            docs = [STORE.get(d["id"]) for d in STORE.open_items()]
        valid = [d for d in STORE.valid_items() if d["valid_until"] <= (datetime.date.today() + datetime.timedelta(days=60)).isoformat()]
        return {"docs": [doc_brief(d) for d in docs[:10]], "expiring_soon": valid,
                "hint": "без query — всё, что ждёт оплаты или действия; summary — что в документе по-русски"}
    if action == "briefing":
        today = datetime.date.today()
        week = (today + datetime.timedelta(days=7)).isoformat()
        month = (today + datetime.timedelta(days=30)).isoformat()
        due = [doc_brief(STORE.get(d["id"])) for d in STORE.open_items() if (d.get("due_date") or "9999") <= week]
        later = len([d for d in STORE.open_items() if (d.get("due_date") or "9999") > week])
        valid = [{"title": d["title"] or d["doc_type"], "valid_until": d["valid_until"]}
                 for d in STORE.valid_items() if today.isoformat() <= d["valid_until"] <= month]
        for d in due:
            d.pop("summary", None)
        return {"due_this_week": due, "open_later": later, "expiring_within_30_days": valid}
    if action == "paid":
        q = (data.get("query") or "").strip()
        cands = [d for d in STORE.open_items() if not q or q.lower() in f"{d.get('title')} {d.get('vendor')} {d.get('bill_type')} {d.get('doc_type')}".lower()]
        if len(cands) != 1:
            return {"error": "уточни, что оплачено" if cands else "не нашёл неоплаченного", "candidates": [doc_brief(d) for d in cands[:5]]}
        mark_paid(cands[0]["id"])
        return {"ok": True, "paid": doc_brief(STORE.get(cands[0]["id"]))}
    if action == "import_from_food":
        return import_from_food(data)
    if action == "upload":
        threading.Thread(target=import_shared, args=(data,), daemon=True).start()
        return {"accepted": True}
    if action == "search":
        docs, matches = STORE.list(q=data.get("query") or "", limit=10)
        return {"found": len(docs), "docs": [doc_short(d, [f"{i['name_ru'] or i['name_he']} — {i['price']} ₪"
                                                            for i in matches.get(d["id"], [])][:5]) for d in docs]}
    if action == "spending":
        res = stats(data.get("period") or None, data.get("date_from") or None, data.get("date_to") or None, items=True)
        cat = data.get("category")
        if cat:
            res["categories"] = [c for c in res["categories"] if cat.lower() in c["category"].lower()]
        prod = (data.get("product") or "").lower()
        res["items"] = [i for i in res["items"] if not prod or prod in (i["name"] or "").lower()][:15 if not prod else 30]
        res.pop("months", None)
        return res
    if action == "bills":
        year = data.get("year") or None
        return {"bills": STORE.bills(year, data.get("type") or None)[:24]}
    if action == "warranties":
        today = datetime.date.today().isoformat()
        q = (data.get("query") or "").lower()
        rows = [w for w in STORE.warranties() if not q or q in f"{w['product']} {w['vendor']}".lower()]
        cands = [c for c in STORE.warranty_candidates() if not q or q in f"{c['product']} {c['name_he']}".lower()]
        return {"warranties": [w | {"active": (w["until"] or "") >= today} for w in rows],
                "not_registered": [{"product": c["product"], "vendor": c["vendor"], "bought": c["doc_date"]} for c in cands],
                "hint": "not_registered — техника из чеков без оформленной гарантии; предложи добавить её во вкладке «Гарантии»"}
    if action == "reimburse":
        docs, _ = STORE.list(reimburse="to_submit", limit=50)
        return {"to_submit": [doc_short(d) for d in docs], "total": round(sum(d["total"] or 0 for d in docs), 2)}
    if action == "show":
        # One receipt or document to show on the TV: the newest match for the query (or by id)
        if data.get("id"):
            doc = STORE.get(int(data["id"]))
        else:
            docs, _ = STORE.list(q=(data.get("query") or "").strip() or None, limit=1)
            doc = STORE.get(docs[0]["id"]) if docs else None
        if not doc:
            return {"error": "не нашёл такого чека или документа"}
        out = {"doc": doc_short(doc), "title": doc.get("title") or doc.get("vendor") or doc.get("doc_type") or "Документ"}
        rel = doc.get("file")
        if rel and os.path.isfile(os.path.join(MEDIA_ROOT, rel)):
            if rel.endswith(".json"):
                with open(os.path.join(MEDIA_ROOT, rel), encoding="utf-8") as fh:
                    out["html"] = receipt_html(json.load(fh), doc)
            else:
                out["file"] = rel  # relative to /media, which the assistant app can read too
        return out
    if action == "last":
        docs, _ = STORE.list(q=data.get("query") or None, limit=5)
        return {"docs": [doc_short(d) for d in docs]}
    raise ValueError(f"неизвестное действие {action}")


def on_jarvis_event(data):
    time.sleep(0.15)
    try:
        result = jarvis_action(data.get("action"), data)
    except Exception as exc:  # pylint: disable=broad-except
        log.exception("jarvis action")
        result = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        HA.fire_event("jarvis_checks_response", {"request_id": data.get("request_id"), "result": result})
    except Exception:  # pylint: disable=broad-except
        log.exception("could not answer Jarvis")


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def receipt_html(d, doc):
    """An electronic receipt (Pairzon data) drawn as a paper-like receipt, in Hebrew, as the store issued it."""
    import html as _h  # pylint: disable=import-outside-toplevel
    e = lambda v: _h.escape(str(v if v is not None else ""))  # noqa: E731
    store = d.get("store") or {}
    rows = []
    for it in d.get("items") or []:
        w = it.get("weight")
        qty = f"{w / 1000:.3f} ק\"ג" if w else (it.get("quantity") or "")
        extra = "".join(f"<div class=s>{e(a.get('key'))} {e(a.get('value'))}</div>" for a in it.get("additionalInfo") or [])
        rows.append(f"<tr><td>{e(it.get('name'))}<div class=s>{e(it.get('code'))}</div>{extra}</td><td>{e(qty)}</td>"
                    f"<td>{e(it.get('total') or it.get('price'))}</td></tr>")
    pays = "".join(f"<tr><td>{e(p.get('name'))}</td><td></td><td>{e(p.get('amount'))}</td></tr>" for p in d.get("payments") or [])
    link = ("<p class=c style='font-size:12px'>Копия электронного чека, сохранённая на Home Assistant. "
            f"<a href='{e(doc.get('source_ref'))}' target=_blank>Страница магазина</a></p>"
            if str(doc.get("source_ref") or "").startswith("http") else "")
    return f"""<!DOCTYPE html><html lang=he dir=rtl><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>{e((store.get('business') or {}).get('name'))}</title>
<style>body{{font:14px/1.4 -apple-system,Segoe UI,sans-serif;max-width:480px;margin:0 auto;padding:16px;background:#fff;color:#111}}
h1{{font-size:20px;text-align:center;margin:4px}}.c{{text-align:center;color:#555}}table{{width:100%;border-collapse:collapse}}
td{{padding:5px 2px;border-bottom:1px dotted #ccc;vertical-align:top}}td:nth-child(2),td:nth-child(3){{white-space:nowrap;text-align:left}}
.s{{font-size:11px;color:#777}}.t{{font-size:22px;font-weight:700;text-align:center;margin:12px}}</style>
<h1>{e((store.get('business') or {}).get('name'))}</h1><div class=c>{e(store.get('name'))} · {e(doc.get('doc_date'))}</div>
<div class=t>₪ {e(d.get('total'))}</div><table>{''.join(rows)}</table><table style="margin-top:10px">{pays}</table>{link}</html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "JarvisChecks/0.1"

    def log_message(self, fmt, *args):
        log.debug(fmt, *args)

    def _send(self, code, payload, ctype="application/json; charset=utf-8", extra=None):
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _raw(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 25_000_000:
            raise ValueError("файл больше 25 МБ")
        return self.rfile.read(length) if length else b""

    def do_GET(self):  # noqa: N802
        url = urllib.parse.urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        try:
            if url.path in ("/", "/index.html"):
                with open(os.path.join(STATIC, "index.html"), "rb") as fh:
                    return self._send(200, fh.read(), "text/html; charset=utf-8")
            if url.path == "/api/meta":
                return self._send(200, {"kinds": KINDS, "categories": CATEGORIES, "bill_types": BILL_TYPES, "doc_types": DOC_TYPES})
            if url.path == "/api/docs":
                docs, matches = STORE.list(q=qs.get("q"), kind=qs.get("kind"), category=qs.get("category"),
                                           month=qs.get("month"), year=qs.get("year"), reimburse=qs.get("reimburse"),
                                           date_from=qs.get("from"), date_to=qs.get("to"))
                return self._send(200, {"docs": docs, "matches": {str(k): v for k, v in matches.items()}})
            if url.path == "/api/doc":
                doc = STORE.get(int(qs.get("id", 0)))
                return self._send(200 if doc else 404, doc or {"error": "нет такого документа"})
            if url.path == "/api/file":
                doc = STORE.get(int(qs.get("id", 0)))
                if not doc or not doc.get("file"):
                    return self._send(404, {"error": "нет файла"})
                path = os.path.join(MEDIA_ROOT, doc["file"])
                with open(path, "rb") as fh:
                    content = fh.read()
                if path.endswith(".json"):
                    return self._send(200, receipt_html(json.loads(content), doc).encode(), "text/html; charset=utf-8")
                return self._send(200, content, MIME.get(path.rsplit(".", 1)[-1], "application/octet-stream"))
            if url.path == "/api/attachment":
                att = STORE.attachment(int(qs.get("id", 0)))
                if not att:
                    return self._send(404, {"error": "нет файла"})
                path = os.path.join(MEDIA_ROOT, att["file"])
                with open(path, "rb") as fh:
                    return self._send(200, fh.read(), MIME.get(path.rsplit(".", 1)[-1], "application/octet-stream"))
            if url.path == "/api/papers":
                docs, _ = STORE.list(kind="document", limit=1000)
                bills_open = [d for d in STORE.list(kind="bill", status="open", limit=200)[0]]
                return self._send(200, {"docs": docs, "open_bills": bills_open, "today": datetime.date.today().isoformat(),
                                        "types": DOC_TYPES})
            if url.path == "/api/stats":
                return self._send(200, stats(qs.get("period"), qs.get("from"), qs.get("to"), items=True))
            if url.path == "/api/bills":
                return self._send(200, {"bills": STORE.bills(qs.get("year"), qs.get("type"))})
            if url.path == "/api/warranties":
                return self._send(200, {"warranties": STORE.warranties(), "candidates": STORE.warranty_candidates(),
                                        "today": datetime.date.today().isoformat()})
            if url.path == "/api/settings":
                return self._send(200, {"settings": get_settings(),
                                        "share": share_url() if HA else None, "share_state": STORE.meta_get("share_state"),
                                        "fts": STORE.fts,
                                        "ha": bool(HA and HA.connected.is_set())})
            if url.path == "/api/export.csv":
                buf = io.StringIO()
                rows = STORE.all_for_export()
                writer = csv.DictWriter(buf, fieldnames=list(rows[0].keys()) if rows else ["id"])
                writer.writeheader()
                writer.writerows(rows)
                return self._send(200, ("﻿" + buf.getvalue()).encode("utf-8"), "text/csv; charset=utf-8",
                                  {"Content-Disposition": "attachment; filename=checks.csv"})
            return self._send(404, {"error": "not found"})
        except Exception as exc:  # pylint: disable=broad-except
            log.exception("GET %s", url.path)
            return self._send(500, {"error": str(exc)})

    def do_POST(self):  # noqa: N802
        url = urllib.parse.urlparse(self.path)
        ctype = self.headers.get("Content-Type", "")
        try:
            if url.path == "/api/upload":
                name = urllib.parse.unquote(self.headers.get("X-Filename", ""))
                attach_to = self.headers.get("X-Attach-To")
                if attach_to:
                    content = self._raw()
                    rel = save_file(content, ext_for(content, ctype, name))
                    role = self.headers.get("X-Role") or "page"
                    if role == "payment":
                        mark_paid(int(attach_to), rel)
                    else:
                        STORE.add_attachment(int(attach_to), rel, role, urllib.parse.unquote(self.headers.get("X-Note", "")) or None)
                    return self._send(200, {"doc": STORE.get(int(attach_to))})
                return self._send(200, import_file(self._raw(), ctype, name))
            raw = self._raw()
            data = json.loads(raw.decode("utf-8")) if raw else {}
            if url.path == "/api/link":
                return self._send(200, import_link(data.get("url", "")))
            if url.path == "/api/text":
                return self._send(200, import_text(data.get("text", ""), "текст"))
            if url.path == "/api/doc":
                doc_id = int(data.pop("id"))
                items = data.pop("items", None)
                if "total" in data:
                    data["total"] = to_float(data["total"])
                if "consumption" in data:
                    data["consumption"] = to_float(data["consumption"])
                STORE.update(doc_id, data)
                if items is not None:
                    STORE.set_items(doc_id, items)
                return self._send(200, STORE.get(doc_id))
            if url.path == "/api/doc/delete":
                for rel in STORE.delete(int(data["id"])):
                    try:
                        os.remove(os.path.join(MEDIA_ROOT, rel))
                    except OSError:
                        pass
                return self._send(200, {"ok": True})
            if url.path == "/api/doc/paid":
                doc_id = int(data["id"])
                if data.get("from_doc"):  # an unmatched payment slip moved onto its document
                    src = STORE.get(int(data["from_doc"]))
                    mark_paid(doc_id, src.get("file"))
                    STORE.update(src["id"], {"file": None})
                    STORE.delete(src["id"])
                elif data.get("paid") is False:
                    STORE.update(doc_id, {"status": "open", "paid_date": None})
                else:
                    mark_paid(doc_id)
                return self._send(200, STORE.get(doc_id))
            if url.path == "/api/attachment/delete":
                rel = STORE.delete_attachment(int(data["id"]))
                if rel:
                    try:
                        os.remove(os.path.join(MEDIA_ROOT, rel))
                    except OSError:
                        pass
                return self._send(200, {"ok": True})
            if url.path == "/api/warranty":
                if data.get("dismiss_item"):
                    STORE.dismiss_item(int(data["dismiss_item"]))
                elif data.get("delete"):
                    STORE.delete_warranty(int(data["delete"]))
                elif data.get("id"):
                    STORE.update_warranty(int(data["id"]), data.get("product"), data.get("until"))
                else:
                    doc = STORE.get(int(data["doc_id"]))
                    until = data.get("until") or add_months(doc["doc_date"], data.get("months") or 12)
                    item = next((i for i in doc["items"] if i["id"] == data.get("item_id")), None)
                    STORE.add_warranty(doc["id"], data.get("product") or (item or {}).get("name_ru") or doc["vendor"], until,
                                       data.get("item_id"), (item or {}).get("price") or doc["total"])
                return self._send(200, {"warranties": STORE.warranties(), "candidates": STORE.warranty_candidates(),
                                        "today": datetime.date.today().isoformat()})
            if url.path == "/api/doc/translate":
                doc = STORE.get(int(data["id"]))
                names = READER.translate([i["name_he"] for i in doc["items"] if i["name_he"] and (data.get("all") or not i["name_ru"])])
                for i in doc["items"]:
                    ru = names.get(i["name_he"], "")
                    if ru:
                        i["food"] = 0 if ru[:1] in "!#" else 1
                        i["tech"] = 1 if ru.startswith("#") else 0
                        i["name_ru"] = ru.lstrip("!#").strip() if data.get("all") else (i["name_ru"] or ru.lstrip("!#").strip())
                STORE.set_items(doc["id"], doc["items"])
                return self._send(200, STORE.get(doc["id"]))
            if url.path == "/api/doc/food":
                return self._send(200, {"food": forward_to_food(int(data["id"]))})
            if url.path == "/api/settings":
                current = get_settings()
                current.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
                STORE.meta_set("settings", current)
                return self._send(200, {"settings": current})
            return self._send(404, {"error": "not found"})
        except ValueError as exc:
            return self._send(400, {"error": str(exc)})
        except Exception as exc:  # pylint: disable=broad-except
            log.exception("POST %s", url.path)
            return self._send(502, {"error": str(exc)})


def main():
    global STORE, HA, READER, TOKEN  # pylint: disable=global-statement
    os.makedirs(DATA_DIR, exist_ok=True)
    STORE = Store(os.path.join(DATA_DIR, "checks.db"))
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        try:
            with open("/run/s6/container_environment/SUPERVISOR_TOKEN", encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError:
            token = None
    TOKEN = token
    if token:
        HA = HAClient(token, on_event=on_jarvis_event, event_type="jarvis_checks_request")
        threading.Thread(target=HA.run_forever, daemon=True).start()
        READER = Reader(HA, ai_task_entity)
        threading.Thread(target=background, daemon=True).start()
    else:
        log.warning("No SUPERVISOR_TOKEN: recognition and Jarvis are off")
    log.info("Checks on port %d", PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
