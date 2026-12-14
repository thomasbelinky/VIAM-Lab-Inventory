#!/usr/bin/env python3
"""Lab Inventory: a quantity front end for Snipe-IT Consumables.

Standard library only (no pip installs), same shape as Printer Hub:
a ThreadingHTTPServer serving a JSON API under /api/... plus the static/ page.

It talks to Snipe-IT over its REST API and writes quantity changes straight to
each consumable's `qty` field (not the checkout endpoints), because the goal is
"how many are in the bin", not "who has one".  Every quantity change is also
recorded in a small local SQLite file (inventory.db) as an audit trail.

Run:
    python3 server.py --config config.json            # http://localhost:8081
    python3 server.py --config config.json --port 8090 --db /path/inventory.db
"""

import argparse
import base64
import csv
import hmac
import io
import json
import mimetypes
import os
import re
import sqlite3
import ssl
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# Bump on every user-visible change, add a CHANGELOG line (newest first), and keep
# PAGE_VERSION at the top of static/app.js equal to it. Open browser tabs compare the
# two and offer a reload after a deploy.
VERSION = "1.0.0"
CHANGELOG = [
    "1.0.0 - First Meerkat release: stdlib server, SQLite audit log with daily backups, "
    "bulk edit, edit form, paste/drag photos, CSV import/export.",
]

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = (BASE_DIR / "static").resolve()
MAX_BODY = 30 * 1024 * 1024  # photos arrive as base64 inside JSON

# Filled in by configure() / main().
CONFIG = {}
SSL_CTX = None
DB_PATH = None
DATA_DIR = None


# ---------------------------------------------------------------------------
# Config: config.json (gitignored) + .env secrets (gitignored)
# ---------------------------------------------------------------------------

def load_env_file(path):
    """Tiny .env reader for running by hand. Never overrides a variable that is
    already set, so the systemd EnvironmentFile (or your shell) always wins."""
    path = Path(path)
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def resolve_env_refs(value):
    """Config values written as "env:NAME" are read from the environment."""
    if isinstance(value, str) and value.startswith("env:"):
        return os.environ.get(value[4:].strip(), "")
    if isinstance(value, dict):
        return {k: resolve_env_refs(v) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_env_refs(v) for v in value]
    return value


def load_config(path):
    path = Path(path)
    if not path.is_file():
        raise SystemExit(f"Config not found: {path}\nCopy config.example.json to config.json and fill it in.")
    try:
        cfg = resolve_env_refs(json.loads(path.read_text(encoding="utf-8")))
    except ValueError as e:
        raise SystemExit(f"{path} is not valid JSON: {e}")
    url = (cfg.get("snipeit_url") or "").strip().rstrip("/")
    if not url or "example.com" in url:
        raise SystemExit(f"Set snipeit_url in {path} to your real Snipe-IT address.")
    if not (cfg.get("snipeit_api_token") or "").strip():
        raise SystemExit("snipeit_api_token is empty. Put SNIPEIT_API_TOKEN=... in .env "
                         "(config.json refers to it as \"env:SNIPEIT_API_TOKEN\").")
    cfg["snipeit_url"] = url
    return cfg


def configure(cfg, db_path):
    """Set the module-level settings. Split out of main() so tests can call it."""
    global CONFIG, SSL_CTX, DB_PATH, DATA_DIR
    CONFIG = cfg
    SSL_CTX = ssl.create_default_context()
    if cfg.get("snipeit_verify_tls", True) is False:
        SSL_CTX.check_hostname = False
        SSL_CTX.verify_mode = ssl.CERT_NONE
    DB_PATH = Path(db_path)
    DATA_DIR = DB_PATH.parent
    init_db()


# ---------------------------------------------------------------------------
# Local SQLite: audit log of every quantity change
# ---------------------------------------------------------------------------

def db_connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_column(conn, table, column, decl):
    """Schema changes happen here in code, never by hand on the live DB."""
    cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with closing(db_connect()) as conn, conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS adjustments (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   ts TEXT NOT NULL,
                   item_id INTEGER,
                   name TEXT,
                   old_qty INTEGER,
                   new_qty INTEGER,
                   delta INTEGER,
                   note TEXT
               )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_adjustments_ts ON adjustments(ts)")


