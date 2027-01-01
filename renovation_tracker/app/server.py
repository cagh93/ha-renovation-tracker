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
PEOPLE_STATUSES = ["Active", "Deactivated", "Archived"]
QUOTE_STATUSES = ["Requested", "Received", "Accepted", "Declined"]
SOURCES = ["ing", "own"]                     # which pot an invoice is paid from; "" = not decided
VERSION = 2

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
        "version": VERSION,
        "funds": {"ing": 0, "own": 0}, "purchaseBudget": 0,
        "lists": {
            "categories": [{"name": n, "de": de, "budget": 0} for n, de in DEFAULT_LISTS["categories"]],
            "rooms": [{"name": n, "de": de, "floor": f} for n, de, f in DEFAULT_LISTS["rooms"]],
            "floors": [{"name": n, "de": de} for n, de in DEFAULT_LISTS["floors"]],
            "trades": list(DEFAULT_LISTS["trades"]),
            "kinds": list(DEFAULT_LISTS["kinds"]),
            "units": list(DEFAULT_LISTS["units"]),
        },
        "tasks": [], "materials": [], "contractors": [], "log": [], "quotes": [], "invoices": [],
    }


def normalize(db):
    """Make any loaded or imported store whole: every list present, every row with an id."""
    if not isinstance(db, dict):
        raise ValueError("That file is not a tracker backup.")
    base = fresh_db()
    old = int(num(db.get("version")) or 1)
    if old > VERSION:
        raise ValueError("That file comes from a newer version of the tracker. Update the App first.")
    funds = db.get("funds") if isinstance(db.get("funds"), dict) else {}
    out = {"version": VERSION, "funds": {k: money(num(funds.get(k))) for k in SOURCES},
           "purchaseBudget": money(num(db.get("purchaseBudget")))}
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
    for key in ("tasks", "materials", "contractors", "log", "quotes", "invoices") + (("payments", "purchase") if old < 2 else ()):
        rows = db.get(key) if isinstance(db.get(key), list) else []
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
    if old < 2:
        upgrade_1_to_2(out, num(db.get("budget")))
    return out


TRADE_WORDS = (("fenster", ("window", "fenster")), ("küche", ("kitchen", "küche")), ("dach", ("roof", "dach")),
               ("elektr", ("electric", "elektr")), ("heizung", ("heat", "heiz")), ("energie", ("heat", "heiz")),
               ("schornstein", ("heat", "heiz")), ("install", ("plumb", "sanitär")), ("fliesen", ("bath", "bad")),
               ("maler", ("wall", "wänd")), ("boden", ("floor", "böden")), ("garten", ("garden", "garten")))


def guess_category(db, name, trade):
    """The category most of a contact's tasks are in, else the one its trade suggests."""
    seen = {}
    for t in db["tasks"]:
        if name and s(t.get("who")) == name and s(t.get("cat")):
            seen[s(t["cat"])] = seen.get(s(t["cat"]), 0) + 1
    if seen:
        return max(seen, key=seen.get)
    for word, wants in TRADE_WORDS:
        if word in trade.lower():
            for c in db["lists"]["categories"]:
                if any(w in (c["name"] + " " + c.get("de", "")).lower() for w in wants):
                    return c["name"]
    return ""


