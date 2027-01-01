#!/usr/bin/env python3
"""
Köpengarten 11 — renovation tracker, as a Home Assistant App.

One small web server, standard library only. Home Assistant shows it in the sidebar
through Ingress, so only people with a login on your Home Assistant can reach it.

Everything is kept in the App's own folder (/data), which Home Assistant includes in
its backups:
  /data/tracker.json     everything you have entered
  /data/changes.jsonl    who changed what, and when
  /data/history/*.json   copies of tracker.json from before changes, for undo
  /data/options.json     the App's settings (written by Home Assistant)
"""
import base64
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape as xml_escape

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", "/data")
STORE = os.path.join(DATA_DIR, "tracker.json")
HISTORY = os.path.join(DATA_DIR, "history")
CHANGES = os.path.join(DATA_DIR, "changes.jsonl")
OPTIONS = os.path.join(DATA_DIR, "options.json")
PORT = int(os.environ.get("PORT", "8099"))
DEV = os.environ.get("DEV") == "1"          # local testing: accept any client, no Ingress
INGRESS_IP = "172.30.32.2"                  # Home Assistant's Ingress proxy
KEEP_SNAPSHOTS = 300
SNAPSHOT_EVERY = 30 * 60                    # seconds between automatic undo points
MAX_BODY = 40 * 1024 * 1024

STATUSES = ["Not started", "In progress", "Blocked", "Done"]
ITEM_STATUSES = ["To choose", "Shortlisted", "Quoted", "Ordered", "Delivered", "Installed"]
COMPANY_KINDS = ["Contractor", "Supplier", "Both"]

DEFAULT_LISTS = {
    "categories": [["Heating", "Heizung"], ["Plumbing", "Sanitär"], ["Electrics", "Elektrik"],
                   ["Windows & doors", "Fenster & Türen"], ["Insulation & energy", "Dämmung & Energie"],
                   ["Roof", "Dach"], ["Walls & painting", "Wände & Maler"], ["Floors", "Böden"],
                   ["Kitchen fit-out", "Küchenmontage"], ["Bathroom fit-out", "Badeinrichtung"],
                   ["Exterior & garden", "Außen & Garten"], ["Other", "Sonstiges"]],
    "trades": ["Statiker", "Abbruch / Bauhelfer", "Elektriker", "Installateur (SHK)", "Heizungsbauer",
               "Fliesenleger", "Maler / Putzer", "Trockenbauer", "Schreiner / Tischler", "Küchenmonteur",
               "Fensterbauer", "Dachdecker", "Zimmerer", "Bodenleger", "Schornsteinfeger",
               "Garten- / Landschaftsbau", "Eigenleistung", "Sonstige"],
    "rooms": [["Cellar", "Keller", "Basement"], ["Utility room", "Hauswirtschaftsraum", "Basement"],
              ["Kitchen", "Küche", "Ground floor"], ["Living room", "Wohnzimmer", "Ground floor"],
              ["Guest toilet", "Gäste-WC", "Ground floor"], ["Hallway", "Flur", "Ground floor"],
              ["Main bathroom", "Hauptbad", "First floor"], ["Bedroom", "Schlafzimmer", "First floor"],
              ["Office", "Arbeitszimmer", "First floor"], ["Garden & façade", "Garten & Fassade", "Outside"]],
    "floors": [["Basement", "Keller"], ["Ground floor", "Erdgeschoss"], ["First floor", "1. OG"],
               ["Second floor", "2. OG"], ["Attic", "Dachgeschoss"], ["Outside", "Außen"]],
    "kinds": ["email", "call", "meeting", "site visit", "letter", "note"],
    "units": ["pcs", "Stk", "m²", "lfm", "m", "set", "tin", "roll", "pack", "pallet", "hour"],
}
DEFAULT_PURCHASE = ["Purchase price (Kaufpreis)", "Property transfer tax (Grunderwerbsteuer)",
                    "Notary (Notar)", "Land registry (Grundbuch)", "Estate agent (Makler)"]

LOCK = threading.RLock()
DB = None


# ─────────────── small helpers ───────────────

def uid():
    return uuid.uuid4().hex[:8]


def s(v, limit=20000):
    return ("" if v is None else str(v)).strip()[:limit]


def b(v):
    if isinstance(v, bool):
        return v
    return str(v or "").strip().lower() in ("yes", "true", "1", "ja", "y")


def num(v):
    """A number from anything: 1234.5, '1.234,50 €', '23,400.00 €', '1,108 €'."""
    if isinstance(v, bool):
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    t = re.sub(r"[^\d,.\-]", "", str(v or ""))
    if not t or t in "-.,":
        return 0.0
    if "," in t and "." in t:
        if t.rfind(".") > t.rfind(","):
            t = t.replace(",", "")                     # 23,400.00
        else:
            t = t.replace(".", "").replace(",", ".")   # 1.234,50
    elif "," in t:
        if re.fullmatch(r"-?\d{1,3}(,\d{3})+", t):
            t = t.replace(",", "")                     # 1,108
        else:
            t = t.replace(",", ".")                    # 12,5
    elif re.fullmatch(r"-?\d{1,3}(\.\d{3}){2,}", t):
        t = t.replace(".", "")                         # 1.234.567
    try:
        return float(t)
    except ValueError:
        return 0.0


def d(v):
    """An ISO date (YYYY-MM-DD) from '2026-09-01', '01.09.2026' or '01/09/26', else ''."""
    t = s(v)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
        return t
    m = re.fullmatch(r"(\d{1,2})[./](\d{1,2})[./](\d{2,4})", t)
    if m:
        y = m.group(3)
        y = "20" + y if len(y) == 2 else y
        return "%s-%02d-%02d" % (y, int(m.group(2)), int(m.group(1)))
    return ""


def today():
    return time.strftime("%Y-%m-%d")


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def find(rows, rid):
    rid = s(rid)
    if not rid:
        return None
    for r in rows:
        if r.get("id") == rid:
            return r
    return None


def money(x):
    x = round(float(x or 0), 2)
    return int(x) if x == int(x) else x


# ─────────────── the store ───────────────

