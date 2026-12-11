"""Acceptance tests for the shared-furnace calibration feature.

Covers the narrative end to end:
* repaired overload history (phantom change, genuine middle +1 kW, relocation);
* integer minimax coalition allocation with the exact 12/18-yuan examples;
* stamped settled/prepaid receipts, atomic read-back by receipt number and
  idempotent collection;
* mutual-aid grants/advances, recovery, earmarking across bills and the
  insufficient-balance hold;
* the 40-read / 80 ms audit budget with two accountants;
* the root-cause fix in the real measurement stream pipeline.
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.domain import calibration_core as core
from service.domain.workflow import ACTIONS, configure
from service.errors import ServiceError
from tests.test_domain_workflow import Workbench

T0 = 1_800_000_000
STALLS = ["甲", "乙", "丙"]
PAIR_QUOTES = [
    {"combination": ["甲", "乙"], "price": 6},
    {"combination": ["乙", "丙"], "price": 6},
    {"combination": ["甲", "丙"], "price": 6},
]


def load_three(kw=4, start=T0, length=60):
    return [{"event": f"load-{s}", "stall": s, "start_at": start, "end_at": start + length, "kw": kw}
            for s in STALLS]


class ProfileRepairTests(unittest.TestCase):
    def test_narrative_minute_is_120_kw_seconds_and_zero_pot_does_not_split_it(self):
        readings = load_three() + [
            {"event": "idle-pot", "start_at": T0 + 20, "end_at": T0 + 40, "kw": 0,
             "registered": True, "note": "没开火的锅接了二十秒电，读数为零"}]
        profile = core.overload_profile(readings, 10)
        self.assertEqual(profile["overload_kw_seconds"], 120)
        self.assertEqual(len(profile["overload_segments"]), 1)
        segment = profile["overload_segments"][0]
        self.assertEqual((segment["start_at"], segment["end_at"], segment["excess_kw"]),
                         (T0, T0 + 60, 2))
        clean = core.overload_profile(load_three(), 10)
        self.assertEqual(profile["profile_key"], clean["profile_key"])
        # Every second of the minute carries exactly 2 kW excess.
        seconds = core.excess_by_second(profile)
        self.assertEqual(len(seconds), 60)
        self.assertTrue(all(item["excess_kw"] == 2 for item in seconds))

    def test_middle_twenty_seconds_extra_kilowatt_is_a_new_situation(self):
        baseline = core.overload_profile(load_three(), 10)
        corrected = load_three() + [
            {"event": "real-middle-extra", "start_at": T0 + 20, "end_at": T0 + 40, "kw": 1}]
        after = core.overload_profile(corrected, 10)
        delta = core.diff_profiles(baseline, after)
        self.assertEqual(delta["kind"], "increased")
        self.assertEqual(delta["before_kw_seconds"], 120)
        self.assertEqual(delta["after_kw_seconds"], 140)
        self.assertEqual(delta["changes"], [
            {"start_at": T0 + 20, "end_at": T0 + 40, "delta_excess_kw": 1, "kw_seconds": 20}])

    def test_same_overload_moved_to_another_window_is_flagged_relocated(self):
        baseline = core.overload_profile(load_three(), 10)
        moved = core.overload_profile(
            [{"event": "moved", "start_at": T0 + 10, "end_at": T0 + 70, "kw": 12}],
            10, start_at=T0, end_at=T0 + 70)
        delta = core.diff_profiles(baseline, moved)
        self.assertEqual(delta["kind"], "relocated")
        self.assertEqual((delta["before_kw_seconds"], delta["after_kw_seconds"]), (120, 120))
        self.assertEqual(delta["added_kw_seconds"], 20)
        self.assertEqual(delta["removed_kw_seconds"], 20)

    def test_repair_marks_the_extra_change_redundant_and_keeps_one_open(self):
        recorded = [
            {"revision": 1, "event": "open", "rule": "furnace_overload_kw_seconds",
             "subject": "stove-main", "residual": 120,
             "evidence": {"intervals": [[T0, T0 + 60, 12]]}},
            {"revision": 2, "event": "update", "rule": "furnace_overload_kw_seconds",
             "subject": "stove-main", "residual": 120,
             "evidence": {"intervals": [[T0, T0 + 20, 12], [T0 + 20, T0 + 40, 12],
                                        [T0 + 40, T0 + 60, 12]]}},
        ]
        result = core.repair_history(
            rating_kw=10,
            frames=[{"revision": 1, "readings": load_three()},
                    {"revision": 2, "readings": load_three() + [
                        {"event": "idle-pot", "start_at": T0 + 20, "end_at": T0 + 40, "kw": 0}]}],
            recorded_events=recorded)
        self.assertEqual(result["spurious_change_count"], 1)
        self.assertEqual(result["electrician_review"], [])
        self.assertFalse(result["new_calibration_fee_required"])
        dispositions = [(item["recorded"]["event"], item["disposition"])
                        for ledger in result["repaired_ledger"] for item in ledger["recorded_changes"]]
        self.assertIn(("open", "confirmed_open"), dispositions)
        self.assertIn(("update", "redundant_change"), dispositions)
        # The repaired basis still says 120 and the per-second profile is unchanged.
        self.assertTrue(result["calibration_basis"]["per_second_unchanged_vs_baseline"])

    def test_genuine_middle_change_surfaces_to_electrician_in_repair(self):
        result = core.repair_history(
            rating_kw=10,
            frames=[{"revision": 1, "readings": load_three()},
                    {"revision": 2, "readings": load_three() + [
                        {"event": "extra", "start_at": T0 + 20, "end_at": T0 + 40, "kw": 1}]}],
            recorded_events=[
                {"revision": 1, "event": "open", "residual": 120,
                 "evidence": {"intervals": [[T0, T0 + 60, 12]]}},
                {"revision": 2, "event": "update", "residual": 140,
                 "evidence": {"intervals": [[T0, T0 + 20, 12], [T0 + 20, T0 + 40, 13],
                                            [T0 + 40, T0 + 60, 12]]}}])
        self.assertEqual(len(result["electrician_review"]), 1)
        self.assertEqual(result["electrician_review"][0]["kind"], "increased")
        self.assertEqual(result["spurious_change_count"], 0)


class AllocationTests(unittest.TestCase):
    def test_twelve_yuan_three_pair_quotes_six_gives_four_each_and_two_over(self):
        result = core.minimax_allocation(STALLS, 12, PAIR_QUOTES)
        self.assertEqual(result["allocations"], {"甲": 4, "乙": 4, "丙": 4})
        self.assertEqual(result["total_allocated"], 12)
        self.assertEqual(result["min_max_excess"], 2)
        self.assertEqual(result["max_overcharge"], 2)
        self.assertEqual(result["status"], "over_quotes")
        self.assertEqual([q["overcharge"] for q in result["quotes"]], [2, 2, 2])
        self.assertEqual([q["paid"] for q in result["quotes"]], [8, 8, 8])
        self.assertEqual({tuple(b["combination"]) for b in result["binding_quotes"]},
                         {("甲", "乙"), ("乙", "丙"), ("甲", "丙")})
        self.assertEqual(len(result["binding_quotes"]), 3)

    def test_eighteen_yuan_same_quotes_gives_six_each(self):
        result = core.minimax_allocation(STALLS, 18, PAIR_QUOTES)
        self.assertEqual(result["allocations"], {"甲": 6, "乙": 6, "丙": 6})
        self.assertEqual(result["max_overcharge"], 6)
        self.assertEqual([q["overcharge"] for q in result["quotes"]], [6, 6, 6])

    def test_no_overpayment_reports_zero(self):
        result = core.minimax_allocation(STALLS, 6, PAIR_QUOTES)
        self.assertEqual(result["allocations"], {"甲": 2, "乙": 2, "丙": 2})
        self.assertLessEqual(result["min_max_excess"], 0)
        self.assertEqual(result["max_overcharge"], 0)
        self.assertEqual(result["status"], "within_quotes")
        self.assertTrue(all(q["overcharge"] == 0 for q in result["quotes"]))
        exact = core.minimax_allocation(STALLS, 12, [
            {"combination": ["甲", "乙"], "price": 8},
            {"combination": ["乙", "丙"], "price": 8},
            {"combination": ["甲", "丙"], "price": 8}])
        self.assertEqual(exact["max_overcharge"], 0)
        self.assertEqual(exact["allocations"], {"甲": 4, "乙": 4, "丙": 4})

    def test_optimality_matches_exhaustive_search_on_random_small_cases(self):
        import random
        rng = random.Random(7)
        for _ in range(120):
            n = rng.randint(1, 4)
            stalls = [f"s{i}" for i in range(n)]
            bill = rng.randint(0, 9)
            quotes = []
            for mask in range(1, 1 << n):
                if rng.random() < 0.55:
                    quotes.append({"combination": [stalls[i] for i in range(n) if mask >> i & 1],
                                   "price": rng.randint(0, 10)})
            if not quotes:
                quotes = [{"combination": [stalls[0]], "price": rng.randint(0, 5)}]
            fast = core.minimax_allocation(stalls, bill, quotes)
            brute = core.brute_force_minimax(stalls, bill, quotes)
            constraints = core._canonical_quotes(stalls, quotes)

            def worst(xs):
                return max(sum(xs[i] for i in members) - price for members, price, _ in constraints)

            fast_xs = tuple(fast["allocations"][s] for s in stalls)
            self.assertEqual(sum(fast_xs), bill)
            self.assertTrue(all(x >= 0 for x in fast_xs))
            self.assertEqual(worst(fast_xs), worst(brute))
            self.assertEqual(fast["minimax_slack"], worst(brute))

    def test_unknown_combination_stall_and_duplicate_combo_rejected(self):
        with self.assertRaises(ValueError):
            core.minimax_allocation(STALLS, 12, [{"combination": ["甲", "丁"], "price": 6}])
        with self.assertRaises(ValueError):
            core.minimax_allocation(STALLS, 12, [
                {"combination": ["甲", "乙"], "price": 6},
                {"combination": ["乙", "甲"], "price": 5}])
        with self.assertRaises(ValueError):
            core.minimax_allocation(STALLS, 12, [{"combination": ["甲", "乙"], "price": -1}])


class CalibrationServiceFlowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "calibration.sqlite3"
        self.app = Application(self.path, configure, ACTIONS)

    def dispatch(self, action, data):
        return self.app.dispatch(action, data)[0]

    def build_narrative_case(self, case_id="cal", receipt_kind="settled", fund_topup=2):
        self.dispatch("repair-calibration-history", {
            "case_id": case_id, "stalls": STALLS, "rating_kw": 10,
            "frames": [
                {"revision": 1, "readings": load_three()},
                {"revision": 2, "readings": load_three() + [
                    {"event": "idle-pot", "start_at": T0 + 20, "end_at": T0 + 40, "kw": 0}]}],
            "recorded_events": [
                {"revision": 1, "event": "open", "residual": 120,
                 "evidence": {"intervals": [[T0, T0 + 60, 12]]}},
                {"revision": 2, "event": "update", "residual": 120,
                 "evidence": {"intervals": [[T0, T0 + 20, 12], [T0 + 20, T0 + 40, 12],
                                            [T0 + 40, T0 + 60, 12]]}}]})
        self.dispatch("issue-calibration-bill", {"case_id": case_id, "amount": 12,
                                                "bill_id": f"{case_id}-bill-1"})
        self.dispatch("record-calibration-quotes", {"case_id": case_id, "quotes": PAIR_QUOTES})
        self.dispatch("issue-stall-receipt", {"case_id": case_id, "receipt_no": f"{case_id}-RC1",
                                              "stall": "甲", "kind": receipt_kind, "amount": 4})
        self.dispatch("amend-calibration-bill", {"case_id": case_id, "amount": 18,
                                                "bill_id": f"{case_id}-bill-2",
                                                "reason": "新测量确认中间二十秒多一千瓦"})
        self.dispatch("collect-stall-payment", {"case_id": case_id, "stall": "乙", "amount": 6,
                                                "payment_id": f"{case_id}-yi"})
        self.dispatch("collect-stall-payment", {"case_id": case_id, "stall": "丙", "amount": 6,
                                                "payment_id": f"{case_id}-bing"})
        if fund_topup is not None:
            self.dispatch("topup-mutual-fund", {"amount": fund_topup,
                                                "request_id": f"{case_id}-fund"})

    def test_settled_receipt_extra_two_yuan_paid_by_mutual_fund(self):
        self.build_narrative_case("settled-case", "settled", fund_topup=2)
        checkout = self.dispatch("checkout-calibration", {"case_id": "settled-case"})
        self.assertEqual(checkout["status"], "closed")
        statement = checkout["statement"]
        self.assertEqual(statement["totals"]["bill_amount"], 18)
        self.assertEqual(statement["totals"]["collected"], 16)
        self.assertEqual(statement["totals"]["fund_grants"], 2)
        jia = next(line for line in statement["lines"] if line["stall"] == "甲")
        self.assertEqual((jia["share"], jia["collected"], jia["fund_grant"]), (6, 4, 2))
        self.assertEqual(jia["bearer"], "mutual_aid_fund_grant")
        # The receipt still reads the bill as stamped (12), the 4 received and
        # the no-future-collection promise, from the same stamp snapshot.
        receipt = self.dispatch("read-stall-receipt", {"receipt_no": "settled-case-RC1"})
        self.assertEqual(receipt["bill_at_stamp"]["amount"], 12)
        self.assertEqual(receipt["received_amount"], 4)
        self.assertTrue(receipt["settled"])
        self.assertFalse(receipt["collectible_after_stamp"])
        self.assertIn("不再向 甲 追收", receipt["promise_text"])
        # Retrying checkout returns the same closed statement without new moves.
        again = self.dispatch("checkout-calibration", {"case_id": "settled-case"})
        self.assertTrue(again["replayed"])
        self.assertEqual(again["statement"]["totals"]["fund_grants"], 2)

    def test_prepaid_receipt_advance_is_recovered_when_stall_returns(self):
        self.build_narrative_case("prepaid-case", "prepaid", fund_topup=5)
        checkout = self.dispatch("checkout-calibration", {"case_id": "prepaid-case"})
        self.assertEqual(checkout["status"], "closed")
        jia = next(line for line in checkout["statement"]["lines"] if line["stall"] == "甲")
        self.assertEqual(jia["fund_advance"], 2)
        self.assertEqual(jia["stall_receivable"], 2)
        self.assertEqual(checkout["fund_balance"], 3)
        receipt = self.dispatch("read-stall-receipt", {"receipt_no": "prepaid-case-RC1"})
        self.assertFalse(receipt["settled"])
        self.assertTrue(receipt["collectible_after_stamp"])
        self.assertEqual(receipt["outstanding_advance"]["amount"], 2)
        # 甲 comes back and pays the shortfall; the fund gets its advance back.
        recovered = self.dispatch("collect-stall-payment", {
            "case_id": "prepaid-case", "stall": "甲", "amount": 2,
            "receipt_no": "prepaid-case-RC1", "purpose": "advance_recovery",
            "payment_id": "prepaid-rec-jia"})
        self.assertFalse(recovered["replayed"])
        self.assertEqual(recovered["fund_balance"], 5)
        self.assertIsNone(self.dispatch(
            "read-stall-receipt", {"receipt_no": "prepaid-case-RC1"})["outstanding_advance"])
        # Retry of the same collection does not move money a second time.
        retry = self.dispatch("collect-stall-payment", {
            "case_id": "prepaid-case", "stall": "甲", "amount": 2,
            "receipt_no": "prepaid-case-RC1", "purpose": "advance_recovery",
            "payment_id": "prepaid-rec-jia"})
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["fund_balance"], 5)

    def test_fund_shortfall_keeps_receipt_and_states_remaining_yuan(self):
        self.build_narrative_case("short-case", "settled", fund_topup=1)
        attempted = self.dispatch("checkout-calibration", {"case_id": "short-case"})
        self.assertEqual(attempted["status"], "awaiting_funds")
        self.assertEqual(attempted["shortfall"], 1)
        # Original receipt is untouched and still readable with its stamp facts.
        receipt = self.dispatch("read-stall-receipt", {"receipt_no": "short-case-RC1"})
        self.assertEqual(receipt["bill_at_stamp"]["amount"], 12)
        self.assertEqual(receipt["received_amount"], 4)
        self.assertTrue(receipt["settled"])
        # No grant was posted while the fund could not cover the bill.
        fund = self.dispatch("read-mutual-fund", {})
        self.assertEqual(fund["balance"], 1)
        self.dispatch("topup-mutual-fund", {"amount": 1, "request_id": "short-fund-2"})
        closed = self.dispatch("checkout-calibration", {"case_id": "short-case"})
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["statement"]["closure"]["shortfall"], 0)

    def test_advanced_money_is_not_pledged_to_another_bill(self):
        # Case A: prepaid 甲 leaves a 2-yuan advance outstanding from a 10-yuan fund.
        self.build_narrative_case("earmark-A", "prepaid", fund_topup=10)
        first = self.dispatch("checkout-calibration", {"case_id": "earmark-A"})
        self.assertEqual(first["status"], "closed")
        self.assertEqual(first["fund_balance"], 8)
        # Case B: bill 30 -> shares 10 each; settled 甲 stamped 1 -> grant 9 needed.
        self.dispatch("open-calibration-case", {"case_id": "earmark-B", "stalls": STALLS})
        self.dispatch("issue-calibration-bill", {"case_id": "earmark-B", "amount": 30,
                                                "bill_id": "B-bill"})
        self.dispatch("record-calibration-quotes", {"case_id": "earmark-B", "quotes": PAIR_QUOTES})
        allocation = self.dispatch("allocate-calibration", {"case_id": "earmark-B"})
        self.assertEqual(allocation["allocations"], {"甲": 10, "乙": 10, "丙": 10})
        self.dispatch("issue-stall-receipt", {"case_id": "earmark-B", "receipt_no": "B-RC",
                                              "stall": "甲", "kind": "settled", "amount": 1})
        self.dispatch("collect-stall-payment", {"case_id": "earmark-B", "stall": "乙",
                                                "amount": 10, "payment_id": "B-yi"})
        self.dispatch("collect-stall-payment", {"case_id": "earmark-B", "stall": "丙",
                                                "amount": 10, "payment_id": "B-bing"})
        blocked = self.dispatch("checkout-calibration", {"case_id": "earmark-B"})
        self.assertEqual(blocked["status"], "awaiting_funds")
        self.assertEqual(blocked["shortfall"], 1)  # 9 needed, only 8 free
        # A's stall returns and recovers the advance; B can now close.
        self.dispatch("collect-stall-payment", {
            "case_id": "earmark-A", "stall": "甲", "amount": 2,
            "receipt_no": "earmark-A-RC1", "purpose": "advance_recovery",
            "payment_id": "A-rec"})
        closed_b = self.dispatch("checkout-calibration", {"case_id": "earmark-B"})
        self.assertEqual(closed_b["status"], "closed")
        self.assertEqual(closed_b["fund_balance"], 1)

    def test_over_collected_prepaid_money_is_refunded_on_downward_amendment(self):
        self.dispatch("open-calibration-case", {"case_id": "refund-case", "stalls": STALLS})
        self.dispatch("issue-calibration-bill", {"case_id": "refund-case", "amount": 12,
                                                "bill_id": "r1"})
        self.dispatch("record-calibration-quotes", {"case_id": "refund-case", "quotes": PAIR_QUOTES})
        self.dispatch("issue-stall-receipt", {"case_id": "refund-case", "receipt_no": "R-RC",
                                              "stall": "甲", "kind": "prepaid", "amount": 4})
        self.dispatch("amend-calibration-bill", {"case_id": "refund-case", "amount": 6,
                                                "bill_id": "r2"})
        allocation = self.dispatch("allocate-calibration", {"case_id": "refund-case"})
        self.assertEqual(allocation["allocations"], {"甲": 2, "乙": 2, "丙": 2})
        self.assertEqual(allocation["max_overcharge"], 0)
        self.dispatch("collect-stall-payment", {"case_id": "refund-case", "stall": "乙",
                                                "amount": 2, "payment_id": "r-yi"})
        self.dispatch("collect-stall-payment", {"case_id": "refund-case", "stall": "丙",
                                                "amount": 2, "payment_id": "r-bing"})
        checkout = self.dispatch("checkout-calibration", {"case_id": "refund-case"})
        self.assertEqual(checkout["status"], "closed")
        self.assertEqual(checkout["statement"]["totals"]["refunds"], 2)
        jia = next(line for line in checkout["statement"]["lines"] if line["stall"] == "甲")
        self.assertEqual(jia["refund_due"], 2)
        with self.app.storage.connection() as db:
            refund = db.execute(
                "SELECT amount FROM payment_ledger WHERE case_id='refund-case' AND direction='refund'"
            ).fetchone()
        self.assertEqual(refund[0], 2)

    def test_state_survives_restart(self):
        self.build_narrative_case("restart-case", "settled", fund_topup=2)
        self.dispatch("checkout-calibration", {"case_id": "restart-case"})
        restarted = Application(self.path, configure, ACTIONS)
        receipt = restarted.dispatch("read-stall-receipt",
                                      {"receipt_no": "restart-case-RC1"})[0]
        self.assertEqual(receipt["bill_at_stamp"]["amount"], 12)
        detail = restarted.dispatch("read-calibration-case", {"case_id": "restart-case"})[0]
        self.assertEqual(detail["case"]["status"], "checkout_closed")
        self.assertEqual(detail["latest_checkout"]["status"], "closed")

    def test_settled_receipt_stall_cannot_be_charged_again(self):
        self.build_narrative_case("guard-case", "settled", fund_topup=2)
        with self.assertRaises(ServiceError) as caught:
            self.dispatch("collect-stall-payment",
                          {"case_id": "guard-case", "stall": "甲", "amount": 2,
                           "payment_id": "guard-jia-extra"})
        self.assertEqual(caught.exception.code, "settled_receipt_closed")
        checkout = self.dispatch("checkout-calibration", {"case_id": "guard-case"})
        self.assertEqual(checkout["status"], "closed")
        jia = next(line for line in checkout["statement"]["lines"] if line["stall"] == "甲")
        self.assertEqual(jia["fund_grant"], 2)

    def test_prepaid_shortfall_without_fund_advance_waits_for_stall_payment(self):
        self.build_narrative_case("noadvance-case", "prepaid", fund_topup=10)
        blocked = self.dispatch("checkout-calibration",
                                {"case_id": "noadvance-case", "advance_prepaid": False})
        self.assertEqual(blocked["status"], "awaiting_collections")
        self.assertEqual(blocked["shortfall"], 0)
        self.assertTrue(any(item["stall"] == "甲" for item in blocked["statement"]["closure"]["missing_collections"]))
        # 甲 returns and pays the 2 yuan shortfall as a normal share collection.
        self.dispatch("collect-stall-payment", {"case_id": "noadvance-case", "stall": "甲",
                                                "amount": 2, "receipt_no": "noadvance-case-RC1",
                                                "payment_id": "noadvance-jia-pay"})
        closed = self.dispatch("checkout-calibration",
                               {"case_id": "noadvance-case", "advance_prepaid": False})
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["statement"]["totals"]["fund_advances"], 0)

    def test_duplicate_receipt_number_with_different_commitment_conflicts(self):
        self.dispatch("open-calibration-case", {"case_id": "dup", "stalls": STALLS})
        self.dispatch("issue-calibration-bill", {"case_id": "dup", "amount": 12, "bill_id": "d1"})
        self.dispatch("issue-stall-receipt", {"case_id": "dup", "receipt_no": "R-DUP",
                                              "stall": "甲", "kind": "settled", "amount": 4})
        with self.assertRaises(ServiceError) as caught:
            self.dispatch("issue-stall-receipt", {"case_id": "dup", "receipt_no": "R-DUP",
                                                 "stall": "甲", "kind": "prepaid", "amount": 4})
        self.assertEqual(caught.exception.code, "receipt_conflict")


class ReceiptAuditPerformanceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "perf.sqlite3"
        self.app = Application(self.path, configure, ACTIONS)
        self.app.dispatch("open-calibration-case", {"case_id": "perf", "stalls": STALLS})
        self.app.dispatch("issue-calibration-bill", {"case_id": "perf", "amount": 12,
                                                     "bill_id": "p-bill"})
        self.app.dispatch("issue-stall-receipt", {"case_id": "perf", "receipt_no": "R-PERF",
                                                  "stall": "甲", "kind": "settled", "amount": 4})

    def test_two_accountants_read_twenty_times_each_within_budget(self):
        latencies = []

        def accountant():
            local = []
            for _ in range(20):
                started = time.perf_counter()
                receipt = self.app.dispatch("read-stall-receipt", {"receipt_no": "R-PERF"})[0]
                local.append((time.perf_counter() - started, receipt))
            return local

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: accountant(), range(2)))
        reads = [item for batch in results for item in batch]
        self.assertEqual(len(reads), 40)
        fast = sum(elapsed < 0.080 for elapsed, _ in reads)
        latencies = sorted(elapsed for elapsed, _ in reads)
        self.assertGreaterEqual(fast, 38, f"only {fast}/40 reads under 80ms; "
                                          f"worst={latencies[-1]*1000:.1f}ms")
        # Money and promise always come from the same stamped snapshot.
        for _, receipt in reads:
            self.assertEqual(receipt["received_amount"], 4)
            self.assertEqual(receipt["bill_at_stamp"]["amount"], 12)
            self.assertTrue(receipt["settled"])
            self.assertEqual(receipt["stamp"]["received_amount"], 4)
            self.assertEqual(receipt["stamp"]["promise"]["text"], receipt["promise_text"])

    def test_late_correction_and_concurrent_collection_keep_stamp_facts(self):
        errors = []

        def amend(index):
            try:
                self.app.dispatch("amend-calibration-bill", {
                    "case_id": "perf", "amount": 18 + index, "bill_id": f"late-{index}"})
            except Exception as exc:  # pragma: no cover - reported below
                errors.append(exc)

        def read_many():
            for _ in range(10):
                receipt = self.app.dispatch("read-stall-receipt", {"receipt_no": "R-PERF"})[0]
                assert receipt["bill_at_stamp"]["amount"] == 12
                assert receipt["received_amount"] == 4

        def collect_many():
            for index in range(5):
                self.app.dispatch("collect-stall-payment", {
                    "case_id": "perf", "stall": "乙", "amount": 1,
                    "payment_id": f"conc-pay-{index}"})

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(amend, i) for i in range(4)]
            futures += [pool.submit(read_many) for _ in range(2)]
            futures.append(pool.submit(collect_many))
            for future in futures:
                future.result()
        self.assertEqual(errors, [])
        # The stamped receipt never moved with the late corrections.
        receipt = self.app.dispatch("read-stall-receipt", {"receipt_no": "R-PERF"})[0]
        self.assertEqual(receipt["bill_at_stamp"]["amount"], 12)
        bills = self.app.dispatch("read-calibration-case", {"case_id": "perf"})[0]["bills"]
        self.assertEqual(len(bills), 5)  # original + 4 late amendments


class StreamRootCauseTests(Workbench):
    def test_zero_registration_frame_does_not_add__history_change(self):
        self.start()
        # Revision 2 in the fixture creates a real 50s overlap (residual 100).
        dirty = self.run_step(4)
        self.assertGreater(dirty["opened"], 0)
        history = self.app.dispatch("incident-history", {"stream": self.stream, "rule": "furnace_overload_kw_seconds"})[0]
        self.assertEqual([event["event"] for event in history["events"]], ["open"])

        # A later revision carries the same overlapping load as revision 2 and
        # appends only a zero-kW connected pot inside the overload overlap;
        # merging equal-level spikes must keep the evidence identical so no
        # phantom update event is logged.
        overlapping = self.steps[4]["data"]["measurements"]
        zero_frame = {
            "stream": self.stream, "inventory_version": 1, "revision": 3,
            "observed_at": self.at + 60,
            "measurements": overlapping + [{
                "event": "idle-pot", "bench": "stove-main", "category": "stew",
                "start_at": 1796846860, "end_at": 1796846880, "kw": 0}],
        }
        report = self.app.dispatch("measure-kitchen-furnace-load", zero_frame)[0]
        self.assertEqual(report["updated"], 0)
        history = self.app.dispatch("incident-history", {"stream": self.stream, "rule": "furnace_overload_kw_seconds"})[0]
        self.assertEqual([event["event"] for event in history["events"]], ["open"])

        # The service repair action can read the stream and reconcile it.
        repaired = self.app.dispatch("repair-calibration-history", {
            "case_id": "stream-repair", "stream": self.stream, "bench": "stove-main",
            "stalls": ["甲", "乙", "丙"]})[0]
        self.assertEqual(repaired["current_overload_kw_seconds"], dirty["residuals_by_rule"]["furnace_overload_kw_seconds"])
        self.assertEqual(repaired["spurious_change_count"], 0)


class CalibrationHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from http.client import HTTPConnection
        from service.http_api import ApiServer
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.path = Path(directory.name) / "http-cal.sqlite3"
        cls.app = Application(cls.path, configure, ACTIONS)
        cls.server = ApiServer(("127.0.0.1", 0), cls.app)
        cls.addClassCleanup(cls.server.server_close)
        worker = __import__("threading").Thread(
            target=cls.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        cls.addClassCleanup(worker.join, 2)
        cls.addClassCleanup(cls.server.shutdown)
        cls.HTTPConnection = HTTPConnection

    def post(self, action, body, headers=None):
        conn = self.HTTPConnection(*self.server.server_address, timeout=5)
        self.addCleanup(conn.close)
        raw = json_dumps(body)
        conn.request("POST", f"/v1/actions/{action}", raw,
                     {"Content-Type": "application/json", **(headers or {})})
        response = conn.getresponse()
        return response.status, json_loads(response.read())

    def test_full_chain_over_http_with_chinese_payloads(self):
        import json
        status, body = self.post("open-calibration-case",
                                 {"case_id": "http", "stalls": STALLS})
        self.assertEqual(status, 200)
        self.post("issue-calibration-bill", {"case_id": "http", "amount": 12, "bill_id": "h-b"})
        self.post("record-calibration-quotes", {"case_id": "http", "quotes": PAIR_QUOTES})
        status, body = self.post("allocate-calibration", {"case_id": "http"})
        self.assertEqual((status, body["result"]["max_overcharge"]), (200, 2))
        status, body = self.post("issue-stall-receipt",
                                 {"case_id": "http", "receipt_no": "H-R", "stall": "甲",
                                  "kind": "settled", "amount": 4})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["receipt"]["bill_at_stamp"]["amount"], 12)
        status, body = self.post("read-stall-receipt", {"receipt_no": "H-R"})
        self.assertEqual((status, body["result"]["received_amount"],
                          body["result"]["bill_at_stamp"]["amount"]), (200, 4, 12))
        # Unknown action still follows the shared 404 contract.
        conn = self.HTTPConnection(*self.server.server_address, timeout=5)
        conn.request("POST", "/v1/actions/no-such-calibration-action", b"{}",
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 404)
        self.assertEqual(json.loads(response.read())["error"]["code"], "unknown_action")
        conn.close()


def json_dumps(value):
    import json
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def json_loads(raw):
    import json
    return json.loads(raw)


if __name__ == "__main__":
    unittest.main()