def upgrade_1_to_2(db, budget):
    """Version 1 had payments, an invoiced amount on each task and one quote on each contact.
    Version 2 keeps quotes and invoices as records of their own."""
    db["funds"] = {"ing": 0, "own": money(budget)}         # split by hand in Settings afterwards
    payments, purchase = db.pop("payments", []), db.pop("purchase", [])
    tasks = {t["id"]: t for t in db["tasks"]}
    mats = {m["id"]: m for m in db["materials"]}
    costs = {x["id"]: x for x in purchase}
    paid, first = {}, set()
    invoices = db["invoices"]

    def refund_of(t):
        if t["id"] in first or not num(t.get("refund")):
            return {}
        first.add(t["id"])
        return {"programme": s(t.get("programme")), "refund": money(num(t.get("refund"))), "refundManual": True,
                "refApplied": b(t.get("refApplied")), "refReceived": b(t.get("refReceived"))}

    for p in payments:
        amount = money(num(p.get("amount")))
        if amount <= 0:
            continue
        ref = s(p.get("ref"))
        t, m, x = tasks.get(ref), mats.get(ref), costs.get(ref)
        paid[ref] = paid.get(ref, 0) + amount
        area = "Purchase" if s(p.get("area")) == "Purchase" else "Renovation"
        inv = {"id": p["id"], "number": "", "who": s(p.get("to")), "what": s(p.get("name")), "date": d(p.get("date")), "due": "",
               "paid": True, "paidDate": d(p.get("date")), "amount": amount, "area": area, "cat": "",
               "source": "own" if area == "Renovation" else "", "submitted": False, "note": s(p.get("note"))}
        if t:
            inv.update({"what": s(t.get("desc")), "taskId": ref, "cat": s(t.get("cat")), "who": inv["who"] or s(t.get("who")),
                        "source": "ing" if b(t.get("loan")) else "own", "submitted": b(t.get("submitted"))})
            inv.update(refund_of(t))
        elif m:
            inv.update({"what": s(m.get("item")), "materialId": ref, "cat": s(m.get("cat")), "who": inv["who"] or s(m.get("supplier"))})
        elif x:
            inv["what"] = s(x.get("item"))
        invoices.append(inv)
    # invoiced but not (fully) paid, and purchase costs still to pay: open invoices
    for t in list(db["tasks"]):
        rest = round(num(t.get("actual")) - paid.get(t["id"], 0), 2)
        if rest >= 1:
            invoices.append(dict({"id": uid(), "number": "", "who": s(t.get("who")), "what": s(t.get("desc")), "date": "", "due": d(t.get("end")),
                                  "paid": False, "paidDate": "", "amount": money(rest), "area": "Renovation", "cat": s(t.get("cat")),
                                  "taskId": t["id"], "source": "ing" if b(t.get("loan")) else "", "submitted": b(t.get("submitted")), "note": ""},
                                 **refund_of(t)))
        if num(t.get("refund")) and t["id"] not in first:
            t["notes"] = (s(t.get("notes")) + "\nRefund expected: %s € %s" % (money(num(t["refund"])), s(t.get("programme")))).strip()
    for x in purchase:
        rest = round(num(x.get("amount")) - paid.get(x["id"], 0), 2)
        if rest >= 1:
            invoices.append({"id": uid(), "number": "", "who": "", "what": s(x.get("item")), "date": "", "due": d(x.get("due")), "paid": False,
                             "paidDate": "", "amount": money(rest), "area": "Purchase", "cat": "", "source": "", "submitted": False, "note": s(x.get("notes"))})
    for c in db["contractors"]:
        amount, agreed = money(num(c.get("quote"))), b(c.get("agreed"))
        if amount or agreed:
            cat = guess_category(db, s(c.get("name")), s(c.get("trade")))
            db["quotes"].append({"id": uid(), "who": s(c.get("name")), "work": cat or s(c.get("trade")) or "Quote", "number": "", "date": "",
                                 "amount": amount, "status": "Accepted" if agreed else "Received", "cat": cat, "programme": s(c.get("programme")),
                                 "rate": 0, "file": s(c.get("docs")), "note": ""})
            # a contact marked paid, and one paid invoice in its category without a name: they belong together
            loose = [i for i in invoices if i["paid"] and not i["who"] and i["area"] == "Renovation" and i["cat"] == cat]
            if agreed and b(c.get("paid")) and cat and len(loose) == 1:
                loose[0].update({"who": s(c.get("name")), "quoteId": db["quotes"][-1]["id"]})
        c["status"] = "Active"
        for k in ("quote", "agreed", "loan", "submitted", "paid", "programme", "refApplied", "refReceived"):
            c.pop(k, None)
    for t in db["tasks"]:
        for k in ("actual", "loan", "submitted", "programme", "refund", "refApplied", "refReceived"):
            t.pop(k, None)
    # the purchase has a budget of its own, so a category for it would count it twice
    used = {s(r.get("cat")).lower() for r in db["tasks"] + db["materials"] + db["quotes"]}
    for c in list(db["lists"]["categories"]):
        if c["name"].lower() == "house purchase":
            if not num(db.get("purchaseBudget")):
                db["purchaseBudget"] = c.get("budget", 0)
            if "house purchase" in used:
                c["budget"] = 0
            else:
                db["lists"]["categories"].remove(c)
    for inv in invoices:
        sync_pay_task(db, inv)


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
            raw = json.load(f)
        DB = normalize(raw)
        if int(num(raw.get("version")) or 1) < VERSION:      # keep the old file as an undo point, then move on
            write_json(os.path.join(HISTORY, time.strftime("%Y%m%d-%H%M%S") + "-before-upgrade.json"), raw)
            write_json(STORE, DB)
            log_change("Tracker", "Upgraded to quotes and invoices (%d quotes, %d invoices)" % (len(DB["quotes"]), len(DB["invoices"])))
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

