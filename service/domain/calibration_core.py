"""Pure rules for the shared-furnace calibration case.

Three concerns live here without any SQLite dependency so they can be tested
directly and reused by the persisted action layer:

1. Reconstruct the canonical second-by-second overload profile from measured
   load rows and reconcile an incident history against it.  A zero-kilowatt
   registration (a pot connected but not firing) must not fragment the
   overload profile and therefore must not create another recorded change.
   A genuine extra kilowatt in the middle segment or a relocation of the same
   overload energy is classified so the electrician sees the new situation.

2. Allocate one whole-yuan calibration bill among stalls as non-negative
   integer shares, minimising the largest amount any quoted coalition pays
   above the whole-yuan joint quote it holds.

3. Turn the stamped receipt promises (settled vs prepaid) plus the final
   allocation into a checkout statement that separates assessed shares from
   cash already collected and names every refund, stall debt and mutual-aid
   fund contribution/advance.
"""
from bisect import bisect_right
from collections import defaultdict
import re

from ..codec import payload_hash

STALL_ID = re.compile(r"^\w[\w.\-]{0,39}\Z", re.UNICODE)
MAX_WINDOW_SECONDS = 30 * 86400
SECOND_EXPANSION_LIMIT = 3600


# ---------------------------------------------------------------------------
# Input helpers
# ---------------------------------------------------------------------------

def stall_id(value, name="stall"):
    """A stall identifier; CJK names such as 甲/乙/丙 are accepted."""
    if not isinstance(value, str) or not (1 <= len(value) <= 40):
        raise ValueError(f"{name} needs 1–40 characters")
    if any(ch.isspace() or ord(ch) < 0x20 for ch in value):
        raise ValueError(f"{name} must not contain whitespace")
    return value


def whole_yuan(value, name, minimum=0, maximum=10**12):
    # type(...) is int deliberately: bool is a subclass of int but is not money.
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum} yuan")
    return value


def ref_id(value, name):
    if not isinstance(value, str) or not 1 <= len(value) <= 64:
        raise ValueError(f"{name} needs a 1–64 character identifier")
    if any(ch.isspace() or ord(ch) < 0x20 for ch in value):
        raise ValueError(f"{name} must not contain whitespace")
    return value


def normalize_reading(value):
    if not isinstance(value, dict):
        raise ValueError("measurement record must be an object")
    start = value.get("start_at")
    end = value.get("end_at")
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= 4_102_444_799:
        raise ValueError("reading needs integer start_at/end_at with start < end")
    if end - start > MAX_WINDOW_SECONDS:
        raise ValueError("reading interval is too long")
    kw = whole_yuan(value.get("kw"), "kw", 0, 180)
    event = value.get("event", value.get("id"))
    if event is not None:
        event = ref_id(str(event), "event")
    stall = value.get("stall")
    if stall is not None:
        stall = stall_id(stall)
    registered = value.get("registered", False)
    if type(registered) is not bool:
        raise ValueError("registered must be a boolean")
    firing = value.get("firing")
    if firing is not None and type(firing) is not bool:
        raise ValueError("firing must be a boolean")
    note = value.get("note")
    if note is not None and not isinstance(note, str):
        raise ValueError("note must be text")
    return {"event": event, "stall": stall, "start_at": start, "end_at": end, "kw": kw,
            "registered": registered or kw == 0 and registered,
            "firing": firing, "note": note}


# ---------------------------------------------------------------------------
# Overload profile reconstruction
# ---------------------------------------------------------------------------

def sweep_levels(readings, lo, hi):
    """Piecewise-constant total kW over [lo, hi) from concurrent readings."""
    events = defaultdict(int)
    events[lo] += 0
    events[hi] += 0
    for row in readings:
        left, right = max(lo, row["start_at"]), min(hi, row["end_at"])
        if left < right:
            events[left] += row["kw"]
            events[right] -= row["kw"]
    points = sorted(events)
    level = 0
    segments = []
    for point, nxt in zip(points, points[1:]):
        level += events[point]
        if point < nxt:
            segments.append([point, nxt, level])
    return segments