def log_adjustment(name, old_qty, new_qty, delta, note="", item_id=None):
    """Best effort: a logging problem must never fail the actual stock change."""
    try:
        with closing(db_connect()) as conn, conn:
            conn.execute(
                "INSERT INTO adjustments (ts, item_id, name, old_qty, new_qty, delta, note) VALUES (?,?,?,?,?,?,?)",
                (datetime.now().isoformat(timespec="seconds"), item_id, name, old_qty, new_qty, delta, note),
            )
    except sqlite3.Error as e:
        print(f"[warn] could not write audit log: {e}", file=sys.stderr)


BACKUP_RE = re.compile(r"^inventory-\d{4}-\d{2}-\d{2}\.db$")


def daily_backup():
    """Once a day copy the live DB to backups/inventory-YYYY-MM-DD.db using SQLite's
    online backup (safe while running) and keep the newest N (default 30)."""
    bdir = DATA_DIR / "backups"
    bdir.mkdir(exist_ok=True)
    target = bdir / f"inventory-{date.today().isoformat()}.db"
    if not target.exists():
        tmp = bdir / (target.name + ".tmp")
        with closing(sqlite3.connect(DB_PATH)) as src, closing(sqlite3.connect(tmp)) as dst:
            src.backup(dst)
        os.replace(tmp, target)
    keep = int(CONFIG.get("backup_keep", 30))
    existing = sorted(p for p in bdir.iterdir() if BACKUP_RE.match(p.name))
    for old in existing[:-keep] if keep > 0 else []:
        old.unlink()


_last_export = None


def export_history_csv():
    """Keep a plain-text copy of the audit log at history/adjustments-log.csv
    (temp file, then os.replace). Only rewritten when something changed."""
    global _last_export
    out = DATA_DIR / "history" / "adjustments-log.csv"
    with closing(db_connect()) as conn:
        stamp = tuple(conn.execute("SELECT COUNT(*), COALESCE(MAX(id), 0) FROM adjustments").fetchone())
        if stamp == _last_export and out.exists():
            return
        rows = conn.execute(
            "SELECT ts, name, old_qty, new_qty, delta, note FROM adjustments ORDER BY id"
        ).fetchall()
    out.parent.mkdir(exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["timestamp", "name", "old_qty", "new_qty", "delta", "note"])
        for r in rows:
            w.writerow(list(r))
    os.replace(tmp, out)
    _last_export = stamp


def maintenance_loop(interval=300):
    while True:
        try:
            daily_backup()
            export_history_csv()
        except Exception:  # keep the thread alive; the next tick tries again
            traceback.print_exc()
        time.sleep(interval)


# ---------------------------------------------------------------------------
# Snipe-IT client (urllib; no third-party packages)
# ---------------------------------------------------------------------------

