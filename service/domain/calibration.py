"""Durable calibration case service: repaired history, bills, quotes, stamped
receipts, idempotent collections, the mutual-aid fund and checkout.

The pure calculations live in :mod:`service.domain.calibration_core` and are
re-exported here so ``service.domain.calibration`` is the single import target
for the feature.  Every action runs inside the Application's
``BEGIN IMMEDIATE`` transaction; reads are plain indexed SELECTs so the
receipt read-back path stays well under the 80 ms budget.
"""
import json
import time
import uuid

from ..codec import encode
from ..errors import ServiceError
from . import inventory as inputs
from .calibration_core import (
    PROMISE_KINDS,
    SETTLED,
    PREPAID,
    minimax_allocation,
    repair_history as pure_repair_history,
    receipt_promise,
    settlement_statement,
    stall_id,
    whole_yuan,
    ref_id,
    normalize_reading,
    overload_profile,
    diff_profiles,
)

MUTUAL_FUND = "mutual-aid"

# Readable aliases for the core entry points.
allocate = minimax_allocation
split_bill = minimax_allocation
compute_allocation = minimax_allocation
repair_overload_history = pure_repair_history

# Re-exported public surface.
__all__ = [
    "configure", "ACTIONS", "minimax_allocation", "allocate", "split_bill",
    "compute_allocation", "repair_history", "repair_overload_history",
    "receipt_promise", "settlement_statement", "overload_profile",
    "diff_profiles", "PROMISE_KINDS", "SETTLED", "PREPAID",
]


def repair_history(*args, **kwargs):
    return pure_repair_history(*args, **kwargs)