def overload_profile(readings, rating_kw=10, start_at=None, end_at=None):
    """Canonical excess profile of one furnace against its rated power.

    Returns raw curve segments, maximal runs of equal excess kW (the canonical
    per-second overload function), the overload intervals and total kW·s.
    """
    if not isinstance(readings, list) or not readings:
        raise ValueError("A profile needs at least one reading")
    rating = whole_yuan(rating_kw, "rating_kw", 1, 1000)
    rows = [normalize_reading(row) for row in readings]
    lo = start_at if start_at is not None else min(row["start_at"] for row in rows)
    hi = end_at if end_at is not None else max(row["end_at"] for row in rows)
    if type(lo) is not int or type(hi) is not int or lo >= hi:
        raise ValueError("profile window must be a nonempty integer interval")
    if hi - lo > MAX_WINDOW_SECONDS:
        raise ValueError("profile window is too long")
    raw = sweep_levels(rows, lo, hi)

    # Merge adjacent curve pieces with the same excess.  A zero-kW registration
    # adds endpoints but no power, so it cannot split one overload run here.
    runs = []
    total = 0
    for a, b, level in raw:
        excess = level - rating if level > rating else 0
        total += (b - a) * excess
        if runs and runs[-1][1] == a and runs[-1][2] == excess:
            runs[-1][1] = b
        else:
            runs.append([a, b, excess])

    overload_segments = [
        {"start_at": a, "end_at": b, "seconds": b - a, "excess_kw": ex,
         "load_kw": rating + ex, "limit_kw": rating, "kw_seconds": (b - a) * ex}
        for a, b, ex in runs if ex > 0
    ]
    return {
        "rating_kw": rating,
        "start_at": lo,
        "end_at": hi,
        "curve": [{"start_at": a, "end_at": b, "load_kw": level} for a, b, level in raw],
        "excess_runs": runs,
        "overload_segments": overload_segments,
        "overload_kw_seconds": total,
        "profile_key": payload_hash([[a, b, ex] for a, b, ex in runs]),
        "registration_only": all(row["kw"] == 0 for row in rows),
        "zero_registration_count": sum(1 for row in rows if row["kw"] == 0),
    }


def _value_at(runs, at):
    starts = [run[0] for run in runs]
    index = bisect_right(starts, at) - 1
    if index >= 0 and runs[index][0] <= at < runs[index][1]:
        return runs[index][2]
    return 0


def excess_by_second(profile):
    """Expand the excess function to one entry per integer second."""
    lo, hi = profile["start_at"], profile["end_at"]
    if hi - lo > SECOND_EXPANSION_LIMIT:
        raise ValueError("Window too long for per-second expansion")
    return [{"at": t, "excess_kw": _value_at(profile["excess_runs"], t)} for t in range(lo, hi)]


def diff_profiles(before, after):
    """Classify the change between two canonical excess profiles."""
    old_runs, new_runs = before["excess_runs"], after["excess_runs"]
    points = sorted({point for run in old_runs + new_runs for point in (run[0], run[1])})
    changes = []
    added_energy = removed_energy = 0
    for left, right in zip(points, points[1:]):
        delta = _value_at(new_runs, left) - _value_at(old_runs, left)
        if delta == 0:
            continue
        if changes and changes[-1]["end_at"] == left and changes[-1]["delta_excess_kw"] == delta:
            changes[-1]["end_at"] = right
            changes[-1]["kw_seconds"] += delta * (right - left)
        else:
            changes.append({"start_at": left, "end_at": right, "delta_excess_kw": delta,
                            "kw_seconds": delta * (right - left)})
        if delta > 0:
            added_energy += delta * (right - left)
        else:
            removed_energy += (-delta) * (right - left)
    old_total, new_total = before["overload_kw_seconds"], after["overload_kw_seconds"]
    if not changes:
        kind = "unchanged"
    elif added_energy and not removed_energy:
        kind = "increased"
    elif removed_energy and not added_energy:
        kind = "decreased"
    elif added_energy == removed_energy:
        kind = "relocated"
    else:
        kind = "changed"
    return {
        "kind": kind,
        "before_kw_seconds": old_total,
        "after_kw_seconds": new_total,
        "delta_kw_seconds": new_total - old_total,
        "added_kw_seconds": added_energy,
        "removed_kw_seconds": removed_energy,
        "changes": changes,
        "same_per_second_overload": before["profile_key"] == after["profile_key"],
    }


