"""Show things on the TV: Jarvis writes a page into /config/www/jarvis/tv/ (served by Home Assistant at
/local/jarvis/tv/...) and opens it in the TV's browser.

Pages get random names and are deleted after PAGE_TTL seconds: /local needs no login, so a page must
not stay guessable or around for long.
"""
import html
import json
import logging
import os
import re
import shutil
import time
import urllib.request
import uuid

log = logging.getLogger("tv")
PAGE_TTL = 1800

STYLE = """
html,body{margin:0;background:#0b0d12;color:#f2f4f8;font-family:-apple-system,"Segoe UI",Roboto,Arial,sans-serif}
body{padding:3vw 5vw;font-size:2.4vw;line-height:1.35}
h1{font-size:4vw;margin:0 0 2vw;color:#7cc4ff;font-weight:600}
h2{font-size:3vw;margin:2.5vw 0 1vw;color:#9fd3ff}h3{font-size:2.6vw;margin:2vw 0 .8vw}
ul,ol{margin:.5vw 0 1vw 2vw;padding:0}li{margin:.4vw 0}
table{border-collapse:collapse;margin:1vw 0;min-width:50%}td,th{border:1px solid #2b3240;padding:.6vw 1.2vw;text-align:left}
th{background:#161b26;color:#9fd3ff}code{background:#161b26;padding:0 .4vw;border-radius:.3vw}
.check{list-style:none;margin-left:0}.check li:before{content:"☐  ";color:#7cc4ff}
.img{display:flex;justify-content:center}.img img{max-width:100%;max-height:82vh;border-radius:1vw}
svg{max-width:100%;height:auto;max-height:80vh;display:block;margin:1vw auto;background:#111622;border-radius:1vw}
.foot{position:fixed;right:3vw;bottom:2vw;font-size:1.4vw;color:#5b6475}
"""


def _inline(text):
    t = html.escape(text)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*", r"<i>\1</i>", t)
    return re.sub(r"`(.+?)`", r"<code>\1</code>", t)


def _clean_svg(svg):
    svg = re.sub(r"<script.*?</script>", "", svg, flags=re.S | re.I)
    svg = re.sub(r"\son\w+\s*=\s*(\"[^\"]*\"|'[^']*')", "", svg, flags=re.I)
    return re.sub(r"(href\s*=\s*[\"'])\s*javascript:[^\"']*", r"\1#", svg, flags=re.I)