def invoice_refund(i):
    return num(i.get("refund")) if b(i.get("refundManual")) else round(num(i.get("amount")) * num(i.get("rate")) / 100, 2)


def state(db, who=""):
    L = db["lists"]
    floor_of = {}
    for r in L["rooms"]:
        floor_of.setdefault(r["name"], r.get("floor", ""))
    task_ids = {t["id"] for t in db["tasks"]}
    mat_ids = {m["id"] for m in db["materials"]}
    quote_ids = {q["id"] for q in db["quotes"]}
    inv_ids = {i["id"] for i in db["invoices"]}
    pick = lambda v, ok, other: s(v) if s(v) in ok else other

    tasks = []
    for t in db["tasks"]:
        room = s(t.get("room"))
        tasks.append({
            "id": t["id"], "cat": s(t.get("cat")), "desc": s(t.get("desc")), "room": room,
            "floor": floor_of.get(room, "") if room in floor_of else s(t.get("floor")),
            "status": pick(t.get("status"), STATUSES, "Not started"),
            "trade": s(t.get("trade")), "who": s(t.get("who")),
            "start": d(t.get("start")), "end": d(t.get("end")),
            "qty": num(t.get("qty")), "est": num(t.get("est")),
            "deps": [x for x in (t.get("deps") or []) if x in task_ids and x != t["id"]],
            "depNote": s(t.get("depNote")), "notes": s(t.get("notes")),
            "invoiceId": pick(t.get("invoiceId"), inv_ids, ""),
        })
    materials = []
    for m in db["materials"]:
        q, u = num(m.get("qty")), num(m.get("unitCost"))
        materials.append({
            "id": m["id"], "item": s(m.get("item")), "cat": s(m.get("cat")), "room": s(m.get("room")),
            "product": s(m.get("product")), "details": s(m.get("details")), "supplier": s(m.get("supplier")),
            "link": s(m.get("link")), "qty": q, "unit": s(m.get("unit")), "unitCost": u,
            "total": round((q or 1) * u, 2) if u else 0,
            "status": pick(m.get("status"), ITEM_STATUSES, "To choose"),
            "due": d(m.get("due")), "forTask": pick(m.get("forTask"), task_ids, ""),
            "photo": s(m.get("photo")), "notes": s(m.get("notes")),
        })
    contractors = [{
        "id": c["id"], "name": s(c.get("name")), "kind": pick(c.get("kind"), COMPANY_KINDS, "Contractor"),
        "status": pick(c.get("status"), PEOPLE_STATUSES, "Active"),
        "trade": s(c.get("trade")), "phone": s(c.get("phone")), "email": s(c.get("email")), "site": s(c.get("site")),
        "docs": s(c.get("docs")), "notes": s(c.get("notes")),
    } for c in db["contractors"] if s(c.get("name"))]
    log = [{
        "id": e["id"], "who": s(e.get("who")), "date": d(e.get("date")), "kind": s(e.get("kind")) or "email",
        "subject": s(e.get("subject")), "summary": s(e.get("summary")), "agreed": s(e.get("agreed")),
        "amount": num(e.get("amount")), "open": s(e.get("open")),
    } for e in db["log"] if s(e.get("who"))]
    quotes = [{
        "id": q["id"], "who": s(q.get("who")), "work": s(q.get("work")), "number": s(q.get("number")), "date": d(q.get("date")),
        "amount": num(q.get("amount")), "status": pick(q.get("status"), QUOTE_STATUSES, "Received"), "cat": s(q.get("cat")),
        "programme": s(q.get("programme")), "rate": num(q.get("rate")), "file": s(q.get("file")), "note": s(q.get("note")),
    } for q in db["quotes"]]
    invoices = [{
        "id": i["id"], "number": s(i.get("number")), "who": s(i.get("who")), "what": s(i.get("what")), "date": d(i.get("date")),
        "due": d(i.get("due")), "paid": b(i.get("paid")), "paidDate": d(i.get("paidDate")), "amount": num(i.get("amount")),
        "area": "Purchase" if s(i.get("area")) == "Purchase" else "Renovation", "cat": s(i.get("cat")),
        "source": pick(i.get("source"), SOURCES, ""), "submitted": b(i.get("submitted")),
        "quoteId": pick(i.get("quoteId"), quote_ids, ""), "taskId": pick(i.get("taskId"), task_ids, ""),
        "materialId": pick(i.get("materialId"), mat_ids, ""),
        "programme": s(i.get("programme")), "rate": num(i.get("rate")), "refund": invoice_refund(i),
        "refundManual": b(i.get("refundManual")), "refApplied": b(i.get("refApplied")), "refReceived": b(i.get("refReceived")),
        "file": s(i.get("file")), "note": s(i.get("note")),
    } for i in db["invoices"] if num(i.get("amount"))]
    funds = {k: num(db["funds"].get(k)) for k in SOURCES}
    return {
        "funds": funds, "budget": funds["ing"] + funds["own"], "purchaseBudget": num(db.get("purchaseBudget")),
        "quotes": quotes, "invoices": invoices,
        "categories": [c["name"] for c in L["categories"]],
        "catBudget": {c["name"]: num(c.get("budget")) for c in L["categories"]},
        "statuses": STATUSES, "itemStatuses": ITEM_STATUSES, "companyKinds": COMPANY_KINDS,
        "peopleStatuses": PEOPLE_STATUSES, "quoteStatuses": QUOTE_STATUSES,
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
        "qty": money(num(t.get("qty"))), "est": money(num(t.get("est"))),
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
    inv = find(db["invoices"], row.get("invoiceId"))
    if inv and b(inv.get("paid")) != (row["status"] == "Done"):       # the pay task and its invoice move together
        inv["paid"] = row["status"] == "Done"
        inv["paidDate"] = today() if inv["paid"] else ""
    return ("Added task “%s”" if new else "Saved task “%s”") % row["desc"]


# ─────────────── quotes and invoices ───────────────

def euros(v):
    t = "{:,.2f}".format(num(v)).replace(",", "#").replace(".", ",").replace("#", ".")
    return (t[:-3] if t.endswith(",00") else t) + " €"


def sync_pay_task(db, inv):
    """An invoice that isn't paid has a task to pay it; paying one finishes the other."""
    row = next((t for t in db["tasks"] if t.get("invoiceId") == inv["id"]), None)
    if b(inv.get("paid")):
        if row:
            row["status"] = "Done"
        return
    if row is None:
        if b(inv.get("noTask")):
            return
        row = {"id": uid(), "invoiceId": inv["id"], "status": "Not started", "room": "", "floor": "", "trade": "", "start": "",
               "qty": 0, "est": 0, "deps": [], "depNote": "", "notes": ""}
        db["tasks"].append(row)
    name = s(inv.get("number")) or s(inv.get("what"))
    row["desc"] = "Pay invoice %s (%s%s)" % (name, s(inv.get("who")) + ", " if s(inv.get("who")) else "", euros(inv.get("amount")))
    row.update({"cat": s(inv.get("cat")), "who": s(inv.get("who")), "end": d(inv.get("due"))})
    if row.get("status") == "Done":
        row["status"] = "Not started"


def op_saveInvoice(db, x):
    x = x or {}
    amount = money(num(x.get("amount")))
    if amount <= 0:
        raise ValueError("Enter the amount of the invoice.")
    who, what, number = s(x.get("who"), 200), s(x.get("what"), 300), s(x.get("number"), 100)
    if not (who or what or number):
        raise ValueError("Say who the invoice is from or what it is for.")
    area = "Purchase" if s(x.get("area")) == "Purchase" else "Renovation"
    paid = b(x.get("paid"))
    source = s(x.get("source")) if s(x.get("source")) in SOURCES and area == "Renovation" else ""
    ref = lambda key, coll: s(x.get(key)) if find(db[coll], x.get(key)) else ""
    row, new = upsert(db["invoices"], x.get("id"), {
        "number": number, "who": who, "what": what, "date": d(x.get("date")), "due": d(x.get("due")), "amount": amount,
        "paid": paid, "paidDate": (d(x.get("paidDate")) or today()) if paid else "", "area": area, "cat": s(x.get("cat"), 200),
        "source": source, "submitted": b(x.get("submitted")) and source == "ing",
        "quoteId": ref("quoteId", "quotes"), "taskId": ref("taskId", "tasks"), "materialId": ref("materialId", "materials"),
        "programme": s(x.get("programme"), 200), "rate": num(x.get("rate")), "refund": money(num(x.get("refund"))),
        "refundManual": b(x.get("refundManual")), "refApplied": b(x.get("refApplied")) or b(x.get("refReceived")),
        "refReceived": b(x.get("refReceived")), "file": s(x.get("file"), 2000), "note": s(x.get("note"), 2000),
    })
    sync_pay_task(db, row)
    return "%s invoice %s, %s" % ("Added" if new else "Saved", number or what or who, euros(amount))


def op_payInvoice(db, x):
    x = x or {}
    inv = find(db["invoices"], x.get("id"))
    if not inv:
        raise ValueError("That invoice no longer exists.")
    inv["paid"] = b(x.get("paid"))
    inv["paidDate"] = (d(x.get("date")) or today()) if inv["paid"] else ""
    if "source" in x and s(inv.get("area")) != "Purchase":
        inv["source"] = s(x.get("source")) if s(x.get("source")) in SOURCES else ""
        if inv["source"] != "ing":
            inv["submitted"] = False
    sync_pay_task(db, inv)
    return "Marked invoice %s as %s" % (s(inv.get("number")) or s(inv.get("what")) or s(inv.get("who")), "paid" if inv["paid"] else "not paid")


def op_flagInvoice(db, x):
    x = x or {}
    inv = find(db["invoices"], x.get("id"))
    key = s(x.get("field"))
    if not inv or key not in ("submitted", "refApplied", "refReceived"):
        raise ValueError("That invoice no longer exists.")
    inv[key] = b(x.get("value"))
    if key == "submitted" and inv[key]:
        inv["source"] = "ing"
    if key == "refReceived" and inv[key]:
        inv["refApplied"] = True
    return "Invoice %s: %s %s" % (s(inv.get("number")) or s(inv.get("what")), {"submitted": "sent to ING", "refApplied": "refund applied for",
                                                                            "refReceived": "refund received"}[key], "yes" if inv[key] else "no")


def decline_rivals(db, q):
    n = 0
    for o in db["quotes"]:
        if o is not q and s(o.get("status")) in ("Requested", "Received") and s(o.get("cat")) == s(q.get("cat")) \
                and s(o.get("work")).lower() == s(q.get("work")).lower():
            o["status"] = "Declined"
            n += 1
    return n


def op_saveQuote(db, x):
    x = x or {}
    who, work = s(x.get("who"), 200), s(x.get("work"), 300)
    if not who:
        raise ValueError("Say who the quote is from.")
    if not work:
        raise ValueError("Say what work the quote is for.")
    row, new = upsert(db["quotes"], x.get("id"), {
        "who": who, "work": work, "number": s(x.get("number"), 100), "date": d(x.get("date")), "amount": money(num(x.get("amount"))),
        "status": s(x.get("status")) if s(x.get("status")) in QUOTE_STATUSES else "Received", "cat": s(x.get("cat"), 200),
        "programme": s(x.get("programme"), 200), "rate": num(x.get("rate")), "file": s(x.get("file"), 2000), "note": s(x.get("note"), 2000),
    })
    n = decline_rivals(db, row) if row["status"] == "Accepted" and b(x.get("declineOthers")) else 0
    return "%s quote from %s for “%s”%s" % ("Added" if new else "Saved", who, work, ", declined %d other" % n if n else "")


def op_setContractorStatus(db, x):
    x = x or {}
    c = find(db["contractors"], x.get("id"))
    if not c or s(x.get("status")) not in PEOPLE_STATUSES:
        raise ValueError("That contact no longer exists.")
    c["status"] = s(x.get("status"))
    return "%s is now %s" % (s(c.get("name")), c["status"].lower())


def op_setFunds(db, x):
    x = x or {}
    for k in SOURCES:
        db["funds"][k] = money(num(x.get(k)))
    db["purchaseBudget"] = money(num(x.get("purchase")))
    return "Set the money available: ING %s, own %s, house purchase %s" % (
        euros(db["funds"]["ing"]), euros(db["funds"]["own"]), euros(db["purchaseBudget"]))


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
        "site": s(x.get("site"), 1000), "docs": s(x.get("docs"), 1000), "notes": s(x.get("notes")),
        "status": s(x.get("status")) if s(x.get("status")) in PEOPLE_STATUSES else (s(old.get("status")) if old else "") or "Active",
    })
    if was and was != name:
        # tasks, correspondence, fixtures, quotes and invoices point at a company by name: they follow a rename
        for coll, field in (("tasks", "who"), ("log", "who"), ("materials", "supplier"), ("quotes", "who"), ("invoices", "who")):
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
          "Materials": "materials", "Quotes": "quotes", "Invoices": "invoices"}