class ApiError(Exception):
    """A problem with the request itself (shown to the user, HTTP 4xx)."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class SnipeError(Exception):
    """Snipe-IT refused, or could not be reached (HTTP 502 to the browser)."""


def _format_messages(m):
    if isinstance(m, str):
        return m
    if isinstance(m, dict):
        return "; ".join(f"{k}: {' '.join(map(str, v)) if isinstance(v, list) else v}" for k, v in m.items())
    if isinstance(m, list):
        return "; ".join(map(str, m))
    return str(m)


def _snipe_message(raw):
    try:
        data = json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace").strip()[:200] or "(no details)"
    if isinstance(data, dict):
        for key in ("messages", "message", "error"):
            if data.get(key):
                return _format_messages(data[key])
    return str(data)[:200]


def snipeit(method, path, params=None, payload=None):
    url = CONFIG["snipeit_url"] + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url, data=data, method=method,
        headers={
            "Authorization": f"Bearer {CONFIG['snipeit_api_token']}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20, context=SSL_CTX) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        raise SnipeError(f"Snipe-IT returned {e.code}: {_snipe_message(e.read())}")
    except urllib.error.URLError as e:
        raise SnipeError(f"Could not reach Snipe-IT: {e.reason}")
    except OSError as e:
        raise SnipeError(f"Could not reach Snipe-IT: {e}")
    try:
        body = json.loads(raw)
    except ValueError:
        raise SnipeError("Snipe-IT did not send JSON back. Check snipeit_url in config.json.")
    # Snipe-IT often reports validation failures as HTTP 200 + {"status": "error"}.
    if isinstance(body, dict) and body.get("status") == "error":
        raise SnipeError(f"Snipe-IT said: {_format_messages(body.get('messages', 'unknown error'))}")
    return body


def unwrap(data):
    """Create/update replies are {status, messages, payload}; GET-single is the raw object."""
    if isinstance(data, dict) and "payload" in data:
        return data["payload"]
    return data


def parse_int(value, label="value"):
    try:
        return int(str(value).strip())
    except ValueError:
        try:
            f = float(str(value).strip())
        except ValueError:
            raise ApiError(400, f"{label} must be a whole number (got {value!r})")
        if f != int(f):
            raise ApiError(400, f"{label} must be a whole number (got {value!r})")
        return int(f)


# ---------------------------------------------------------------------------
# Category / Location / Manufacturer / Supplier: type a name, we find or create it
# ---------------------------------------------------------------------------

LOOKUP_PATHS = {
    "category": "/api/v1/categories",
    "location": "/api/v1/locations",
    "manufacturer": "/api/v1/manufacturers",
    "supplier": "/api/v1/suppliers",
}


def fetch_lookup_rows(kind):
    params = {"limit": 500}
    if kind == "category":
        params["category_type"] = "consumable"
    return snipeit("GET", LOOKUP_PATHS[kind], params=params).get("rows", [])


def resolve_or_create(kind, name, cache=None):
    """Case-insensitive match on an existing one, else create it. `cache` (a dict)
    lets a long operation such as a CSV import avoid re-fetching the lists per row."""
    name = (name or "").strip()
    if not name:
        return None
    if cache is not None:
        rows = cache.setdefault(kind, fetch_lookup_rows(kind))
    else:
        rows = fetch_lookup_rows(kind)
    for row in rows:
        if (row.get("name") or "").strip().lower() == name.lower():
            return row.get("id")
    payload = {"name": name}
    if kind == "category":
        payload["category_type"] = "consumable"
    created = unwrap(snipeit("POST", LOOKUP_PATHS[kind], payload=payload))
    if not created or not created.get("id"):
        raise SnipeError(f"Snipe-IT did not create the {kind} '{name}'.")
    if cache is not None:
        cache[kind].append({"id": created["id"], "name": name})
    return created["id"]


# ---------------------------------------------------------------------------
# Consumables
# ---------------------------------------------------------------------------

def consumable_to_row(row):
    image = row.get("image")
    image_url = image if (image and str(image).startswith("http")) else None
    return {
        "id": row.get("id"),
        "name": row.get("name"),
        "category": (row.get("category") or {}).get("name"),
        "location": (row.get("location") or {}).get("name"),
        "manufacturer": (row.get("manufacturer") or {}).get("name"),
        "supplier": (row.get("supplier") or {}).get("name"),
        "model_number": row.get("model_number"),
        "item_no": row.get("item_no"),
        "order_number": row.get("order_number"),
        "min_amt": row.get("min_amt"),
        "purchase_cost": row.get("purchase_cost"),
        "notes": row.get("notes"),
        "qty": row.get("qty"),
        "image_url": image_url,
    }


def all_consumables_raw(sort=True):
    rows, offset, limit = [], 0, 200
    while True:
        params = {"limit": limit, "offset": offset}
        if sort:
            params.update(sort="name", order="asc")
        data = snipeit("GET", "/api/v1/consumables", params=params)
        page = data.get("rows", [])
        rows.extend(page)
        offset += limit
        if offset >= data.get("total", 0) or not page:
            break
    return rows


def build_create_payload(body, cache=None):
    """Shared by the Add form and the CSV importer."""
    name = (body.get("name") or "").strip()
    if not name:
        return None, "Name is required"
    category_id = resolve_or_create("category", body.get("category"), cache)
    if not category_id:
        return None, "Category is required"

    payload = {"name": name, "qty": parse_int(body.get("qty") or 0, "Quantity"), "category_id": category_id}
    for kind in ("manufacturer", "location", "supplier"):
        found = resolve_or_create(kind, body.get(kind), cache)
        if found:
            payload[f"{kind}_id"] = found
    for field in ("model_number", "item_no", "order_number", "notes"):
        if body.get(field):
            payload[field] = body[field]
    if body.get("purchase_cost") not in (None, ""):
        payload["purchase_cost"] = body["purchase_cost"]
    if body.get("min_amt") not in (None, ""):
        payload["min_amt"] = parse_int(body["min_amt"], "Min. qty")
    if body.get("image"):
        payload["image"] = body["image"]  # base64 data URI; Snipe-IT stores it as a file
    return payload, None


# ---------------------------------------------------------------------------
# HTTP plumbing
# ---------------------------------------------------------------------------

class Raw:
    """A non-JSON response (the CSV download)."""

    def __init__(self, body, content_type, headers=None):
        self.body, self.content_type, self.headers = body, content_type, headers or {}


class Req:
    def __init__(self, handler):
        self.handler = handler
        self._body = None

    def body(self):
        if self._body is None:
            n = int(self.handler.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ApiError(413, "That upload is too large.")
            self._body = self.handler.rfile.read(n) if n else b""
        return self._body

    def json(self):
        raw = self.body()
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            raise ApiError(400, "Request body is not valid JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "Request body must be a JSON object")
        return data


ROUTES = []


def route(method, pattern):
    rx = re.compile("^" + pattern + "$")

    def deco(fn):
        ROUTES.append((method, rx, fn))
        return fn

    return deco


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------

@route("GET", "/api/version")
def api_version(req):
    return {"version": VERSION, "changelog": CHANGELOG[:5]}


@route("GET", "/api/lookups")
def api_lookups(req):
    def names(kind):
        return sorted(r["name"] for r in fetch_lookup_rows(kind) if r.get("name"))

    return {
        "categories": names("category"),
        "locations": names("location"),
        "manufacturers": names("manufacturer"),
        "suppliers": names("supplier"),
    }


@route("GET", "/api/consumables")
def api_list(req):
    return [consumable_to_row(r) for r in all_consumables_raw()]


@route("POST", r"/api/consumables/(\d+)/adjust")
def api_adjust(req, item_id):
    """Add or subtract `delta` from the current qty. Never goes below 0."""
    item_id = int(item_id)
    body = req.json()
    delta = parse_int(body.get("delta", 0), "delta")
    current = snipeit("GET", f"/api/v1/consumables/{item_id}")
    old_qty = int(current.get("qty") or 0)
    new_qty = max(0, old_qty + delta)
    snipeit("PATCH", f"/api/v1/consumables/{item_id}", payload={"qty": new_qty})
    log_adjustment(current.get("name"), old_qty, new_qty, new_qty - old_qty, str(body.get("note", "")), item_id)
    return {"id": item_id, "name": current.get("name"), "old_qty": old_qty, "new_qty": new_qty}


@route("POST", r"/api/consumables/(\d+)/set")
def api_set(req, item_id):
    """Set qty to an exact value (handy after a physical recount)."""
    item_id = int(item_id)
    new_qty = max(0, parse_int(req.json().get("qty", 0), "Quantity"))
    current = snipeit("GET", f"/api/v1/consumables/{item_id}")
    old_qty = int(current.get("qty") or 0)
    snipeit("PATCH", f"/api/v1/consumables/{item_id}", payload={"qty": new_qty})
    log_adjustment(current.get("name"), old_qty, new_qty, new_qty - old_qty, "manual set", item_id)
    return {"id": item_id, "name": current.get("name"), "old_qty": old_qty, "new_qty": new_qty}


@route("POST", "/api/consumables/bulk")
def api_bulk(req):
    """Many quantity changes in one request (Bulk edit mode).

    Body: {"changes": [{"id": 12, "delta": 5}, ...]}.  Deltas, not absolute numbers, so
    a count that changed in Snipe-IT while you were editing still gets your +5 on top.
    Each item is independent: one failure doesn't block the rest."""
    changes = req.json().get("changes")
    if not isinstance(changes, list) or not changes:
        raise ApiError(400, "No changes provided")
    results, errors = [], []
    for change in changes:
        try:
            item_id = parse_int(change["id"], "id")
            delta = parse_int(change["delta"], "delta")
        except (KeyError, TypeError, ApiError):
            errors.append({"id": change.get("id") if isinstance(change, dict) else None, "error": "Bad change entry"})
            continue
        if delta == 0:
            continue
        try:
            current = snipeit("GET", f"/api/v1/consumables/{item_id}")
            old_qty = int(current.get("qty") or 0)
            new_qty = max(0, old_qty + delta)
            snipeit("PATCH", f"/api/v1/consumables/{item_id}", payload={"qty": new_qty})
            log_adjustment(current.get("name"), old_qty, new_qty, new_qty - old_qty, "bulk", item_id)
            results.append({"id": item_id, "name": current.get("name"), "old_qty": old_qty, "new_qty": new_qty})
        except SnipeError as e:
            errors.append({"id": item_id, "error": str(e)})
    return {"results": results, "errors": errors}