def markdown(text):
    """A small Markdown subset: headings, lists, tables, bold/italic, ```svg``` blocks for drawings."""
    out, lines, i = [], (text or "").replace("\r", "").split("\n"), 0
    while i < len(lines):
        line = lines[i].rstrip()
        if line.strip().startswith("```"):
            lang = line.strip()[3:].strip().lower()
            j = i + 1
            while j < len(lines) and not lines[j].strip().startswith("```"):
                j += 1
            body = "\n".join(lines[i + 1:j])
            out.append(_clean_svg(body) if lang == "svg" or body.lstrip().startswith("<svg") else f"<pre>{html.escape(body)}</pre>")
            i = j + 1
            continue
        if line.lstrip().startswith("<svg"):
            j = i
            while j < len(lines) and "</svg>" not in lines[j]:
                j += 1
            out.append(_clean_svg("\n".join(lines[i:j + 1])))
            i = j + 1
            continue
        m = re.match(r"^(#{1,3})\s+(.*)", line)
        if m:
            n = len(m.group(1))
            out.append(f"<h{n}>{_inline(m.group(2))}</h{n}>")
        elif line.strip().startswith("|"):
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                    rows.append(cells)
                i += 1
            head, *body = rows or [[]]
            out.append("<table><tr>" + "".join(f"<th>{_inline(c)}</th>" for c in head) + "</tr>" +
                       "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in body) + "</table>")
            continue
        elif re.match(r"^\s*([-*•]|\d+[.)])\s+", line):
            ordered = bool(re.match(r"^\s*\d", line))
            items = []
            while i < len(lines) and re.match(r"^\s*([-*•]|\d+[.)])\s+", lines[i]):
                items.append(re.sub(r"^\s*([-*•]|\d+[.)])\s+", "", lines[i]))
                i += 1
            tag = "ol" if ordered else "ul"
            out.append(f"<{tag}>" + "".join(f"<li>{_inline(x)}</li>" for x in items) + f"</{tag}>")
            continue
        elif line.strip():
            out.append(f"<p>{_inline(line)}</p>")
        i += 1
    return "\n".join(out)


class TV:
    def __init__(self, ha, config_root, media_root, ask_app, settings):
        self.ha, self.ask_app, self.settings = ha, ask_app, settings
        self.dir = os.path.join(config_root, "www", "jarvis", "tv")
        self.media_root = media_root

    # ------------------------------------------------------------------ helpers
    def player(self):
        wanted = self.settings().get("tv", {}).get("entity")
        if wanted:
            return wanted
        reg = self.ha.request({"type": "config/entity_registry/list"})
        tvs = [e["entity_id"] for e in reg if e.get("platform") == "webostv" and e["entity_id"].startswith("media_player.")
               and not e.get("disabled_by")]
        if not tvs:
            raise RuntimeError("не нашёл телевизор LG (webOS)")
        return tvs[0]

    def base_url(self):
        url = (self.settings().get("tv", {}).get("base_url") or "").strip()
        if url:
            return url.rstrip("/")
        cfg = self.ha.request({"type": "get_config"}) or {}
        if cfg.get("internal_url"):
            return cfg["internal_url"].rstrip("/")
        token = os.environ.get("SUPERVISOR_TOKEN", "")

        def sup(path):
            req = urllib.request.Request("http://supervisor" + path, headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
                return json.loads(resp.read()).get("data", {})
        try:
            ip = next((a.split("/")[0] for i in sup("/network/info").get("interfaces", []) if i.get("primary")
                       for a in (i.get("ipv4") or {}).get("address", [])), None)
            port = sup("/core/info").get("port") or 8123
        except Exception as exc:  # pylint: disable=broad-except
            log.warning("supervisor network info: %s", exc)
            ip, port = None, 8123
        if not ip:
            if cfg.get("external_url"):
                return cfg["external_url"].rstrip("/")
            raise RuntimeError("не знаю адрес Home Assistant в сети; задайте его в настройках")
        return f"http://{ip}" + ("" if port == 80 else f":{port}")

    def _cleanup(self):
        os.makedirs(self.dir, exist_ok=True)
        now = time.time()
        for name in os.listdir(self.dir):
            path = os.path.join(self.dir, name)
            try:
                if now - os.path.getmtime(path) > PAGE_TTL:
                    os.remove(path)
            except OSError:
                pass

    def _page(self, title, body, raw=None):
        self._cleanup()
        key = uuid.uuid4().hex
        doc = raw or (f"<!doctype html><html lang=ru><head><meta charset=utf-8><title>{html.escape(title)}</title>"
                      f"<style>{STYLE}</style></head><body>" + (f"<h1>{html.escape(title)}</h1>" if title else "") +
                      body + f"<div class=foot>Джарвис · {time.strftime('%H:%M')}</div></body></html>")
        with open(os.path.join(self.dir, key + ".html"), "w", encoding="utf-8") as fh:
            fh.write(doc)
        return key

    def _open(self, key):
        url = f"{self.base_url()}/local/jarvis/tv/{key}.html"
        if getattr(self, "dry", False):
            return url
        self.ha.call_service("script", "turn_on", {"variables": {"target": url}}, {"entity_id": "script.tv_open_url"})
        return url

    # ------------------------------------------------------------------ kinds
    def show(self, kind, title="", text="", query="", camera="", dry=False):
        """dry=True builds the page but leaves the TV alone (for testing)."""
        self.dry = dry
        kind = (kind or "text").lower()
        if kind == "close":
            self.ha.call_service("webostv", "button", {"entity_id": self.player(), "button": "EXIT"})
            return {"ok": True, "hint": "закрыл страницу на телевизоре"}
        if kind == "shopping":
            entity = self.settings().get("tv", {}).get("shopping") or "todo.shopping_list"
            resp = self.ha.call_service("todo", "get_items", {"status": "needs_action"}, {"entity_id": entity},
                                        return_response=True) or {}
            items = [x.get("summary") for x in (resp.get(entity) or {}).get("items", [])]
            body = ("<ul class=check>" + "".join(f"<li>{html.escape(x)}</li>" for x in items) + "</ul>") if items \
                else "<p>Список пуст.</p>"
            key = self._page(title or f"Список покупок · {len(items)}", body)
            return {"ok": True, "items": len(items), "url": self._open(key)}
        if kind == "receipt":
            res = self.ask_app("checks", "show", {"query": query}) or {}
            if res.get("error"):
                return res
            title = title or res.get("title") or "Чек"
            if res.get("html"):
                page = res["html"]
                zoom = "<style>body{zoom:1.7;background:#f4f4f2}</style>"
                page = page.replace("</head>", zoom + "</head>", 1) if "</head>" in page else zoom + page
                key = self._page(title, "", raw=page)
            elif res.get("file"):
                src = os.path.realpath(os.path.join(self.media_root, res["file"]))
                if not src.startswith(os.path.realpath(self.media_root)) or not os.path.isfile(src):
                    return {"error": "файл чека не найден"}
                ext = src.rsplit(".", 1)[-1].lower()
                self._cleanup()
                img = uuid.uuid4().hex + "." + ext
                shutil.copyfile(src, os.path.join(self.dir, img))
                inner = (f"<iframe src='{img}' style='width:100%;height:85vh;border:0;background:#fff'></iframe>" if ext == "pdf"
                         else f"<div class=img><img src='{img}'></div>")
                key = self._page(title, inner)
            else:
                return {"error": "у этого документа нет файла", "doc": res.get("doc")}
            return {"ok": True, "doc": res.get("doc"), "url": self._open(key)}
        if kind == "camera":
            cam = camera if camera.startswith("camera.") else None
            if not cam:
                sts = self.ha.request({"type": "get_states"})
                cams = [s for s in sts if s["entity_id"].startswith("camera.") and "map" not in s["entity_id"]]
                q = (camera or "").lower()
                cam = next((s["entity_id"] for s in cams if q and q in (s["attributes"].get("friendly_name", "") + s["entity_id"]).lower()),
                           cams[0]["entity_id"] if cams else None)
            if not cam:
                return {"error": "не нашёл камеру"}
            self._cleanup()
            img = uuid.uuid4().hex + ".jpg"
            self.ha.call_service("camera", "snapshot", {"filename": f"/config/www/jarvis/tv/{img}"}, {"entity_id": cam})
            for _ in range(20):
                if os.path.isfile(os.path.join(self.dir, img)):
                    break
                time.sleep(0.25)
            key = self._page(title or "Камера", f"<div class=img><img src='{img}'></div>")
            return {"ok": True, "camera": cam, "url": self._open(key)}
        # text: anything Jarvis writes itself (plans, tables, lists, explanations, drawings as SVG)
        if not (text or "").strip():
            return {"error": "нечего показывать: передай tekst"}
        key = self._page(title, markdown(text))
        return {"ok": True, "url": self._open(key)}