def _event_brief(event):
    if not isinstance(event, dict):
        raise ValueError("recorded event must be an object")
    evidence = event.get("evidence") or {}
    intervals = evidence.get("intervals") if isinstance(evidence, dict) else None
    return {
        "revision": event.get("revision"),
        "event": event.get("event"),
        "rule": event.get("rule"),
        "subject": event.get("subject"),
        "residual": event.get("residual"),
        "intervals": intervals,
    }


def repair_history(rating_kw=10, frames=(), recorded_events=()):
    """Reconcile measured revisions with the stored incident history.

    ``frames`` is an ascending list of ``{"revision": int, "readings": [...]}``.
    ``recorded_events`` are the rows already present in the exception history
    (open/update/close with residual and interval evidence).  The result is the
    repaired ledger: every recorded change gets a disposition against the
    canonical profile, and genuine new/relocated situations are listed for the
    electrician.  This function never opens a fee itself.
    """
    if not frames:
        raise ValueError("At least one measured frame is required")
    ordered = sorted(frames, key=lambda frame: frame["revision"])
    revisions = [whole_yuan(frame["revision"], "revision", 1, 2**62) for frame in ordered]
    if len(set(revisions)) != len(revisions):
        raise ValueError("Frame revisions must be distinct")

    profiles, frame_records = [], []
    for frame in ordered:
        profile = overload_profile(frame["readings"], rating_kw,
                                   frame.get("start_at"), frame.get("end_at"))
        profiles.append(profile)
        frame_records.append({"revision": frame["revision"], "profile": profile,
                              "registration_only": profile["registration_only"]})

    events_by_revision = defaultdict(list)
    for raw in recorded_events:
        brief = _event_brief(raw)
        events_by_revision[brief["revision"]].append(brief)

    transitions = []
    ledger = []
    spurious = 0
    review_items = []

    for index, record in enumerate(frame_records):
        revision = record["revision"]
        profile = record["profile"]
        if index == 0:
            canonical_action = "open" if profile["overload_kw_seconds"] > 0 else "none"
            transition = None
        else:
            transition = diff_profiles(frame_records[index - 1]["profile"], profile)
            transitions.append({"from_revision": frame_records[index - 1]["revision"],
                                "to_revision": revision, **transition})
            canonical_action = {
                "unchanged": "none",
                "increased": "update_new_load",
                "decreased": "update_reduced_load",
                "relocated": "update_relocated_window",
                "changed": "update",
            }[transition["kind"]]
            if transition["kind"] in ("increased", "relocated", "changed"):
                review_items.append({
                    "revision": revision,
                    "kind": transition["kind"],
                    "before_kw_seconds": transition["before_kw_seconds"],
                    "after_kw_seconds": transition["after_kw_seconds"],
                    "changes": transition["changes"],
                    "message": _review_message(transition["kind"], transition),
                })

        dispositions = []
        for event in events_by_revision.get(revision, []):
            disposition, reason = _disposition(event, transition, profile, index == 0)
            if disposition == "redundant_change":
                spurious += 1
            dispositions.append({"recorded": event, "disposition": disposition, "reason": reason})

        # A canonical transition with no matching stored event is itself a gap
        # in the exception history and must be surfaced by the repair.
        recorded_kinds = {item["recorded"]["event"] for item in dispositions}
        if transition is not None and transition["kind"] != "unchanged" and not dispositions:
            dispositions.append({"recorded": None, "disposition": "missing_recorded_change",
                                 "reason": "Canonical profile changed but the history has no event"})

        ledger.append({
            "revision": revision,
            "canonical_action": canonical_action,
            "registration_only_frame": record["registration_only"],
            "overload_kw_seconds": profile["overload_kw_seconds"],
            "overload_segments": profile["overload_segments"],
            "profile_key": profile["profile_key"],
            "recorded_changes": dispositions,
        })

    current = profiles[-1]
    baseline = profiles[0]
    return {
        "rating_kw": rating_kw,
        "revisions": revisions,
        "current_revision": revisions[-1],
        "baseline_kw_seconds": baseline["overload_kw_seconds"],
        "current_overload_kw_seconds": current["overload_kw_seconds"],
        "current_overload_segments": current["overload_segments"],
        "current_profile_key": current["profile_key"],
        "transitions": transitions,
        "repaired_ledger": ledger,
        "spurious_change_count": spurious,
        "genuine_situations": review_items,
        "electrician_review": review_items,
        "registration_only_supplement": any(item["registration_only"] for item in frame_records[1:]),
        "new_calibration_fee_required": False,
        "calibration_basis": {
            "rule": "furnace_overload_kw_seconds",
            "rating_kw": rating_kw,
            "overload_kw_seconds": current["overload_kw_seconds"],
            "segments": current["overload_segments"],
            "per_second_unchanged_vs_baseline": baseline["profile_key"] == current["profile_key"],
        },
    }


