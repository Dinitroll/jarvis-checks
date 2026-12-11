"""SQLite storage for documents: receipts, bills, warranties, medical papers.

One row per document, its lines in `items`, and a full-text index over the
shop/provider name, the product and every line (Hebrew and Russian), so a
search for «утюг» or «מגבות» finds the receipt it came on.
"""

import datetime
import json
import sqlite3
import threading

KINDS = {"receipt": "Чек", "bill": "Счёт", "document": "Бумага", "warranty": "Гарантия", "medical": "Медицина", "other": "Другое"}
DOC_TYPES = ["Штраф", "Ришайон рехев", "Права", "Страховка", "Налоги", "Банк", "Договор", "Письмо", "Работа",
             "Дети и школа", "Квартира", "Госучреждения", "Другое"]
CATEGORIES = ["Продукты", "Аптека и уход", "Дом и техника", "Одежда и обувь", "Кафе и рестораны",
              "Транспорт и топливо", "Коммунальные", "Связь и интернет", "Медицина", "Дети",
              "Развлечения и подарки", "Другое"]
BILL_TYPES = ["Вода", "Электричество", "Арнона", "Газ", "Интернет и связь", "Ваад байт", "Другое"]

DOC_FIELDS = ["kind", "vendor", "vendor_he", "category", "doc_date", "total", "currency", "bill_type",
              "period_from", "period_to", "due_date", "consumption", "consumption_unit", "product",
              "warranty_until", "reimburse", "reimbursed", "person", "notes", "file", "file_hash",
              "source", "source_ref", "raw", "created", "food_sent", "warranty_notified",
              "title", "summary", "doc_type", "valid_until", "status", "ref_number", "paid_date", "reminded"]
EDITABLE = {"kind", "vendor", "category", "doc_date", "total", "bill_type", "period_from", "period_to",
            "due_date", "consumption", "consumption_unit", "product", "warranty_until", "reimburse",
            "reimbursed", "person", "notes", "title", "summary", "doc_type", "valid_until", "status", "ref_number",
            "paid_date", "reminded"}