@route("POST", "/api/consumables")
def api_create(req):
    payload, error = build_create_payload(req.json())
    if error:
        raise ApiError(400, error)
    created = unwrap(snipeit("POST", "/api/v1/consumables", payload=payload))
    if not created or not created.get("id"):
        raise ApiError(502, "Snipe-IT did not return the new item. Check its response/logs.")
    log_adjustment(created.get("name", payload["name"]), 0, payload["qty"], payload["qty"], "created", created.get("id"))
    return consumable_to_row(created)


@route("PATCH", r"/api/consumables/(\d+)")
def api_update(req, item_id):
    """Edit details. Quantity is left to the +/- and set controls (own debounce + audit log)."""
    item_id = int(item_id)
    body = req.json()
    name = (body.get("name") or "").strip()
    if not name:
        raise ApiError(400, "Name is required")
    category_id = resolve_or_create("category", body.get("category"))
    if not category_id:
        raise ApiError(400, "Category is required")

    payload = {
        "name": name,
        "category_id": category_id,
        # null clears the field when it was emptied in the form
        "manufacturer_id": resolve_or_create("manufacturer", body.get("manufacturer")),
        "location_id": resolve_or_create("location", body.get("location")),
        "supplier_id": resolve_or_create("supplier", body.get("supplier")),
        "model_number": (body.get("model_number") or "").strip() or None,
        "notes": (body.get("notes") or "").strip() or None,
        "min_amt": parse_int(body["min_amt"], "Min. qty") if body.get("min_amt") not in (None, "") else None,
        "purchase_cost": body["purchase_cost"] if body.get("purchase_cost") not in (None, "") else None,
    }
    snipeit("PATCH", f"/api/v1/consumables/{item_id}", payload=payload)
    # Re-read: the PATCH reply doesn't always carry resolved relations/URLs the way GET does.
    return consumable_to_row(snipeit("GET", f"/api/v1/consumables/{item_id}"))