def _review_message(kind, transition):
    if kind == "increased":
        extra = sum(item["kw_seconds"] for item in transition["changes"] if item["delta_excess_kw"] > 0)
        return f"中间/局部时段真的多用电，新增超载 {extra} 千瓦秒，需要电工查看新情况"
    if kind == "relocated":
        return "超载总量不变但时段已移动，电工需按新时段查看"
    if kind == "decreased":
        return "超载量减少，电工可核对减量时段"
    return "超载轮廓发生变化，电工需要查看"


def _disposition(event, transition, profile, first_frame):
    action = event.get("event")
    residual = event.get("residual")
    if first_frame:
        if action == "open" and residual == profile["overload_kw_seconds"]:
            return "confirmed_open", "初次超载与规范轮廓一致，保留为唯一一次校表履历"
        if action == "open":
            return "confirmed_open_mismatch", "开单残量与规范轮廓不一致，需人工核对"
        return "kept", "首帧已有履历事件，按证据保留"
    if transition is None:
        return "kept", "无帧间比较"
    if transition["kind"] == "unchanged":
        if action == "update":
            return ("redundant_change",
                    "逐秒超载完全相同；变化仅来自零耗电登记把同一超载区间切成多段，"
                    "属于多记的一次变化，修复后不产生第二笔校表活")
        if action in ("open", "close"):
            return "kept", "规范轮廓未变，保留原履历事件"
    if transition["kind"] in ("increased", "relocated", "changed", "decreased"):
        if action in ("open", "update") and residual == transition["after_kw_seconds"]:
            return "confirmed_change", "记录的残量与修复后的规范轮廓一致，电工需要看到这次变化"
        if action == "close" and transition["after_kw_seconds"] == 0:
            return "confirmed_close", "规范轮廓已恢复，闭单成立"
    return "unreconciled", "记录事件与规范轮廓不能自动对应，保留并提示人工核对"


# ---------------------------------------------------------------------------
# Integer minimax coalition allocation
# ---------------------------------------------------------------------------

def _canonical_quotes(stalls, quotes):
    index = {stall: i for i, stall in enumerate(stalls)}
    parsed = []
    seen = set()
    for raw in quotes or []:
        if not isinstance(raw, dict):
            raise ValueError("quote must be an object")
        combo = raw.get("combination")
        if not isinstance(combo, list) or not combo:
            raise ValueError("quote combination must be a nonempty list of stalls")
        ids = [stall_id(member, "combination stall") for member in combo]
        missing = [member for member in ids if member not in index]
        if missing:
            raise ValueError(f"quote names unknown stalls: {sorted(set(missing))}")
        key = tuple(sorted((index[member] for member in ids)))
        if key in seen:
            raise ValueError("duplicate quote combination")
        seen.add(key)
        price = whole_yuan(raw.get("price"), "quote price", 0)
        parsed.append((key, price, tuple(stalls[i] for i in key)))
    return parsed


def _equal_split(stalls, total):
    base, extra = divmod(total, len(stalls))
    return tuple(base + (1 if i < extra else 0) for i in range(len(stalls)))