NOUNS = {"tasks": "task", "contractors": "contact", "log": "correspondence entry",
         "materials": "fixture", "quotes": "quote", "invoices": "invoice"}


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
        inv = find(db["invoices"], row.get("invoiceId"))
        if inv:
            inv["noTask"] = True                  # deleted on purpose: don't make it again
    if coll == "invoices":
        for t in [t for t in db["tasks"] if t.get("invoiceId") == rid]:
            db["tasks"].remove(t)
            drop_task_links(db, t["id"])
    label = row.get("desc") or row.get("name") or row.get("item") or row.get("subject") or row.get("work") or row.get("number") or row.get("what") or ""
    return "Deleted %s%s" % (NOUNS[coll], " “%s”" % label if label else "")


LIST_REFS = {
    "categories": (("tasks", "cat"), ("materials", "cat"), ("quotes", "cat"), ("invoices", "cat")),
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
    for q in p.get("quotes") or []:
        if s(q.get("who")):
            op_saveQuote(db, dict(q, id="", work=s(q.get("work")) or s(q.get("cat")) or "Quote"))
            n += 1
    for i in p.get("invoices") or []:
        if num(i.get("amount")) > 0:
            op_saveInvoice(db, dict(i, id=""))
            n += 1
    return "Added %d item%s read from a file" % (n, "" if n == 1 else "s") if n else ""


def op_importBackup(db, data):
    new = normalize(data)
    db.clear()
    db.update(new)
    return "Loaded a backup (%d tasks, %d contacts, %d invoices)" % (len(new["tasks"]), len(new["contractors"]), len(new["invoices"]))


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
    "saveTask": op_saveTask, "saveContractor": op_saveContractor, "saveMaterial": op_saveMaterial, "saveEntry": op_saveEntry,
    "saveQuote": op_saveQuote, "saveInvoice": op_saveInvoice, "payInvoice": op_payInvoice, "flagInvoice": op_flagInvoice,
    "setContractorStatus": op_setContractorStatus, "setFunds": op_setFunds,
    "deleteRow": op_deleteRow, "saveLists": op_saveLists,
    "applyImport": op_applyImport, "importBackup": op_importBackup, "restore": op_restore,
}
# changes that remove or replace a lot: always keep an undo point right before them
BIG = {"deleteRow", "saveLists", "applyImport", "importBackup", "restore"}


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
    body = json.dumps({"model": model, "max_tokens": 8000, "messages": [{"role": "user", "content": content}]}).encode()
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
    out = {"note": s(j.get("note"), 500), "tasks": [], "materials": [], "contractors": [], "quotes": [], "invoices": []}
    for t in j.get("tasks") or []:
        if isinstance(t, dict) and s(t.get("desc")):
            out["tasks"].append({"desc": s(t.get("desc"), 300), "cat": fix(t.get("cat"), cat_names), "room": fix(t.get("room"), room_names),
                                 "trade": s(t.get("trade"), 100), "who": s(t.get("who"), 200), "start": d(t.get("start")), "end": d(t.get("end")),
                                 "est": money(num(t.get("est"))), "notes": s(t.get("notes"), 2000)})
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
                                       "site": s(c.get("site"), 500), "notes": s(c.get("notes"), 2000)})
    for q in j.get("quotes") or []:
        if isinstance(q, dict) and s(q.get("who")):
            out["quotes"].append({"who": s(q.get("who"), 200), "work": s(q.get("work"), 200), "number": s(q.get("number"), 100), "date": d(q.get("date")),
                                  "amount": money(num(q.get("amount"))), "cat": fix(q.get("cat"), cat_names), "status": "Received", "note": s(q.get("note"), 2000)})
    for i in j.get("invoices") or []:
        if isinstance(i, dict) and num(i.get("amount")) > 0:
            out["invoices"].append({"who": s(i.get("who"), 200), "what": s(i.get("what"), 300), "number": s(i.get("number"), 100), "date": d(i.get("date")),
                                    "due": d(i.get("due")), "amount": money(num(i.get("amount"))), "cat": fix(i.get("cat"), cat_names), "note": s(i.get("note"), 2000)})
    return out