@route("POST", r"/api/consumables/(\d+)/photo")
def api_photo(req, item_id):
    """Attach/replace just the photo."""
    item_id = int(item_id)
    image = req.json().get("image")
    if not image:
        raise ApiError(400, "No image provided")
    snipeit("PATCH", f"/api/v1/consumables/{item_id}", payload={"image": image})
    # Re-read so the browser gets the resolved image URL immediately (no refresh needed).
    return consumable_to_row(snipeit("GET", f"/api/v1/consumables/{item_id}"))


# --- CSV export / import ---------------------------------------------------

EXPORT_HEADER = [
    "Name", "Category", "Manufacturer", "Model No.", "Item No.", "Location",
    "Min. QTY", "Total", "Last Unit Cost", "Order Number", "Supplier", "Notes",
]

IMPORT_HEADER_MAP = {
    "name": "name",
    "category": "category",
    "manufacturer": "manufacturer", "brand": "manufacturer",
    "model no": "model_number", "model number": "model_number", "model": "model_number",
    "item no": "item_no", "item number": "item_no", "sku": "item_no",
    "location": "location",
    "min. qty": "min_amt", "min qty": "min_amt", "min. quantity": "min_amt", "low bound": "min_amt",
    "total": "qty", "qty": "qty", "quantity": "qty",
    "last unit cost": "purchase_cost", "unit cost": "purchase_cost", "purchase cost": "purchase_cost",
    "order number": "order_number", "po": "order_number",
    "supplier": "supplier",
    "notes": "notes",
}