def _solve(n, total, constraints, slack, balanced=False):
    """Exact integer solver for ``sum x_i = total`` with subset-sum caps.

    ``constraints`` is ``((member indices tuple, price), ...)`` and each cap is
    ``price + slack``.  The DFS is complete (every value is tried on
    backtrack) but prunes with per-variable domains, the total-sum capacity
    check and an aggregate dual bound.  ``balanced=True`` orders values near
    the equal share so the first solution is already fair;
    :func:`_polish_balance` finishes the equalisation.
    """
    caps = [price + slack for _, price, _ in constraints]
    m = len(constraints)
    contains = [[] for _ in range(n)]
    degree = [0] * n
    for cid, (members, _, _) in enumerate(constraints):
        for i in members:
            contains[i].append(cid)
            degree[i] += 1
    xs = [0] * n
    assigned = [False] * n
    covered = [0] * m

    def prune(unassigned, remaining):
        upper = {}
        for i in unassigned:
            bound = remaining  # the fixed total forces every other share >= 0
            for cid in contains[i]:
                bound = min(bound, caps[cid] - covered[cid])
            if bound < 0:
                return None
            upper[i] = bound
        if sum(upper.values()) < remaining:
            return None
        # Aggregate bound: summing residual cap room over all quoted coalitions
        # must cover the remaining units weighted by coalition memberships.
        residual_room = sum(caps[c] - covered[c] for c in range(m))
        if residual_room < remaining * min(degree[i] for i in unassigned):
            return None
        # Complement propagation: for each coalition, the units that must sit
        # inside it (remaining minus the max the outside stalls can carry)
        # cannot exceed its residual cap.
        unassigned_set = set(unassigned)
        for cid, (members, _, _) in enumerate(constraints):
            inside = [i for i in members if i in unassigned_set]
            if not inside:
                continue
            residual_cap = caps[cid] - covered[cid]
            max_outside = sum(upper[i] for i in unassigned if i not in set(inside))
            if remaining - max_outside > residual_cap:
                return None
        return upper

    def dfs(done):
        for cid, cap in enumerate(caps):
            if covered[cid] > cap:
                return None
        unassigned = [i for i in range(n) if not assigned[i]]
        remaining = total - done
        if remaining < 0:
            return None
        if not unassigned:
            return tuple(xs) if remaining == 0 else None
        upper = prune(unassigned, remaining)
        if upper is None:
            return None
        i = min(unassigned, key=lambda j: (upper[j], -degree[j], j))
        assigned[i] = True
        if balanced:
            center = remaining / len(unassigned)
            values = sorted(range(upper[i] + 1), key=lambda v: (abs(v - center), v))
        else:
            values = range(upper[i], -1, -1)  # concentrated values first: fast success
        for value in values:
            xs[i] = value
            for cid in contains[i]:
                covered[cid] += value
            found = dfs(done + value)
            if found is not None:
                return found
            for cid in contains[i]:
                covered[cid] -= value
        xs[i] = 0
        assigned[i] = False
        return None

    return dfs(0)


def _feasible(n, total, constraints, slack):
    """Backwards-compatible existence check returning an assignment or None."""
    return _solve(n, total, constraints, slack, balanced=False)


def _polish_balance(n, constraints, slack, x):
    """Deterministic pair transfers that reduce sum of squares while keeping
    every quoted coalition within its cap and the total unchanged."""
    caps = [price + slack for _, price, _ in constraints]
    x = list(x)
    improved = True
    while improved:
        improved = False
        for i in range(n):
            for j in range(n):
                if i == j or x[i] >= x[j] or x[j] == 0:
                    continue
                candidate = x[:]
                candidate[i] += 1
                candidate[j] -= 1
                if all(sum(candidate[k] for k in members) <= cap
                       for (members, _, _), cap in zip(constraints, caps)) \
                        and candidate[i] * candidate[i] + candidate[j] * candidate[j] \
                        < x[i] * x[i] + x[j] * x[j]:
                    x = candidate
                    improved = True
    return tuple(x)


def _balanced_allocation(n, total, constraints, slack):
    x = _solve(n, total, constraints, slack, balanced=True)
    if x is None:
        return None
    return _polish_balance(n, constraints, slack, x)


