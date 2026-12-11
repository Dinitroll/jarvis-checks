"""Reading documents: photos, PDFs, web pages, Osher Ad (Pairzon) links, e-mail bodies.

Recognition goes through Home Assistant's AI task (Claude). The answer is kept
compact (lines as short arrays) so that a long supermarket receipt fits in one
response.
"""

import datetime
import html.parser
import json
import logging
import re
import urllib.parse
import urllib.request

from store import BILL_TYPES, CATEGORIES, DOC_TYPES

log = logging.getLogger("reader")

PROMPT = """Это документ из Израиля (чаще на иврите): кассовый чек, счёт за коммунальные услуги, гарантийный талон,
медицинская квитанция, подтверждение оплаты или любая другая бумага (штраф, письмо, ришайон рехев, страховка, договор…).
Распознай его. Ответь ТОЛЬКО JSON, без пояснений и без ```:
{"kind": "receipt" | "bill" | "document" | "payment" | "warranty" | "medical" | "other",
 "vendor": "магазин или организация по-русски: известные сети по-русски (Ошер Ад, Шуферсаль, Рами Леви, Супер-Фарм, KSP, Ивори…), иначе транслитерацией; для коммунальных — название и в скобках что это, например «Мей Ришон (вода)»",
 "vendor_he": "название как на документе",
 "category": одна из CATS,
 "date": "YYYY-MM-DD — дата покупки или выставления счёта",
 "total": итог к оплате числом,
 "bill": null или {"type": одна из BILLS, "period_from": "YYYY-MM-DD", "period_to": "YYYY-MM-DD", "due_date": "YYYY-MM-DD",
          "consumption": расход числом или null, "unit": "м³" | "кВт·ч" | null,
          "autopay": true если оплата спишется сама (הוראת קבע, חיוב בכרטיס אשראי)},
 "warranty": null или {"product": "что за вещь по-русски", "months": срок гарантии в месяцах},
 "medical": null или {"provider": "клиника, аптека, врач", "person": "на кого (имя как на документе) или null",
          "reimbursable": true если это стоит подать на возврат в купат холим или страховку},
 "document": null или {"type": одна из DOCTYPES, "title": "коротко по-русски: «Штраф за парковку», «Ришайон рехев Mazda 3»",
          "summary": "3–6 предложений по-русски простыми словами: что это за бумага, от кого, о чём, что нужно сделать, до какого числа, сколько платить и что будет, если не сделать",
          "issuer": "кто выдал (по-русски с ивритом в скобках)", "due_date": "YYYY-MM-DD — до когда оплатить/ответить/сделать, или null",
          "valid_until": "YYYY-MM-DD — до когда действует (права, ришайон рехев, страховка, паспорт), или null",
          "amount": сумма к оплате или null, "ref": "номер штрафа/дела/счёта/полиса для сверки с оплатой или null",
          "action_needed": true если нужно что-то оплатить или сделать},
 "payment": null или {"paid_to": "кому заплатили", "ref": "номер штрафа/счёта, за который оплата", "amount": сумма, "date": "YYYY-MM-DD"},
 "items": [["строка на иврите", "коротко по-русски в именительном падеже", количество, сумма строки, 1 если это еда или напиток, иначе 0, 1 если это техника или вещь, на которую обычно дают гарантию (бытовая техника, электроника, инструмент, мебель), иначе 0], ...]}
Правила: kind=payment — подтверждение оплаты (אישור תשלום, קבלה על תשלום) штрафа, счёта или налога, а не покупка в магазине.
kind=document — штраф (דו"ח), письмо, уведомление, ришайон рехев (רישיון רכב), права, страховка, договор, налоги, банк, школа и любые бумаги,
которые не чек и не коммунальный счёт. Номера удостоверений личности и банковских счетов в summary не переписывай. kind=bill для воды, электричества, арноны, газа, интернета, связи, ваад байта. kind=medical для врачей,
анализов, лекарств по рецепту, стоматолога, очков, если документ про лечение. Обычный чек магазина техники — receipt,
но если на нём указан срок гарантии (אחריות), заполни warranty. Весовой товар: количество = вес в кг.
Не включай в items пакеты, залог за бутылки, отдельные строки скидок (вычти скидку из суммы строки), итоги и оплату.
Для счетов items можно не заполнять. Бренды пиши как звучат (שוופס — Швепс), не подменяй."""
PROMPT = PROMPT.replace("DOCTYPES", json.dumps(DOC_TYPES, ensure_ascii=False)).replace("CATS", json.dumps(CATEGORIES, ensure_ascii=False)).replace(
    "BILLS", json.dumps(BILL_TYPES, ensure_ascii=False))

UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
      "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
SKIP_LINES = re.compile(r"מיחזור|פיקדון|שקית|קופון|עיגול")


def http_get(url, timeout=40):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "he,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), resp.headers.get("Content-Type", ""), resp.geturl()


def to_float(value):
    try:
        return float(str(value).replace(",", "").replace("₪", "").strip())
    except (TypeError, ValueError):
        return None


def parse_json(raw):
    if isinstance(raw, (dict, list)):
        return raw
    match = re.search(r"[\{\[].*[\}\]]", str(raw or ""), re.S)
    if not match:
        raise RuntimeError("ИИ не вернул данные")
    return json.loads(match.group(0))


def iso_date(value):
    m = re.search(r"(\d{4})-(\d\d)-(\d\d)", str(value or ""))
    if m:
        return m.group(0)
    m = re.search(r"(\d{1,2})[./](\d{1,2})[./](\d{2,4})", str(value or ""))
    if m:
        d, mo, y = m.groups()
        y = int(y) + (2000 if len(y) == 2 else 0)
        try:
            return datetime.date(y, int(mo), int(d)).isoformat()
        except ValueError:
            return None
    return None


class Reader:
    def __init__(self, ha, ai_entity):
        self.ha = ha
        self.ai_entity = ai_entity  # () -> entity id

    def ai(self, instructions, attachment=None, timeout=180):
        payload = {"task_name": "jarvis checks", "instructions": instructions, "entity_id": self.ai_entity()}
        if attachment:
            payload["attachments"] = [attachment]
        resp = self.ha.call_service("ai_task", "generate_data", payload, return_response=True, timeout=timeout)
        return parse_json((resp or {}).get("data"))

    # ---------------- recognition ----------------
    def recognize(self, attachment=None, text=None):
        tail = ("\n\nДокумент пришёл текстом (страница или письмо):\n" + text[:30000]) if text else ""
        try:
            return normalize(self.ai(PROMPT + tail, attachment))
        except Exception as exc:  # pylint: disable=broad-except
            if "token limit" not in str(exc):
                raise
        # a long receipt: shorter lines, then no lines at all
        log.info("long document, retrying with short lines")
        short = PROMPT.replace('[["строка на иврите", "коротко по-русски в именительном падеже", количество, сумма строки, 1 если это еда или напиток, иначе 0], ...]',
                               '[["", "коротко по-русски, 1–3 слова", количество, сумма строки, 1 если еда, иначе 0], ...] (иврит не пиши)')
        try:
            return normalize(self.ai(short + tail, attachment))
        except Exception as exc:  # pylint: disable=broad-except
            if "token limit" not in str(exc):
                raise
        data = normalize(self.ai(PROMPT + "\nВАЖНО: items оставь пустым списком []." + tail, attachment))
        data["note"] = "чек длинный — позиции не распознаны"
        return data

    def translate(self, names, size=15):
        out = {}
        for start in range(0, len(names), size):
            chunk = names[start:start + size]
            prompt = ("Переведи названия товаров с израильского чека на русский: коротко, в именительном падеже, как в "
                      "списке покупок. Бренды пиши как звучат (שוופס — Швепс, תנובה — Тнува), не подменяй. "
                      "Если это не еда и не напиток (химия, посуда, текстиль, косметика, пакеты), поставь в начале «!» — "
                      "например «!Кухонные полотенца». Если это техника или вещь, на которую обычно дают гарантию "
                      "(бытовая техника, электроника, инструмент, мебель), поставь в начале «#» — например «#Утюг Браун». Ответь ТОЛЬКО JSON-массивом строк той же длины и в том же порядке:\n"
                      + json.dumps(chunk, ensure_ascii=False))
            try:
                answer = self.ai(prompt, timeout=120)
            except Exception as exc:  # pylint: disable=broad-except
                log.warning("translate: %s", exc)
                if size > 5 and "token limit" in str(exc):
                    out.update(self.translate(chunk, 5))
                    continue
                answer = []
            for he, ru in zip(chunk, answer if isinstance(answer, list) else []):
                out[he] = str(ru).strip()
        return out

    def categorize(self, vendor_he, names):
        prompt = ("Это чек израильского магазина «" + vendor_he + "». Позиции: " + json.dumps(names[:30], ensure_ascii=False)
                  + "\nОтветь ТОЛЬКО JSON: {\"vendor\": \"название магазина по-русски\", \"category\": одна из "
                  + json.dumps(CATEGORIES, ensure_ascii=False) + "}")
        try:
            return self.ai(prompt, timeout=60)
        except Exception:  # pylint: disable=broad-except
            return {}

    # ---------------- links ----------------
    def from_link(self, url):
        """Returns (parsed, original_bytes, ext). parsed is normalize()'d."""
        match = re.search(r"https?://\S+", url or "")
        if not match:
            raise ValueError("это не ссылка")
        url = match.group(0).rstrip(").,")
        body, ctype, final = http_get(url)
        doc = pairzon_doc(final)
        if doc is not None:
            return self.from_pairzon(doc), json.dumps(doc, ensure_ascii=False).encode(), "json"
        for _hop in range(2):
            if "pdf" in ctype or body[:4] == b"%PDF":
                return None, body, "pdf"
            if ctype.startswith("image/"):
                return None, body, "png" if "png" in ctype else "jpg"
            page = PageText()
            page.feed(body.decode("utf-8", "replace"))
            text = page.text()
            if len(re.findall(r"\d+\.\d\d", text)) >= 2:
                return self.recognize(text=text), text.encode(), "txt"
            nxt = next((l for l in page.links if re.search(r"\.pdf|pdf|receipt|invoice|document|download", l, re.I)), None)
            if not nxt:
                break
            body, ctype, final = http_get(urllib.parse.urljoin(final, nxt))
        raise RuntimeError("страница открывается только в браузере — сделай скриншот и загрузи как фото")

    def from_pairzon(self, d):
        store = d.get("store") or {}
        chain = ((store.get("business") or {}).get("name") or "").strip()
        date = next((str(v) for k, v in d.items() if re.search("date|time|created", k, re.I) and v), "")
        lines = []
        for it in d.get("items") or []:
            he = (it.get("name") or "").strip()
            price = to_float(it.get("total")) or to_float(it.get("price")) or 0
            if not he or SKIP_LINES.search(he) or price <= 0:
                continue
            weight = to_float(it.get("weight"))
            qty = round(weight / 1000, 3) if weight else (to_float(it.get("quantity")) or 1)
            lines.append({"he": he, "qty": qty, "unit": "кг" if weight else "шт", "price": price,
                          "code": str(it.get("code") or "") or None})
        names = self.translate([l["he"] for l in lines]) if lines else {}
        for l in lines:
            ru = names.get(l["he"], "")
            l["food"] = 0 if ru[:1] in "!#" and ru else (1 if ru else None)
            l["tech"] = 1 if ru.startswith("#") else 0
            l["ru"] = ru.lstrip("!#").strip()
        known = {"אושר עד": ("Ошер Ад", "Продукты")}
        vendor, category = known.get(chain, (None, None))
        if not vendor:
            guess = self.categorize(chain, [l["he"] for l in lines])
            vendor, category = guess.get("vendor") or chain, guess.get("category") or "Другое"
        if store.get("name"):
            vendor_he = f"{chain}, {store.get('name')}"
        else:
            vendor_he = chain
        return {"kind": "receipt", "vendor": vendor, "vendor_he": vendor_he, "category": category,
                "date": iso_date(date) or datetime.date.today().isoformat(), "total": to_float(d.get("total")),
                "bill": None, "warranty": None, "medical": None, "items": lines}