PROMPT = """You are filling in a German house-renovation tracker. Today is {today}.
The attached files may be screenshots, photos, PDFs or CSV/text: contractor quotes (Angebot, Kostenvoranschlag), invoices (Rechnung),
product pages, shopping lists, handwritten notes, chats, spreadsheets.

Find:
- quotes: one record for each quote (Angebot), with its gross total. Not one per position.
- invoices: one record for each invoice (Rechnung, Abschlagsrechnung), with the gross amount to pay.
- contractors: the companies or people behind them, with their contact details.
- tasks: things someone still has to do, from notes, lists or chats. Do not turn the positions of a quote or invoice into tasks.
- materials: things to buy, i.e. fixtures and finishes (a tile, a tap, a mirror, an appliance), often from a product page or shop.

Answer with ONLY one JSON object, no prose and no code fences, in exactly this shape:
{{"note": string,
 "quotes": [{{"who": string, "work": string, "number": string, "date": "YYYY-MM-DD"|"", "amount": number, "cat": string, "note": string}}],
 "invoices": [{{"who": string, "what": string, "number": string, "date": "YYYY-MM-DD"|"", "due": "YYYY-MM-DD"|"", "amount": number, "cat": string, "note": string}}],
 "contractors": [{{"name": string, "kind": "Contractor"|"Supplier"|"Both", "trade": string, "phone": string, "email": string, "site": string, "notes": string}}],
 "tasks": [{{"desc": string, "cat": string, "room": string, "trade": string, "who": string, "start": "YYYY-MM-DD"|"", "end": "YYYY-MM-DD"|"", "est": number, "notes": string}}],
 "materials": [{{"item": string, "cat": string, "room": string, "product": string, "details": string, "supplier": string, "link": string, "qty": number, "unit": string, "unitCost": number, "notes": string}}]}}

Rules:
- "note": one short English sentence saying what the file is (e.g. "Roof quote with 14 positions, 97,000 € gross").
- "work": two to four English words for the work quoted, e.g. "Windows", "Roof renovation". "what": what the invoice is for, e.g. "First instalment (Abschlag 1)".
- "due": the payment date; if the invoice only gives a period (zahlbar innerhalb 14 Tagen), add it to the invoice date.
- "cat" must be one of: {cats}. "room" must be one of: {rooms}, or "" if the whole house or unclear.
- "trade": prefer one of: {trades}.
- "who" / "supplier": the company's name. Known contacts: {people}. Use the same spelling if it is one of them.
- Amounts are numbers in EUR without symbols. German "1.234,56" means 1234.56. Use gross (brutto) amounts.
- In "note" of a quote, list the main positions with their amounts in one or two lines.
- Do not invent anything that is not in the files.
- Write descriptions in English; keep German technical terms in brackets where useful.
Tasks already in the tracker (do not propose these again):
{have}
"""