def fresh_db():
    return {
        "version": 1,
        "budget": 0, "purchaseBudget": 0,
        "lists": {
            "categories": [{"name": n, "de": de, "budget": 0} for n, de in DEFAULT_LISTS["categories"]],
            "rooms": [{"name": n, "de": de, "floor": f} for n, de, f in DEFAULT_LISTS["rooms"]],
            "floors": [{"name": n, "de": de} for n, de in DEFAULT_LISTS["floors"]],
            "trades": list(DEFAULT_LISTS["trades"]),
            "kinds": list(DEFAULT_LISTS["kinds"]),
            "units": list(DEFAULT_LISTS["units"]),
        },
        "tasks": [], "materials": [], "contractors": [], "log": [], "payments": [],
        "purchase": [{"id": uid(), "item": x, "amount": 0, "due": "", "notes": ""} for x in DEFAULT_PURCHASE],
    }


def normalize(db):
    """Make any loaded or imported store whole: every list present, every row with an id."""
    if not isinstance(db, dict):
        raise ValueError("That file is not a tracker backup.")
    base = fresh_db()
    out = {"version": 1, "budget": money(num(db.get("budget"))), "purchaseBudget": money(num(db.get("purchaseBudget")))}
    L = db.get("lists") if isinstance(db.get("lists"), dict) else {}
    lists = {}
    for key in ("categories", "rooms", "floors"):
        rows = L.get(key) if isinstance(L.get(key), list) else base["lists"][key]
        clean = []
        for r in rows:
            if isinstance(r, str):
                r = {"name": r}
            if not isinstance(r, dict) or not s(r.get("name")):
                continue
            item = {"name": s(r.get("name"), 200), "de": s(r.get("de"), 200)}
            if key == "categories":
                item["budget"] = money(num(r.get("budget")))
            if key == "rooms":
                item["floor"] = s(r.get("floor"), 200)
            clean.append(item)
        lists[key] = clean
    for key in ("trades", "kinds", "units"):
        rows = L.get(key) if isinstance(L.get(key), list) else base["lists"][key]
        lists[key] = [s(x, 200) for x in rows if s(x)]
    out["lists"] = lists
    for key in ("tasks", "materials", "contractors", "log", "payments", "purchase"):
        rows = db.get(key) if isinstance(db.get(key), list) else (base[key] if key == "purchase" else [])
        seen, clean = set(), []
        for r in rows:
            if not isinstance(r, dict):
                continue
            r = dict(r)
            if not s(r.get("id")) or r["id"] in seen:
                r["id"] = uid()
            seen.add(r["id"])
            clean.append(r)
        out[key] = clean
    return out


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def load():
    global DB
    os.makedirs(HISTORY, exist_ok=True)
    if os.path.exists(STORE):
        with open(STORE, encoding="utf-8") as f:
            DB = normalize(json.load(f))
    else:
        DB = fresh_db()
        DB["empty"] = True            # a brand-new store: the page offers to import a backup
        write_json(STORE, DB)


def snapshot(force=False, label=""):
    """Keep a copy of the store as it is now, before it changes."""
    os.makedirs(HISTORY, exist_ok=True)
    names = sorted(n for n in os.listdir(HISTORY) if n.endswith(".json"))
    if names and not force:
        last = os.path.getmtime(os.path.join(HISTORY, names[-1]))
        if time.time() - last < SNAPSHOT_EVERY:
            return
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name, n = stamp + ".json", 1
    while os.path.exists(os.path.join(HISTORY, name)):
        n += 1
        name = "%s-%d.json" % (stamp, n)
    data = dict(DB)
    data["snapshotLabel"] = label
    write_json(os.path.join(HISTORY, name), data)
    names = sorted(x for x in os.listdir(HISTORY) if x.endswith(".json"))
    for old in names[:-KEEP_SNAPSHOTS]:
        try:
            os.remove(os.path.join(HISTORY, old))
        except OSError:
            pass


