# /// script
# requires-python = ">=3.10"
# dependencies = ["requests", "python-dotenv", "tzdata", "defusedxml"]
# ///
"""Compound Crowns monthly run: Steps 3-8 of the methodology.

Two brokers (BROKER in .env, or --broker):
  alpaca     Alpaca PAPER account. --execute places the orders through Alpaca's API.
  robinhood  Ticket mode. Reads holdings from data/robinhood_holdings.csv and writes an order ticket to
             data/orders/. Nothing is ever placed by this script: you, or an agent you connect to Robinhood
             and approve, place the ticket. --execute records the month's run in the state file.
Both use Alpaca's free market data for prices and dividend history.

  uv run run_monthly.py            # dry run: builds the plan and report, places nothing
  uv run run_monthly.py --execute  # alpaca: places the planned orders; robinhood: records the run

Inputs:  data/crown_scores.csv (from compute_crown_scores.py) and the broker's state file (created on the first --execute).
Outputs: data/reports/run_<date>.md, data/orders/ (robinhood), and on --execute an updated state file.

Dividends: Alpaca's docs say paper accounts don't simulate dividends, but an occasional one is credited
(account activity type DIV). Each run reads the payments made, and estimates the rest from Alpaca's dividend history and the
account's own fills (shares held before each ex-date x dividend per share). A dividend past its pay date that
Alpaca hasn't paid is covered from DIVIDEND_RESERVE, paper cash parked for this, so it can be invested and
counts in performance. Once Alpaca pays it, the cover ends, so it is never counted twice. The rest of the
reserve is never invested and is left out of performance (equity - reserve + covered dividends).
"""
import argparse
import csv
import json
import math
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

from compute_crown_scores import (FREEZE_MONTHS, MAX_PER_SECTOR, PAYOUT_LIMIT, SEC_TICKERS, TARGET_POSITIONS,
                                  company_facts, dividend_flags, payout_block, payout_from_sec, payout_readings,
                                  payout_weakness, pts_payout, rank_rows, row_payout_high, sec_get, sectors_to_hold,
                                  select_portfolio)

ROOT = Path(__file__).parent
CSCORES = ROOT / "data" / "crown_scores.csv"
STATE = ROOT / "data" / "crown_score_state.json"
STATE_ROBINHOOD = ROOT / "data" / "crown_score_state_robinhood.json"
ROBINHOOD_HOLDINGS = ROOT / "data" / "robinhood_holdings.csv"
TICKETS = ROOT / "data" / "orders"
REPORTS = ROOT / "data" / "reports"
BROKERS = ("alpaca", "robinhood")

TRADING = "https://paper-api.alpaca.markets/v2"
DATA = "https://data.alpaca.markets"

# ---- CONFIG (methodology) ----
DCA_MONTHS = 6
VALUE_OVERLAY = True
VALUE_TIME_STOP_MONTHS = 6
POSITION_HARD_CAP = 0.08
TRIM_TO = 0.06
CASH_BUFFER = 0.01
MAX_ORDERS_PER_RUN = 35
MIN_ORDER_USD = 25
BENCHMARKS = ("SPY", "NOBL")
# ---- additions agreed after the methodology review ----
DIVIDEND_RESERVE = 5_000.0      # parked paper cash: only covers dividends Alpaca hasn't paid on time
# No DRIP: dividends are never reinvested automatically into the stock that paid them (keep any broker DRIP
# off too). Each run reports the dividends received since the last run, and the buy engine deploys them,
# with any other spendable cash, into the most underweight sectors first.
DRIP_ENABLED = False
# Payout rule (PAYOUT_LIMIT, checked every run): a high payout lowers the score and rank, and pauses new buys until
# it recovers. It never sells.
# Energy is exempt, and Court Picks are the user's call, so for those it's only an alert.
# Matching Alpaca's dividend payments to the estimates: the amount must fit (lower is allowed for withholding tax).
PAID_MIN, PAID_MAX = 0.65, 1.05
# Low turnover: this is a buy-and-hold bot, not a trader. Every sale is a taxable event, so the only sells are
# rule exits (dividend cut, dividend freeze, corporate event). Overweight positions are not trimmed; new money
# goes to the underweight ones instead. Set TRIM_OVERWEIGHTS = True to trim above POSITION_HARD_CAP.
TRIM_OVERWEIGHTS = False
ONE_EXECUTED_RUN_PER_MONTH = True  # override with --allow-second-run
# Sell decisions are the user's: a dividend cut, suspension, freeze or corporate event never sells on its own.
# The holding is paused (no new money) until the user chooses one of:
#   --approve-sell SYM  sell it and rotate into the next-best company in the same sector
#   --keep SYM          keep it as "Dethroned" (paused for good, no new money) and appoint a "Regent": the
#                       next-best company in the same sector, which takes the slot and receives its new money
# Court Picks: up to MAX_COURT_PICKS companies the user wants to own even though the methodology cuts them,
# listed in court_picks.txt. They are extra slots on top of the 30, bought like the others, never sold by a rule.
COURT_PICKS_FILE = ROOT / "court_picks.txt"
MAX_COURT_PICKS = 10
MAX_SPEND_PCT_PER_RUN = 0.40    # emergency stop: refuse --execute if buys exceed this share of equity
CSCORES_MAX_AGE_DAYS = 45       # warn when the screen is older than this
LIMIT_OFFSET = 0.001            # buy at ask + 0.10%, sell at bid - 0.10%
ORDER_PREFIX = "crown"
# Spin-offs: when a holding spins off a company, its own dividend usually shrinks because the payout is now
# split between two companies. The cut check uses the dividend per ORIGINAL share: the parent's dividend plus
# the spun-off company's dividend times the shares received. If the new company hasn't declared a dividend
# yet, the check waits up to SPIN_WAIT_MONTHS before calling it a cut. The new company's shares are never
# sold automatically: they're listed under Decisions needed (sell, or keep them with no new money).
SPIN_WAIT_MONTHS = 6
# Alpaca reports some non-US companies' dividends after foreign withholding tax, and the withholding rate in its
# data can change (15% one quarter, 25% the next), which looks like a cut. For those dividends, a drop smaller than
# this share is listed as a data flag to verify instead of a sell decision.
FOREIGN_CUT_TOLERANCE = 0.80


# ---------- Alpaca ----------