# ─────────────── export ───────────────

def sheet_rows(db):
    st = state(db)
    T = lambda rows, cols: [[c[0] for c in cols]] + [[c[1](r) for c in cols] for r in rows]
    task_name = {t["id"]: t["desc"] for t in st["tasks"]}
    quote_name = {q["id"]: q["work"] for q in st["quotes"]}
    yn = lambda v: "Yes" if v else "No"
    return [
        ("Tasks", T(st["tasks"], [
            ("Category", lambda r: r["cat"]), ("Task", lambda r: r["desc"]), ("Room", lambda r: r["room"]), ("Floor", lambda r: r["floor"]),
            ("Status", lambda r: r["status"]), ("Trade (Gewerk)", lambda r: r["trade"]), ("Contractor", lambda r: r["who"]),
            ("Start", lambda r: r["start"]), ("Target end", lambda r: r["end"]), ("How many", lambda r: r["qty"] or ""),
            ("Estimated €", lambda r: r["est"] or ""),
            ("Depends on (tasks)", lambda r: " · ".join(task_name.get(x, x) for x in r["deps"])),
            ("Notes", lambda r: r["notes"]), ("ID", lambda r: r["id"])])),
        ("Fixtures", T(st["materials"], [
            ("Item", lambda r: r["item"]), ("Category", lambda r: r["cat"]), ("Room", lambda r: r["room"]),
            ("Product / model", lambda r: r["product"]), ("Details (size, colour, finish)", lambda r: r["details"]),
            ("Supplier", lambda r: r["supplier"]), ("Link", lambda r: r["link"]), ("Qty", lambda r: r["qty"] or ""),
            ("Unit", lambda r: r["unit"]), ("Unit cost €", lambda r: r["unitCost"] or ""), ("Total €", lambda r: r["total"] or ""),
            ("Status", lambda r: r["status"]), ("Expected delivery", lambda r: r["due"]),
            ("For task", lambda r: task_name.get(r["forTask"], "")), ("Photo", lambda r: r["photo"]),
            ("Notes", lambda r: r["notes"]), ("ID", lambda r: r["id"])])),
        ("Contractors", T(st["contractors"], [
            ("Name / company", lambda r: r["name"]), ("Kind", lambda r: r["kind"]), ("Trade (Gewerk)", lambda r: r["trade"]),
            ("Phone", lambda r: r["phone"]), ("Email", lambda r: r["email"]), ("Website", lambda r: r["site"]),
            ("Documents", lambda r: r["docs"]), ("Status", lambda r: r["status"]), ("Notes", lambda r: r["notes"]), ("ID", lambda r: r["id"])])),
        ("Quotes", T(st["quotes"], [
            ("Contractor", lambda r: r["who"]), ("Work", lambda r: r["work"]), ("Number", lambda r: r["number"]), ("Date", lambda r: r["date"]),
            ("Amount €", lambda r: r["amount"] or ""), ("Status", lambda r: r["status"]), ("Category", lambda r: r["cat"]),
            ("Invoiced €", lambda r: sum(i["amount"] for i in st["invoices"] if i["quoteId"] == r["id"]) or ""),
            ("Refund programme", lambda r: r["programme"]), ("Refund rate %", lambda r: r["rate"] or ""),
            ("File", lambda r: r["file"]), ("Note", lambda r: r["note"]), ("ID", lambda r: r["id"])])),
        ("Invoices", T(sorted(st["invoices"], key=lambda i: i["date"] or i["paidDate"] or "9999"), [
            ("From", lambda r: r["who"]), ("Number", lambda r: r["number"]), ("What for", lambda r: r["what"]), ("Date", lambda r: r["date"]),
            ("Due", lambda r: r["due"]), ("Amount €", lambda r: r["amount"]), ("Paid", lambda r: yn(r["paid"])), ("Paid on", lambda r: r["paidDate"]),
            ("Paid from", lambda r: {"ing": "ING money", "own": "Own money"}.get(r["source"], "")), ("Sent to ING", lambda r: yn(r["submitted"])),
            ("Area", lambda r: r["area"]), ("Category", lambda r: r["cat"]), ("Quote", lambda r: quote_name.get(r["quoteId"], "")),
            ("Task", lambda r: task_name.get(r["taskId"], "")), ("Refund programme", lambda r: r["programme"]), ("Refund €", lambda r: r["refund"] or ""),
            ("Refund applied", lambda r: yn(r["refApplied"])), ("Refund received", lambda r: yn(r["refReceived"])),
            ("File", lambda r: r["file"]), ("Note", lambda r: r["note"]), ("ID", lambda r: r["id"])])),
        ("Correspondence", T(st["log"], [
            ("Contractor", lambda r: r["who"]), ("Date", lambda r: r["date"]), ("Kind", lambda r: r["kind"]),
            ("Subject", lambda r: r["subject"]), ("What it was about", lambda r: r["summary"]),
            ("Agreed (one per line)", lambda r: r["agreed"]), ("Amount named €", lambda r: r["amount"] or ""),
            ("Still open (one per line)", lambda r: r["open"]), ("ID", lambda r: r["id"])])),
        ("Categories", [["Category", "German", "Category budget €"]] +
         [[c["name"], c.get("de", ""), c.get("budget") or ""] for c in st["lists"]["categories"]]),
        ("Rooms", [["Room", "German", "Floor"]] + [[r["name"], r.get("de", ""), r.get("floor", "")] for r in st["lists"]["rooms"]]),
        ("Budgets", [["Budget", "€"], ["ING money", st["funds"]["ing"]], ["Own money", st["funds"]["own"]], ["Renovation in total", st["budget"]], ["House purchase", st["purchaseBudget"]]]),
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
    server_version = "RenovationTracker/2"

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
