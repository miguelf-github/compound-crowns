# /// script
# requires-python = ">=3.10"
# dependencies = ["requests", "python-dotenv", "tzdata", "defusedxml"]
# ///
"""Tests for the money rules: dividend matching, reserve cover, spin-offs, the payout rule and slot filling.

They use made-up data only: no network, no keys, no orders.

Run:  uv run tests/test_rules.py
"""
import os
import sys
import unittest
from datetime import date
from pathlib import Path

os.environ["ACCOUNT_TYPE"] = "taxable"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import compute_crown_scores as ccs  # noqa: E402
import run_monthly as rm  # noqa: E402

TODAY = date(2026, 12, 19)
FCF = "FCF, TTM to 2026-09-30"


def due(pay, amount, ex=None, special=False, sym="X"):
    return {"symbol": sym, "ex_date": ex or pay, "pay_date": pay, "rate": 1.0, "shares": amount, "amount": amount,
            "special": special, "status": "x"}


def paid(day, amount, rec=None, sym="X"):
    return {"symbol": sym, "date": day, "net_amount": str(amount), "per_share_amount": "1",
            "description": f"Cash DIV @ 1, Pos QTY: {amount}, Rec Date: {rec}" if rec else ""}


def totals(rows, today=TODAY):
    """(cash Alpaca paid, dividends covered from the reserve)"""
    return round(sum(x["amount"] for x in rows if x["status"] == "credited"), 2), round(rm.uncredited_on(rows, today), 2)


class DividendMatching(unittest.TestCase):
    def test_not_covered_before_pay_date(self):
        self.assertEqual(totals(rm.apply_paid([due("2026-12-20", 15.0)], [], TODAY)), (0, 0))

    def test_missing_is_covered(self):
        self.assertEqual(totals(rm.apply_paid([due("2026-12-01", 15.0)], [], TODAY)), (0, 15.0))

    def test_late_payment_ends_cover(self):
        rows = rm.apply_paid([due("2026-12-01", 15.0)], [paid("2026-12-18", 15)], TODAY)
        self.assertEqual(totals(rows), (15.0, 0))
        self.assertEqual(rm.uncredited_on(rows, date(2026, 12, 10)), 15.0)  # it was covered until it was paid
        self.assertEqual(len(rows), 1)

    def test_withholding_tax_still_matches(self):
        self.assertEqual(totals(rm.apply_paid([due("2026-12-01", 20.0)], [paid("2026-12-01", 14)], TODAY)), (14.0, 0))

    def test_special_is_not_matched_to_regular(self):
        rows = rm.apply_paid([due("2026-12-01", 15.0), due("2026-12-03", 50.0, special=True)], [paid("2026-12-01", 50)], TODAY)
        self.assertEqual(totals(rows), (50.0, 15.0))

    def test_stray_payment_does_not_hide_missing_dividend(self):
        rows = rm.apply_paid([due("2026-12-01", 15.0)], [paid("2026-12-10", 0.40)], TODAY)
        self.assertEqual(totals(rows), (0.40, 15.0))
        self.assertTrue(any(x.get("unmatched") for x in rows))

    def test_late_payment_near_next_quarter_takes_the_right_one(self):
        today = date(2027, 3, 3)
        rows = rm.apply_paid([due("2026-12-01", 15.0), due("2027-03-01", 16.0)], [paid("2027-02-25", 15)], today)
        self.assertEqual(totals(rows, today), (15.0, 16.0))

    def test_record_date_decides_between_equal_amounts(self):
        rows = rm.apply_paid([due("2026-12-01", 15.0, ex="2026-11-15"), due("2027-03-01", 15.0, ex="2027-02-15")],
                             [paid("2027-02-27", 15, rec="2026-11-15")], date(2027, 3, 3))
        self.assertEqual([x["status"] for x in rows], ["credited", "due"])

    def test_reversal_makes_dividend_owed_again(self):
        rows = [due("2026-12-01", 15.0)]
        back = [paid("2026-12-01", 15), paid("2026-12-05", -15)]
        self.assertEqual(totals(rm.apply_paid(rows, back, TODAY)), (0, 15.0))
        self.assertEqual(totals(rm.apply_paid(rows, back + [paid("2026-12-08", 15)], TODAY)), (15.0, 0))


def ev(day, rate):
    day = date.fromisoformat(day)
    return {"ex_date": day, "pay_date": day, "rate": rate, "rate_today_shares": rate, "special": False}


def spin(ex="2026-03-01", ratio=1):
    return {"MOM": [{"ex_date": ex, "new_symbol": "KID", "new_rate": ratio, "source_rate": 1}]}


def verdict(mom, kid, today=TODAY):
    v = rm.spin_adjusted("MOM", {"MOM": mom, "KID": kid}, spin(), today)[1]
    return v[0] if v else None