def aggregate_lower_bound(n, total, constraints):
    """Valid integer lower bound on the minimax slack from summing all quotes.

    With m quotes whose stall-membership degrees are d_i, summing the cap
    inequalities gives ``total * min(d_i) <= sum(price) + m * t``.
    """
    m = len(constraints)
    if m == 0:
        return None
    degree = [0] * n
    price_sum = 0
    for members, price, _ in constraints:
        price_sum += price
        for i in members:
            degree[i] += 1
    numerator = total * min(degree) - price_sum
    return (numerator + m - 1) // m  # ceiling of numerator / m


def minimax_allocation(stalls, bill_amount, quotes):
    """Return the canonical integer minimax allocation.

    Minimises ``t = max over quoted combos C of (sum_{i in C} x_i - q_C)``
    over non-negative integer vectors summing to ``bill_amount``.  The reported
    ``max_overcharge`` is ``max(0, t)``: when nobody (no stall and no quoted
    group) pays above its quote, the answer is zero.
    """
    stalls = [stall_id(s) for s in stalls]
    if not stalls:
        raise ValueError("At least one stall is required")
    if len(set(stalls)) != len(stalls):
        raise ValueError("Stall identifiers must be distinct")
    total = whole_yuan(bill_amount, "bill_amount", 0)
    constraints = _canonical_quotes(stalls, quotes)
    base = {"stalls": stalls, "bill_amount": total, "currency": "CNY_yuan",
            "integer_shares": True, "objective": "minimize_max_quoted_coalition_excess"}

    if not constraints:
        allocation = _equal_split(stalls, total)
        return _allocation_result(base, allocation, constraints, 0, reported=0,
                                 status="no_quoted_coalitions")

    sentinel_low = -max(price for _, price, _ in constraints) - 1
    aggregate_low = aggregate_lower_bound(len(stalls), total, constraints) - 1
    low, high = max(sentinel_low, aggregate_low), total
    # high is always feasible: every coalition pays at most the whole bill and
    # q_C + total >= total >= x(C).  Both candidates for low are proven
    # infeasible (a negative cap and the summed-quote dual bound).
    while low + 1 < high:
        mid = (low + high) // 2
        if _feasible(len(stalls), total, constraints, mid) is not None:
            high = mid
        else:
            low = mid
    slack = high
    allocation = _balanced_allocation(len(stalls), total, constraints, slack)
    if allocation is None:  # pragma: no cover - feasibility was just proven
        allocation = _feasible(len(stalls), total, constraints, slack)
    return _allocation_result(base, allocation, constraints, slack,
                              reported=max(0, slack),
                              status="within_quotes" if slack <= 0 else "over_quotes")


def _allocation_result(base, allocation, constraints, slack, reported, status):
    allocations = {stall: allocation[i] for i, stall in enumerate(base["stalls"])}
    quote_results = []
    worst = None
    for members, price, names in constraints:
        paid = sum(allocation[i] for i in members)
        difference = paid - price
        worst = difference if worst is None else max(worst, difference)
        quote_results.append({
            "combination": list(names),
            "price": price,
            "paid": paid,
            "difference": difference,
            "overcharge": max(0, difference),
            "exceeded": difference > 0,
        })
    binding = [{"combination": item["combination"], "price": item["price"],
                "paid": item["paid"], "overcharge": item["overcharge"]}
               for item in quote_results if item["overcharge"] > 0]
    result = dict(base)
    result.update({
        "allocations": allocations,
        "total_allocated": sum(allocation),
        "min_max_excess": worst if worst is not None else slack,
        "minimax_slack": slack,
        "max_overcharge": reported,
        "overcharge": reported,
        "status": status,
        "quotes": quote_results,
        "exceeded_quotes": binding,
        "binding_quotes": binding,
    })
    return result


# Readable aliases for callers that name the operation differently.
allocate_bill = minimax_allocation
split_calibration_fee = minimax_allocation
solve_coalition_allocation = minimax_allocation


def _compositions(total, n):
    if n == 1:
        yield (total,)
        return
    for first in range(total + 1):
        for rest in _compositions(total - first, n - 1):
            yield (first, *rest)