def normalize_header(h):
    h = h.strip().lower()
    return h if h in IMPORT_HEADER_MAP else h.rstrip(".")


@route("GET", "/api/export")
def api_export(req):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(EXPORT_HEADER)
    for row in all_consumables_raw(sort=False):
        w.writerow([
            row.get("name") or "",
            (row.get("category") or {}).get("name") or "",
            (row.get("manufacturer") or {}).get("name") or "",
            row.get("model_number") or "",
            row.get("item_no") or "",
            (row.get("location") or {}).get("name") or "",
            row.get("min_amt") or "",
            row.get("qty") or 0,
            row.get("purchase_cost") or "",
            row.get("order_number") or "",
            (row.get("supplier") or {}).get("name") or "",
            row.get("notes") or "",
        ])
    filename = f"consumables-export-{datetime.now().strftime('%Y-%m-%d')}.csv"
    return Raw(buf.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
               {"Content-Disposition": f'attachment; filename="{filename}"'})


@route("POST", "/api/import")
def api_import(req):
    """Body is the raw CSV text. Updates an existing item when the name matches
    (qty, min qty, cost, notes), otherwise creates a new one."""
    try:
        text = req.body().decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ApiError(400, "That file isn't UTF-8 text. Save it as CSV (UTF-8) and try again.")
    reader = csv.DictReader(io.StringIO(text))
    field_for_header = {}
    for raw_header in reader.fieldnames or []:
        key = normalize_header(raw_header)
        if key in IMPORT_HEADER_MAP:
            field_for_header[raw_header] = IMPORT_HEADER_MAP[key]
    if "name" not in field_for_header.values():
        raise ApiError(400, "No 'Name' column found in that CSV.")

    existing = {r["name"].strip().lower(): r for r in all_consumables_raw(sort=False) if r.get("name")}
    cache = {}
    created, updated, errors = [], [], []

    for i, raw_row in enumerate(reader, start=2):  # row 1 is the header
        record = {}
        for raw_header, value in raw_row.items():
            field = field_for_header.get(raw_header)
            if field and value is not None and value.strip() != "":
                record[field] = value.strip()
        name = record.get("name")
        if not name:
            continue  # blank/footer rows are skipped silently
        try:
            match = existing.get(name.lower())
            if match:
                update = {}
                if "qty" in record:
                    update["qty"] = max(0, parse_int(record["qty"], "Quantity"))
                if "min_amt" in record:
                    update["min_amt"] = parse_int(record["min_amt"], "Min. qty")
                if "purchase_cost" in record:
                    update["purchase_cost"] = record["purchase_cost"]
                if "notes" in record:
                    update["notes"] = record["notes"]
                if update:
                    snipeit("PATCH", f"/api/v1/consumables/{match['id']}", payload=update)
                    old_qty = int(match.get("qty") or 0)
                    if "qty" in update and update["qty"] != old_qty:
                        log_adjustment(match.get("name"), old_qty, update["qty"], update["qty"] - old_qty,
                                       "csv import", match["id"])
                        match["qty"] = update["qty"]
                updated.append(name)
            else:
                payload, error = build_create_payload(record, cache)
                if error:
                    errors.append({"row": i, "name": name, "error": error})
                    continue
                made = unwrap(snipeit("POST", "/api/v1/consumables", payload=payload))
                if not made or not made.get("id"):
                    errors.append({"row": i, "name": name, "error": "Snipe-IT did not return the new item"})
                    continue
                log_adjustment(name, 0, payload["qty"], payload["qty"], "created (csv import)", made["id"])
                existing[name.lower()] = {"id": made["id"], "name": name, "qty": payload["qty"]}
                created.append(name)
        except (SnipeError, ApiError) as e:
            errors.append({"row": i, "name": name, "error": str(e)})

    return {"created": created, "updated": updated, "errors": errors}