class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.fts = True
        with self.db() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS docs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT, vendor TEXT, vendor_he TEXT, category TEXT, doc_date TEXT, total REAL,
                    currency TEXT, bill_type TEXT, period_from TEXT, period_to TEXT, due_date TEXT,
                    consumption REAL, consumption_unit TEXT, product TEXT, warranty_until TEXT,
                    reimburse TEXT, reimbursed REAL, person TEXT, notes TEXT, file TEXT, file_hash TEXT,
                    source TEXT, source_ref TEXT, raw TEXT, created TEXT, food_sent INTEGER DEFAULT 0,
                    warranty_notified INTEGER DEFAULT 0);
                CREATE INDEX IF NOT EXISTS docs_date ON docs(doc_date);
                CREATE INDEX IF NOT EXISTS docs_hash ON docs(file_hash);
                CREATE TABLE IF NOT EXISTS items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id INTEGER, name_he TEXT, name_ru TEXT,
                    qty REAL, unit TEXT, price REAL, code TEXT);
                CREATE INDEX IF NOT EXISTS items_doc ON items(doc_id);
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
            """)
            dcols = {r[1] for r in conn.execute("PRAGMA table_info(docs)")}
            for col in ("title TEXT", "summary TEXT", "doc_type TEXT", "valid_until TEXT", "status TEXT",
                        "ref_number TEXT", "paid_date TEXT", "reminded TEXT"):
                if col.split()[0] not in dcols:
                    conn.execute(f"ALTER TABLE docs ADD COLUMN {col}")
            conn.execute("""CREATE TABLE IF NOT EXISTS attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id INTEGER, file TEXT, role TEXT, note TEXT, created TEXT)""")
            cols = {r[1] for r in conn.execute("PRAGMA table_info(items)")}
            for col in ("food INTEGER", "tech INTEGER", "tech_dismissed INTEGER"):
                if col.split()[0] not in cols:
                    conn.execute(f"ALTER TABLE items ADD COLUMN {col}")
            conn.execute("""CREATE TABLE IF NOT EXISTS warranties (
                id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id INTEGER, item_id INTEGER, product TEXT,
                until TEXT, price REAL, notified INTEGER DEFAULT 0, created TEXT)""")
            if not conn.execute("SELECT 1 FROM warranties LIMIT 1").fetchone():
                conn.execute("INSERT INTO warranties(doc_id, product, until, price, notified, created) "
                             "SELECT id, coalesce(product, vendor), warranty_until, total, warranty_notified, created FROM docs "
                             "WHERE warranty_until IS NOT NULL AND warranty_until!=''")
            try:
                conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS search USING fts5(body, doc_id UNINDEXED, "
                             "tokenize='unicode61 remove_diacritics 2')")
            except sqlite3.OperationalError:
                self.fts = False

    def db(self):
        conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return _Conn(conn)

    # ---------------- meta ----------------
    def meta_get(self, key, default=None):
        with self.db() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def meta_set(self, key, value):
        with self.lock, self.db() as conn:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                         (key, json.dumps(value, ensure_ascii=False)))

    # ---------------- documents ----------------
    def add(self, doc, items):
        doc = {k: doc.get(k) for k in DOC_FIELDS}
        doc["created"] = doc.get("created") or datetime.datetime.now().isoformat(timespec="seconds")
        with self.lock, self.db() as conn:
            cols = ", ".join(DOC_FIELDS)
            cur = conn.execute(f"INSERT INTO docs({cols}) VALUES ({', '.join('?' for _ in DOC_FIELDS)})",
                               [doc[k] for k in DOC_FIELDS])
            doc_id = cur.lastrowid
            for it in items:
                conn.execute("INSERT INTO items(doc_id, name_he, name_ru, qty, unit, price, code, food, tech) VALUES (?,?,?,?,?,?,?,?,?)",
                             (doc_id, it.get("he"), it.get("ru"), it.get("qty"), it.get("unit"), it.get("price"),
                              it.get("code"), it.get("food"), it.get("tech")))
            self._index(conn, doc_id)
        return doc_id

    def update(self, doc_id, fields):
        fields = {k: v for k, v in fields.items() if k in EDITABLE or k in ("file", "food_sent", "warranty_notified")}
        if not fields:
            return
        with self.lock, self.db() as conn:
            conn.execute(f"UPDATE docs SET {', '.join(k + '=?' for k in fields)} WHERE id=?",
                         list(fields.values()) + [doc_id])
            self._index(conn, doc_id)

    def set_items(self, doc_id, items):
        """Rewrite the lines in place (ids kept, so warranties stay attached)."""
        with self.lock, self.db() as conn:
            for it in items:
                conn.execute("UPDATE items SET name_he=?, name_ru=?, qty=?, unit=?, price=?, food=?, tech=? WHERE id=? AND doc_id=?",
                             (it.get("name_he"), it.get("name_ru"), it.get("qty"), it.get("unit"), it.get("price"),
                              it.get("food"), it.get("tech"), it.get("id"), doc_id))
            self._index(conn, doc_id)

    # ---------------- warranties ----------------
    def add_warranty(self, doc_id, product, until, item_id=None, price=None):
        with self.lock, self.db() as conn:
            cur = conn.execute("INSERT INTO warranties(doc_id, item_id, product, until, price, created) VALUES (?,?,?,?,?,?)",
                               (doc_id, item_id, product, until, price, datetime.datetime.now().isoformat(timespec="seconds")))
            return cur.lastrowid

    def update_warranty(self, wid, product=None, until=None):
        with self.lock, self.db() as conn:
            conn.execute("UPDATE warranties SET product=coalesce(?, product), until=coalesce(?, until), notified=0 WHERE id=?",
                         (product, until, wid))

    def delete_warranty(self, wid):
        with self.lock, self.db() as conn:
            conn.execute("DELETE FROM warranties WHERE id=?", (wid,))

    def mark_warranty_notified(self, wid):
        with self.lock, self.db() as conn:
            conn.execute("UPDATE warranties SET notified=1 WHERE id=?", (wid,))

    def dismiss_item(self, item_id):
        with self.lock, self.db() as conn:
            conn.execute("UPDATE items SET tech_dismissed=1 WHERE id=?", (item_id,))

    def warranty_candidates(self):
        """Appliances and gadgets on receipts that have no warranty yet and were not waved away."""
        with self.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT i.id AS item_id, i.doc_id, coalesce(nullif(i.name_ru,''), i.name_he) AS product, i.name_he, i.price, "
                "d.vendor, d.doc_date FROM items i JOIN docs d ON d.id=i.doc_id "
                "WHERE i.tech=1 AND coalesce(i.tech_dismissed,0)=0 "
                "AND NOT EXISTS (SELECT 1 FROM warranties w WHERE w.item_id=i.id) ORDER BY d.doc_date DESC")]

    def delete(self, doc_id):
        with self.lock, self.db() as conn:
            row = conn.execute("SELECT file FROM docs WHERE id=?", (doc_id,)).fetchone()
            conn.execute("DELETE FROM docs WHERE id=?", (doc_id,))
            conn.execute("DELETE FROM items WHERE doc_id=?", (doc_id,))
            conn.execute("DELETE FROM warranties WHERE doc_id=?", (doc_id,))
            extra = [r["file"] for r in conn.execute("SELECT file FROM attachments WHERE doc_id=?", (doc_id,))]
            conn.execute("DELETE FROM attachments WHERE doc_id=?", (doc_id,))
            if self.fts:
                conn.execute("DELETE FROM search WHERE doc_id=?", (doc_id,))
        return ([row["file"]] if row and row["file"] else []) + extra

    def _index(self, conn, doc_id):
        if not self.fts:
            return
        d = conn.execute("SELECT vendor, vendor_he, product, notes, bill_type, category, person, title, summary, doc_type, "
                         "ref_number FROM docs WHERE id=?", (doc_id,)).fetchone()
        lines = conn.execute("SELECT name_he, name_ru FROM items WHERE doc_id=?", (doc_id,)).fetchall()
        body = " ".join(str(x) for x in list(d or []) + [v for r in lines for v in r] if x)
        conn.execute("DELETE FROM search WHERE doc_id=?", (doc_id,))
        conn.execute("INSERT INTO search(body, doc_id) VALUES (?, ?)", (body, doc_id))

    def get(self, doc_id):
        with self.db() as conn:
            row = conn.execute("SELECT * FROM docs WHERE id=?", (doc_id,)).fetchone()
            if not row:
                return None
            doc = dict(row)
            doc["items"] = [dict(r) for r in conn.execute(
                "SELECT i.id, name_he, name_ru, qty, unit, i.price, code, food, tech, tech_dismissed, w.id AS warranty_id, "
                "w.until AS warranty_until FROM items i LEFT JOIN warranties w ON w.item_id=i.id "
                "WHERE i.doc_id=? ORDER BY i.id", (doc_id,))]
            doc["warranties"] = [dict(r) for r in conn.execute(
                "SELECT id, item_id, product, until FROM warranties WHERE doc_id=? ORDER BY until", (doc_id,))]
            doc["attachments"] = [dict(r) for r in conn.execute(
                "SELECT id, file, role, note, created FROM attachments WHERE doc_id=? ORDER BY id", (doc_id,))]
        doc.pop("raw", None)
        return doc

    def find_duplicate(self, file_hash=None, vendor=None, doc_date=None, total=None, exclude=None):
        with self.db() as conn:
            if file_hash:
                row = conn.execute("SELECT id FROM docs WHERE file_hash=?", (file_hash,)).fetchone()
                if row:
                    return row["id"]
            if vendor and doc_date and total:
                row = conn.execute("SELECT id FROM docs WHERE vendor=? AND doc_date=? AND abs(total-?)<0.01 AND id!=?",
                                   (vendor, doc_date, total, exclude or -1)).fetchone()
                if row:
                    return row["id"]
        return None

    # ---------------- attachments ----------------
    def add_attachment(self, doc_id, rel, role="other", note=None):
        with self.lock, self.db() as conn:
            return conn.execute("INSERT INTO attachments(doc_id, file, role, note, created) VALUES (?,?,?,?,?)",
                                (doc_id, rel, role, note, datetime.datetime.now().isoformat(timespec="seconds"))).lastrowid

    def attachment(self, att_id):
        with self.db() as conn:
            row = conn.execute("SELECT * FROM attachments WHERE id=?", (att_id,)).fetchone()
        return dict(row) if row else None

    def delete_attachment(self, att_id):
        with self.lock, self.db() as conn:
            row = conn.execute("SELECT file FROM attachments WHERE id=?", (att_id,)).fetchone()
            conn.execute("DELETE FROM attachments WHERE id=?", (att_id,))
        return row["file"] if row else None

    def open_items(self):
        """Documents and bills still to be paid or answered."""
        with self.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT id, kind, title, vendor, doc_type, bill_type, due_date, total, ref_number, doc_date, reminded FROM docs "
                "WHERE coalesce(status,'')='open' ORDER BY coalesce(due_date,'9999')")]

    def valid_items(self):
        with self.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT id, title, vendor, doc_type, valid_until, reminded FROM docs WHERE coalesce(valid_until,'')!='' "
                "ORDER BY valid_until")]

    def list(self, q=None, kind=None, category=None, month=None, year=None, reimburse=None, limit=300,
             date_from=None, date_to=None, status=None):
        where, args = [], []
        matches = {}
        if q:
            ids = self.search_ids(q)
            if not ids:
                return [], {}
            where.append(f"id IN ({','.join('?' for _ in ids)})")
            args += ids
            matches = self.matching_items(q, ids)
        if kind:
            where.append("kind=?")
            args.append(kind)
        if category:
            where.append("category=?")
            args.append(category)
        if month:
            where.append("substr(doc_date,1,7)=?")
            args.append(month)
        if year:
            where.append("substr(doc_date,1,4)=?")
            args.append(str(year))
        if reimburse:
            where.append("reimburse=?")
            args.append(reimburse)
        if status:
            where.append("coalesce(status,'')=?")
            args.append(status)
        if date_from:
            where.append("doc_date>=?")
            args.append(date_from)
        if date_to:
            where.append("doc_date<=?")
            args.append(date_to)
        sql = ("SELECT d.*, (SELECT count(*) FROM items i WHERE i.doc_id=d.id) AS n_items FROM docs d"
               + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY doc_date DESC, id DESC LIMIT ?")
        with self.db() as conn:
            rows = [dict(r) for r in conn.execute(sql, args + [limit])]
        for r in rows:
            r.pop("raw", None)
        return rows, matches

    def search_ids(self, q):
        words = [w for w in q.replace('"', " ").split() if w]
        if not words:
            return []
        with self.db() as conn:
            if self.fts:
                expr = " AND ".join(f'"{w}"*' for w in words)
                try:
                    return [r["doc_id"] for r in conn.execute("SELECT doc_id FROM search WHERE search MATCH ?", (expr,))]
                except sqlite3.OperationalError:
                    pass
            like = " AND ".join("(d.vendor LIKE ? OR d.product LIKE ? OR d.notes LIKE ? OR EXISTS (SELECT 1 FROM items i "
                                "WHERE i.doc_id=d.id AND (i.name_he LIKE ? OR i.name_ru LIKE ?)))" for _ in words)
            args = [a for w in words for a in [f"%{w}%"] * 5]
            return [r["id"] for r in conn.execute(f"SELECT id FROM docs d WHERE {like}", args)]

    def matching_items(self, q, ids):
        words = [w.lower() for w in q.split() if w]
        out = {}
        with self.db() as conn:
            rows = conn.execute(f"SELECT doc_id, name_he, name_ru, qty, price FROM items WHERE doc_id IN "
                                f"({','.join('?' for _ in ids)})", ids).fetchall()
        for r in rows:
            text = f"{r['name_he'] or ''} {r['name_ru'] or ''}".lower()
            if any(w in text for w in words):
                out.setdefault(r["doc_id"], []).append(dict(r))
        return out

    # ---------------- summaries ----------------
    def spending(self, start, end):
        """Totals by category and by kind for doc_date in [start, end)."""
        with self.db() as conn:
            cats = [dict(r) for r in conn.execute(
                "SELECT coalesce(category,'Другое') AS category, round(sum(total),2) AS total, count(*) AS n FROM docs "
                "WHERE doc_date>=? AND doc_date<? AND (kind NOT IN ('warranty','document') OR (kind='document' AND status='paid')) AND total IS NOT NULL "
                "GROUP BY 1 ORDER BY 2 DESC", (start, end))]
        return cats

    def items_summary(self, start, end, limit=200):
        """What was bought in [start, end): one row per product, summed over receipts."""
        with self.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT coalesce(nullif(i.name_ru,''), i.name_he) AS name, "
                "round(sum(coalesce(i.qty,1)),3) AS qty, max(i.unit) AS unit, round(sum(i.price),2) AS total, "
                "count(DISTINCT i.doc_id) AS times, max(d.doc_date) AS last, max(i.food) AS food "
                "FROM items i JOIN docs d ON d.id=i.doc_id WHERE d.doc_date>=? AND d.doc_date<? AND i.price IS NOT NULL "
                "GROUP BY lower(coalesce(nullif(i.name_ru,''), i.name_he)) ORDER BY total DESC LIMIT ?", (start, end, limit))]

    def vendors(self, start, end):
        with self.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT vendor, round(sum(total),2) AS total, count(*) AS n FROM docs WHERE doc_date>=? AND doc_date<? "
                "AND total IS NOT NULL AND (kind NOT IN ('warranty','document') OR (kind='document' AND status='paid')) GROUP BY vendor ORDER BY 2 DESC LIMIT 15", (start, end))]

    def months(self, n=12):
        today = datetime.date.today().replace(day=1)
        firsts = []
        y, m = today.year, today.month
        for _ in range(n):
            firsts.append(f"{y:04d}-{m:02d}")
            m -= 1
            if m == 0:
                y, m = y - 1, 12
        with self.db() as conn:
            rows = {r["m"]: r["t"] for r in conn.execute(
                "SELECT substr(doc_date,1,7) AS m, round(sum(total),2) AS t FROM docs WHERE (kind NOT IN ('warranty','document') OR (kind='document' AND status='paid')) "
                "AND total IS NOT NULL GROUP BY 1")}
        return [{"month": f, "total": rows.get(f, 0)} for f in reversed(firsts)]

    def bills(self, year=None, bill_type=None):
        where, args = ["kind='bill'"], []
        if year:
            where.append("substr(coalesce(period_to, doc_date),1,4)=?")
            args.append(str(year))
        if bill_type:
            where.append("bill_type=?")
            args.append(bill_type)
        with self.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT id, bill_type, vendor, doc_date, period_from, period_to, due_date, total, consumption, "
                f"consumption_unit FROM docs WHERE {' AND '.join(where)} ORDER BY coalesce(period_to, doc_date) DESC", args)]

    def warranties(self):
        with self.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT w.id, w.doc_id, w.item_id, w.product, w.until, coalesce(w.price, d.total) AS price, w.notified, "
                "d.vendor, d.doc_date FROM warranties w JOIN docs d ON d.id=w.doc_id ORDER BY w.until")]

    def all_for_export(self):
        with self.db() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT id, kind, doc_date, vendor, category, total, bill_type, period_from, period_to, consumption, "
                "consumption_unit, product, warranty_until, reimburse, person, notes, source FROM docs ORDER BY doc_date")]


class _Conn:
    """sqlite3 connection as a context manager that commits and closes."""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, exc_type, *_):
        if exc_type is None:
            self.conn.commit()
        self.conn.close()