def now_ts():
    return int(time.time())


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS calibration_cases (
            case_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            furnace TEXT NOT NULL DEFAULT 'stove-main',
            rating_kw INTEGER NOT NULL DEFAULT 10,
            stalls TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            repair TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS calibration_repair_log (
            repair_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES calibration_cases(case_id),
            result TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS calibration_bills (
            bill_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES calibration_cases(case_id),
            version INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'open',
            created_at INTEGER NOT NULL,
            UNIQUE(case_id, version)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS coalition_quotes (
            quote_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES calibration_cases(case_id),
            combo_key TEXT NOT NULL,
            combination TEXT NOT NULL,
            price INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            UNIQUE(case_id, combo_key)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS calibration_allocations (
            case_id TEXT NOT NULL REFERENCES calibration_cases(case_id),
            bill_id TEXT NOT NULL REFERENCES calibration_bills(bill_id),
            result TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            PRIMARY KEY(case_id, bill_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS stall_receipts (
            receipt_no TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES calibration_cases(case_id),
            stall TEXT NOT NULL,
            kind TEXT NOT NULL,
            stamped_amount INTEGER NOT NULL,
            bill_id TEXT NOT NULL REFERENCES calibration_bills(bill_id),
            bill_amount INTEGER NOT NULL,
            snapshot TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            UNIQUE(case_id, stall)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS payment_ledger (
            payment_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES calibration_cases(case_id),
            receipt_no TEXT,
            stall TEXT NOT NULL,
            direction TEXT NOT NULL,
            amount INTEGER NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            bill_id TEXT,
            fund_entry_id TEXT,
            created_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS fund_account (
            fund_id TEXT PRIMARY KEY,
            balance INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS fund_ledger (
            entry_id TEXT PRIMARY KEY,
            fund_id TEXT NOT NULL REFERENCES fund_account(fund_id),
            case_id TEXT,
            bill_id TEXT,
            stall TEXT,
            receipt_no TEXT,
            direction TEXT NOT NULL,
            amount INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'posted',
            request_id TEXT UNIQUE,
            created_at INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS checkout_records (
            checkout_id TEXT PRIMARY KEY,
            case_id TEXT NOT NULL REFERENCES calibration_cases(case_id),
            bill_id TEXT NOT NULL REFERENCES calibration_bills(bill_id),
            status TEXT NOT NULL,
            shortfall INTEGER NOT NULL DEFAULT 0,
            statement TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS payment_case_stall ON payment_ledger(case_id, stall)")
    db.execute("CREATE INDEX IF NOT EXISTS fund_case ON fund_ledger(case_id)")
    db.execute("CREATE INDEX IF NOT EXISTS checkout_case ON checkout_records(case_id, created_at)")


# ---------------------------------------------------------------------------
# Small persistence helpers
# ---------------------------------------------------------------------------

def get_case(db, case_id):
    row = db.execute("SELECT * FROM calibration_cases WHERE case_id=?", (case_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "calibration_case_unknown", f"No calibration case {case_id}")
    return row


def case_stalls(row):
    return json.loads(row["stalls"])


def require_stall(stalls, stall):
    stall = stall_id(stall)
    if stall not in stalls:
        raise ValueError(f"Stall {stall} is not part of this calibration case")
    return stall


def latest_bill(db, case_id):
    return db.execute(
        "SELECT * FROM calibration_bills WHERE case_id=? ORDER BY version DESC LIMIT 1",
        (case_id,)).fetchone()


def bill_public(row):
    return {"bill_id": row["bill_id"], "case_id": row["case_id"], "version": row["version"],
            "amount": row["amount"], "reason": row["reason"], "source": row["source"],
            "status": row["status"], "created_at": row["created_at"]}


def list_quote_rows(db, case_id):
    rows = db.execute(
        "SELECT * FROM coalition_quotes WHERE case_id=? ORDER BY created_at, quote_id",
        (case_id,)).fetchall()
    return [{"quote_id": r["quote_id"], "combination": json.loads(r["combination"]),
            "price": r["price"]} for r in rows]


def quote_inputs(db, case_id):
    return [{"combination": item["combination"], "price": item["price"]}
            for item in list_quote_rows(db, case_id)]


def fund_balance(db, fund_id=MUTUAL_FUND):
    row = db.execute("SELECT balance FROM fund_account WHERE fund_id=?", (fund_id,)).fetchone()
    return row["balance"] if row else 0


def ensure_fund(db, fund_id=MUTUAL_FUND, at=None):
    at = at or now_ts()
    db.execute("INSERT OR IGNORE INTO fund_account(fund_id, balance, updated_at) VALUES(?,0,?)",
              (fund_id, at))


def collected_totals(db, case_id):
    rows = db.execute(
        "SELECT stall, COALESCE(SUM(amount),0) AS total FROM payment_ledger "
        "WHERE case_id=? AND direction='collect' GROUP BY stall", (case_id,)).fetchall()
    return {r["stall"]: r["total"] for r in rows}


def refunded_totals(db, case_id):
    rows = db.execute(
        "SELECT stall, COALESCE(SUM(amount),0) AS total FROM payment_ledger "
        "WHERE case_id=? AND direction='refund' GROUP BY stall", (case_id,)).fetchall()
    return {r["stall"]: r["total"] for r in rows}


def receipt_map(db, case_id):
    result = {}
    for row in db.execute("SELECT * FROM stall_receipts WHERE case_id=?", (case_id,)).fetchall():
        snapshot = json.loads(row["snapshot"])
        result[row["stall"]] = {
            "receipt_no": row["receipt_no"], "kind": row["kind"],
            "stamped_amount": row["stamped_amount"],
            "bill_id": row["bill_id"], "bill_amount": row["bill_amount"],
            "snapshot": snapshot,
        }
    return result


def latest_closed_checkout(db, case_id, bill_id):
    return db.execute(
        "SELECT * FROM checkout_records WHERE case_id=? AND bill_id=? AND status='closed' "
        "ORDER BY created_at DESC, checkout_id DESC LIMIT 1", (case_id, bill_id)).fetchone()


# ---------------------------------------------------------------------------
# Case opening and history repair
# ---------------------------------------------------------------------------

def open_case(db, data):
    inputs.fields(data, ("case_id", "stalls"),
                  ("title", "furnace", "rating_kw"))
    case_id = ref_id(data["case_id"], "case_id")
    raw_stalls = data["stalls"]
    if not isinstance(raw_stalls, list) or not 1 <= len(raw_stalls) <= 30:
        raise ValueError("stalls must be a list of 1–30 identifiers")
    stalls = []
    for item in raw_stalls:
        name = stall_id(item)
        if name in stalls:
            raise ValueError("Stall identifiers must be distinct")
        stalls.append(name)
    rating = inputs.number(data.get("rating_kw", 10), "rating_kw", 1, 1000)
    furnace = ref_id(data.get("furnace", "stove-main"), "furnace")
    title = data.get("title")
    if title is not None and not isinstance(title, str):
        raise ValueError("title must be text")
    title = (title or f"校表案件 {case_id}").strip()[:120] or f"校表案件 {case_id}"
    at = now_ts()
    existing = db.execute("SELECT * FROM calibration_cases WHERE case_id=?", (case_id,)).fetchone()
    if existing:
        if json.loads(existing["stalls"]) != stalls or existing["rating_kw"] != rating \
                or existing["furnace"] != furnace:
            raise ServiceError(409, "case_conflict", "case_id already names a different case")
        return {"case": case_public(existing), "replayed": True}
    db.execute("INSERT INTO calibration_cases(case_id,title,furnace,rating_kw,stalls,status,"
               "created_at,updated_at) VALUES(?,?,?,?,?,'open',?,?)",
               (case_id, title, furnace, rating, encode(stalls), at, at))
    row = get_case(db, case_id)
    return {"case": case_public(row), "replayed": False}


def case_public(row):
    return {"case_id": row["case_id"], "title": row["title"], "furnace": row["furnace"],
            "rating_kw": row["rating_kw"], "stalls": json.loads(row["stalls"]),
            "status": row["status"], "updated_at": row["updated_at"]}


def _inline_frames(data):
    if "frames" in data:
        frames = data["frames"]
        if not isinstance(frames, list) or not 1 <= len(frames) <= 40:
            raise ValueError("frames must be a list of 1–40 revisions")
        parsed = []
        seen_rev = set()
        for frame in frames:
            if not isinstance(frame, dict) or "readings" not in frame:
                raise ValueError("each frame needs revision and readings")
            revision = inputs.number(frame["revision"], "frame revision", 1, 2**62)
            if revision in seen_rev:
                raise ValueError("frame revisions must be distinct")
            seen_rev.add(revision)
            parsed.append({"revision": revision,
                           "readings": [normalize_reading(r) for r in frame["readings"]],
                           "start_at": frame.get("start_at"), "end_at": frame.get("end_at")})
        return parsed
    readings = data.get("readings")
    if not isinstance(readings, list) or not readings:
        raise ValueError("Provide frames or a nonempty readings list")
    current = [normalize_reading(r) for r in readings]
    baseline = data.get("baseline_readings")
    if isinstance(baseline, list) and baseline:
        return [{"revision": 1, "readings": [normalize_reading(r) for r in baseline]},
                {"revision": 2, "readings": current}]
    return [{"revision": 1, "readings": current}]


def repair_history_action(db, data):
    inputs.fields(data, (), ("case_id", "stream", "bench", "rating_kw", "title", "stalls",
                             "readings", "baseline_readings", "frames", "recorded_events"))
    rating = inputs.number(data.get("rating_kw", 10), "rating_kw", 1, 1000)
    case_id = data.get("case_id")
    if "frames" in data or "readings" in data:
        frames = _inline_frames(data)
        recorded = data.get("recorded_events", [])
        if not isinstance(recorded, list):
            raise ValueError("recorded_events must be a list")
        result = pure_repair_history(rating_kw=rating, frames=frames, recorded_events=recorded)
        if case_id:
            case_id = ref_id(case_id, "case_id")
            stalls = _validate_optional_stalls(data.get("stalls"), frames)
            _ensure_case(db, case_id, data.get("title"), data.get("bench", "stove-main"),
                         rating, stalls)
            _store_repair(db, case_id, result)
        result["case_id"] = case_id
        return result

    stream = inputs.token(data["stream"], "stream")
    bench = ref_id(data["bench"], "bench") if data.get("bench") else None
    frames, recorded, effective_rating = _stream_frames_with_rating(db, stream, bench, rating,
                                                                     "rating_kw" in data)
    result = pure_repair_history(rating_kw=effective_rating, frames=frames,
                                 recorded_events=recorded)
    case_id = ref_id(case_id or f"cal-{stream}-{bench or 'furnace'}", "case_id")
    stalls = _validate_optional_stalls(data.get("stalls"), frames)
    _ensure_case(db, case_id, data.get("title"), bench or "stove-main", effective_rating, stalls)
    _store_repair(db, case_id, result)
    result["case_id"] = case_id
    result["source_stream"] = stream
    return result


def _stream_frames_with_rating(db, stream, bench, requested_rating, rating_provided):
    frame_rows = db.execute(
        "SELECT revision, measurements FROM measurement_frames WHERE stream=? ORDER BY revision",
        (stream,)).fetchall()
    if not frame_rows:
        raise ServiceError(404, "measurement_stream_unknown", f"No measured frames for {stream}")
    catalog_rating = None
    if bench:
        try:
            active = inputs.active(db)
            for asset in inputs.rows(db, active["feed"]):
                if asset.get("id") == bench:
                    catalog_rating = asset.get("peak_kw")
                    break
        except ServiceError:
            catalog_rating = None
    effective_rating = requested_rating if rating_provided else (catalog_rating or 10)
    frames = []
    for row in frame_rows:
        measurements = json.loads(row["measurements"])
        chosen = [m for m in measurements if not bench or m.get("bench") == bench]
        if chosen:
            frames.append({"revision": row["revision"],
                           "readings": [normalize_reading(
                               {"event": m.get("event"), "stall": m.get("stall"),
                                "start_at": m["start_at"], "end_at": m["end_at"], "kw": m["kw"]})
                               for m in chosen]})
    if not frames:
        raise ServiceError(404, "furnace_readings_unknown",
                            f"No measurements for furnace {bench} in stream {stream}")
    event_rows = db.execute(
        "SELECT revision,event,rule,subject,residual,evidence FROM incident_events "
        "WHERE stream=? AND rule='furnace_overload_kw_seconds' "
        "AND (? IS NULL OR subject=?) ORDER BY revision, signature",
        (stream, bench, bench)).fetchall()
    recorded = [dict(r) | {"evidence": json.loads(r["evidence"])} for r in event_rows]
    return frames, recorded, effective_rating


def _validate_optional_stalls(raw, frames):
    if raw is None:
        discovered = []
        for frame in frames:
            for reading in frame["readings"]:
                stall = reading.get("stall")
                if stall and stall not in discovered:
                    discovered.append(stall)
        return discovered
    if not isinstance(raw, list) or not 1 <= len(raw) <= 30:
        raise ValueError("stalls must be a list of 1–30 identifiers")
    stalls = []
    for item in raw:
        name = stall_id(item)
        if name not in stalls:
            stalls.append(name)
    return stalls


def _ensure_case(db, case_id, title, furnace, rating, stalls):
    at = now_ts()
    existing = db.execute("SELECT * FROM calibration_cases WHERE case_id=?", (case_id,)).fetchone()
    if existing:
        return existing
    if not stalls:
        stalls = ["stall-1", "stall-2", "stall-3"]
    title = (title or f"校表案件 {case_id}").strip()[:120] or f"校表案件 {case_id}"
    db.execute("INSERT INTO calibration_cases(case_id,title,furnace,rating_kw,stalls,status,"
               "created_at,updated_at) VALUES(?,?,?,?,?,'open',?,?)",
               (case_id, title, furnace, rating, encode(stalls), at, at))
    return get_case(db, case_id)


def _store_repair(db, case_id, result):
    repair_id = f"repair-{uuid.uuid4().hex[:16]}"
    at = now_ts()
    db.execute("INSERT INTO calibration_repair_log(repair_id,case_id,result,created_at) "
                "VALUES(?,?,?,?)", (repair_id, case_id, encode(result), at))
    db.execute("UPDATE calibration_cases SET repair=?, updated_at=? WHERE case_id=?",
               (encode(result), at, case_id))
    return repair_id


def case_detail(db, data):
    inputs.fields(data, ("case_id",), ("include_log",))
    case = get_case(db, ref_id(data["case_id"], "case_id"))
    stalls = case_stalls(case)
    bills = [bill_public(r) for r in db.execute(
        "SELECT * FROM calibration_bills WHERE case_id=? ORDER BY version", (case["case_id"],))]
    quotes = list_quote_rows(db, case["case_id"])
    receipts = []
    for row in db.execute("SELECT * FROM stall_receipts WHERE case_id=? ORDER BY created_at",
                          (case["case_id"],)).fetchall():
        receipts.append({"receipt_no": row["receipt_no"], "stall": row["stall"],
                         "kind": row["kind"], "stamped_amount": row["stamped_amount"],
                         "bill_id": row["bill_id"], "bill_amount": row["bill_amount"],
                         "promise": json.loads(row["snapshot"])["promise"]})
    alloc_rows = {r["bill_id"]: json.loads(r["result"]) for r in db.execute(
        "SELECT bill_id,result FROM calibration_allocations WHERE case_id=?",
        (case["case_id"],)).fetchall()}
    latest_checkout = db.execute(
        "SELECT * FROM checkout_records WHERE case_id=? ORDER BY created_at DESC LIMIT 1",
        (case["case_id"],)).fetchone()
    fund_rows = db.execute("SELECT balance FROM fund_account WHERE fund_id=?",
                          (MUTUAL_FUND,)).fetchone()
    outstanding = db.execute(
        "SELECT COALESCE(SUM(amount),0) FROM fund_ledger WHERE fund_id=? AND direction='advance' "
        "AND status='outstanding'", (MUTUAL_FUND,)).fetchone()[0]
    detail = {"case": case_public(case), "bills": bills, "quotes": quotes, "receipts": receipts,
              "allocations": alloc_rows,
              "latest_checkout": None if latest_checkout is None else {
                  "checkout_id": latest_checkout["checkout_id"],
                  "bill_id": latest_checkout["bill_id"], "status": latest_checkout["status"],
                  "shortfall": latest_checkout["shortfall"],
                  "statement": json.loads(latest_checkout["statement"])},
              "fund": {"fund_id": MUTUAL_FUND, "balance": fund_rows["balance"] if fund_rows else 0,
                       "outstanding_advances": outstanding}}
    if case["repair"]:
        detail["repaired_history"] = json.loads(case["repair"])
    if data.get("include_log"):
        detail["repair_log"] = [
            {"repair_id": r["repair_id"], "created_at": r["created_at"],
             "result": json.loads(r["result"])}
            for r in db.execute("SELECT repair_id,result,created_at FROM calibration_repair_log "
                                "WHERE case_id=? ORDER BY created_at", (case["case_id"],))]
    return detail


def list_cases(db, data):
    inputs.fields(data, (), ("limit",))
    limit = inputs.number(data.get("limit", 25), "limit", 1, 100)
    rows = db.execute("SELECT * FROM calibration_cases ORDER BY updated_at DESC LIMIT ?",
                      (limit,)).fetchall()
    return {"cases": [case_public(row) for row in rows]}


# ---------------------------------------------------------------------------
# Bills and quotes
# ---------------------------------------------------------------------------

def create_bill(db, data, amend):
    need = ("case_id", "amount") if amend else ("case_id", "amount")
    inputs.fields(data, need, ("bill_id", "reason", "source", "created_at"))
    case = get_case(db, ref_id(data["case_id"], "case_id"))
    amount = whole_yuan(data["amount"], "bill amount", 1)
    bill_id = ref_id(data["bill_id"], "bill_id") if data.get("bill_id") else f"bill-{uuid.uuid4().hex[:16]}"
    existing = db.execute("SELECT * FROM calibration_bills WHERE bill_id=?", (bill_id,)).fetchone()
    if existing:
        if existing["case_id"] != case["case_id"] or existing["amount"] != amount:
            raise ServiceError(409, "bill_conflict", "bill_id already names another bill")
        return {"bill": bill_public(existing), "replayed": True}
    latest = latest_bill(db, case["case_id"])
    if latest is None:
        if amend:
            raise ServiceError(409, "bill_missing", "Issue the first calibration bill before amending")
        version = 1
    else:
        if not amend:
            raise ServiceError(409, "bill_exists",
                               "Case already has a bill; use amend-calibration-bill for a new ticket")
        version = latest["version"] + 1
        if latest["status"] == "open":
            db.execute("UPDATE calibration_bills SET status='superseded' WHERE bill_id=?",
                       (latest["bill_id"],))
    at = inputs.timestamp(data["created_at"], "created_at") if data.get("created_at") is not None else now_ts()
    reason = str(data.get("reason", "")).strip()[:200]
    source = str(data.get("source", "")).strip()[:120]
    db.execute("INSERT INTO calibration_bills(bill_id,case_id,version,amount,reason,source,"
               "status,created_at) VALUES(?,?,?,?,?,?, 'open', ?)",
               (bill_id, case["case_id"], version, amount, reason, source, at))
    db.execute("UPDATE calibration_cases SET status='open', updated_at=? WHERE case_id=?",
               (at, case["case_id"]))
    row = db.execute("SELECT * FROM calibration_bills WHERE bill_id=?", (bill_id,)).fetchone()
    return {"bill": bill_public(row), "replayed": False,
            "previous_bill_id": latest["bill_id"] if latest else None}


def issue_bill(db, data):
    return create_bill(db, data, False)


def amend_bill(db, data):
    return create_bill(db, data, True)


def record_quotes(db, data):
    inputs.fields(data, ("case_id", "quotes"), ())
    case = get_case(db, ref_id(data["case_id"], "case_id"))
    stalls = case_stalls(case)
    raw_quotes = data["quotes"]
    if not isinstance(raw_quotes, list) or not 1 <= len(raw_quotes) <= 100:
        raise ValueError("quotes must be a list of 1–100 offers")
    parsed, keys = [], set()
    at = now_ts()
    for raw in raw_quotes:
        if not isinstance(raw, dict):
            raise ValueError("quote must be an object")
        combo_raw = raw.get("combination")
        if not isinstance(combo_raw, list) or not combo_raw:
            raise ValueError("quote combination must be a nonempty list")
        names = [require_stall(stalls, member) for member in combo_raw]
        canonical = sorted(names, key=lambda name: stalls.index(name))
        key = "+".join(canonical)
        if key in keys:
            raise ValueError(f"Duplicate quote combination {key}")
        keys.add(key)
        price = whole_yuan(raw.get("price"), "quote price", 0)
        quote_id = ref_id(raw["quote_id"], "quote_id") if raw.get("quote_id") else f"quote-{uuid.uuid4().hex[:14]}"
        parsed.append((quote_id, key, encode(canonical), price))
    inserted = unchanged = 0
    for quote_id, key, combo_json, price in parsed:
        old = db.execute("SELECT * FROM coalition_quotes WHERE case_id=? AND combo_key=?",
                        (case["case_id"], key)).fetchone()
        if old:
            if old["price"] == price:
                unchanged += 1
                continue
            raise ServiceError(409, "quote_conflict",
                               f"Quote for {key} already recorded at {old['price']} yuan")
        db.execute("INSERT INTO coalition_quotes(quote_id,case_id,combo_key,combination,price,"
                   "created_at) VALUES(?,?,?,?,?,?)",
                   (quote_id, case["case_id"], key, combo_json, price, at))
        inserted += 1
    return {"case_id": case["case_id"], "recorded": inserted, "unchanged": unchanged,
            "quotes": list_quote_rows(db, case["case_id"])}


def add_quote(db, data):
    inputs.fields(data, ("case_id", "combination", "price"), ("quote_id",))
    return record_quotes(db, {"case_id": data["case_id"], "quotes": [
        {"combination": data["combination"], "price": data["price"],
         **({"quote_id": data["quote_id"]} if "quote_id" in data else {})}]})


def allocate_action(db, data):
    inputs.fields(data, (), ("case_id", "bill_id", "stalls", "bill_amount", "quotes"))
    if data.get("case_id"):
        case = get_case(db, ref_id(data["case_id"], "case_id"))
        stalls = case_stalls(case)
        if data.get("bill_id"):
            bill = db.execute("SELECT * FROM calibration_bills WHERE bill_id=? AND case_id=?",
                              (ref_id(data["bill_id"], "bill_id"), case["case_id"])).fetchone()
            if bill is None:
                raise ServiceError(404, "bill_unknown", "No such bill for this case")
        else:
            bill = latest_bill(db, case["case_id"])
        if bill is None:
            raise ServiceError(409, "bill_missing", "Issue a calibration bill before allocating")
        result = minimax_allocation(stalls, bill["amount"], quote_inputs(db, case["case_id"]))
        result.update({"case_id": case["case_id"], "bill_id": bill["bill_id"],
                       "bill_version": bill["version"]})
        at = now_ts()
        db.execute("INSERT INTO calibration_allocations(case_id,bill_id,result,created_at) "
                   "VALUES(?,?,?,?) ON CONFLICT(case_id,bill_id) DO UPDATE SET "
                   "result=excluded.result, created_at=excluded.created_at",
                   (case["case_id"], bill["bill_id"], encode(result), at))
        return result
    stalls = data.get("stalls")
    if not isinstance(stalls, list) or not stalls:
        raise ValueError("Inline allocation needs stalls or a case_id")
    if "bill_amount" not in data:
        raise ValueError("Inline allocation needs bill_amount")
    result = minimax_allocation(stalls, data["bill_amount"], data.get("quotes", []))
    return result


# ---------------------------------------------------------------------------
# Stamped receipts and collections
# ---------------------------------------------------------------------------

def issue_receipt(db, data):
    inputs.fields(data, ("case_id", "receipt_no", "stall", "kind", "amount"), ("created_at", "note"))
    case = get_case(db, ref_id(data["case_id"], "case_id"))
    stalls = case_stalls(case)
    stall = require_stall(stalls, data["stall"])
    kind = data["kind"]
    if kind not in PROMISE_KINDS:
        raise ValueError("kind must be 'settled' (结清) or 'prepaid' (预付款)")
    amount = whole_yuan(data["amount"], "receipt amount", 1)
    receipt_no = ref_id(data["receipt_no"], "receipt_no")
    at = inputs.timestamp(data["created_at"], "created_at") if data.get("created_at") is not None else now_ts()

    existing = db.execute("SELECT * FROM stall_receipts WHERE receipt_no=?", (receipt_no,)).fetchone()
    if existing:
        if (existing["case_id"], existing["stall"], existing["kind"],
                existing["stamped_amount"]) == (case["case_id"], stall, kind, amount):
            return {"receipt": json.loads(existing["snapshot"]), "replayed": True}
        raise ServiceError(409, "receipt_conflict",
                           "Receipt number already stamped for a different commitment")
    duplicate = db.execute("SELECT receipt_no FROM stall_receipts WHERE case_id=? AND stall=?",
                           (case["case_id"], stall)).fetchone()
    if duplicate:
        raise ServiceError(409, "receipt_exists",
                           f"Stall {stall} already holds receipt {duplicate['receipt_no']}")
    bill = latest_bill(db, case["case_id"])
    if bill is None:
        raise ServiceError(409, "bill_missing",
                           "Issue the electrician's whole-yuan bill before stamping receipts")

    promise = receipt_promise(kind, stall=stall, amount=amount, receipt_no=receipt_no,
                              bill_id=bill["bill_id"], bill_amount=bill["amount"])
    snapshot = {
        "receipt_no": receipt_no,
        "case_id": case["case_id"],
        "stall": stall,
        "kind": kind,
        "kind_label": promise["label"],
        "received_amount": amount,
        "stamped_amount": amount,
        "bill_at_stamp": {"bill_id": bill["bill_id"], "version": bill["version"],
                          "amount": bill["amount"], "status": bill["status"]},
        "promise": promise,
        "promise_text": promise["text"],
        "issued_at": at,
        "seal": "community-accountant-seal",
        "stamp_atomic": True,
    }
    db.execute("INSERT INTO stall_receipts(receipt_no,case_id,stall,kind,stamped_amount,"
               "bill_id,bill_amount,snapshot,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
               (receipt_no, case["case_id"], stall, kind, amount, bill["bill_id"],
                bill["amount"], encode(snapshot), at))
    # The stamped money is collected at the same stamp and enters the ledger
    # under a deterministic id so a retried stamp never double-counts.
    db.execute("INSERT INTO payment_ledger(payment_id,case_id,receipt_no,stall,direction,amount,"
               "reason,bill_id,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
               (f"stamp:{receipt_no}", case["case_id"], receipt_no, stall, "collect", amount,
                "stamp", bill["bill_id"], at))
    return {"receipt": snapshot, "replayed": False}


def _receipt_public(row):
    snapshot = json.loads(row["snapshot"])
    return {"receipt_no": row["receipt_no"], "case_id": row["case_id"], "stall": row["stall"],
            "kind": row["kind"], "kind_label": snapshot["kind_label"],
            "settled": snapshot["promise"]["settled"],
            "collectible_after_stamp": snapshot["promise"]["collectible_after_stamp"],
            "received_amount": row["stamped_amount"],
            "stamped_amount": row["stamped_amount"],
            "bill_at_stamp": snapshot["bill_at_stamp"],
            "promise": snapshot["promise"],
            "promise_text": snapshot["promise_text"],
            "issued_at": row["created_at"],
            "stamp": snapshot}


def read_receipt(db, data):
    inputs.fields(data, ("receipt_no",), ())
    row = db.execute("SELECT * FROM stall_receipts WHERE receipt_no=?",
                     (ref_id(data["receipt_no"], "receipt_no"),)).fetchone()
    if row is None:
        raise ServiceError(404, "receipt_unknown", "No stamped receipt with this number")
    result = _receipt_public(row)
    current_bill = latest_bill(db, row["case_id"])
    result["current_bill"] = bill_public(current_bill) if current_bill else None
    alloc = db.execute("SELECT result FROM calibration_allocations WHERE case_id=? AND bill_id=?",
                       (row["case_id"], current_bill["bill_id"] if current_bill else None)).fetchone()
    result["current_allocation"] = json.loads(alloc["result"])["allocations"] if alloc else None
    outstanding = db.execute(
        "SELECT entry_id,amount FROM fund_ledger WHERE receipt_no=? AND direction='advance' "
        "AND status='outstanding' ORDER BY created_at DESC LIMIT 1", (row["receipt_no"],)).fetchone()
    result["outstanding_advance"] = dict(outstanding) if outstanding else None
    return result


def payment_public(row):
    return {"payment_id": row["payment_id"], "case_id": row["case_id"],
            "receipt_no": row["receipt_no"], "stall": row["stall"],
            "direction": row["direction"], "amount": row["amount"], "reason": row["reason"],
            "bill_id": row["bill_id"], "fund_entry_id": row["fund_entry_id"],
            "created_at": row["created_at"]}


def collect_payment(db, data):
    inputs.fields(data, ("case_id", "stall", "amount"),
                  ("payment_id", "receipt_no", "purpose", "note", "created_at"))
    case = get_case(db, ref_id(data["case_id"], "case_id"))
    stall = require_stall(case_stalls(case), data["stall"])
    amount = whole_yuan(data["amount"], "amount", 1)
    purpose = data.get("purpose", "share")
    if purpose not in ("share", "advance_recovery", "settlement"):
        raise ValueError("purpose must be share, settlement or advance_recovery")
    receipt_no = data.get("receipt_no")
    receipt_row = None
    if receipt_no is not None:
        receipt_no = ref_id(receipt_no, "receipt_no")
        receipt_row = db.execute("SELECT * FROM stall_receipts WHERE receipt_no=?",
                                  (receipt_no,)).fetchone()
        if receipt_row is None or receipt_row["case_id"] != case["case_id"] or receipt_row["stall"] != stall:
            raise ServiceError(404, "receipt_unknown", "Receipt does not belong to this stall/case")
    payment_id = data.get("payment_id")
    if payment_id is None:
        payment_id = f"pay:{case['case_id']}:{stall}:{purpose}:{amount}:{receipt_no or '-'}"
    payment_id = ref_id(payment_id, "payment_id")
    existing = db.execute("SELECT * FROM payment_ledger WHERE payment_id=?", (payment_id,)).fetchone()
    if existing:
        return {"payment": payment_public(existing), "replayed": True,
                "collected_total": collected_totals(db, case["case_id"]).get(stall, 0),
                "fund_balance": fund_balance(db)}
    # A settled receipt is a final promise: the stall cannot be chased for
    # later amounts (including a higher revised bill).  Only the stamped
    # collection exists for such a stall; the fund covers any increase.
    settled = db.execute(
        "SELECT receipt_no FROM stall_receipts WHERE case_id=? AND stall=? AND kind='settled'",
        (case["case_id"], stall)).fetchone()
    if settled is not None and purpose != "advance_recovery":
        raise ServiceError(409, "settled_receipt_closed",
                           f"Stall {stall} holds settled receipt {settled['receipt_no']}; "
                           "no further collection may be demanded after the stamped settlement")
    at = inputs.timestamp(data["created_at"], "created_at") if data.get("created_at") is not None else now_ts()
    fund_entry_id = None

    if purpose == "advance_recovery":
        if receipt_row is None or receipt_row["kind"] != PREPAID:
            raise ValueError("advance_recovery requires a prepaid receipt")
        advance = db.execute(
            "SELECT * FROM fund_ledger WHERE case_id=? AND stall=? AND direction='advance' "
            "AND status='outstanding' ORDER BY created_at DESC, entry_id DESC LIMIT 1",
            (case["case_id"], stall)).fetchone()
        if advance is None:
            raise ServiceError(409, "no_outstanding_advance",
                               f"No outstanding fund advance for {stall}")
        if amount != advance["amount"]:
            raise ValueError(
                f"Recovery amount must equal the outstanding advance {advance['amount']} yuan")
        fund_entry_id = f"fund-recover-{uuid.uuid4().hex[:14]}"
        ensure_fund(db, at=at)
        db.execute("INSERT INTO fund_ledger(entry_id,fund_id,case_id,bill_id,stall,receipt_no,"
                   "direction,amount,status,request_id,created_at) VALUES(?,?,?,?,?,?, "
                   "'recover',?, 'posted', ?, ?)",
                   (fund_entry_id, MUTUAL_FUND, case["case_id"], advance["bill_id"], stall,
                    receipt_no, amount, payment_id, at))
        db.execute("UPDATE fund_ledger SET status='recovered' WHERE entry_id=?",
                   (advance["entry_id"],))
        db.execute("UPDATE fund_account SET balance=balance+?, updated_at=? WHERE fund_id=?",
                   (amount, at, MUTUAL_FUND))
        reason = "advance_recovery"
    else:
        reason = purpose

    db.execute("INSERT INTO payment_ledger(payment_id,case_id,receipt_no,stall,direction,amount,"
               "reason,bill_id,fund_entry_id,created_at) VALUES(?,?,?,?, 'collect', ?,?,?,?,?)",
               (payment_id, case["case_id"], receipt_no, stall, amount, reason,
                receipt_row["bill_id"] if receipt_row else (latest_bill(db, case["case_id"])["bill_id"]
                                                            if latest_bill(db, case["case_id"]) else None),
                fund_entry_id, at))
    row = db.execute("SELECT * FROM payment_ledger WHERE payment_id=?", (payment_id,)).fetchone()
    return {"payment": payment_public(row), "replayed": False,
            "collected_total": collected_totals(db, case["case_id"]).get(stall, 0),
            "fund_balance": fund_balance(db)}


def recover_advance_action(db, data):
    data = dict(data)
    data["purpose"] = "advance_recovery"
    return collect_payment(db, data)


# ---------------------------------------------------------------------------
# Mutual-aid fund
# ---------------------------------------------------------------------------

def topup_fund(db, data):
    inputs.fields(data, ("amount",), ("fund_id", "request_id", "note", "created_at"))
    amount = whole_yuan(data["amount"], "fund top-up", 1)
    fund_id = ref_id(data.get("fund_id", MUTUAL_FUND), "fund_id")
    request_id = data.get("request_id")
    if request_id is not None:
        request_id = ref_id(request_id, "request_id")
        old = db.execute("SELECT * FROM fund_ledger WHERE request_id=?", (request_id,)).fetchone()
        if old:
            return {"fund_id": fund_id, "balance": fund_balance(db, fund_id),
                    "topup": old["amount"], "entry": dict(old), "replayed": True}
    at = inputs.timestamp(data["created_at"], "created_at") if data.get("created_at") is not None else now_ts()
    ensure_fund(db, fund_id, at)
    entry_id = f"fund-topup-{uuid.uuid4().hex[:14]}"
    db.execute("INSERT INTO fund_ledger(entry_id,fund_id,case_id,bill_id,stall,receipt_no,"
               "direction,amount,status,request_id,created_at) VALUES(?,?,NULL,NULL,NULL,NULL,"
               "'topup',?,'posted',?,?)",
               (entry_id, fund_id, amount, request_id, at))
    db.execute("UPDATE fund_account SET balance=balance+?, updated_at=? WHERE fund_id=?",
               (amount, at, fund_id))
    return {"fund_id": fund_id, "balance": fund_balance(db, fund_id), "topup": amount,
            "entry_id": entry_id, "replayed": False}


def fund_status(db, data):
    inputs.fields(data, (), ("fund_id", "limit"))
    fund_id = ref_id(data.get("fund_id", MUTUAL_FUND), "fund_id")
    ensure_fund(db, fund_id)
    limit = inputs.number(data.get("limit", 20), "limit", 1, 100)
    rows = db.execute("SELECT * FROM fund_ledger WHERE fund_id=? ORDER BY created_at DESC, "
                      "entry_id DESC LIMIT ?", (fund_id, limit)).fetchall()
    outstanding = db.execute(
        "SELECT COALESCE(SUM(amount),0) FROM fund_ledger WHERE fund_id=? AND direction='advance' "
        "AND status='outstanding'", (fund_id,)).fetchone()[0]
    return {"fund_id": fund_id, "balance": fund_balance(db, fund_id),
            "outstanding_advances": outstanding,
            "free_for_new_bills": fund_balance(db, fund_id),
            "ledger": [dict(r) for r in rows]}


# ---------------------------------------------------------------------------
# Checkout
# ---------------------------------------------------------------------------

def checkout(db, data):
    inputs.fields(data, ("case_id",), ("advance_prepaid", "created_at", "note"))
    case = get_case(db, ref_id(data["case_id"], "case_id"))
    case_id = case["case_id"]
    bill = latest_bill(db, case_id)
    if bill is None:
        raise ServiceError(409, "bill_missing", "Issue a calibration bill before checkout")
    closed = latest_closed_checkout(db, case_id, bill["bill_id"])
    if closed is not None:
        return {"checkout_id": closed["checkout_id"], "status": "closed",
                "statement": json.loads(closed["statement"]), "replayed": True}

    stalls = case_stalls(case)
    allocation_result = minimax_allocation(stalls, bill["amount"], quote_inputs(db, case_id))
    allocation = allocation_result["allocations"]
    receipts = receipt_map(db, case_id)
    collected = collected_totals(db, case_id)
    refunded = refunded_totals(db, case_id)
    ensure_fund(db)
    balance = fund_balance(db)
    advance_prepaid = data.get("advance_prepaid", True)
    if type(advance_prepaid) is not bool:
        raise ValueError("advance_prepaid must be a boolean")
    statement = settlement_statement(
        case_id=case_id, bill=bill_public(bill), allocation=allocation,
        allocation_result=allocation_result,
        receipts={stall: {"receipt_no": item["receipt_no"], "kind": item["kind"],
                          "stamped_amount": item["stamped_amount"]}
                  for stall, item in receipts.items()},
        collected=collected, refunded=refunded, fund_balance=balance,
        advance_prepaid=advance_prepaid)

    at = inputs.timestamp(data["created_at"], "created_at") if data.get("created_at") is not None else now_ts()
    checkout_id = f"checkout-{uuid.uuid4().hex[:16]}"
    if statement["closure"]["status"] != "closed":
        db.execute("INSERT INTO checkout_records(checkout_id,case_id,bill_id,status,shortfall,"
                   "statement,created_at) VALUES(?,?,?,?,?,?,?)",
                   (checkout_id, case_id, bill["bill_id"], statement["closure"]["status"],
                    statement["closure"]["shortfall"], encode(statement), at))
        return {"checkout_id": checkout_id, "status": statement["closure"]["status"],
                "shortfall": statement["closure"]["shortfall"], "statement": statement,
                "replayed": False}

    # Money arrives in full: post the fund grants/advances and refunds atomically.
    totals = statement["totals"]
    for line in statement["lines"]:
        stall = line["stall"]
        cid_stall = stall
        if line["fund_grant"]:
            entry_id = f"grant:{checkout_id}:{cid_stall}"
            db.execute("INSERT INTO fund_ledger(entry_id,fund_id,case_id,bill_id,stall,receipt_no,"
                       "direction,amount,status,request_id,created_at) VALUES(?,?,?,?,?,?, "
                       "'grant',?, 'posted', NULL, ?)",
                       (entry_id, MUTUAL_FUND, case_id, bill["bill_id"], stall,
                        line["receipt_no"], line["fund_grant"], at))
            db.execute("UPDATE fund_account SET balance=balance-?, updated_at=? WHERE fund_id=?",
                       (line["fund_grant"], at, MUTUAL_FUND))
        if line["fund_advance"]:
            entry_id = f"advance:{checkout_id}:{cid_stall}"
            db.execute("INSERT INTO fund_ledger(entry_id,fund_id,case_id,bill_id,stall,receipt_no,"
                       "direction,amount,status,request_id,created_at) VALUES(?,?,?,?,?,?, "
                       "'advance',?, 'outstanding', NULL, ?)",
                       (entry_id, MUTUAL_FUND, case_id, bill["bill_id"], stall,
                        line["receipt_no"], line["fund_advance"], at))
            db.execute("UPDATE fund_account SET balance=balance-?, updated_at=? WHERE fund_id=?",
                       (line["fund_advance"], at, MUTUAL_FUND))
        if line["refund_due"]:
            refund_id = f"refund:{checkout_id}:{cid_stall}"
            db.execute("INSERT INTO payment_ledger(payment_id,case_id,receipt_no,stall,direction,"
                       "amount,reason,bill_id,fund_entry_id,created_at) VALUES(?,?,?,?, "
                       "'refund',?, 'checkout_refund', ?, NULL, ?)",
                       (refund_id, case_id, line["receipt_no"], stall, line["refund_due"],
                        bill["bill_id"], at))
    db.execute("INSERT INTO checkout_records(checkout_id,case_id,bill_id,status,shortfall,"
               "statement,created_at) VALUES(?,?,?, 'closed', 0, ?, ?)",
               (checkout_id, case_id, bill["bill_id"], encode(statement), at))
    db.execute("UPDATE calibration_bills SET status='closed' WHERE bill_id=?", (bill["bill_id"],))
    db.execute("UPDATE calibration_cases SET status='checkout_closed', updated_at=? WHERE case_id=?",
               (at, case_id))
    db.execute("INSERT INTO calibration_allocations(case_id,bill_id,result,created_at) "
               "VALUES(?,?,?,?) ON CONFLICT(case_id,bill_id) DO UPDATE SET "
               "result=excluded.result, created_at=excluded.created_at",
               (case_id, bill["bill_id"], encode(allocation_result), at))
    return {"checkout_id": checkout_id, "status": "closed", "statement": statement,
            "fund_balance": fund_balance(db), "replayed": False}


def read_checkout(db, data):
    inputs.fields(data, ("case_id",), ("checkout_id",))
    case_id = ref_id(data["case_id"], "case_id")
    get_case(db, case_id)
    if data.get("checkout_id"):
        row = db.execute("SELECT * FROM checkout_records WHERE checkout_id=? AND case_id=?",
                         (ref_id(data["checkout_id"], "checkout_id"), case_id)).fetchone()
        if row is None:
            raise ServiceError(404, "checkout_unknown", "No such checkout record")
    else:
        row = db.execute("SELECT * FROM checkout_records WHERE case_id=? ORDER BY created_at "
                         "DESC, checkout_id DESC LIMIT 1", (case_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "checkout_unknown", "No checkout has been attempted")
    return {"checkout_id": row["checkout_id"], "case_id": row["case_id"], "bill_id": row["bill_id"],
            "status": row["status"], "shortfall": row["shortfall"],
            "created_at": row["created_at"], "statement": json.loads(row["statement"])}


ACTIONS = {
    "open-calibration-case": open_case,
    "create-calibration-case": open_case,
    "calibration-case": case_detail,
    "repair-calibration-history": repair_history_action,
    "repair-incident-history": repair_history_action,
    "repair-overload-history": repair_history_action,
    "fix-calibration-history": repair_history_action,
    "read-calibration-case": case_detail,
    "get-calibration-case": case_detail,
    "list-calibration-cases": list_cases,
    "issue-calibration-bill": issue_bill,
    "create-calibration-bill": issue_bill,
    "open-calibration-bill": issue_bill,
    "issue-calibration-order": issue_bill,
    "amend-calibration-bill": amend_bill,
    "update-calibration-bill": amend_bill,
    "revise-calibration-bill": amend_bill,
    "record-calibration-quotes": record_quotes,
    "record-coalition-quotes": record_quotes,
    "submit-calibration-quotes": record_quotes,
    "add-calibration-quote": add_quote,
    "record-calibration-quote": add_quote,
    "add-coalition-quote": add_quote,
    "allocate-calibration": allocate_action,
    "allocate-calibration-fee": allocate_action,
    "split-calibration-fee": allocate_action,
    "split-calibration-bill": allocate_action,
    "issue-stall-receipt": issue_receipt,
    "stamp-stall-receipt": issue_receipt,
    "issue-calibration-receipt": issue_receipt,
    "create-stall-receipt": issue_receipt,
    "read-stall-receipt": read_receipt,
    "get-stall-receipt": read_receipt,
    "read-receipt": read_receipt,
    "inspect-stall-receipt": read_receipt,
    "collect-stall-payment": collect_payment,
    "record-stall-payment": collect_payment,
    "collect-payment": collect_payment,
    "record-payment": collect_payment,
    "recover-fund-advance": recover_advance_action,
    "topup-mutual-fund": topup_fund,
    "mutual-fund-topup": topup_fund,
    "topup-fund": topup_fund,
    "add-mutual-fund": topup_fund,
    "read-mutual-fund": fund_status,
    "mutual-fund-balance": fund_status,
    "checkout-calibration": checkout,
    "checkout-calibration-case": checkout,
    "settle-calibration-case": checkout,
    "settle-calibration": checkout,
    "close-calibration-checkout": checkout,
    "inspect-calibration-checkout": read_checkout,
    "read-calibration-checkout": read_checkout,
}