class Alpaca:
    def __init__(self, key, secret):
        self.s = requests.Session()
        self.s.headers.update({"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})

    def get(self, url, **params):
        r = self.s.get(url, params=params, timeout=30)
        r.raise_for_status()
        return r.json()

    def paged(self, url, key, **params):
        """Collect a paginated data-API response; `key` is the top-level field holding results."""
        out, token = None, None
        while True:
            body = self.get(url, **params, **({"page_token": token} if token else {}))
            chunk = body.get(key) or {}
            if out is None:
                out = chunk
            elif isinstance(chunk, dict):
                for k, v in chunk.items():
                    if isinstance(out.get(k), list):
                        out[k] += v
                    else:
                        out[k] = v
            token = body.get("next_page_token")
            if not token:
                return out or {}

    def account(self):        return self.get(f"{TRADING}/account")
    def clock(self):          return self.get(f"{TRADING}/clock")

    def first_trading_day(self, today):
        """The first trading day of today's month, from Alpaca's market calendar."""
        days = self.get(f"{TRADING}/calendar", start=today.replace(day=1).isoformat(),
                        end=(today.replace(day=1) + timedelta(days=10)).isoformat())
        return date.fromisoformat(days[0]["date"]) if days else None
    def positions(self):      return {p["symbol"]: p for p in self.get(f"{TRADING}/positions")}
    def asset(self, sym):     return self.get(f"{TRADING}/assets/{sym.replace('-', '.')}")

    def orders(self, status="all", after=None):
        out, after = [], after or "2000-01-01T00:00:00Z"
        while True:
            batch = self.get(f"{TRADING}/orders", status=status, after=after, direction="asc", limit=500)
            out += batch
            if len(batch) < 500:
                return out
            after = batch[-1]["submitted_at"]

    def dividends_paid(self, after):
        """Cash dividends Alpaca actually credited to this account (activity type DIV) after `after`."""
        out, token = [], None
        while True:
            batch = self.get(f"{TRADING}/account/activities/DIV", after=after.isoformat(), direction="asc",
                             page_size=100, **({"page_token": token} if token else {}))
            out += batch
            if len(batch) < 100:
                return out
            token = batch[-1]["id"]

    def cancel(self, order_id):
        self.s.delete(f"{TRADING}/orders/{order_id}", timeout=30).raise_for_status()

    def submit(self, order):
        r = self.s.post(f"{TRADING}/orders", json=order, timeout=30)
        if r.status_code >= 400:
            return {"error": f"{r.status_code} {r.text[:200]}"}
        return r.json()

    def quotes(self, symbols):
        q = self.get(f"{DATA}/v2/stocks/quotes/latest", symbols=",".join(symbols), feed="iex").get("quotes", {})
        t = self.get(f"{DATA}/v2/stocks/trades/latest", symbols=",".join(symbols), feed="iex").get("trades", {})
        return {s: {"ask": (q.get(s) or {}).get("ap") or 0, "bid": (q.get(s) or {}).get("bp") or 0,
                    "last": (t.get(s) or {}).get("p") or 0} for s in symbols}

    def monthly_closes(self, symbols, start):
        bars = self.paged(f"{DATA}/v2/stocks/bars", "bars", symbols=",".join(symbols), timeframe="1Month",
                          start=start.isoformat(), end=(date.today() - timedelta(days=1)).isoformat(),
                          adjustment="split", feed="sip", limit=10000)
        return {s: [(date.fromisoformat(b["t"][:10]), b["c"]) for b in v] for s, v in bars.items()}

    def corporate_actions(self, symbols, start, end):
        return self.paged(f"{DATA}/v1/corporate-actions", "corporate_actions", symbols=",".join(symbols),
                          types="cash_dividend,forward_split,reverse_split,spin_off",
                          start=start.isoformat(), end=end.isoformat(), limit=1000)

    def portfolio_history(self):
        return self.get(f"{TRADING}/account/portfolio/history", period="1A", timeframe="1D")


def load_robinhood_holdings():
    """(cash, {symbol: {"qty", "cost_basis"}}) from data/robinhood_holdings.csv.

    Columns: symbol, quantity, average_cost. One row with symbol CASH holds the cash to invest
    (quantity = dollars). See examples/robinhood_holdings.example.csv.
    """
    if not ROBINHOOD_HOLDINGS.exists():
        sys.exit(f"Robinhood mode needs {ROBINHOOD_HOLDINGS.relative_to(ROOT)}: copy "
                 f"examples/robinhood_holdings.example.csv there and fill in your holdings and cash.")
    cash, holdings = 0.0, {}
    with ROBINHOOD_HOLDINGS.open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            sym = (r.get("symbol") or "").strip().upper()
            qty = float(r.get("quantity") or 0)
            if sym == "CASH":
                cash = qty
            elif sym and qty > 0:
                holdings[our_sym(sym)] = {"qty": qty, "cost_basis": qty * float(r.get("average_cost") or 0)}
    return cash, holdings


def load_court_picks():
    """Tickers from court_picks.txt (one per line, # comments allowed), deduplicated, in file order."""
    if not COURT_PICKS_FILE.exists():
        return []
    picks = []
    for line in COURT_PICKS_FILE.read_text(encoding="utf-8").splitlines():
        sym = our_sym(line.split("#", 1)[0].strip().upper())
        if sym and sym not in picks:
            picks.append(sym)
    return picks


def write_ticket(planned, today, dry_run):
    """Order ticket for Robinhood: dollar amounts for fractional buys, plus share quantity and a limit price."""
    TICKETS.mkdir(parents=True, exist_ok=True)
    path = TICKETS / f"robinhood_ticket_{today.isoformat()}{'_dryrun' if dry_run else ''}.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["side", "symbol", "dollars", "quantity", "limit_price", "reason"])
        for p in planned:
            w.writerow([p["side"], p["symbol"], f"{p['value']:.2f}", p["qty"], f"{p['limit']:.2f}", p["reason"]])
    return path


def alpaca_sym(s):  return s.replace("-", ".")
def our_sym(s):     return s.replace(".", "-")


# ---------- dividends ----------

def dividend_events(ca, today):
    """{symbol: [event, ...]} with split-restated rates, newest first. Events keep pay date and special flag."""
    splits = ca.get("forward_splits", []) + ca.get("reverse_splits", [])
    out = {}
    for d in ca.get("cash_dividends", []):
        ex = date.fromisoformat(d["ex_date"])
        factor = 1.0  # restate to today's share count
        for s in splits:
            if s["symbol"] == d["symbol"] and ex < date.fromisoformat(s["ex_date"]) <= today:
                factor *= s["old_rate"] / s["new_rate"]
        out.setdefault(our_sym(d["symbol"]), []).append({
            "ex_date": ex, "pay_date": date.fromisoformat(d.get("payable_date") or d["ex_date"]),
            "rate": d["rate"], "rate_today_shares": d["rate"] * factor, "special": bool(d.get("special")),
            "foreign": bool(d.get("foreign")),
        })
    for v in out.values():
        v.sort(key=lambda e: e["ex_date"], reverse=True)
    return out, splits


def spin_offs(ca):
    """{parent symbol: [spin-off, ...]} from Alpaca corporate actions (our ticker format)."""
    out = {}
    for s in ca.get("spin_offs", []):
        if s.get("source_symbol") and s.get("new_symbol") and s.get("ex_date"):
            out.setdefault(our_sym(s["source_symbol"]), []).append(s)
    return out


def regular_history(events, sym, today):
    """Newest-first [(ex_date, rate per today's share)] of regular (non-special) dividends already ex."""
    return [(e["ex_date"], e["rate_today_shares"]) for e in events.get(sym, [])
            if not e["special"] and e["ex_date"] <= today]


def spin_adjusted(sym, events, spins, today):
    """(history, verdict) for a holding. history is its regular dividend per ORIGINAL share, newest first: after
    each spin-off, the spun-off company's dividend times the shares received per parent share is added. verdict is
    None, ("wait", text) while the new company hasn't declared a dividend, or ("cut", text) when the dividend per
    original share fell after a spin-off in the last FREEZE_MONTHS. Both the first combined dividend and the latest
    one are checked, so a later raise doesn't hide a cut."""
    hist, verdict = regular_history(events, sym, today), None
    for sp in sorted(spins.get(sym, []), key=lambda s: s["ex_date"]):
        ex = date.fromisoformat(sp["ex_date"])
        # Only recent spin-offs: an old one (and its later dividend changes) has nothing to say about today's cut.
        if ex > today or (today - ex).days / 30.44 > FREEZE_MONTHS:
            continue
        child = our_sym(sp["new_symbol"])
        ratio = float(sp.get("new_rate") or 0) / float(sp.get("source_rate") or 1)
        child_hist = regular_history(events, child, today)

        def child_rate(d):
            # the new company's latest dividend on or before the parent's ex-date, else its first one if that came
            # within a quarter after it (the two companies may pay in different months)
            r = next((r for cd, r in child_hist if cd <= d), None)
            if r is None:
                r = next((r for cd, r in reversed(child_hist) if cd <= d + timedelta(days=92)), None)
            return (r or 0.0) * ratio

        own_hist = hist
        hist = [(d, r + child_rate(d)) if d >= ex else (d, r) for d, r in hist]
        before = next((r for d, r in hist if d < ex), None)
        # First combined dividend: the parent's first one after the spin-off plus the new company's, which may have
        # started paying later.
        first_day, own = next(((d, r) for d, r in reversed(own_hist) if d >= ex), (None, None))
        first = None
        if first_day:
            started = next((r for cd, r in child_hist if cd <= first_day), child_hist[-1][1] if child_hist else 0.0)
            first = own + started * ratio
        latest = next((r for d, r in hist if d >= ex), None)
        after = None if first is None else min(first, latest)
        months = (today - ex).days / 30.44
        if before and after is not None and after < before * 0.98:
            text = (f"spun off {child} on {ex} ({ratio:g} {child} per share); dividend per original share "
                    f"{before:.4f} before, {after:.4f} after (including {child})")
            if latest >= before * 0.98:
                text += f"; since raised to {latest:.4f}"
            if not child_hist and months < SPIN_WAIT_MONTHS:
                until = ex + timedelta(days=round(SPIN_WAIT_MONTHS * 30.44))
                verdict = ("wait", f"{text}. {child} hasn't declared a dividend yet, so the cut check waits until {until}.")
            else:
                verdict = ("cut", f"dividend cut after a spin-off: {text}")
    return hist, verdict


def shares_before(fills, symbol, ex_date, splits):
    """Shares of `symbol` held at the close before `ex_date`, from the account's own fills (split-aware)."""
    qty = 0.0
    for f in fills:
        if f["symbol"] != symbol or f["date"] >= ex_date:
            continue
        q = f["qty"]
        for s in splits:  # a split between the fill and the ex-date changes the share count
            if our_sym(s["symbol"]) == symbol and f["date"] < date.fromisoformat(s["ex_date"]) <= ex_date:
                q *= s["new_rate"] / s["old_rate"]
        qty += q
    return qty


def with_spin_shares(fills, spins, splits, held, today):
    """The account's fills plus the shares it received in spin-offs, which have no fill of their own, so dividends on
    them are counted. `held` maps each symbol to the shares held now; a spun-off company that was never in the
    account is left out."""
    fills = list(fills)
    for parent, sp in sorted(((p, s) for p, v in spins.items() for s in v), key=lambda x: x[1]["ex_date"]):
        ex, child = date.fromisoformat(sp["ex_date"]), our_sym(sp["new_symbol"])
        traded = any(f["symbol"] == child for f in fills)
        owned = shares_before(fills, parent, ex, splits)
        if ex > today or owned <= 0 or not (held.get(child) or traded):
            continue
        qty = owned * float(sp.get("new_rate") or 0) / float(sp.get("source_rate") or 1)
        if not traded and not any(our_sym(s["symbol"]) == child for s in splits):
            qty = held[child]  # what actually arrived (fractions can be paid out as cash)
        fills.append({"symbol": child, "date": ex - timedelta(days=1), "qty": qty})
    return fills


def build_ledger(events, fills, splits, today):
    """Every dividend the account would have earned since its first fill."""
    ledger = []
    for sym, evs in events.items():
        for e in evs:
            shares = shares_before(fills, sym, e["ex_date"], splits)
            if shares <= 0:
                continue
            ledger.append({
                "symbol": sym, "ex_date": e["ex_date"].isoformat(), "pay_date": e["pay_date"].isoformat(),
                "rate": e["rate"], "shares": round(shares, 6), "amount": round(shares * e["rate"], 2),
                "special": e["special"], "status": "credited" if e["pay_date"] <= today else "pending",
            })
    return sorted(ledger, key=lambda x: (x["pay_date"], x["symbol"]))


def find_unpaid(rows, sym, day, amount, record_date):
    """The unpaid estimate a payment belongs to, or None. The amount has to fit, the pay date can't be more than 7
    days ahead (Alpaca can pay weeks late), and a record date, when Alpaca gives one, has to match the ex-date."""
    fits = []
    for x in rows:
        ahead = (date.fromisoformat(x["pay_date"]) - day).days
        if x["symbol"] != sym or x["status"] != "pending" or ahead > 7 or not x["amount"]:
            continue
        if not x["amount"] * PAID_MIN - 0.01 <= amount <= x["amount"] * PAID_MAX + 0.01:
            continue
        off = abs((date.fromisoformat(x["ex_date"]) - record_date).days) if record_date else 0
        if off <= 10:
            fits.append((off, abs(amount / x["amount"] - 1) > 0.02, abs(ahead), x))
    return min(fits, key=lambda f: f[:3])[3] if fits else None


def apply_paid(ledger, paid, today):
    """Merge the estimated ledger with the dividends Alpaca actually paid. Paid rows are 'credited' with the
    amount Alpaca paid; rows past their pay date that Alpaca hasn't paid yet are 'due'. A payment that fits no
    estimate gets its own row, marked 'unmatched', and never cancels a missing dividend. A reversal (negative
    payment) makes the dividend it takes back unpaid again."""
    rows = [dict(x, status="pending") for x in ledger]
    for p in sorted(paid, key=lambda p: p["date"][:10]):
        sym, day, amount = our_sym(p["symbol"]), date.fromisoformat(p["date"][:10]), float(p["net_amount"])
        text = p.get("description") or ""
        if amount < 0:
            back = next((x for x in reversed(rows) if x["symbol"] == sym and x["status"] == "credited"
                         and abs(x["amount"] + amount) < 0.011), None)
            if back and "estimate" in back:
                back.update(amount=back.pop("estimate"), status="pending")
                del back["paid_date"]
                continue
            if back:  # the payment had no estimate either, so both simply go
                rows.remove(back)
                continue
        rec = re.search(r"Rec Date: (\d{4}-\d{2}-\d{2})", text)
        match = find_unpaid(rows, sym, day, amount, date.fromisoformat(rec.group(1)) if rec else None)
        if match:
            match.update(estimate=match["amount"], amount=round(amount, 2), status="credited", paid_date=day.isoformat())
        else:
            qty = re.search(r"Pos QTY: ([\d.]+)", text)
            rows.append({"symbol": sym, "ex_date": "-", "pay_date": day.isoformat(), "paid_date": day.isoformat(),
                         "rate": float(p.get("per_share_amount") or 0), "shares": float(qty.group(1)) if qty else 0,
                         "amount": round(amount, 2), "special": False, "status": "credited", "unmatched": True})
    for x in rows:
        if x["status"] == "pending" and date.fromisoformat(x["pay_date"]) <= today:
            x["status"] = "due"
    return sorted(rows, key=lambda x: (x["pay_date"], x["symbol"]))


class SecPayouts:
    """Current payout figures from SEC filings, fetched once per stock per run."""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = (os.getenv("SEC_USER_AGENT", "").strip()
                                              or "Compound Crowns research script (personal use)")
        self.ciks, self.seen = None, {}

    def connect(self):
        if self.ciks is None:
            tickers = sec_get(self.session, SEC_TICKERS, "company_tickers.json")
            self.ciks = {v["ticker"].upper(): v["cik_str"] for v in tickers.values()}

    def get(self, sym):
        """(payout, basis, recent quarterly readings)"""
        self.connect()
        if sym not in self.seen:
            facts = company_facts(self.session, self.ciks, sym)[2]
            payout, basis = payout_from_sec(facts)[:2] if facts else (None, "no SEC data")
            self.seen[sym] = payout, basis, payout_readings(facts) if facts else []
        return self.seen[sym]

    def is_high(self, row, today):
        """Would the payout rule stop buying this score row's company today? Uses the score file if SEC is down."""
        try:
            payout, basis, _ = self.get(row["symbol"])
        except (Exception, SystemExit):
            return row_payout_high(row)
        return bool(payout_block(row["sector"], payout, basis, today))


def payout_check(syms, sector_of, picks, today, source):
    """Each stock's latest dividends / free cash flow from SEC filings. Returns (alerts, data flags, pauses,
    high), where pauses maps each stock the payout rule stops buying to the reason, and high maps each of those
    stocks to its (payout, basis)."""
    alerts, flags, pauses, high_payouts = [], [], {}, {}
    try:
        source.connect()
    except (Exception, SystemExit) as err:  # the SEC being down must not stop the monthly run
        return [], [f"payout rule NOT applied to any stock this run: SEC data unavailable ({err})"], {}, {}
    for sym in sorted(syms):
        try:
            payout, basis, readings = source.get(sym)
        except (Exception, SystemExit) as err:
            flags.append(f"{sym}: payout rule NOT applied, the check failed ({err})")
            continue
        if payout is None:
            flags.append(f"{sym}: payout can't be checked ({basis})")
            continue
        weak = payout_weakness(basis, today)
        if weak:
            flags.append(f"{sym}: weak payout figure ({'negative' if payout < 0 else f'{payout:.0%}'}, {basis}): {weak}, "
                         f"so it earns no point and can't pause buying")
        if payout < 0 or payout >= PAYOUT_LIMIT:
            what = "free cash flow" if basis.startswith("FCF") else "operating cash flow" if basis.startswith("OCF") else "earnings"
            level = f"{payout:.0%} of {what}" if payout >= 0 else f"more than its {what}, which is negative"
            msg = f"HIGH PAYOUT {sym}: dividends are {level} ({basis})"
            if readings and readings[0][0].isoformat() in basis:
                end, d, fcf = readings[0]
                high = sum(f <= 0 or x / f >= PAYOUT_LIMIT for _, x, f in readings)
                msg += (f". Paid ${d / 1e6:,.0f}M against ${fcf / 1e6:,.0f}M of free cash flow; at or over "
                        f"{PAYOUT_LIMIT:.0%} in {high} of the last {len(readings)} quarterly readings")
            blocked = payout_block(sector_of.get(sym), payout, basis, today)
            if blocked:
                high_payouts[sym] = payout, basis
            if sym in picks:
                msg += ". Alert only: Court Picks are your call."
            elif blocked:
                pauses[sym] = blocked
                msg += ". New buys are paused until it recovers; nothing is sold."
            elif weak:
                msg += f". Alert only: {weak}, so check the company's cash flow yourself."
            else:
                msg += f". Alert only: {sector_of.get(sym)} is exempt because its cash flow swings with commodity prices."
            alerts.append(msg)
    return alerts, flags, pauses, high_payouts


def uncredited_on(ledger, day):
    """Dividends past their pay date on `day` that Alpaca had not paid by then (dollars)."""
    d = day.isoformat()
    return sum(x["amount"] for x in ledger if x["pay_date"] <= d
               and (x["status"] == "due" or (x["status"] == "credited" and x.get("paid_date", x["pay_date"]) > d)))


def ttm_dps(evs, as_of):
    return sum(e["rate_today_shares"] for e in evs if not e["special"] and as_of - timedelta(days=365) < e["ex_date"] <= as_of)


def yield_ratio(evs, closes, price, today):
    """Y = current yield / average of month-end yields over the last 60 months (None if < 36 months)."""
    cur = ttm_dps(evs, today) / price if price else 0
    hist = []
    for month_start, close in closes[-61:]:
        month_end = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        if month_end >= today.replace(day=1):  # skip the current, unfinished month
            continue
        d = ttm_dps(evs, month_end)
        if d and close:
            hist.append(d / close)
    hist = hist[-60:]
    if len(hist) < 36 or not cur:
        return None, cur, None
    avg = sum(hist) / len(hist)
    return cur / avg, cur, avg


def overlay_multiplier(y):
    if y is None:   return None
    if y >= 1.10:   return 2.0
    if y >= 1.00:   return 1.0
    if y >= 0.90:   return 0.5
    return 0.0


# ---------- selection (Step 3 and Step 6 replacement) ----------

def load_scores():
    with CSCORES.open(encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        r["rank"], r["crown_score"] = int(r["rank"]), int(r["crown_score"])
        # Re-apply the payout points, so score files written under older payout rules still rank correctly.
        apply_payout(r, float(r["payout"]) if r.get("payout") else None, r["payout_basis"], date.fromisoformat(r["as_of"]))
    return rank_rows(rows)


def apply_payout(row, payout, basis, today):
    """Update a score row in place for a payout figure."""
    points = pts_payout(row["symbol"], row["sector"], payout, basis, today)
    row["crown_score"] += points - int(row["pts_payout"])
    row["pts_payout"], row["payout"], row["payout_basis"] = points, payout, basis


def score_with_payouts(scores, payouts, today):
    """Each stock's (score, rank) after replacing the payouts in `payouts` with current (payout, basis) figures."""
    rows = [dict(r) for r in scores]
    for r in rows:
        if r["symbol"] in payouts:
            apply_payout(r, *payouts[r["symbol"]], today)
    return {r["symbol"]: (r["crown_score"], r["rank"]) for r in rank_rows(rows)}


def replacement(scores, sector, selected_syms, sold_syms, is_high=row_payout_high):
    """The best company for an open slot: same sector first, then any sector with room. Companies the payout rule
    wouldn't buy (is_high) are passed over, and used only if nothing else is eligible."""
    per_sector = {}
    for r in scores:
        if r["symbol"] in selected_syms:
            per_sector[r["sector"]] = per_sector.get(r["sector"], 0) + 1
    pool = [r for r in scores if r["symbol"] not in selected_syms and r["symbol"] not in sold_syms
            and r["sector"] in sectors_to_hold() and not r.get("blocked")]
    in_order = ([r for r in pool if r["sector"] == sector]
                + [r for r in pool if r["sector"] != sector and per_sector.get(r["sector"], 0) < MAX_PER_SECTOR])
    return next((r for r in in_order if not is_high(r)), in_order[0] if in_order else None)


def months_between(a, b):
    return (b.year - a.year) * 12 + (b.month - a.month)


# ---------- the run ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--execute", action="store_true",
                    help="alpaca: place orders; robinhood: record this month's run (default is a dry run)")
    ap.add_argument("--broker", choices=BROKERS, help="override BROKER from .env (default alpaca)")
    ap.add_argument("--deploy-all", action="store_true",
                    help="one-time: buy every selected stock up to its full target now, skipping the DCA spread, "
                         "the value overlay and the per-run spending cap (user-approved initial deployment)")
    ap.add_argument("--first-trading-day-only", action="store_true",
                    help="exit quietly unless today is the month's first trading day (for daily schedulers)")
    ap.add_argument("--approve-sell", action="append", default=[], metavar="SYM",
                    help="approve selling a holding flagged by a sell rule (repeatable)")
    ap.add_argument("--keep", action="append", default=[], metavar="SYM",
                    help="keep a flagged holding as Dethroned (paused) and appoint a Regent in its place (repeatable)")
    ap.add_argument("--allow-second-run", action="store_true",
                    help="allow a second executed run in the same calendar month")
    args = ap.parse_args()
    if DRIP_ENABLED:
        sys.exit("DRIP_ENABLED is not supported: dividends are pooled and sent to underweight sectors.")
    sys.stdout.reconfigure(encoding="utf-8")  # the report uses ✅/❌; Windows consoles default to cp1252
    load_dotenv(ROOT / ".env")
    key, secret = os.getenv("ALPACA_API_KEY", "").strip(), os.getenv("ALPACA_SECRET_KEY", "").strip()
    if not key or not secret:
        sys.exit("ALPACA_API_KEY / ALPACA_SECRET_KEY missing from .env")
    api = Alpaca(key, secret)
    now_utc = datetime.now(timezone.utc)
    today = date.today()
    notes, skipped, alerts, data_flags = [], [], [], []

    if args.first_trading_day_only:
        market_today = datetime.now(ZoneInfo("America/New_York")).date()
        first = api.first_trading_day(market_today)
        if first != market_today:
            print(f"Not the first trading day of the month (that's {first}); nothing to do.")
            return

    broker = (args.broker or os.getenv("BROKER", "") or "alpaca").strip().lower()
    if broker not in BROKERS:
        sys.exit(f"BROKER must be one of {', '.join(BROKERS)} (got {broker!r}).")
    robinhood = broker == "robinhood"
    state_path = STATE_ROBINHOOD if robinhood else STATE

    # --- hard safety rules 1 and 4 ---
    clock = api.clock()
    market_open = bool(clock.get("is_open"))
    if robinhood:  # real-money account: this script only plans, never places orders
        cash, rh_holdings = load_robinhood_holdings()
        acct = {"account_number": "Robinhood (ticket mode, real money)", "buying_power": cash}
        is_paper = False
        equity = None  # set once holdings are priced
    else:
        acct = api.account()
        is_paper = str(acct.get("account_number", "")).startswith("PA")
        if not is_paper:
            sys.exit(f"STOP: account {acct.get('account_number')} is not a paper account. No orders placed.")
        cash, equity = float(acct["cash"]), float(acct["equity"])

    # --- inputs ---
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else None
    first_run = state is None
    scores = load_scores()
    score_by = {r["symbol"]: r for r in scores}
    qs_age = (today - date.fromisoformat(scores[0]["as_of"])).days
    if qs_age > CSCORES_MAX_AGE_DAYS:
        data_flags.append(f"crown_scores.csv is {qs_age} days old; re-run build_universe.py and compute_crown_scores.py")
    if today.month == 1 and state and not state.get("last_full_screen", "").startswith(str(today.year)):
        notes.append("January: full re-screen due (build_universe.py, compute_crown_scores.py) before this run")

    if robinhood:
        positions = {alpaca_sym(s): {"qty": h["qty"], "cost_basis": h["cost_basis"], "market_value": 0.0}
                     for s, h in rh_holdings.items()}
        orders, fills, open_orders = [], [], []
    else:
        positions = api.positions()
        orders = api.orders()
        fills = [{"symbol": our_sym(o["symbol"]), "date": date.fromisoformat(o["filled_at"][:10]),
                  "qty": float(o["filled_qty"]) * (1 if o["side"] == "buy" else -1)}
                 for o in orders if o.get("filled_at") and float(o.get("filled_qty") or 0) > 0]
        open_orders = [o for o in orders if o["status"] in ("new", "accepted", "partially_filled", "pending_new")]

    # --- selection ---
    if first_run:
        sel_rows = select_portfolio(scores)
        selected = [{"symbol": r["symbol"], "sector": r["sector"], "crown_score": r["crown_score"],
                     "selected_date": today.isoformat(), "first_buy_date": None} for r in sel_rows]
        sold_log = []
    else:
        selected, sold_log = state["selected"], state.get("sold_log", [])
    for s in selected:
        s.setdefault("role", "core")
    dethroned = list((state or {}).get("dethroned", []))
    approve_sell = {our_sym(s.upper()) for s in args.approve_sell}
    keep = {our_sym(s.upper()) for s in args.keep}

    # Court Picks: extra user-chosen slots, kept separate from the scored 30.
    pick_syms = load_court_picks()
    if len(pick_syms) > MAX_COURT_PICKS:
        alerts.append(f"court_picks.txt lists {len(pick_syms)} names; only the first {MAX_COURT_PICKS} are used.")
        pick_syms = pick_syms[:MAX_COURT_PICKS]
    prior_picks = {p["symbol"]: p for p in (state or {}).get("court_picks", [])}
    core_syms = {s["symbol"] for s in selected}
    court_picks = []
    for sym in pick_syms:
        if sym in core_syms:
            notes.append(f"Court Pick {sym} is already one of the scored holdings; no extra slot used.")
            continue
        scored = score_by.get(sym)
        court_picks.append(prior_picks.get(sym) or {
            "symbol": sym, "sector": scored["sector"] if scored else "Court Picks",
            "crown_score": scored["crown_score"] if scored else None, "role": "court_pick",
            "selected_date": today.isoformat(), "first_buy_date": None})

    held_syms = {our_sym(s) for s in positions}
    universe_syms = sorted({s["symbol"] for s in selected + court_picks} | held_syms)

    # --- market data ---
    def market_data(syms):
        """Dividend events, splits, monthly closes and quotes for syms (our ticker format)."""
        # Alpaca filters on payment date, so look 60 days ahead for dividends already ex but not yet paid.
        ca = api.corporate_actions([alpaca_sym(s) for s in syms],
                                   today - timedelta(days=6 * 365 + 60), today + timedelta(days=60))
        ev, sp = dividend_events(ca, today)
        cl = {our_sym(k): v for k, v in api.monthly_closes([alpaca_sym(s) for s in syms],
                                                           today - timedelta(days=5 * 365 + 62)).items()}
        qu = {our_sym(k): v for k, v in api.quotes([alpaca_sym(s) for s in syms]).items()}
        return ev, sp, cl, qu, spin_offs(ca)

    events, splits, closes, quotes, spins = market_data(universe_syms + list(BENCHMARKS))
    # Spun-off companies' dividends count toward the parent's dividend per original share, so fetch them too.
    spin_children = sorted({our_sym(s["new_symbol"]) for v in spins.values() for s in v} - set(universe_syms))
    if spin_children:
        events.update(market_data(spin_children)[0])
    spun_from = {our_sym(s["new_symbol"]): (parent, s["ex_date"]) for parent, v in spins.items() for s in v
                 if date.fromisoformat(s["ex_date"]) <= today and s["ex_date"] >= (state or {}).get("bench_start", {}).get(
                     "date", "0000")}  # only spin-offs while the bot held shares can put new shares in the account
    kept_spins = set((state or {}).get("spinoffs_kept", []))

    if robinhood:
        # Real account: dividends arrive as real cash (keep DRIP off in Robinhood). The ledger here is only an
        # estimate for the report: current shares x each dividend paid since the last run.
        for s, h in rh_holdings.items():
            positions[alpaca_sym(s)]["market_value"] = h["qty"] * (quotes.get(s, {}).get("last") or 0)
        equity = cash + sum(p["market_value"] for p in positions.values())
        since = date.fromisoformat(state["last_run"]) if state and state.get("last_run") else today - timedelta(days=31)
        ledger = []
        for s, h in rh_holdings.items():
            for e in events.get(s, []):
                if e["ex_date"] <= today and e["pay_date"] > since:
                    ledger.append({"symbol": s, "ex_date": e["ex_date"].isoformat(), "pay_date": e["pay_date"].isoformat(),
                                   "rate": e["rate"], "shares": h["qty"], "amount": round(h["qty"] * e["rate"], 2),
                                   "special": e["special"], "status": "credited" if e["pay_date"] <= today else "pending"})
        ledger.sort(key=lambda x: (x["pay_date"], x["symbol"]))
        notes.append("Robinhood: dividend amounts are estimated from your current shares; check them against "
                     "Robinhood's history. Keep dividend reinvestment (DRIP) off in the Robinhood app.")
        credited = sum(x["amount"] for x in ledger if x["status"] == "credited")
        pending = sum(x["amount"] for x in ledger if x["status"] == "pending")
        reserve = covered = 0.0
        syn_equity = equity
        spendable = max(0.0, cash - CASH_BUFFER * syn_equity)
    else:
        # --- dividends: real cash credited by Alpaca, plus estimates for the ones not paid yet ---
        share_log = with_spin_shares(fills, spins, splits, {our_sym(s): float(p["qty"]) for s, p in positions.items()}, today)
        estimated = build_ledger({s: events.get(s, []) for s in held_syms | {f["symbol"] for f in share_log}},
                                 share_log, splits, today)
        first_fill = min((f["date"] for f in fills), default=today)
        ledger = apply_paid(estimated, api.dividends_paid(first_fill - timedelta(days=1)), today)
        for x in ledger:
            if x.get("unmatched") and (today - date.fromisoformat(x["pay_date"])).days <= 45:
                data_flags.append(f"{x['symbol']}: Alpaca's ${x['amount']:,.2f} dividend payment on {x['pay_date']} fits no "
                                  f"expected dividend. It's counted as cash; check it isn't an overdue one.")
        credited = sum(x["amount"] for x in ledger if x["status"] == "credited")
        pending = sum(x["amount"] for x in ledger if x["status"] == "pending")
        # Overdue dividends are covered from the parked reserve until Alpaca pays them. A payment raises cash and
        # ends the cover by the same amount, so nothing is counted twice.
        covered = uncredited_on(ledger, today)
        reserve = state.get("dividend_reserve", DIVIDEND_RESERVE) if state else DIVIDEND_RESERVE
        if covered > reserve:
            alerts.append(f"Unpaid dividends (${covered:,.2f}) exceed the ${reserve:,.2f} reserve; the excess counts "
                          f"in performance but can't be invested.")
        syn_equity = equity - reserve + covered
        spendable = max(0.0, cash - max(0.0, reserve - covered) - CASH_BUFFER * syn_equity)

    # --- Step 6: sell rules ---
    sells, decisions, paused, keeps = [], [], set(), []
    spin_decisions = set()  # decisions about shares received in a spin-off (no slot, so no Regent)
    selected_syms = {s["symbol"] for s in selected}
    pick_set = {p["symbol"] for p in court_picks}
    dethroned_syms = {d["symbol"] for d in dethroned}
    for parent in sorted(held_syms):  # announced spin-offs that haven't happened yet
        for s in spins.get(parent, []):
            if date.fromisoformat(s["ex_date"]) > today:
                alerts.append(f"{parent} will spin off {our_sym(s['new_symbol'])} (ex-date {s['ex_date']}, "
                              f"{float(s.get('new_rate') or 0) / float(s.get('source_rate') or 1):g} per share). "
                              f"Nothing to do yet: the dividend check will count both companies, and the new "
                              f"shares will be listed for your decision.")
    for sym in sorted(held_syms):
        pos = positions[alpaca_sym(sym)]
        qty, mv = float(pos["qty"]), float(pos["market_value"])
        regular, spin_verdict = spin_adjusted(sym, events, spins, today)
        _, flags = dividend_flags(regular, today)
        if spin_verdict and spin_verdict[0] == "wait":
            flags = [f for f in flags if not f.startswith("possible CUT")]
            alerts.append(f"{sym}: {spin_verdict[1]}")
        latest = next((e for e in events.get(sym, []) if not e["special"] and e["ex_date"] <= today), None)
        cut_flags = [f for f in flags if f.startswith("possible CUT")]
        if (cut_flags and latest and latest["foreign"] and len(regular) >= 2
                and regular[0][1] >= regular[1][1] * FOREIGN_CUT_TOLERANCE):
            flags = [f for f in flags if not f.startswith("possible CUT")]
            data_flags.append(f"{sym}: {cut_flags[0]}. Alpaca reports this non-US dividend after withholding tax, "
                              f"and a drop this small can be a withholding change, so it isn't treated as a cut. "
                              f"Check the company's declared dividend.")
        asset = api.asset(sym)
        reason = None
        if sym in spun_from and sym not in selected_syms | pick_set | dethroned_syms:
            parent, ex = spun_from[sym]
            if sym in kept_spins:
                continue  # kept by the user earlier: held, no new money
            if sym in approve_sell:
                sells.append({"symbol": sym, "qty": qty, "value": mv, "full": True,
                              "reason": f"approved sale of shares received in the {parent} spin-off"})
                alerts.append(f"SELL {sym} (approved): shares received in the {parent} spin-off")
            elif sym in keep:
                kept_spins.add(sym)
                notes.append(f"{sym} (from the {parent} spin-off) is kept: held, no new money")
            else:
                decisions.append((sym, f"shares received in the {parent} spin-off on {ex}; {sym} isn't one of "
                                       f"the bot's picks"))
                spin_decisions.add(sym)
                paused.add(sym)
            continue
        if spin_verdict and spin_verdict[0] == "cut":
            reason = spin_verdict[1]
        elif any(f.startswith("possible CUT") for f in flags):
            reason = "dividend cut or suspension: " + "; ".join(flags)
        elif any(f.startswith("possible FREEZE") for f in flags):
            reason = "dividend freeze: " + "; ".join(flags)
        elif not asset.get("tradable") or asset.get("status") != "active":
            reason = f"corporate event: asset status {asset.get('status')}, tradable={asset.get('tradable')}"

        if sym in dethroned_syms:  # already kept by the user; only an explicit approval sells it
            if sym in approve_sell:
                sells.append({"symbol": sym, "qty": qty, "value": mv, "full": True, "reason": "approved sale of Dethroned holding"})
            continue
        if sym in pick_set:  # Court Picks are the user's call: report, never act
            if reason:
                alerts.append(f"Court Pick {sym}: {reason} (no action; Court Picks are never sold by a rule)")
            continue
        if reason and sym in approve_sell:
            sells.append({"symbol": sym, "qty": qty, "value": mv, "reason": f"approved sale: {reason}", "full": True})
            alerts.append(f"SELL {sym} (approved): {reason}")
        elif reason and sym in keep:
            keeps.append((sym, reason))
        elif reason:
            decisions.append((sym, reason))
            paused.add(sym)
        elif sym not in selected_syms:
            alerts.append(f"{sym} is held but not in the selection (left alone)")
        if not reason and (sym in approve_sell or sym in keep):
            alerts.append(f"--approve-sell/--keep {sym} ignored: no sell rule is flagged for it.")
        if reason:
            continue
        if mv > POSITION_HARD_CAP * syn_equity and TRIM_OVERWEIGHTS:
            trim_value = mv - TRIM_TO * syn_equity
            sells.append({"symbol": sym, "qty": None, "value": trim_value, "full": False,
                          "reason": f"trim: weight {mv / syn_equity:.1%} > cap {POSITION_HARD_CAP:.0%}"})
        elif mv > POSITION_HARD_CAP * syn_equity:
            alerts.append(f"{sym} is {mv / syn_equity:.1%} of equity, above the {POSITION_HARD_CAP:.0%} cap. "
                          f"Not trimmed (TRIM_OVERWEIGHTS is off); new money goes to other holdings.")

    sec_payouts = SecPayouts()

    def high_now(row):
        return sec_payouts.is_high(row, today)

    def taken():
        return ({x["symbol"] for x in selected} | pick_set | {d["symbol"] for d in dethroned})

    for s in sells:
        if s["full"] and s["symbol"] in {d["symbol"] for d in dethroned}:
            sold_log.append({"symbol": s["symbol"], "date": today.isoformat(), "reason": s["reason"]})
            dethroned = [d for d in dethroned if d["symbol"] != s["symbol"]]  # its Regent already holds the slot
        elif s["full"] and s["symbol"] in selected_syms:
            sold_log.append({"symbol": s["symbol"], "date": today.isoformat(), "reason": s["reason"]})
            gone = next(x for x in selected if x["symbol"] == s["symbol"])
            selected.remove(gone)
            rep = replacement(scores, gone["sector"], taken(), {x["symbol"] for x in sold_log}, high_now)
            if rep:
                selected.append({"symbol": rep["symbol"], "sector": rep["sector"], "crown_score": rep["crown_score"],
                                 "role": "core", "selected_date": today.isoformat(), "first_buy_date": None})
                notes.append(f"{rep['symbol']} replaces {gone['symbol']} ({rep['sector']})")

    for sym, reason in keeps:  # Dethroned: keep the shares, pause them, appoint a Regent for the slot
        gone = next((x for x in selected if x["symbol"] == sym), None)
        if gone:
            selected.remove(gone)
        sector = gone["sector"] if gone else (score_by.get(sym) or {}).get("sector", "")
        rep = replacement(scores, sector, taken() | {sym}, {x["symbol"] for x in sold_log}, high_now)
        dethroned.append({"symbol": sym, "date": today.isoformat(), "reason": reason,
                          "regent": rep["symbol"] if rep else None})
        if rep:
            selected.append({"symbol": rep["symbol"], "sector": rep["sector"], "crown_score": rep["crown_score"],
                             "role": "regent", "regent_for": sym, "selected_date": today.isoformat(),
                             "first_buy_date": None})
            notes.append(f"{sym} is Dethroned (kept, paused); {rep['symbol']} is its Regent ({rep['sector']})")
        else:
            notes.append(f"{sym} is Dethroned (kept, paused); no eligible Regent was found")

    # Replacements and Regents chosen above need market data too.
    new_syms = sorted({s["symbol"] for s in selected} - set(universe_syms))
    if new_syms:
        ev, sp, cl, qu, _ = market_data(new_syms)
        events.update(ev)
        splits += sp
        closes.update(cl)
        quotes.update(qu)

    # Payout rule: checked after replacements, so a new name with a high payout isn't bought either.
    slot_sector = {s["symbol"]: s["sector"] for s in selected + court_picks}
    sector_map = {sym: slot_sector.get(sym) or (score_by.get(sym) or {}).get("sector") for sym in held_syms | set(slot_sector)}
    payout_alerts, payout_flags, payout_paused, high_payouts = payout_check(
        sector_map, sector_map, pick_set, today, sec_payouts)
    alerts += payout_alerts
    rescored = score_with_payouts(scores, high_payouts, today)
    for sym in sorted(set(high_payouts) & set(rescored)):
        (new, rank), was = rescored[sym], score_by[sym]
        change = (f"drops from {was['crown_score']} to {new} and its rank from #{was['rank']} to #{rank}"
                  if new != was["crown_score"] else f"is {new}, rank #{rank}, including the high-payout penalty")
        alerts.append(f"{sym}: Crown-score {change} (of {len(scores)})")
    data_flags += payout_flags

    # --- Steps 4-5: buy engine ---
    slots = selected + court_picks  # the scored 30 (with any Regents) plus up to 10 Court Picks
    target_weight = (1 - CASH_BUFFER) / len(slots)
    tranche = target_weight * syn_equity / DCA_MONTHS
    candidates, holdings = [], []
    for s in slots:
        sym = s["symbol"]
        is_pick = s.get("role") == "court_pick"
        pos = positions.get(alpaca_sym(sym))
        mv = float(pos["market_value"]) if pos else 0.0
        shares = float(pos["qty"]) if pos else 0.0
        target = target_weight * syn_equity
        gap = target - mv
        q = quotes.get(sym, {})
        price = q.get("last") or q.get("ask") or 0
        y, cur_yield, avg_yield = yield_ratio(events.get(sym, []), closes.get(sym, []), price, today)
        mult = overlay_multiplier(y) if VALUE_OVERLAY and not is_pick else 1.0
        waited = months_between(date.fromisoformat(s["selected_date"]), today)
        why = ("Court Pick" if is_pick else "Regent" if s.get("role") == "regent" else "DCA tranche") if mult == 1.0             else ("overlay 2x" if mult == 2.0 else "overlay 0.5x")
        if shares == 0 and waited >= VALUE_TIME_STOP_MONTHS and (mult is None or mult < 1):
            mult, why = 1.0, "time stop"
        regular = [(e["ex_date"], e["rate_today_shares"]) for e in events.get(sym, [])
                   if not e["special"] and e["ex_date"] <= today]
        last_inc, dflags = dividend_flags(regular, today)
        role = {"court_pick": "Court Pick", "regent": f"Regent for {s.get('regent_for')}"}.get(s.get("role"), "")
        status = "PAUSED: sell decision needed" if sym in paused else "PAUSED: high payout" if sym in payout_paused else ("; ".join(dflags) or f"ok (last raise {last_inc})")
        holdings.append({"symbol": sym, "sector": s["sector"], "y": y,
                         "crown_score": rescored[sym][0] if sym in high_payouts and sym in rescored else s["crown_score"], "shares": shares,
                         "mv": mv, "weight": mv / syn_equity if syn_equity else 0, "target": target, "gap": gap,
                         "streak": f"{role}: {status}" if role else status})
        if gap <= 0:
            continue
        if sym in paused:
            skipped.append((sym, "paused: a sell rule flagged it; waiting for your decision"))
            continue
        if sym in payout_paused:
            skipped.append((sym, f"paused: {payout_paused[sym]}"))
            continue
        if args.deploy_all:
            mult, why = 1.0, "deploy-all: full target"
        if mult is None:
            skipped.append((sym, "data missing: under 36 months of yield history for the value overlay"))
            data_flags.append(f"{sym}: yield history too short for Y ratio")
            continue
        if mult == 0:
            skipped.append((sym, f"expensive: Y={y:.2f} < 0.90"))
            continue
        if any(o["symbol"] == alpaca_sym(sym) and o["side"] == "buy" for o in open_orders):
            skipped.append((sym, "open buy order already working"))
            continue
        candidates.append({"symbol": sym, "crown_score": s["crown_score"] or 0, "gap_pct": gap / target,
                           "value": gap if args.deploy_all else min(gap, tranche * mult), "reason": why, "quote": q})

    # Cash (including dividends) goes to the most underweight sector first, then the most underweight stock in it.
    sector_target, sector_mv = {}, {}
    for h in holdings:
        sector_target[h["sector"]] = sector_target.get(h["sector"], 0) + h["target"]
        sector_mv[h["sector"]] = sector_mv.get(h["sector"], 0) + h["mv"]
    sector_gap = {s: 1 - sector_mv[s] / t for s, t in sector_target.items() if t}
    sector_of = {h["symbol"]: h["sector"] for h in holdings}
    candidates.sort(key=lambda c: (-sector_gap.get(sector_of[c["symbol"]], 0), -c["gap_pct"], -c["crown_score"]))
    planned, budget = [], spendable
    for c in candidates:
        value = min(c["value"], budget)
        if value < MIN_ORDER_USD:
            skipped.append((c["symbol"], "insufficient cash" if budget < c["value"] else f"under ${MIN_ORDER_USD}"))
            continue
        ask = c["quote"].get("ask") or c["quote"].get("last")
        if not ask:
            skipped.append((c["symbol"], "data missing: no quote"))
            continue
        limit = round(ask * (1 + LIMIT_OFFSET), 2)
        if args.deploy_all and api.asset(c["symbol"]).get("fractionable"):
            qty = math.floor(value / limit * 1e4) / 1e4  # fractional, so the full target is invested
        elif value >= limit:
            qty = math.floor(value / limit)
        else:
            asset = api.asset(c["symbol"])
            if not asset.get("fractionable"):
                skipped.append((c["symbol"], "not fractionable and one share exceeds the order value"))
                continue
            qty = round(value / limit, 4)
        cost = qty * limit
        budget -= cost
        planned.append({"symbol": c["symbol"], "side": "buy", "qty": qty, "limit": limit, "value": cost,
                        "reason": c["reason"]})

    for s in sells:
        q = quotes.get(s["symbol"], {})
        bid = q.get("bid") or q.get("last")
        if not bid:
            skipped.append((s["symbol"], "data missing: no quote for sell"))
            continue
        limit = round(bid * (1 - LIMIT_OFFSET), 2)
        qty = s["qty"] if s["full"] else round(s["value"] / limit, 4)
        planned.insert(0, {"symbol": s["symbol"], "side": "sell", "qty": qty, "limit": limit,
                           "value": qty * limit, "reason": s["reason"]})

    if len(planned) > MAX_ORDERS_PER_RUN:
        for p in planned[MAX_ORDERS_PER_RUN:]:
            skipped.append((p["symbol"], f"over MAX_ORDERS_PER_RUN ({MAX_ORDERS_PER_RUN})"))
        planned = planned[:MAX_ORDERS_PER_RUN]
    buy_total = sum(p["value"] for p in planned if p["side"] == "buy")

    # --- execute ---
    placed = []
    ticket = write_ticket(planned, today, dry_run=not args.execute) if robinhood else None
    if args.execute and robinhood:  # record the month's run; the ticket is placed by you or your agent
        if (ONE_EXECUTED_RUN_PER_MONTH and state and state.get("last_run", "")[:7] == today.isoformat()[:7]
                and not args.allow_second_run):
            sys.exit(f"Already recorded a run this month ({state['last_run']}). This bot runs monthly; "
                     f"use --allow-second-run only if that run failed.")
        if buy_total > MAX_SPEND_PCT_PER_RUN * syn_equity and not args.deploy_all:
            sys.exit(f"Emergency stop: buys ${buy_total:,.0f} exceed {MAX_SPEND_PCT_PER_RUN:.0%} of equity.")
        for p in planned:
            p["result"] = "on ticket"
            placed.append(p)
            if p["side"] == "buy":
                s = next(x for x in slots if x["symbol"] == p["symbol"])
                s["first_buy_date"] = s["first_buy_date"] or today.isoformat()
    elif args.execute:
        if not market_open:
            sys.exit(f"Market is closed (next open {clock.get('next_open')}). Run without --execute for the plan.")
        if (ONE_EXECUTED_RUN_PER_MONTH and state and state.get("last_run", "")[:7] == today.isoformat()[:7]
                and not args.allow_second_run):
            sys.exit(f"Already executed a run this month ({state['last_run']}). This bot trades monthly; "
                     f"use --allow-second-run only if that run failed.")
        if buy_total > MAX_SPEND_PCT_PER_RUN * syn_equity and not args.deploy_all:
            sys.exit(f"Emergency stop: buys ${buy_total:,.0f} exceed {MAX_SPEND_PCT_PER_RUN:.0%} of equity.")
        for o in open_orders:  # rule 5: cancel stale orders from earlier runs
            if o["client_order_id"].startswith(ORDER_PREFIX) and o["submitted_at"][:10] < today.isoformat():
                api.cancel(o["id"])
                notes.append(f"cancelled stale order {o['symbol']} from {o['submitted_at'][:10]}")
        for p in planned:
            res = api.submit({
                "symbol": alpaca_sym(p["symbol"]), "qty": str(p["qty"]), "side": p["side"], "type": "limit",
                "time_in_force": "day", "limit_price": f"{p['limit']:.2f}",
                "client_order_id": f"{ORDER_PREFIX}-{today.isoformat()}-{p['symbol']}-{p['side']}",
            })
            p["result"] = res.get("error") or res.get("status")
            placed.append(p)
            if p["side"] == "buy" and not res.get("error"):
                s = next(x for x in slots if x["symbol"] == p["symbol"])
                s["first_buy_date"] = s["first_buy_date"] or today.isoformat()

    # --- performance ---
    bench_now = {b: quotes.get(b, {}).get("last") for b in BENCHMARKS}
    if state and state.get("bench_start"):
        bench_start = state["bench_start"]
    else:
        bench_start = {"date": today.isoformat(), "equity": syn_equity, **bench_now}

    def bench_return(b):
        start = bench_start.get(b)
        if not start or not bench_now.get(b):
            return None
        divs = sum(e["rate_today_shares"] for e in events.get(b, [])
                   if date.fromisoformat(bench_start["date"]) < e["ex_date"] <= today)
        return (bench_now[b] + divs) / start - 1

    port_return = syn_equity / bench_start["equity"] - 1
    hist = {} if robinhood else api.portfolio_history()  # Robinhood: deposits make equity history misleading
    max_dd, peak = 0.0, None
    for ts, eq in zip(hist.get("timestamp") or [], hist.get("equity") or []):
        if eq is None or datetime.fromtimestamp(ts, timezone.utc).date() < date.fromisoformat(bench_start["date"]):
            continue
        # equity history includes the dividends Alpaca had paid by that day; add the overdue ones
        syn = eq - reserve + uncredited_on(ledger, datetime.fromtimestamp(ts, timezone.utc).date())
        peak = max(peak or syn, syn)
        max_dd = min(max_dd, syn / peak - 1)
    divs_ttm = sum(x["amount"] for x in ledger if x["status"] in ("credited", "due")
                   and date.fromisoformat(x["pay_date"]) > today - timedelta(days=365))
    fwd_income, cost_basis = 0.0, 0.0
    for sym in held_syms:
        pos = positions[alpaca_sym(sym)]
        regular = [e for e in events.get(sym, []) if not e["special"]]
        per_year = sum(1 for e in regular if e["ex_date"] > today - timedelta(days=365)) or 4
        if regular:
            fwd_income += float(pos["qty"]) * regular[0]["rate_today_shares"] * per_year
        cost_basis += float(pos["cost_basis"])
    invested = sum(float(p["market_value"]) for p in positions.values())

    # --- report (Step 7) ---
    def pct(v):  return "-" if v is None else f"{v:+.2%}"
    def ratio(v): return "-" if v is None else f"{v:.2f}"
    lines = [
        f"RUN DATE / TIME (ET): {datetime.now(ZoneInfo('America/New_York')):%Y-%m-%d %H:%M}"
        f"  ({'EXECUTE' if args.execute else 'DRY RUN - nothing placed'})",
        (f"ACCOUNT CHECK: {acct['account_number']}: this script only writes a ticket, nothing is placed | "
         f"cash ${cash:,.2f} | holdings + cash ${equity:,.2f} | spendable ${spendable:,.2f}" if robinhood else
         f"ACCOUNT CHECK: paper {'✅' if is_paper else '❌'} ({acct['account_number']}) | cash ${cash:,.2f} | "
         f"equity ${equity:,.2f} | buying power ${float(acct['buying_power']):,.2f}"),
        (f"DIVIDENDS (estimated from current shares): since last run ${credited:,.2f} | declared, not yet paid "
         f"${pending:,.2f}" if robinhood else
         f"DIVIDENDS: paid by Alpaca since inception ${credited:,.2f} | declared, not yet paid ${pending:,.2f} | "
         f"overdue, covered from the reserve ${covered:,.2f} | reserve left ${max(0.0, reserve - covered):,.2f} "
         f"(not invested, not in performance) | equity ex-reserve "
         f"${syn_equity:,.2f} | spendable ${spendable:,.2f}"),
        f"MARKET STATUS: {'open' if market_open else 'closed'} (next open {clock.get('next_open', '')[:16]})",
        f"SCREEN USED: {scores[0]['as_of']} crown_scores.csv ({len(scores)} scored) | "
        f"{'first run: selection built now' if first_run else 'selection from state'} | re-screened this run? N",
        "",
        f"DIVIDEND CHECK (DRIP off: dividends are pooled with cash and sent to the most underweight sectors):",
    ]
    last_run = (state or {}).get("last_run")
    received = [x for x in ledger if x["status"] == "credited"
                and (not last_run or x.get("paid_date", x["pay_date"]) > last_run)]
    upcoming = [x for x in ledger if x["status"] == "pending"]
    overdue = [x for x in ledger if x["status"] == "due"]
    lines.append(f"received since {last_run or 'inception'}: {len(received)} payments, "
                 f"${sum(x['amount'] for x in received):,.2f} | declared, not yet paid: {len(upcoming)} payments, "
                 f"${sum(x['amount'] for x in upcoming):,.2f}")
    for x in received:
        lines.append(f"- {x['symbol']}: ${x['amount']:,.2f} paid {x.get('paid_date', x['pay_date'])}"
                     f"{' (special)' if x['special'] else ''}")
    if overdue:
        lines.append(f"overdue, not paid by Alpaca yet: {len(overdue)} payments, ${covered:,.2f}, covered from the reserve: "
                     + ", ".join(f"{x['symbol']} ${x['amount']:,.2f} ({x['pay_date']})" for x in overdue))
    lines += ["", "SECTOR WEIGHTS (buys go to the most underweight sector first):",
              "| sector | weight | target | gap |", "|---|---|---|---|"]
    for sec in sorted(sector_target, key=lambda s: -sector_gap.get(s, 0)):
        lines.append(f"| {sec} | {sector_mv[sec] / syn_equity:.1%} | {sector_target[sec] / syn_equity:.1%} | "
                     f"{sector_gap.get(sec, 0):.0%} |")
    lines += [
        "",
        "HOLDINGS TABLE:",
        "| symbol | sector | Crown | Y ratio | shares | mkt value | weight | target | gap | streak status |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for h in sorted(holdings, key=lambda h: -h["gap"]):
        lines.append(f"| {h['symbol']} | {h['sector']} | {'-' if h['crown_score'] is None else h['crown_score']} | {ratio(h['y'])} | "
                     f"{h['shares']:g} | ${h['mv']:,.0f} | {h['weight']:.1%} | ${h['target']:,.0f} | ${h['gap']:,.0f} | {h['streak']} |")
    heading = (f"ORDERS ON THE ROBINHOOD TICKET ({ticket.relative_to(ROOT)}): place these yourself or via your agent"
               if robinhood else f"ORDERS {'PLACED' if args.execute else 'PLANNED'}")
    lines += ["", f"{heading} ({len(planned)}, buys ${buy_total:,.2f}):",
              "| symbol | side | qty | type | limit | value | reason | result |", "|---|---|---|---|---|---|---|---|"]
    for p in placed or planned:
        lines.append(f"| {p['symbol']} | {p['side']} | {p['qty']:g} | limit day | ${p['limit']:.2f} | ${p['value']:,.2f} | "
                     f"{p['reason']} | {p.get('result', '-')} |")
    lines += ["", "ORDERS SKIPPED:"] + ([f"- {s}: {r}" for s, r in skipped] or ["- none"])
    lines += ["", "DECISIONS NEEDED (a sell rule flagged these; they get no new money until you decide):"]
    for sym, reason in decisions:
        if sym in spin_decisions:
            lines += [f"- {sym}: {reason}",
                      f"  sell the spun-off shares: uv run run_monthly.py --execute --approve-sell {sym}",
                      f"  keep them, with no new money: uv run run_monthly.py --execute --keep {sym}"]
            continue
        lines += [f"- {sym}: {reason}",
                  f"  sell and rotate: uv run run_monthly.py --execute --approve-sell {sym}",
                  f"  keep it paused and appoint a Regent: uv run run_monthly.py --execute --keep {sym}"]
    if not decisions:
        lines.append("- none")
    if dethroned:
        lines += ["", "DETHRONED (kept by your choice, paused, no new money):",
                  "| symbol | since | reason | Regent | mkt value |", "|---|---|---|---|---|"]
        for d in dethroned:
            mv = float((positions.get(alpaca_sym(d["symbol"])) or {}).get("market_value") or 0)
            lines.append(f"| {d['symbol']} | {d['date']} | {d['reason'][:60]} | {d.get('regent') or '-'} | ${mv:,.0f} |")
    if court_picks:
        lines += ["", f"COURT PICKS ({len(court_picks)} of {MAX_COURT_PICKS} extra slots, from court_picks.txt): "
                  + ", ".join(p["symbol"] for p in court_picks)]
    lines += ["", "ALERTS (sell rules, high payouts, overweights, spin-offs):"] + ([f"- {a}" for a in alerts] or ["- none"])
    lines += ["", "DATA FLAGS:"] + ([f"- {d}" for d in data_flags] or ["- none"])
    if notes:
        lines += ["", "NOTES:"] + [f"- {n}" for n in notes]
    if robinhood:  # regular deposits (DCA) make an equity-based return misleading; compare to cost instead
        lines += ["", "PERFORMANCE:",
                  f"holdings ${invested:,.2f} vs cost ${cost_basis:,.2f} ({pct(invested / cost_basis - 1 if cost_basis else None)}) | "
                  f"forward annual dividend income ${fwd_income:,.2f} | yield on cost "
                  f"{(fwd_income / cost_basis if cost_basis else 0):.2%}"]
    else:
        lines += ["", "PERFORMANCE (since inception, equity ex-reserve, including dividends paid or covered):",
                  f"portfolio {pct(port_return)} | SPY {pct(bench_return('SPY'))} | NOBL {pct(bench_return('NOBL'))} | "
                  f"max drawdown {max_dd:.2%} | dividends earned TTM ${divs_ttm:,.2f} | "
                  f"forward annual dividend income ${fwd_income:,.2f} | yield on cost "
                  f"{(fwd_income / cost_basis if cost_basis else 0):.2%}"]
    lines += [
              f"DEPLOYMENT: {invested / syn_equity:.1%} invested | {1 - invested / syn_equity:.1%} cash",
              "", "DIVIDEND LEDGER (last 12 entries):",
              "| symbol | ex-date | pay date | rate | shares | amount | status |", "|---|---|---|---|---|---|---|"]
    for x in ledger[-12:]:
        lines.append(f"| {x['symbol']} | {x['ex_date']} | {x['pay_date']} | ${x['rate']:.4f} | {x['shares']:g} | "
                     f"${x['amount']:,.2f} | {x['status']}{' (special)' if x['special'] else ''} |")
    if not ledger:
        lines.append("| - | - | - | - | - | - | no dividends earned yet |")
    report = "\n".join(lines)
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"run_{today.isoformat()}{'_robinhood' if robinhood else ''}{'' if args.execute else '_dryrun'}.md"
    path.write_text(report, encoding="utf-8")
    print(report)
    print(f"\nReport saved to {path.relative_to(ROOT)}")
    if ticket:
        print(f"Robinhood order ticket saved to {ticket.relative_to(ROOT)}")

    # --- state (Step 8): only an executed run changes it ---
    if args.execute:
        new_state = {
            "last_run": today.isoformat(),
            "last_full_screen": (state or {}).get("last_full_screen") or scores[0]["as_of"],
            "screen_source": "data/crown_scores.csv",
            "selected": [{**s, "target_weight": round(target_weight, 5),
                          "runs_unstarted": 0 if s["first_buy_date"] else months_between(
                              date.fromisoformat(s["selected_date"]), today)} for s in selected],
            "bench_start": bench_start,
            "sold_log": sold_log,
            "dethroned": dethroned,
            "spinoffs_kept": sorted(kept_spins),
            "court_picks": court_picks,
            "dividend_reserve": reserve,
            "dividend_ledger": ledger,
        }
        state_path.write_text(json.dumps(new_state, indent=2), encoding="utf-8")
        print(f"State saved to {state_path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