class SpinOffs(unittest.TestCase):
    BEFORE = ev("2026-01-05", 1.0)

    def test_combined_dividend_kept_is_not_a_cut(self):
        self.assertIsNone(verdict([ev("2026-04-01", .6), self.BEFORE], [ev("2026-04-10", .4)]))

    def test_new_company_that_starts_paying_later_is_not_a_cut(self):
        mom = [ev("2026-10-01", .6), ev("2026-07-01", .6), ev("2026-04-01", .6), self.BEFORE]
        self.assertIsNone(verdict(mom, [ev("2026-09-20", .4)]))

    def test_waits_then_calls_a_cut(self):
        mom = [ev("2026-04-01", .6), self.BEFORE]
        self.assertEqual(verdict(mom, [], date(2026, 4, 10)), "wait")
        self.assertEqual(verdict(mom, []), "cut")

    def test_later_raise_does_not_hide_a_cut(self):
        self.assertEqual(verdict([ev("2026-10-01", 1.05), ev("2026-07-01", .6), ev("2026-04-01", .6), self.BEFORE], []), "cut")

    def test_old_spin_off_is_ignored(self):
        self.assertIsNone(verdict([ev("2026-04-01", .6), self.BEFORE], [], date(2028, 1, 1)))

    def ledger(self, held, extra=()):
        fills = [{"symbol": "MOM", "date": date(2026, 1, 1), "qty": 100.0}, *extra]
        log = rm.with_spin_shares(fills, spin(ratio=.25), [], held, TODAY)
        return [(x["symbol"], x["shares"], x["amount"]) for x in rm.build_ledger({"KID": [ev("2026-11-01", .5)]}, log, [], TODAY)]

    def test_dividends_on_received_shares_are_counted(self):
        self.assertEqual(self.ledger({"KID": 25.0}), [("KID", 25.0, 12.5)])

    def test_shares_sold_before_the_dividend_are_not_counted(self):
        self.assertEqual(self.ledger({}, [{"symbol": "KID", "date": date(2026, 6, 1), "qty": -25.0}]), [])

    def test_shares_that_never_arrived_are_not_counted(self):
        self.assertEqual(self.ledger({}), [])


class FakeSec:
    def __init__(self, **figures):
        self.figures = figures

    def connect(self):
        if not self.figures:
            raise SystemExit("SEC refused")

    def get(self, sym):
        return (*self.figures[sym], [])


def check(sector, payout, basis=FCF, picks=()):
    return rm.payout_check(["X"], {"X": sector}, set(picks), TODAY, FakeSec(X=(payout, basis)))


class PayoutRule(unittest.TestCase):
    def test_high_or_negative_pauses_outside_energy(self):
        for payout in (.90, 2.9, -1):
            self.assertIn("X", check("Materials", payout)[2])
        self.assertNotIn("X", check("Materials", .89)[2])

    def test_energy_and_court_picks_only_alert(self):
        for alerts, _, pauses, _ in (check("Energy", 2.9), check("Materials", 2.9, picks=["X"])):
            self.assertEqual((len(alerts), pauses), (1, {}))

    def test_weak_figures_flag_but_do_not_pause(self):
        for basis in ("OCF only, TTM to 2026-09-30", "EPS fallback, TTM to 2026-09-30", "FCF, TTM to 2026-03-31",
                      "FCF, TTM to 2024-12-31 (IFRS, USD)"):
            alerts, flags, pauses, _ = check("Materials", 2.9, basis)
            self.assertEqual((len(alerts), len(flags), pauses), (1, 1, {}), basis)

    def test_sec_down_does_not_stop_the_run(self):
        _, flags, pauses, _ = rm.payout_check(["X"], {"X": "Materials"}, set(), TODAY, FakeSec())
        self.assertIn("NOT applied", flags[0])
        self.assertEqual(pauses, {})

    def test_points(self):
        def pts(payout, basis=FCF, sector="Materials", sym="X"):
            return ccs.pts_payout(sym, sector, payout, basis, TODAY)
        self.assertEqual([pts(.5), pts(.7), pts(.9), pts(-1), pts(None)], [1, 0, -5, -5, 0])
        self.assertEqual([pts(2.9, sector="Energy"), pts(.4, sector="Energy", sym="CVX")], [-2, -2])
        self.assertEqual([pts(.4, "OCF only, TTM to 2026-09-30"), pts(2.9, "OCF only, TTM to 2026-09-30")], [0, -2])


def row(sym, sector, rank, payout=.5, basis=FCF):
    return {"symbol": sym, "sector": sector, "rank": rank, "payout": payout, "payout_basis": basis, "blocked": "",
            "as_of": TODAY.isoformat()}


class FillingSlots(unittest.TestCase):
    def test_replacement_passes_over_high_payouts(self):
        rows = [row("BAD", "Materials", 1, 2.9), row("OK", "Materials", 2), row("OTHER", "Utilities", 3)]
        self.assertEqual(rm.replacement(rows, "Materials", set(), set())["symbol"], "OK")
        self.assertEqual(rm.replacement(rows, "Materials", set(), {"OK"})["symbol"], "OTHER")
        self.assertEqual(rm.replacement(rows[:1], "Materials", set(), set())["symbol"], "BAD")

    def test_selection_uses_high_payouts_last(self):
        sectors = ccs.sectors_to_hold()
        rows = [row("BAD", sectors[0], 1, -1)] + [row(f"S{i}", sectors[1 + i % 8], 2 + i) for i in range(40)]
        picked = [r["symbol"] for r in ccs.select_portfolio(rows)]
        self.assertEqual(len(picked), ccs.TARGET_POSITIONS)
        self.assertNotIn("BAD", picked)
        self.assertIn("BAD", [r["symbol"] for r in ccs.select_portfolio(rows[:5])])


if __name__ == "__main__":
    unittest.main()