def log_change(who, what):
    line = json.dumps({"ts": now_iso(), "who": who, "what": what}, ensure_ascii=False)
    with open(CHANGES, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    try:
        if os.path.getsize(CHANGES) > 2_000_000:          # keep the log from growing forever
            with open(CHANGES, encoding="utf-8") as f:
                lines = f.readlines()
            with open(CHANGES, "w", encoding="utf-8") as f:
                f.writelines(lines[-5000:])
    except OSError:
        pass


def options():
    try:
        with open(OPTIONS, encoding="utf-8") as f:
            return json.load(f) or {}
    except (OSError, ValueError):
        return {}


# ─────────────── what the page sees ───────────────

def state(db, who=""):
    L = db["lists"]
    paid = {}
    for p in db["payments"]:
        k = s(p.get("ref"))
        if k:
            paid[k] = paid.get(k, 0) + num(p.get("amount"))
    names = {}
    for t in db["tasks"]:
        names[t["id"]] = s(t.get("desc"))
    for m in db["materials"]:
        names[m["id"]] = s(m.get("item"))
    for x in db["purchase"]:
        names[x["id"]] = s(x.get("item"))
    floor_of = {}
    for r in L["rooms"]:
        floor_of.setdefault(r["name"], r.get("floor", ""))

    tasks = []
    task_ids = {t["id"] for t in db["tasks"]}
    for t in db["tasks"]:
        room = s(t.get("room"))
        pa = round(paid.get(t["id"], 0), 2)
        inv = num(t.get("actual"))
        tasks.append({
            "id": t["id"], "cat": s(t.get("cat")), "desc": s(t.get("desc")), "room": room,
            "floor": floor_of.get(room, "") if room in floor_of else s(t.get("floor")),
            "status": s(t.get("status")) if s(t.get("status")) in STATUSES else "Not started",
            "trade": s(t.get("trade")), "who": s(t.get("who")),
            "start": d(t.get("start")), "end": d(t.get("end")),
            "qty": num(t.get("qty")), "est": num(t.get("est")), "actual": inv,
            "loan": b(t.get("loan")), "submitted": b(t.get("submitted")),
            "paid": pa > 0 and pa >= inv - 0.005, "paidAmt": pa,
            "programme": s(t.get("programme")), "refund": num(t.get("refund")),
            "refApplied": b(t.get("refApplied")), "refReceived": b(t.get("refReceived")),
            "deps": [x for x in (t.get("deps") or []) if x in task_ids and x != t["id"]],
            "depNote": s(t.get("depNote")), "notes": s(t.get("notes")),
        })
    materials = []
    for m in db["materials"]:
        q, u = num(m.get("qty")), num(m.get("unitCost"))
        total = round((q or 1) * u, 2) if u else 0
        pa = round(paid.get(m["id"], 0), 2)
        materials.append({
            "id": m["id"], "item": s(m.get("item")), "cat": s(m.get("cat")), "room": s(m.get("room")),
            "product": s(m.get("product")), "details": s(m.get("details")), "supplier": s(m.get("supplier")),
            "link": s(m.get("link")), "qty": q, "unit": s(m.get("unit")), "unitCost": u, "total": total,
            "status": s(m.get("status")) if s(m.get("status")) in ITEM_STATUSES else "To choose",
            "due": d(m.get("due")), "forTask": s(m.get("forTask")) if s(m.get("forTask")) in task_ids else "",
            "photo": s(m.get("photo")), "paid": pa > 0 and pa >= total - 0.005, "paidAmt": pa,
            "notes": s(m.get("notes")),
        })
    contractors = [{
        "id": c["id"], "name": s(c.get("name")), "kind": s(c.get("kind")) if s(c.get("kind")) in COMPANY_KINDS else "Contractor",
        "trade": s(c.get("trade")), "phone": s(c.get("phone")), "email": s(c.get("email")), "site": s(c.get("site")),
        "docs": s(c.get("docs")), "quote": num(c.get("quote")), "agreed": b(c.get("agreed")), "loan": b(c.get("loan")),
        "submitted": b(c.get("submitted")), "paid": b(c.get("paid")), "programme": s(c.get("programme")),
        "refApplied": b(c.get("refApplied")), "refReceived": b(c.get("refReceived")), "notes": s(c.get("notes")),
    } for c in db["contractors"] if s(c.get("name"))]
    log = [{
        "id": e["id"], "who": s(e.get("who")), "date": d(e.get("date")), "kind": s(e.get("kind")) or "email",
        "subject": s(e.get("subject")), "summary": s(e.get("summary")), "agreed": s(e.get("agreed")),
        "amount": num(e.get("amount")), "open": s(e.get("open")),
    } for e in db["log"] if s(e.get("who"))]
    payments = []
    for p in db["payments"]:
        amt = num(p.get("amount"))
        if not amt:
            continue
        ref = s(p.get("ref"))
        kind = s(p.get("kind")) if s(p.get("kind")) in ("task", "fixture", "purchase") else "other"
        payments.append({
            "id": p["id"], "date": d(p.get("date")), "amount": amt,
            "area": "Purchase" if s(p.get("area")) == "Purchase" else "Renovation",
            "kind": kind, "ref": ref, "name": names.get(ref) or s(p.get("name")),
            "to": s(p.get("to")), "note": s(p.get("note")),
        })
    purchase = [{
        "id": x["id"], "item": s(x.get("item")), "amount": num(x.get("amount")), "due": d(x.get("due")),
        "notes": s(x.get("notes")), "paidAmt": round(paid.get(x["id"], 0), 2),
    } for x in db["purchase"] if s(x.get("item"))]
    return {
        "budget": num(db.get("budget")), "purchaseBudget": num(db.get("purchaseBudget")),
        "purchase": purchase, "payments": payments,
        "categories": [c["name"] for c in L["categories"]],
        "catBudget": {c["name"]: num(c.get("budget")) for c in L["categories"]},
        "statuses": STATUSES, "itemStatuses": ITEM_STATUSES, "companyKinds": COMPANY_KINDS,
        "trades": L["trades"], "kinds": L["kinds"], "units": L["units"],
        "rooms": [{"name": r["name"], "de": r.get("de", ""), "floor": r.get("floor", "")} for r in L["rooms"]],
        "floors": [{"name": f["name"], "de": f.get("de", "")} for f in L["floors"]],
        "lists": L,
        "tasks": tasks, "contractors": contractors, "log": log, "materials": materials,
        "today": today(), "user": who, "empty": bool(db.get("empty")),
        "hasAI": bool(s(options().get("anthropic_api_key"))),
    }


# ─────────────── writing ───────────────

def task_fields(db, t, self_id):
    ids = {x["id"] for x in db["tasks"]}
    deps = []
    for x in t.get("deps") or []:
        x = s(x)
        if x in ids and x != self_id and x not in deps:
            deps.append(x)
    room = s(t.get("room"), 200)
    return {
        "cat": s(t.get("cat"), 200), "desc": s(t.get("desc"), 500), "room": room,
        "floor": "" if room else s(t.get("floor"), 200),
        "status": s(t.get("status")) if s(t.get("status")) in STATUSES else "Not started",
        "trade": s(t.get("trade"), 200), "who": s(t.get("who"), 200),
        "start": d(t.get("start")), "end": d(t.get("end")),
        "qty": money(num(t.get("qty"))), "est": money(num(t.get("est"))), "actual": money(num(t.get("actual"))),
        "loan": b(t.get("loan")), "submitted": b(t.get("submitted")),
        "programme": s(t.get("programme"), 200), "refund": money(num(t.get("refund"))),
        "refApplied": b(t.get("refApplied")), "refReceived": b(t.get("refReceived")),
        "deps": deps, "depNote": s(t.get("depNote"), 500), "notes": s(t.get("notes")),
    }


def upsert(rows, rid, fields):
    row = find(rows, rid)
    if row is None:
        row = {"id": uid()}
        rows.append(row)
        new = True
    else:
        new = False
    row.update(fields)
    return row, new


def op_saveTask(db, t):
    t = t or {}
    if not s(t.get("desc")):
        raise ValueError("A task needs a description.")
    existing = find(db["tasks"], t.get("id"))
    row, new = upsert(db["tasks"], t.get("id"), task_fields(db, t, existing["id"] if existing else ""))
    return ("Added task “%s”" if new else "Saved task “%s”") % row["desc"]


def op_saveContractor(db, x):
    x = x or {}
    name = s(x.get("name"), 200)
    if not name:
        raise ValueError("A contractor needs a name.")
    old = find(db["contractors"], x.get("id"))
    was = s(old.get("name")) if old else ""
    row, new = upsert(db["contractors"], x.get("id"), {
        "name": name, "kind": s(x.get("kind")) if s(x.get("kind")) in COMPANY_KINDS else "Contractor",
        "trade": s(x.get("trade"), 200), "phone": s(x.get("phone"), 100), "email": s(x.get("email"), 200),
        "site": s(x.get("site"), 1000), "docs": s(x.get("docs"), 1000), "quote": money(num(x.get("quote"))),
        "agreed": b(x.get("agreed")), "loan": b(x.get("loan")), "submitted": b(x.get("submitted")),
        "paid": b(x.get("paid")), "programme": s(x.get("programme"), 200),
        "refApplied": b(x.get("refApplied")), "refReceived": b(x.get("refReceived")), "notes": s(x.get("notes")),
    })
    if was and was != name:
        # tasks, correspondence, fixtures and payments point at a company by name: they follow a rename
        for coll, field in (("tasks", "who"), ("log", "who"), ("materials", "supplier"), ("payments", "to")):
            for r in db[coll]:
                if s(r.get(field)) == was:
                    r[field] = name
    return ("Added %s" if new else "Saved %s") % name


def op_saveMaterial(db, m):
    m = m or {}
    item = s(m.get("item"), 300)
    if not item:
        raise ValueError("An item needs a name.")
    task_ids = {t["id"] for t in db["tasks"]}
    row, new = upsert(db["materials"], m.get("id"), {
        "item": item, "cat": s(m.get("cat"), 200), "room": s(m.get("room"), 200),
        "product": s(m.get("product"), 500), "details": s(m.get("details"), 500),
        "supplier": s(m.get("supplier"), 200), "link": s(m.get("link"), 2000),
        "qty": money(num(m.get("qty"))), "unit": s(m.get("unit"), 50), "unitCost": money(num(m.get("unitCost"))),
        "status": s(m.get("status")) if s(m.get("status")) in ITEM_STATUSES else "To choose",
        "due": d(m.get("due")), "forTask": s(m.get("forTask")) if s(m.get("forTask")) in task_ids else "",
        "photo": s(m.get("photo"), 2000), "notes": s(m.get("notes")),
    })
    return ("Added fixture “%s”" if new else "Saved fixture “%s”") % item


def item_name(db, ref):
    for coll, field in (("tasks", "desc"), ("materials", "item"), ("purchase", "item")):
        r = find(db[coll], ref)
        if r:
            return s(r.get(field))
    return ""


def op_savePayment(db, p):
    p = p or {}
    amount = money(num(p.get("amount")))
    if amount <= 0:
        raise ValueError("Enter the amount that was paid.")
    kind = s(p.get("kind"))
    if kind not in ("task", "fixture", "purchase"):
        kind = "other"
    area = "Purchase" if kind == "purchase" or (kind == "other" and s(p.get("area")) == "Purchase") else "Renovation"
    ref = "" if kind == "other" else s(p.get("ref"))
    name = s(p.get("name"), 300) if kind == "other" else (item_name(db, ref) or s(p.get("name"), 300))
    row, new = upsert(db["payments"], p.get("id"), {
        "date": d(p.get("date")), "amount": amount, "area": area, "kind": kind, "ref": ref,
        "name": name, "to": s(p.get("to"), 200), "note": s(p.get("note"), 500),
    })
    return ("Recorded a payment of %s € for “%s”" if new else "Changed a payment of %s € for “%s”") % (amount, name or "other")


def op_savePurchaseCost(db, x):
    x = x or {}
    item = s(x.get("item"), 300)
    if not item:
        raise ValueError("A purchase cost needs a name.")
    row, new = upsert(db["purchase"], x.get("id"), {
        "item": item, "amount": money(num(x.get("amount"))), "due": d(x.get("due")), "notes": s(x.get("notes")),
    })
    return ("Added purchase cost “%s”" if new else "Saved purchase cost “%s”") % item


def op_saveEntry(db, e):
    e = e or {}
    who = s(e.get("who"), 200)
    if not who:
        raise ValueError("Choose who the entry is with.")
    row, new = upsert(db["log"], e.get("id"), {
        "who": who, "date": d(e.get("date")), "kind": s(e.get("kind"), 50) or "email",
        "subject": s(e.get("subject"), 500), "summary": s(e.get("summary")), "agreed": s(e.get("agreed")),
        "amount": money(num(e.get("amount"))), "open": s(e.get("open")),
    })
    return ("Logged %s with %s" if new else "Edited a %s with %s") % (row["kind"], who)


def drop_task_links(db, tid):
    for t in db["tasks"]:
        if tid in (t.get("deps") or []):
            t["deps"] = [x for x in t["deps"] if x != tid]
    for m in db["materials"]:
        if s(m.get("forTask")) == tid:
            m["forTask"] = ""


SHEETS = {"Tasks": "tasks", "Contractors": "contractors", "Correspondence": "log",
          "Materials": "materials", "Payments": "payments", "Purchase": "purchase"}
NOUNS = {"tasks": "task", "contractors": "contact", "log": "correspondence entry",
         "materials": "fixture", "payments": "payment", "purchase": "purchase cost"}


def op_deleteRow(db, p):
    p = p or {}
    coll = SHEETS.get(s(p.get("sheet")))
    rid = s(p.get("id"))
    if not coll or not rid:
        raise ValueError("Nothing to delete.")
    row = find(db[coll], rid)
    if not row:
        return ""
    db[coll] = [r for r in db[coll] if r.get("id") != rid]
    if coll == "tasks":
        drop_task_links(db, rid)
    label = row.get("desc") or row.get("name") or row.get("item") or row.get("subject") or ""
    return "Deleted %s%s" % (NOUNS[coll], " “%s”" % label if label else "")


def op_setBudget(db, v):
    db["budget"] = money(num(v))
    return "Set the renovation budget to %s €" % db["budget"]


def op_setPurchaseBudget(db, v):
    db["purchaseBudget"] = money(num(v))
    return "Set the house purchase budget to %s €" % db["purchaseBudget"]


def op_setCategoryBudget(db, p):
    p = p or {}
    want = s(p.get("category"))
    for c in db["lists"]["categories"]:
        if c["name"] == want:
            c["budget"] = money(num(p.get("amount")))
            return "Set the budget for %s to %s €" % (want, c["budget"])
    raise ValueError("That category no longer exists.")


def op_moveToPurchase(db, p):
    """Tasks or fixtures entered under the renovation that belong to buying the house."""
    p = p or {}
    moved = {}
    for coll, ids in (("tasks", p.get("tasks") or []), ("materials", p.get("materials") or [])):
        want = {s(x) for x in ids}
        keep = []
        for r in db[coll]:
            if r["id"] not in want:
                keep.append(r)
                continue
            if coll == "tasks":
                who = s(r.get("who"))
                item, amount, due = s(r.get("desc")), num(r.get("actual")) or num(r.get("est")), d(r.get("end"))
                notes = [s(r.get("notes")), "with " + who if who else "", "moved from the renovation tasks"]
            else:
                q, u, sup = num(r.get("qty")), num(r.get("unitCost")), s(r.get("supplier"))
                item, amount, due = s(r.get("item")), ((q or 1) * u if u else 0), d(r.get("due"))
                notes = [s(r.get("notes")), "from " + sup if sup else "", "moved from the renovation fixtures"]
            new = {"id": uid(), "item": item, "amount": money(amount), "due": due, "notes": " · ".join(x for x in notes if x)}
            db["purchase"].append(new)
            moved[r["id"]] = new["id"]
        db[coll] = keep
    for pay in db["payments"]:
        to = moved.get(s(pay.get("ref")))
        if to:
            pay.update({"area": "Purchase", "kind": "purchase", "ref": to})
    for old in moved:
        drop_task_links(db, old)
    n = len(moved)
    return "Moved %d item%s to the house purchase" % (n, "" if n == 1 else "s") if n else ""


LIST_REFS = {
    "categories": (("tasks", "cat"), ("materials", "cat")),
    "rooms": (("tasks", "room"), ("materials", "room")),
    "floors": (("tasks", "floor"),),
    "trades": (("tasks", "trade"), ("contractors", "trade")),
    "kinds": (("log", "kind"),),
    "units": (("materials", "unit"),),
}
LIST_NAMES = {"categories": "categories", "rooms": "rooms", "floors": "floors", "trades": "trades",
              "kinds": "kinds of contact", "units": "units"}


def op_saveLists(db, p):
    """One editable list, rows in order. A row that carries its old name ('was') is a rename,
    and every task, fixture, contact or entry that used the old name follows it."""
    p = p or {}
    key = s(p.get("key"))
    if key not in LIST_REFS:
        raise ValueError("Unknown list.")
    out, renames = [], {}
    for it in p.get("items") or []:
        if not isinstance(it, dict):
            continue
        name = s(it.get("name"), 200)
        if not name:
            continue
        was = s(it.get("was"), 200)
        if was and was != name:
            renames[was] = name
        if key in ("categories", "rooms", "floors"):
            row = {"name": name, "de": s(it.get("de"), 200)}
            if key == "categories":
                row["budget"] = money(num(it.get("budget")))
            if key == "rooms":
                row["floor"] = s(it.get("floor"), 200)
            out.append(row)
        elif name not in out:
            out.append(name)
    db["lists"][key] = out
    for coll, field in LIST_REFS[key]:
        for r in db[coll]:
            v = s(r.get(field))
            if v in renames:
                r[field] = renames[v]
    if key == "floors":
        for r in db["lists"]["rooms"]:
            if r.get("floor") in renames:
                r["floor"] = renames[r["floor"]]
    return "Updated the list of %s" % LIST_NAMES[key]


def op_applyImport(db, p):
    """Rows picked on the review screen after Claude read a file."""
    p = p or {}
    n = 0
    for c in p.get("contractors") or []:
        if s(c.get("name")):
            c = dict(c, id="")
            op_saveContractor(db, c)
            n += 1
    for t in p.get("tasks") or []:
        if s(t.get("desc")):
            op_saveTask(db, dict(t, id="", deps=[]))
            n += 1
    for m in p.get("materials") or []:
        if s(m.get("item")):
            op_saveMaterial(db, dict(m, id=""))
            n += 1
    if num(p.get("budget")) > 0:
        db["budget"] = money(num(p.get("budget")))
        n += 1
    return "Added %d item%s read from a file" % (n, "" if n == 1 else "s") if n else ""


def op_importBackup(db, data):
    new = normalize(data)
    db.clear()
    db.update(new)
    return "Loaded a backup (%d tasks, %d contacts, %d payments)" % (len(new["tasks"]), len(new["contractors"]), len(new["payments"]))


def op_restore(db, name):
    name = s(name)
    if not re.fullmatch(r"[\w.\-]+\.json", name):
        raise ValueError("Unknown undo point.")
    path = os.path.join(HISTORY, name)
    if not os.path.exists(path):
        raise ValueError("That undo point is gone.")
    with open(path, encoding="utf-8") as f:
        new = normalize(json.load(f))
    db.clear()
    db.update(new)
    return "Went back to the state of %s" % label_of(name)


def label_of(name):
    m = re.match(r"(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})", name)
    return "%s.%s.%s %s:%s" % (m.group(3), m.group(2), m.group(1), m.group(4), m.group(5)) if m else name


# ─────────────── dates hiding in the text ───────────────

MONTHS = {"januar": 1, "jänner": 1, "februar": 2, "märz": 3, "maerz": 3, "april": 4, "mai": 5, "juni": 6,
          "juli": 7, "august": 8, "september": 9, "oktober": 10, "november": 11, "dezember": 12}


def find_dates(text, when):
    found, seen = [], set()

    def ctx(i):
        return re.sub(r"\s+", " ", text[max(0, i - 70):i + 70]).strip()[:120]

    def push(iso, c):
        try:
            dt.date.fromisoformat(iso)
        except ValueError:
            return
        if (iso, c) in seen:
            return
        seen.add((iso, c))
        found.append({"d": iso, "what": c})

    for m in re.finditer(r"(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{2,4})", text):
        y = m.group(3)
        y = "20" + y if len(y) == 2 else y
        push("%s-%02d-%02d" % (y, int(m.group(2)), int(m.group(1))), ctx(m.start()))
    for m in re.finditer(r"(\d{1,2})\.\s*([A-Za-zäöüÄÖÜ]+)\s*(\d{4})?", text):
        mon = MONTHS.get(m.group(2).lower())
        if not mon:
            continue
        y = m.group(3) or (when[:4] if when else str(dt.date.today().year))
        push("%s-%02d-%02d" % (y, mon, int(m.group(1))), ctx(m.start()))
    for m in re.finditer(r"\bKW\s*(\d{1,2})\b", text, re.I):
        week = int(m.group(1))
        if not 1 <= week <= 53:
            continue
        year = int(when[:4]) if when else dt.date.today().year
        jan4 = dt.date(year, 1, 4)
        monday = jan4 - dt.timedelta(days=jan4.weekday()) + dt.timedelta(weeks=week - 1)
        push(monday.isoformat(), "KW %d — %s" % (week, ctx(m.start())))
    return found[:8]


def op_suggestDates(db, eid):
    e = find(db["log"], eid)
    if not e:
        return []
    text = "\n".join(s(e.get(k)) for k in ("subject", "summary", "agreed"))
    return find_dates(text, d(e.get("date")))


def op_getHistory(db, _):
    changes = []
    try:
        with open(CHANGES, encoding="utf-8") as f:
            lines = f.readlines()[-400:]
        for ln in reversed(lines):
            try:
                changes.append(json.loads(ln))
            except ValueError:
                pass
    except OSError:
        pass
    snaps = []
    for n in sorted((x for x in os.listdir(HISTORY) if x.endswith(".json")), reverse=True)[:120]:
        snaps.append({"name": n, "label": label_of(n), "size": os.path.getsize(os.path.join(HISTORY, n))})
    return {"changes": changes, "snapshots": snaps}


READS = {"getState": None, "suggestDates": op_suggestDates, "getHistory": op_getHistory}
WRITES = {
    "saveTask": op_saveTask, "saveContractor": op_saveContractor, "saveMaterial": op_saveMaterial,
    "savePayment": op_savePayment, "savePurchaseCost": op_savePurchaseCost, "saveEntry": op_saveEntry,
    "deleteRow": op_deleteRow, "setBudget": op_setBudget, "setPurchaseBudget": op_setPurchaseBudget,
    "setCategoryBudget": op_setCategoryBudget, "moveToPurchase": op_moveToPurchase, "saveLists": op_saveLists,
    "applyImport": op_applyImport, "importBackup": op_importBackup, "restore": op_restore,
}
# changes that remove or replace a lot: always keep an undo point right before them
BIG = {"deleteRow", "moveToPurchase", "saveLists", "applyImport", "importBackup", "restore"}


def dispatch(fn, arg, who):
    if fn == "getState":
        with LOCK:
            return state(DB, who)
    if fn in READS:
        with LOCK:
            return READS[fn](DB, arg)
    if fn not in WRITES:
        raise ValueError("Unknown action: %s" % fn)
    with LOCK:
        work = json.loads(json.dumps(DB))          # change a copy; keep the store untouched if it fails
        what = WRITES[fn](work, arg)
        if fn in BIG or DB.get("empty") is not True:
            snapshot(force=fn in BIG, label=what)
        work.pop("empty", None)
        DB.clear()
        DB.update(work)
        write_json(STORE, DB)
        if what:
            log_change(who, what)
        return state(DB, who)


# ─────────────── reading files with Claude ───────────────

def extract(files, who):
    opts = options()
    key = s(opts.get("anthropic_api_key"))
    if not key:
        raise ValueError("Add an Anthropic API key in the App's Configuration tab to read files.")
    model = s(opts.get("model")) or "claude-sonnet-5-6"
    with LOCK:
        L = DB["lists"]
        cats = ", ".join(c["name"] for c in L["categories"])
        rooms = ", ".join(r["name"] for r in L["rooms"])
        trades = ", ".join(L["trades"])
        people = ", ".join(s(c.get("name")) for c in DB["contractors"])
        have = "\n".join("- " + s(t.get("desc")) for t in DB["tasks"][:80])
    content = []
    for f in files[:10]:
        name = s(f.get("name"), 200) or "file"
        if f.get("text") is not None:
            content.append({"type": "text", "text": "File “%s”:\n%s" % (name, s(f.get("text"), 60000))})
            continue
        data = s(f.get("data"), MAX_BODY)
        mime = s(f.get("mime")) or "image/jpeg"
        if mime == "application/pdf":
            content.append({"type": "document", "source": {"type": "base64", "media_type": mime, "data": data}})
        elif mime in ("image/jpeg", "image/png", "image/gif", "image/webp"):
            content.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}})
    if not content:
        raise ValueError("Those files can't be read. Use screenshots, photos, PDFs, CSV or text.")
    content.append({"type": "text", "text": PROMPT.format(today=today(), cats=cats, rooms=rooms, trades=trades,
                                                          people=people or "none yet", have=have or "none yet")})
    body = json.dumps({"model": model, "max_tokens": 6000, "messages": [{"role": "user", "content": content}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, method="POST", headers={
        "content-type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            res = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read().decode()).get("error", {}).get("message", "")
        except Exception:
            pass
        raise ValueError("Claude couldn't read the file (%s). %s" % (e.code, detail))
    except urllib.error.URLError as e:
        raise ValueError("Home Assistant couldn't reach Claude: %s" % e.reason)
    text = "".join(x.get("text", "") for x in res.get("content", []) if x.get("type") == "text")
    text = re.sub(r"```(?:json)?", "", text)
    try:
        j = json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        raise ValueError("Claude's answer couldn't be understood. Try a clearer screenshot or fewer pages.")
    cat_names = {c["name"] for c in L["categories"]}
    room_names = {r["name"] for r in L["rooms"]}
    fix = lambda v, ok: s(v) if s(v) in ok else ""
    out = {"budget": num(j.get("budget")) or 0, "note": s(j.get("note"), 500), "tasks": [], "materials": [], "contractors": []}
    for t in j.get("tasks") or []:
        if isinstance(t, dict) and s(t.get("desc")):
            out["tasks"].append({"desc": s(t.get("desc"), 300), "cat": fix(t.get("cat"), cat_names), "room": fix(t.get("room"), room_names),
                                 "trade": s(t.get("trade"), 100), "who": s(t.get("who"), 200), "start": d(t.get("start")), "end": d(t.get("end")),
                                 "est": money(num(t.get("est"))), "actual": money(num(t.get("actual"))), "notes": s(t.get("notes"), 2000)})
    for m in j.get("materials") or []:
        if isinstance(m, dict) and s(m.get("item")):
            out["materials"].append({"item": s(m.get("item"), 300), "cat": fix(m.get("cat"), cat_names), "room": fix(m.get("room"), room_names),
                                     "product": s(m.get("product"), 300), "details": s(m.get("details"), 300), "supplier": s(m.get("supplier"), 200),
                                     "link": s(m.get("link"), 2000), "qty": money(num(m.get("qty"))), "unit": s(m.get("unit"), 30),
                                     "unitCost": money(num(m.get("unitCost"))), "notes": s(m.get("notes"), 2000)})
    for c in j.get("contractors") or []:
        if isinstance(c, dict) and s(c.get("name")):
            out["contractors"].append({"name": s(c.get("name"), 200), "kind": s(c.get("kind")) if s(c.get("kind")) in COMPANY_KINDS else "Contractor",
                                       "trade": s(c.get("trade"), 100), "phone": s(c.get("phone"), 60), "email": s(c.get("email"), 200),
                                       "site": s(c.get("site"), 500), "quote": money(num(c.get("quote"))), "notes": s(c.get("notes"), 2000)})
    return out


PROMPT = """You are filling in a German house-renovation tracker (house: Köpengarten 11, Swisttal-Odendorf). Today is {today}.
The attached files may be screenshots, photos, PDFs or CSV/text: contractor quotes (Angebot, Kostenvoranschlag), invoices (Rechnung),
product pages, shopping lists, handwritten notes, chats, spreadsheets.

Find three kinds of things:
- tasks: work someone has to do (labour). A quote or invoice line for work is a task.
- materials: things to buy, i.e. fixtures and finishes (a tile, a tap, a mirror, an appliance, flooring), often from a product page or shop.
- contractors: companies or people who do work or sell things, with their contact details and the total quoted.

Answer with ONLY one JSON object, no prose and no code fences, in exactly this shape:
{{"note": string, "budget": number|null,
 "tasks": [{{"desc": string, "cat": string, "room": string, "trade": string, "who": string, "start": "YYYY-MM-DD"|"", "end": "YYYY-MM-DD"|"", "est": number, "actual": number, "notes": string}}],
 "materials": [{{"item": string, "cat": string, "room": string, "product": string, "details": string, "supplier": string, "link": string, "qty": number, "unit": string, "unitCost": number, "notes": string}}],
 "contractors": [{{"name": string, "kind": "Contractor"|"Supplier"|"Both", "trade": string, "phone": string, "email": string, "site": string, "quote": number, "notes": string}}]}}

Rules:
- "note": one short English sentence saying what the file is (e.g. "Roof quote from Büschkes, 14 positions, 97,000 € gross").
- "cat" must be one of: {cats}. "room" must be one of: {rooms}, or "" if the whole house or unclear.
- "trade": prefer one of: {trades}.
- "who" / "supplier": the company's name. Known contacts: {people}. Use the same spelling if it is one of them.
- Amounts are numbers in EUR without symbols. German "1.234,56" means 1234.56. Use gross (brutto) amounts when both are shown.
  A quote or estimate goes in "est" (actual 0); an invoice goes in "actual".
- Group the small positions of one trade into a handful of meaningful tasks rather than copying every line; put the position numbers in "notes".
- Do not invent anything that is not in the files. Skip subtotal and VAT lines.
- "budget": only if the file states a total renovation budget or loan amount for the renovation, else null.
- Task descriptions in English; keep German technical terms in brackets where useful.
Tasks already in the tracker (do not propose these again):
{have}
"""


# ─────────────── export ───────────────

def sheet_rows(db):
    st = state(db)
    T = lambda rows, cols: [[c[0] for c in cols]] + [[c[1](r) for c in cols] for r in rows]
    task_name = {t["id"]: t["desc"] for t in st["tasks"]}
    yn = lambda v: "Yes" if v else "No"
    return [
        ("Tasks", T(st["tasks"], [
            ("Category", lambda r: r["cat"]), ("Task", lambda r: r["desc"]), ("Room", lambda r: r["room"]), ("Floor", lambda r: r["floor"]),
            ("Status", lambda r: r["status"]), ("Trade (Gewerk)", lambda r: r["trade"]), ("Contractor", lambda r: r["who"]),
            ("Start", lambda r: r["start"]), ("Target end", lambda r: r["end"]), ("How many", lambda r: r["qty"] or ""),
            ("Estimated €", lambda r: r["est"] or ""), ("Invoiced €", lambda r: r["actual"] or ""), ("Bank loan", lambda r: yn(r["loan"])),
            ("Invoice submitted", lambda r: yn(r["submitted"])), ("Paid", lambda r: yn(r["paid"])), ("Paid €", lambda r: r["paidAmt"] or ""),
            ("Refund programme", lambda r: r["programme"]), ("Refund €", lambda r: r["refund"] or ""),
            ("Refund applied", lambda r: yn(r["refApplied"])), ("Refund received", lambda r: yn(r["refReceived"])),
            ("Depends on (tasks)", lambda r: " · ".join(task_name.get(x, x) for x in r["deps"])),
            ("Notes", lambda r: r["notes"]), ("ID", lambda r: r["id"])])),
        ("Fixtures", T(st["materials"], [
            ("Item", lambda r: r["item"]), ("Category", lambda r: r["cat"]), ("Room", lambda r: r["room"]),
            ("Product / model", lambda r: r["product"]), ("Details (size, colour, finish)", lambda r: r["details"]),
            ("Supplier", lambda r: r["supplier"]), ("Link", lambda r: r["link"]), ("Qty", lambda r: r["qty"] or ""),
            ("Unit", lambda r: r["unit"]), ("Unit cost €", lambda r: r["unitCost"] or ""), ("Total €", lambda r: r["total"] or ""),
            ("Status", lambda r: r["status"]), ("Expected delivery", lambda r: r["due"]),
            ("For task", lambda r: task_name.get(r["forTask"], "")), ("Photo", lambda r: r["photo"]),
            ("Paid €", lambda r: r["paidAmt"] or ""), ("Notes", lambda r: r["notes"]), ("ID", lambda r: r["id"])])),
        ("Contractors", T(st["contractors"], [
            ("Name / company", lambda r: r["name"]), ("Kind", lambda r: r["kind"]), ("Trade (Gewerk)", lambda r: r["trade"]),
            ("Phone", lambda r: r["phone"]), ("Email", lambda r: r["email"]), ("Website", lambda r: r["site"]),
            ("Documents", lambda r: r["docs"]), ("Quoted €", lambda r: r["quote"] or ""), ("Agreed with", lambda r: yn(r["agreed"])),
            ("Bank loan", lambda r: yn(r["loan"])), ("Invoice submitted", lambda r: yn(r["submitted"])), ("Paid", lambda r: yn(r["paid"])),
            ("Refund programme", lambda r: r["programme"]), ("Refund applied", lambda r: yn(r["refApplied"])),
            ("Refund received", lambda r: yn(r["refReceived"])), ("Notes", lambda r: r["notes"]), ("ID", lambda r: r["id"])])),
        ("Correspondence", T(st["log"], [
            ("Contractor", lambda r: r["who"]), ("Date", lambda r: r["date"]), ("Kind", lambda r: r["kind"]),
            ("Subject", lambda r: r["subject"]), ("What it was about", lambda r: r["summary"]),
            ("Agreed (one per line)", lambda r: r["agreed"]), ("Amount named €", lambda r: r["amount"] or ""),
            ("Still open (one per line)", lambda r: r["open"]), ("ID", lambda r: r["id"])])),
        ("Payments", T(sorted(st["payments"], key=lambda p: p["date"] or "9999"), [
            ("Date", lambda r: r["date"]), ("Amount €", lambda r: r["amount"]), ("Area", lambda r: r["area"]),
            ("Kind", lambda r: r["kind"]), ("For", lambda r: r["name"]), ("Paid to", lambda r: r["to"]),
            ("Note", lambda r: r["note"]), ("ID", lambda r: r["id"])])),
        ("Purchase", T(st["purchase"], [
            ("Item", lambda r: r["item"]), ("Amount €", lambda r: r["amount"] or ""), ("Due", lambda r: r["due"]),
            ("Paid €", lambda r: r["paidAmt"] or ""), ("Notes", lambda r: r["notes"]), ("ID", lambda r: r["id"])])),
        ("Categories", [["Category", "German", "Category budget €"]] +
         [[c["name"], c.get("de", ""), c.get("budget") or ""] for c in st["lists"]["categories"]]),
        ("Rooms", [["Room", "German", "Floor"]] + [[r["name"], r.get("de", ""), r.get("floor", "")] for r in st["lists"]["rooms"]]),
        ("Budgets", [["Budget", "€"], ["Renovation", st["budget"]], ["House purchase", st["purchaseBudget"]]]),
    ]


def col(i):
    out = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        out = chr(65 + r) + out
    return out


BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def xlsx(sheets):
    """A plain .xlsx that Excel, Numbers and Google Sheets open — no libraries needed."""
    buf = io.BytesIO()
    z = zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED)
    names = [n for n, _ in sheets]
    z.writestr("[Content_Types].xml",
               '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
               '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
               '<Default Extension="xml" ContentType="application/xml"/>'
               '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
               '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>' +
               "".join('<Override PartName="/xl/worksheets/sheet%d.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' % (i + 1)
                       for i in range(len(names))) + "</Types>")
    z.writestr("_rels/.rels",
               '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
               '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
               "</Relationships>")
    z.writestr("xl/workbook.xml",
               '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
               'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>' +
               "".join('<sheet name="%s" sheetId="%d" r:id="rId%d"/>' % (xml_escape(n), i + 1, i + 1) for i, n in enumerate(names)) +
               "</sheets></workbook>")
    z.writestr("xl/_rels/workbook.xml.rels",
               '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' +
               "".join('<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet%d.xml"/>' % (i + 1, i + 1)
                       for i in range(len(names))) +
               '<Relationship Id="rId%d" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>' % (len(names) + 1) +
               "</Relationships>")
    z.writestr("xl/styles.xml",
               '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
               '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
               '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
               '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
               '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
               '<cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
               '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs>'
               '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
    for i, (_, rows) in enumerate(sheets):
        out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
               '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
               "<sheetData>"]
        for ri, row in enumerate(rows):
            out.append('<row r="%d">' % (ri + 1))
            for ci, v in enumerate(row):
                ref = "%s%d" % (col(ci), ri + 1)
                style = ' s="1"' if ri == 0 else ""
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    out.append('<c r="%s"%s><v>%s</v></c>' % (ref, style, repr(float(v)) if v != int(v) else int(v)))
                elif v not in (None, ""):
                    txt = xml_escape(BAD_XML.sub("", str(v)))[:32000]
                    out.append('<c r="%s" t="inlineStr"%s><is><t xml:space="preserve">%s</t></is></c>' % (ref, style, txt))
            out.append("</row>")
        out.append("</sheetData></worksheet>")
        z.writestr("xl/worksheets/sheet%d.xml" % (i + 1), "".join(out))
    z.close()
    return buf.getvalue()


# ─────────────── the web server ───────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "RenovationTracker/1"

    def log_message(self, fmt, *args):
        if DEV:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def allowed(self):
        if DEV or self.client_address[0] == INGRESS_IP:
            return True
        self.send_error(403, "Open the tracker from the Home Assistant sidebar.")
        return False

    def who(self):
        for h in ("X-Remote-User-Display-Name", "X-Remote-User-Name"):
            v = self.headers.get(h)
            if v:
                return s(v, 100)
        return "someone"

    def send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def path_only(self):
        p = self.path.split("?", 1)[0]
        return "/" + p.lstrip("/")

    def do_GET(self):
        if not self.allowed():
            return
        p = self.path_only()
        if p in ("/", "/index.html"):
            with open(os.path.join(APP_DIR, "index.html"), "rb") as f:
                return self.send(200, f.read(), "text/html; charset=utf-8")
        if p == "/api/backup.json":
            with LOCK:
                body = json.dumps(DB, ensure_ascii=False, indent=1)
            return self.send(200, body, "application/json; charset=utf-8",
                             {"Content-Disposition": 'attachment; filename="renovation-tracker-backup-%s.json"' % today()})
        if p == "/api/export.xlsx":
            with LOCK:
                body = xlsx(sheet_rows(DB))
            return self.send(200, body, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             {"Content-Disposition": 'attachment; filename="renovation-tracker-%s.xlsx"' % today()})
        if p.startswith("/api/history/") and p.endswith(".json"):
            name = p.rsplit("/", 1)[1]
            path = os.path.join(HISTORY, name)
            if re.fullmatch(r"[\w.\-]+\.json", name) and os.path.exists(path):
                with open(path, "rb") as f:
                    return self.send(200, f.read(), "application/json; charset=utf-8",
                                     {"Content-Disposition": 'attachment; filename="renovation-tracker-%s"' % name})
        self.send(404, json.dumps({"ok": False, "error": "Not found"}))

    def do_POST(self):
        if not self.allowed():
            return
        p = self.path_only()
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ValueError("That is too big to send — try fewer or smaller files.")
            req = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            if p == "/api/call":
                result = dispatch(s(req.get("fn")), req.get("arg"), self.who())
            elif p == "/api/extract":
                result = extract(req.get("files") or [], self.who())
            else:
                return self.send(404, json.dumps({"ok": False, "error": "Not found"}))
            self.send(200, json.dumps({"ok": True, "result": result}, ensure_ascii=False))
        except ValueError as e:
            self.send(200, json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
        except Exception as e:                       # keep the server up, tell the page what went wrong
            traceback.print_exc()
            self.send(500, json.dumps({"ok": False, "error": "Something went wrong: %s" % e}, ensure_ascii=False))


def main():
    load()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("Renovation tracker listening on port %d, data in %s" % (PORT, DATA_DIR), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