def brute_force_minimax(stalls, bill_amount, quotes):
    """Exhaustive reference used by property tests (small instances only).

    Returns the lexicographically balanced optimal vector under the same
    minimax objective, mirroring ``minimax_allocation``'s tie-break.
    """
    stalls = [stall_id(s) for s in stalls]
    constraints = _canonical_quotes(stalls, quotes)
    best_key = None
    best_x = None
    for xs in _compositions(bill_amount, len(stalls)):
        worst = max((sum(xs[i] for i in members) - price
                     for members, price, _ in constraints), default=0)
        key = (worst, sum(x * x for x in xs), xs)
        if best_key is None or key < best_key:
            best_key, best_x = key, xs
    return best_x


# ---------------------------------------------------------------------------
# Stamped receipt promises and checkout settlement
# ---------------------------------------------------------------------------

SETTLED = "settled"
PREPAID = "prepaid"
PROMISE_KINDS = (SETTLED, PREPAID)

PROMISE_TERMS = {
    SETTLED: {
        "kind": SETTLED,
        "label": "结清收据",
        "settled": True,
        "future_collection": "none",
        "collectible_after_stamp": False,
        "price_increase_bearer": "mutual_aid_fund",
        "overpayment_refundable": True,
        "description": "摊主当场结清，以后电工加价不再向该摊位追收；涨价差额由互助金承担。",
    },
    PREPAID: {
        "kind": PREPAID,
        "label": "预付款收据",
        "settled": False,
        "future_collection": "stall_shortfall",
        "collectible_after_stamp": True,
        "price_increase_bearer": "stall_until_settled",
        "fund_role": "advance_for_absent_stall_and_recover",
        "overpayment_refundable": True,
        "description": "已收款计入最终分摊，结账多退少补；少收部分可向摊主追收，"
                       "互助金可先行垫款并在摊位回来时收回。",
    },
}


def receipt_promise(kind, *, stall, amount, receipt_no, bill_id, bill_amount):
    """Build the human-readable commitment written into one stamped receipt."""
    if kind not in PROMISE_TERMS:
        raise ValueError("receipt kind must be 'settled' or 'prepaid'")
    amount = whole_yuan(amount, "receipt amount", 1)
    terms = PROMISE_TERMS[kind]
    stamp_bill = {"bill_id": bill_id, "amount": bill_amount}
    if kind == SETTLED:
        text = (
            f"收据 {receipt_no}（盖章）：{stall} 已于当场付清校表费 {amount} 元，"
            f"盖章时公单 {bill_id} 票款 {bill_amount} 元。本收据为当日结清凭证："
            f"自盖章起 {stall} 的本次校表费即告结清，电工日后凭新测量改票或加价，"
            f"均不再向 {stall} 追收；最终分摊若高于已收 {amount} 元，差额由社区互助金承担；"
            f"若最终分摊低于已收，多收部分照数退回。"
        )
    else:
        text = (
            f"收据 {receipt_no}（盖章）：{stall} 已预付校表费 {amount} 元，"
            f"盖章时公单 {bill_id} 票款 {bill_amount} 元。本收据为预付款凭证而非结清凭证："
            f"已收款计入 {stall} 的最终分摊，结账时多退少补；最终分摊高于 {amount} 元的部分，"
            f"{stall} 仍须补付，会计可凭本收据号追收；摊位离场期间互助金可代为垫款，"
            f"垫款在 {stall} 回来补款时收回；最终分摊低于已收的，多收部分退回。"
        )
    promise = dict(terms)
    promise.update({
        "stall": stall,
        "receipt_no": receipt_no,
        "received_amount": amount,
        "bill_at_stamp": stamp_bill,
        "text": text,
    })
    return promise