# ---------------------------------------------------------------------------
# Request handler
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "LabInventory"
    sys_version = ""

    def log_message(self, fmt, *args):
        if self.path.startswith("/api/version"):
            return  # open tabs poll this every minute; keep the journal readable
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PATCH(self):
        self._dispatch("PATCH")

    # -- auth: INVENTORY_PASSWORD turns on one shared password (HTTP basic, any username)
    def _authorized(self):
        password = os.environ.get("INVENTORY_PASSWORD", "")
        if not password:
            return True
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                decoded = base64.b64decode(header[6:]).decode("utf-8")
            except Exception:
                return False
            supplied = decoded.partition(":")[2]
            return hmac.compare_digest(supplied.encode("utf-8"), password.encode("utf-8"))
        return False

    def _send(self, status, body, content_type, headers=None, cache="no-store"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status, obj):
        self._send(status, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def _dispatch(self, method):
        path = urllib.parse.urlsplit(self.path).path
        try:
            if not self._authorized():
                self._send(401, b"Password required", "text/plain; charset=utf-8",
                           {"WWW-Authenticate": 'Basic realm="Lab Inventory"'})
            elif path.startswith("/api/"):
                self._api(method, path)
            elif method == "GET":
                self._static(path)
            else:
                self._send_json(405, {"error": "Method not allowed"})
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _api(self, method, path):
        path_known = False
        for route_method, rx, fn in ROUTES:
            match = rx.match(path)
            if not match:
                continue
            path_known = True
            if route_method != method:
                continue
            try:
                result = fn(Req(self), *match.groups())
            except ApiError as e:
                return self._send_json(e.status, {"error": str(e)})
            except SnipeError as e:
                return self._send_json(502, {"error": str(e)})
            except Exception:
                traceback.print_exc()
                return self._send_json(500, {"error": "Internal error. See: journalctl -u lab-inventory -n 50"})
            if isinstance(result, Raw):
                return self._send(200, result.body, result.content_type, result.headers)
            return self._send_json(200, result)
        self._send_json(405 if path_known else 404, {"error": "Method not allowed" if path_known else "Not found"})

    def _static(self, path):
        rel = "index.html" if path in ("", "/") else urllib.parse.unquote(path).lstrip("/")
        target = (STATIC_DIR / rel).resolve()
        if STATIC_DIR not in target.parents or not target.is_file():
            return self._send(404, b"Not found", "text/plain; charset=utf-8")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype, cache="no-cache")


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------

def check_page_version():
    """Warn if static/app.js forgot to bump PAGE_VERSION along with VERSION."""
    try:
        text = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    except OSError:
        return
    found = re.search(r"PAGE_VERSION\s*=\s*'([^']+)'", text)
    if not found or found.group(1) != VERSION:
        print(f"[warn] PAGE_VERSION in static/app.js ({found.group(1) if found else 'missing'}) "
              f"does not match VERSION ({VERSION}).", file=sys.stderr)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Lab Inventory (Snipe-IT quantity front end)")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8081)
    p.add_argument("--config", default=str(BASE_DIR / "config.json"))
    p.add_argument("--db", default=str(BASE_DIR / "inventory.db"))
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    load_env_file(Path(args.config).resolve().parent / ".env")
    configure(load_config(args.config), args.db)
    check_page_version()
    threading.Thread(target=maintenance_loop, daemon=True).start()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    auth = "password on" if os.environ.get("INVENTORY_PASSWORD") else "NO password (set INVENTORY_PASSWORD to require one)"
    print(f"Lab Inventory {VERSION} on http://{args.host}:{args.port}  [{auth}]  db={DB_PATH}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