def pairzon_doc(final_url):
    parts = urllib.parse.urlparse(final_url)
    q = urllib.parse.parse_qs(parts.query)
    if "pairzon.com" not in parts.netloc or not q.get("id"):
        return None
    api = f"{parts.scheme}://{parts.netloc}/v1.0/documents/{q['id'][0]}?p={q.get('p', [''])[0]}"
    raw, _ct, _f = http_get(api)
    return json.loads(raw.decode("utf-8", "replace"))


def normalize(data):
    """AI answer -> one shape, whatever the model put where."""
    items = []
    for it in data.get("items") or []:
        if isinstance(it, list):
            he, ru, qty, price, food, tech = (list(it) + [None] * 6)[:6]
            items.append({"he": he, "ru": ru, "qty": to_float(qty), "price": to_float(price),
                          "food": None if food is None else int(bool(to_float(food))),
                          "tech": int(bool(to_float(tech))) if tech is not None else 0})
        elif isinstance(it, dict):
            items.append({"he": it.get("he") or it.get("name"), "ru": it.get("ru"), "qty": to_float(it.get("qty")),
                          "price": to_float(it.get("price")), "food": it.get("food"), "tech": it.get("tech")})
    kind = data.get("kind") if data.get("kind") in ("receipt", "bill", "document", "payment", "warranty", "medical", "other") else "other"
    category = data.get("category") if data.get("category") in CATEGORIES else None
    bill = data.get("bill") if isinstance(data.get("bill"), dict) else None
    if kind == "bill" and not category:
        category = "Связь и интернет" if bill and bill.get("type") == "Интернет и связь" else "Коммунальные"
    if kind == "medical" and not category:
        category = "Медицина"
    document = data.get("document") if isinstance(data.get("document"), dict) else None
    payment = data.get("payment") if isinstance(data.get("payment"), dict) else None
    return {"kind": kind, "vendor": (data.get("vendor") or "").strip(), "vendor_he": (data.get("vendor_he") or "").strip(),
            "category": category or "Другое", "date": iso_date(data.get("date")), "total": to_float(data.get("total")),
            "bill": bill, "warranty": data.get("warranty") if isinstance(data.get("warranty"), dict) else None,
            "medical": data.get("medical") if isinstance(data.get("medical"), dict) else None, "items": items,
            "document": document, "payment": payment}


def add_months(date_iso, months):
    try:
        d = datetime.date.fromisoformat(date_iso)
        months = int(float(months))
    except (TypeError, ValueError):
        return None
    y, m = divmod(d.month - 1 + months, 12)
    day = min(d.day, [31, 29 if (d.year + y) % 4 == 0 else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m])
    return datetime.date(d.year + y, m + 1, day).isoformat()


class PageText(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self.links, self._skip = [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "head"):
            self._skip += 1
        a = dict(attrs)
        for key in ("href", "src"):
            if a.get(key):
                self.links.append(a[key])
        if tag in ("tr", "div", "p", "br", "li", "table"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "head") and self._skip:
            self._skip -= 1
        if tag in ("td", "th"):
            self.parts.append(" | ")

    def handle_data(self, data):
        if not self._skip and data.strip():
            self.parts.append(data.strip() + " ")

    def text(self):
        text = re.sub(r"[ \t]+", " ", "".join(self.parts))
        return re.sub(r"\n\s*\n+", "\n", text).strip()
