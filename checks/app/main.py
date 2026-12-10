"""Чеки — Home Assistant app: receipts, bills, warranties and medical papers.

Standard library only. Runs behind HA ingress; talks to HA over the Supervisor
WebSocket (AI task for recognition, notifications, Jarvis voice bridge).
"""

import csv
import datetime
import email
import email.header
import email.policy
import hashlib
import imaplib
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
from store import Store, KINDS, CATEGORIES, BILL_TYPES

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


def options():
    try:
        with open(os.path.join(DATA_DIR, "options.json"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def get_settings():
    return {**DEFAULT_SETTINGS, **(STORE.meta_get("settings", {}) or {})}


def now_iso():
    return datetime.datetime.now().isoformat(timespec="seconds")


def ai_task_entity():
    entity = os.environ.get("AI_TASK_ENTITY")
    if entity:
        return entity
    states = HA.request({"type": "get_states"})
    entity = next((st["entity_id"] for st in states
                   if st["entity_id"].startswith("ai_task.") and st["state"] != "unavailable"), None)
    if not entity:
        raise RuntimeError("в Home Assistant нет ИИ-задач (AI Task) — добавь её в интеграции Anthropic")
    return entity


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


def save_parsed(p, rel, digest, source, source_ref):
    bill, warranty, medical = p.get("bill") or {}, p.get("warranty") or {}, p.get("medical") or {}
    date = p.get("date") or datetime.date.today().isoformat()
    doc = {"kind": p["kind"], "vendor": p.get("vendor") or p.get("vendor_he") or "?", "vendor_he": p.get("vendor_he"),
           "category": p.get("category"), "doc_date": date, "total": p.get("total"), "currency": "ILS",
           "bill_type": bill.get("type") if bill else None,
           "period_from": iso_date(bill.get("period_from")), "period_to": iso_date(bill.get("period_to")),
           "due_date": iso_date(bill.get("due_date")), "consumption": to_float(bill.get("consumption")),
           "consumption_unit": bill.get("unit"),
           "product": warranty.get("product") or None,
           "warranty_until": add_months(date, warranty.get("months")) if warranty.get("months") else None,
           "reimburse": "to_submit" if medical.get("reimbursable") else None, "person": medical.get("person"),
           "file": rel, "file_hash": digest, "source": source, "source_ref": source_ref,
           "raw": json.dumps(p, ensure_ascii=False), "notes": p.get("note")}
    if p["kind"] == "medical" and medical.get("provider") and not p.get("vendor"):
        doc["vendor"] = medical["provider"]
    maybe_dup = STORE.find_duplicate(vendor=doc["vendor"], doc_date=date, total=doc["total"])
    doc_id = STORE.add(doc, p.get("items") or [])
    result = {"doc": STORE.get(doc_id), "possible_duplicate": maybe_dup}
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
# E-mail (IMAP): a mailbox the user forwards receipts and bills to
# --------------------------------------------------------------------------

LINK_HOSTS = re.compile(r"pairzon\.com|invoice|receipt|kabala|קבלה|bill|pdf", re.I)


def _decode(value):
    parts = email.header.decode_header(value or "")
    return "".join(p.decode(c or "utf-8", "replace") if isinstance(p, bytes) else p for p, c in parts)


def poll_mail():
    opt = options()
    host, user, password = opt.get("imap_host"), opt.get("imap_user"), opt.get("imap_password")
    if not (host and user and password):
        return {"state": "off"}
    imported, errors = [], []
    conn = imaplib.IMAP4_SSL(host, 993, timeout=60)
    try:
        conn.login(user, password)
        conn.select(opt.get("imap_folder") or "INBOX")
        _typ, data = conn.search(None, "UNSEEN")
        for num in (data[0] or b"").split()[:20]:
            _typ, msg_data = conn.fetch(num, "(RFC822)")
            msg = email.message_from_bytes(msg_data[0][1], policy=email.policy.default)
            subject = _decode(msg.get("Subject"))
            ref = f"mail:{msg.get('Message-ID') or subject}"
            try:
                imported += import_message(msg, subject, ref)
            except Exception as exc:  # pylint: disable=broad-except
                log.exception("mail import")
                errors.append(f"{subject}: {exc}")
            conn.store(num, "+FLAGS", "\\Seen")
    finally:
        try:
            conn.logout()
        except Exception:  # pylint: disable=broad-except
            pass
    state = {"state": "ok", "checked": now_iso(), "imported": len(imported), "errors": errors[-5:]}
    STORE.meta_set("mail_state", state)
    if imported and get_settings().get("notify"):
        notify("Из почты: " + ", ".join(f"{d['vendor']} {d['total'] or ''}" for d in imported[:5]), "Чеки")
    return state


def import_message(msg, subject, ref):
    out = []
    source = f"почта: {subject}"[:120]
    for part in msg.iter_attachments():
        content = part.get_content()
        if isinstance(content, str):
            continue
        ctype, name = part.get_content_type(), part.get_filename() or ""
        if ctype == "application/pdf" or ctype.startswith("image/") or name.lower().endswith(".pdf"):
            if ctype.startswith("image/") and len(content) < 15000:
                continue  # logos and signatures
            res = import_file(content, ctype, name, source, ref)
            if not res.get("duplicate"):
                out.append(res["doc"])
    if out:
        return out
    body = msg.get_body(preferencelist=("html", "plain"))
    text = body.get_content() if body else ""
    links = re.findall(r"https?://[^\s\"'<>]+", text)
    for link in [l for l in links if LINK_HOSTS.search(l)][:3]:
        try:
            res = import_link(link, source)
            if not res.get("duplicate"):
                out.append(res["doc"])
                return out
        except Exception as exc:  # pylint: disable=broad-except
            log.info("mail link %s: %s", link, exc)
    from reader import PageText  # pylint: disable=import-outside-toplevel
    page = PageText()
    page.feed(text)
    plain = page.text() if "<" in text else text
    if len(re.findall(r"\d+\.\d\d", plain)) >= 1:
        res = import_text(f"Тема письма: {subject}\nОт: {_decode(msg.get('From'))}\n\n{plain}", source, ref)
        if not res.get("duplicate"):
            out.append(res["doc"])
    return out


# --------------------------------------------------------------------------
# Notifications and background jobs
# --------------------------------------------------------------------------

def ingress_url():
    slug = os.environ.get("APP_SLUG") or socket.gethostname().replace("-", "_", 1)
    return f"/hassio/ingress/{slug}"


def notify(message, title="Чеки"):
    if HA is None or not get_settings().get("notify"):
        return
    try:
        services = HA.request({"type": "get_services"}).get("notify", {})
    except Exception:  # pylint: disable=broad-except
        return
    for target in [s for s in services if s.startswith("mobile_app_")]:
        try:
            HA.call_service("notify", target, {"title": title, "message": message,
                                               "data": {"url": ingress_url(), "clickAction": ingress_url()}})
        except Exception as exc:  # pylint: disable=broad-except
            log.warning("notify %s: %s", target, exc)


def warranty_check():
    days = int(get_settings().get("warranty_days_before") or 30)
    today = datetime.date.today()
    for w in STORE.warranties():
        try:
            until = datetime.date.fromisoformat(w["warranty_until"])
        except (TypeError, ValueError):
            continue
        left = (until - today).days
        if 0 <= left <= days and not w["warranty_notified"]:
            notify(f"Через {left} дн. заканчивается гарантия: {w['product'] or w['vendor']} (куплено {w['doc_date']}).")
            STORE.update(w["id"], {"warranty_notified": 1})


def background():
    last_mail, last_day, share_done = 0, None, False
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
                if time.time() - last_mail > 300:
                    last_mail = time.time()
                    try:
                        poll_mail()
                    except Exception as exc:  # pylint: disable=broad-except
                        log.warning("mail: %s", exc)
                        STORE.meta_set("mail_state", {"state": "error", "checked": now_iso(), "error": str(exc)})
                today = datetime.date.today()
                if today != last_day and datetime.datetime.now().hour >= 10:
                    last_day = today
                    warranty_check()
        except Exception:  # pylint: disable=broad-except
            log.exception("background")
        time.sleep(30)


# --------------------------------------------------------------------------
# Summaries (UI and Jarvis)
# --------------------------------------------------------------------------

def period_bounds(period):
    """'2026-12' -> month, '2026' -> year, 'month'/'year'/'last_month' -> relative."""
    today = datetime.date.today()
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


def stats(period=None):
    period, start, end = period_bounds(period)
    cats = STORE.spending(start, end)
    return {"period": period, "total": round(sum(c["total"] or 0 for c in cats), 2), "categories": cats,
            "months": STORE.months(12)}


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
               + (" · ушло в «Еду»" if res.get("food") == "sent" else ""))
        notify(msg, "Чек сохранён")
    except Exception as exc:  # pylint: disable=broad-except
        log.exception("shared import")
        notify(f"Не получилось: {exc}", "Чеки")


def jarvis_action(action, data):
    if action == "upload":
        threading.Thread(target=import_shared, args=(data,), daemon=True).start()
        return {"accepted": True}
    if action == "search":
        docs, matches = STORE.list(q=data.get("query") or "", limit=10)
        return {"found": len(docs), "docs": [doc_short(d, [f"{i['name_ru'] or i['name_he']} — {i['price']} ₪"
                                                            for i in matches.get(d["id"], [])][:5]) for d in docs]}
    if action == "spending":
        res = stats(data.get("period") or None)
        cat = data.get("category")
        if cat:
            res["categories"] = [c for c in res["categories"] if cat.lower() in c["category"].lower()]
        res.pop("months", None)
        return res
    if action == "bills":
        year = data.get("year") or None
        return {"bills": STORE.bills(year, data.get("type") or None)[:24]}
    if action == "warranties":
        today = datetime.date.today().isoformat()
        q = (data.get("query") or "").lower()
        rows = [w for w in STORE.warranties() if not q or q in f"{w['product']} {w['vendor']}".lower()]
        return {"warranties": [w | {"active": (w["warranty_until"] or "") >= today} for w in rows]}
    if action == "reimburse":
        docs, _ = STORE.list(reimburse="to_submit", limit=50)
        return {"to_submit": [doc_short(d) for d in docs], "total": round(sum(d["total"] or 0 for d in docs), 2)}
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
                return self._send(200, {"kinds": KINDS, "categories": CATEGORIES, "bill_types": BILL_TYPES})
            if url.path == "/api/docs":
                docs, matches = STORE.list(q=qs.get("q"), kind=qs.get("kind"), category=qs.get("category"),
                                           month=qs.get("month"), year=qs.get("year"), reimburse=qs.get("reimburse"))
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
                    return self._send(200, fh.read(), MIME.get(path.rsplit(".", 1)[-1], "application/octet-stream"))
            if url.path == "/api/stats":
                return self._send(200, stats(qs.get("period")))
            if url.path == "/api/bills":
                return self._send(200, {"bills": STORE.bills(qs.get("year"), qs.get("type"))})
            if url.path == "/api/warranties":
                return self._send(200, {"warranties": STORE.warranties(), "today": datetime.date.today().isoformat()})
            if url.path == "/api/settings":
                opt = options()
                return self._send(200, {"settings": get_settings(), "mail": STORE.meta_get("mail_state", {"state": "off"}),
                                        "share": share_url() if HA else None, "share_state": STORE.meta_get("share_state"),
                                        "mail_user": opt.get("imap_user") or "", "fts": STORE.fts,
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
                rel = STORE.delete(int(data["id"]))
                if rel:
                    try:
                        os.remove(os.path.join(MEDIA_ROOT, rel))
                    except OSError:
                        pass
                return self._send(200, {"ok": True})
            if url.path == "/api/doc/translate":
                doc = STORE.get(int(data["id"]))
                names = READER.translate([i["name_he"] for i in doc["items"] if i["name_he"] and (data.get("all") or not i["name_ru"])])
                for i in doc["items"]:
                    ru = names.get(i["name_he"], "")
                    if ru:
                        i["food"] = 0 if ru.startswith("!") else 1
                    i["name_ru"] = i["name_ru"] or ru.lstrip("!").strip()
                STORE.set_items(doc["id"], doc["items"])
                return self._send(200, STORE.get(doc["id"]))
            if url.path == "/api/doc/food":
                return self._send(200, {"food": forward_to_food(int(data["id"]))})
            if url.path == "/api/settings":
                current = get_settings()
                current.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
                STORE.meta_set("settings", current)
                return self._send(200, {"settings": current})
            if url.path == "/api/mail/check":
                try:
                    return self._send(200, poll_mail())
                except Exception as exc:  # pylint: disable=broad-except
                    state = {"state": "error", "checked": now_iso(), "error": str(exc)}
                    STORE.meta_set("mail_state", state)
                    return self._send(200, state)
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
        log.warning("No SUPERVISOR_TOKEN: recognition, mail and Jarvis are off")
    log.info("Checks on port %d", PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