def settlement_statement(*, case_id, bill, allocation, allocation_result=None,
                         receipts=None, collected=None, refunded=None,
                         fund_balance=0, advance_prepaid=True):
    """Reconcile final shares against stamped receipts and cash collected.

    receipts: stall -> {"receipt_no","kind","stamped_amount"} (only stamped
              stalls appear; the stamped amount is already in ``collected``).
    collected: stall -> total cash collected from that stall so far, including
               the stamped amount.  Defaults to the stamped amount.
    refunded: stall -> refunds already paid (normally zero before checkout).
    Returns the full checkout statement with per-stall bearers and closure state.
    """
    receipts = receipts or {}
    collected = dict(collected or {})
    refunded = dict(refunded or {})
    stalls = list(allocation.keys())
    lines = []
    totals = {"bill_amount": bill["amount"], "collected": 0, "refunds": 0,
              "fund_grants": 0, "fund_advances": 0, "stall_receivables": 0,
              "uncollected_due": 0}
    receivables, fund_movements = [], []

    for stall in stalls:
        share = whole_yuan(allocation[stall], f"allocation[{stall}]", 0)
        receipt = receipts.get(stall)
        stamped = receipt["stamped_amount"] if receipt else 0
        kind = receipt["kind"] if receipt else None
        cash = collected.get(stall, stamped if receipt else 0)
        already_refunded = refunded.get(stall, 0)
        line = {
            "stall": stall,
            "share": share,
            "receipt_no": receipt["receipt_no"] if receipt else None,
            "receipt_kind": kind,
            "stamped_amount": stamped,
            "collected": cash,
            "already_refunded": already_refunded,
            "refund_due": 0,
            "due_from_stall": 0,
            "fund_grant": 0,
            "fund_advance": 0,
            "stall_receivable": 0,
            "bearer": "stall",
            "promise": None,
        }
        if cash - already_refunded > share:
            line["refund_due"] = cash - already_refunded - share
            line["bearer"] = "refund_to_stall"
        elif cash < share:
            gap = share - cash
            if kind == SETTLED:
                # The stamped promise caps the stall at what it paid; the fund
                # manager explicitly bears later price increases.
                line["fund_grant"] = gap
                line["bearer"] = "mutual_aid_fund_grant"
                fund_movements.append({"stall": stall, "amount": gap, "type": "grant",
                                       "receipt_no": receipt["receipt_no"]})
            elif kind == PREPAID:
                if advance_prepaid:
                    line["fund_advance"] = gap
                    line["bearer"] = "mutual_aid_fund_advance_recoverable"
                    fund_movements.append({"stall": stall, "amount": gap, "type": "advance",
                                           "receipt_no": receipt["receipt_no"]})
                    receivables.append({"stall": stall, "amount": gap,
                                        "receipt_no": receipt["receipt_no"],
                                        "bearer": "stall_debt_recoverable_from_stall"})
                    line["stall_receivable"] = gap
                else:
                    line["stall_receivable"] = gap
                    line["due_from_stall"] = gap
                    line["bearer"] = "stall_debt"
                    totals["uncollected_due"] += gap
                    receivables.append({"stall": stall, "amount": gap,
                                        "receipt_no": receipt["receipt_no"],
                                        "bearer": "stall_debt"})
            else:
                # No receipt: the stall is present and must pay its own share.
                line["due_from_stall"] = gap
                line["bearer"] = "stall_collection"
                totals["uncollected_due"] += gap
                receivables.append({"stall": stall, "amount": gap, "receipt_no": None,
                                    "bearer": "stall_collection"})
        if kind is not None:
            line["promise"] = PROMISE_TERMS[kind]
        totals["collected"] += cash
        totals["refunds"] += line["refund_due"]
        totals["fund_grants"] += line["fund_grant"]
        totals["fund_advances"] += line["fund_advance"]
        totals["stall_receivables"] += line["stall_receivable"]
        lines.append(line)

    fund_required = totals["fund_grants"] + totals["fund_advances"]
    shortfall = max(0, fund_required - fund_balance)
    missing = [item for item in receivables
               if item["bearer"] in ("stall_collection", "stall_debt")]
    if totals["uncollected_due"] > 0:
        status = "awaiting_collections"
    elif shortfall > 0:
        status = "awaiting_funds"
    else:
        status = "closed"
    return {
        "case_id": case_id,
        "bill": {"bill_id": bill["bill_id"], "version": bill.get("version"),
                 "amount": bill["amount"]},
        "allocation": dict(allocation),
        "allocation_result": allocation_result,
        "lines": lines,
        "totals": totals,
        "receivables": receivables,
        "fund_movements": fund_movements,
        "fund": {"balance": fund_balance, "required": fund_required,
                 "shortfall": shortfall, "after_balance": fund_balance - fund_required},
        "closure": {"status": status, "ready": status == "closed",
                    "shortfall": shortfall, "missing_collections": missing},
    }
