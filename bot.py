"""Theta Spread Desk - live options bot for predicted-options-all-week-01.

Strategy (defined-risk short premium, sized for MPPM gamma=10):
  SPY bull put spread, width $5, short strike ~2% out of the money,
  expiry the first listed SPY expiry on/after 2027-01-08 (the Friday weekly;
  falls forward to the next listed expiry, e.g. 2027-01-15, if needed).
  Size: floor(1.5% of equity / max-loss-per-spread) spreads (~3 at $100k),
  entered leg-by-leg as single-leg orders (rules specify single-leg;
  long leg first, qty 1 tranches, so entry is 2 fills per spread and
  exit the same: >=12 fills at 3 spreads). Combo mode remains available
  via MODE=combo but is not the default (combo fill counting unproven).
  Entry gate: estimated credit >= 12% of width ($0.60). predicted.gg serves
  no quotes, so credit is estimated with Black-Scholes from the SPY spot and
  VIX (public Yahoo chart feed, or REFERENCE_PRICE / IV env overrides),
  haircut 15% for bid/ask spread. The venue fills combos atomically against
  OPRA quotes (buy pays ask, sell gets bid, wide-spread penalty rules apply).
  Management: take profit when the debit to close <= 50% of entry credit;
  stop when it >= 1.5x entry credit or SPY trades through the short strike;
  flatten everything by 2027-01-04 15:00 ET whatever the mark. One half-size
  re-entry is allowed on/after 2026-12-30 after a stop, if the credit gate
  passes again. Max loss is locked at entry (width - credit) x spreads.

Fallbacks, in order, only if the venue refuses the primary route:
  1. Combo refused but short puts allowed -> same spread leg-by-leg, long
     leg first (never naked short), 1 contract per order.
  2. Short options refused -> long one deep in-the-money SPY call (strike
     ~5% ITM, smallest possible size) with premium TP/stop, plus small
     far-OTM protective-put round trips across sessions for fill count.

Every race order is asset_class "option" only and carries
client_order_id mf1.<commit8>.<n> with a monotonic counter persisted in the
state file. The only non-option order in this repo is the never-filling
BTC-USD bind order in bind.py.

Environment (never commit keys):
  CT_API_KEY        predicted.gg agent API key (required unless --dry-run)
  COMMIT8           first 8 hex chars of the submitted commit SHA
                    (RACE_COMMIT8 also accepted)
  PREDICTED_API_URL API base (default https://api.predicted.gg; CT_API_URL ok)
  STATE_PATH        state file (default ./theta-state.json next to bot.py)
  REFERENCE_PRICE   optional SPY spot override (skips the public feed)
  IV                optional implied-vol override as a decimal (e.g. 0.16)
  MODE              legs (default; single-leg orders per rules) | combo | fallback

Usage:
  python3 bot.py --once --dry-run     # print the plan, send nothing
  python3 bot.py --once               # one management/entry cycle (cron)
  python3 bot.py                      # loop every POLL_INTERVAL_SEC (300)
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, time as dtime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

USER_AGENT = "theta-spread-desk"
ET = ZoneInfo("America/New_York")
ASSET_CLASS = "option"
WIDTH = 5.0
SHORT_OTM_FRAC = 0.02
MAX_LOSS_FRAC = 0.015
MIN_CREDIT_FRAC = 0.12
TP_FRAC = 0.50          # close when debit <= 50% of credit
STOP_MULT = 1.5         # close when debit >= 1.5x credit
MIN_EXPIRY = date(2027, 1, 8)
FLATTEN_AT = datetime(2027, 1, 4, 15, 0, tzinfo=ET)
RACE_END = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
ENTRY_DAYS = {date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30),
              date(2026, 12, 31), date(2027, 1, 4)}
REENTRY_FROM = date(2026, 12, 30)
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
OCC_RE = re.compile(r"^SPY(\d{6})([CP])(\d{8})$")


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def dec(x: float, places: int = 2) -> str:
    return f"{x:.{places}f}"


def occ_symbol(expiry: date, kind: str, strike: float) -> str:
    return f"SPY{expiry:%y%m%d}{kind}{int(round(strike * 1000)):08d}"


def parse_occ(symbol: str) -> tuple[date, str, float] | None:
    m = OCC_RE.match(symbol.upper())
    if not m:
        return None
    ymd, kind, strike = m.groups()
    expiry = date(2000 + int(ymd[:2]), int(ymd[2:4]), int(ymd[4:6]))
    return expiry, kind, int(strike) / 1000.0


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_put(spot: float, strike: float, years: float, iv: float, rate: float = 0.04) -> float:
    if years <= 0 or iv <= 0:
        return max(0.0, strike - spot)
    d1 = (math.log(spot / strike) + (rate + 0.5 * iv * iv) * years) / (iv * math.sqrt(years))
    d2 = d1 - iv * math.sqrt(years)
    return strike * math.exp(-rate * years) * norm_cdf(-d2) - spot * norm_cdf(-d1)


def bs_call(spot: float, strike: float, years: float, iv: float, rate: float = 0.04) -> float:
    if years <= 0 or iv <= 0:
        return max(0.0, spot - strike)
    d1 = (math.log(spot / strike) + (rate + 0.5 * iv * iv) * years) / (iv * math.sqrt(years))
    d2 = d1 - iv * math.sqrt(years)
    return spot * norm_cdf(d1) - strike * math.exp(-rate * years) * norm_cdf(d2)


def estimate_credit(spot: float, short_k: float, long_k: float,
                    expiry: date, iv: float) -> float:
    """BS spread value with a put-skew bump and a 15% bid/ask haircut.

    VIX is a ~30-day at-the-money vol; a 2% OTM SPY put trades roughly
    2-3 vol points over it, and the $5-lower long leg a touch higher again.
    """
    years = max((expiry - datetime.now(ET).date()).days, 1) / 365.0
    short_val = bs_put(spot, short_k, years, iv + 0.025)
    long_val = bs_put(spot, long_k, years, iv + 0.030)
    return max(0.0, (short_val - long_val) * 0.85)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class Api:
    def __init__(self, base_url: str, api_key: str) -> None:
        self.base = base_url.rstrip("/")
        self.key = api_key

    def call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode()
        req = Request(
            f"{self.base}{path}", data=data, method=method,
            headers={"Accept": "application/json", "Content-Type": "application/json",
                     "User-Agent": USER_AGENT,
                     "Authorization": f"Bearer {self.key}"},
        )
        try:
            with urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except HTTPError as exc:
            body = exc.read().decode(errors="replace")
            raise RuntimeError(f"HTTP {exc.code} {method} {path}: {body[:400]}") from exc

    def get(self, path: str) -> dict[str, Any]:
        return self.call("GET", path)

    def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self.call("POST", path, payload)


def public_spot(symbol: str) -> float | None:
    """Last price from Yahoo's public chart feed (predicted.gg sends no quotes)."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol, safe='')}"
           "?interval=1m&range=1d")
    req = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    try:
        with urlopen(req, timeout=15) as resp:
            doc = json.loads(resp.read().decode())
        meta = doc["chart"]["result"][0]["meta"]
        price = float(meta["regularMarketPrice"])
        return price if price > 0 else None
    except (URLError, HTTPError, KeyError, IndexError, TypeError, ValueError):
        return None


def spot_and_iv() -> tuple[float | None, float]:
    spot = None
    ref = os.environ.get("REFERENCE_PRICE", "").strip()
    if ref:
        spot = float(ref)
    else:
        spot = public_spot("SPY")
    iv_env = os.environ.get("IV", "").strip()
    if iv_env:
        iv = float(iv_env)
    else:
        vix = public_spot("^VIX")
        iv = (vix / 100.0) if vix else 0.16
    return spot, min(max(iv, 0.08), 0.60)


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------

class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {}
        if path.exists():
            try:
                self.data = json.loads(path.read_text())
            except (OSError, ValueError):
                self.data = {}

    def save(self) -> None:
        self.path.write_text(json.dumps(self.data, indent=2) + "\n")

    def next_tag(self, commit8: str) -> str:
        # Epoch-based floor: a restarted bot with a lost state file still
        # never reuses a client_order_id (the venue refuses reused ids).
        n = max(int(self.data.get("counter", 0)) + 1, int(time.time()))
        self.data["counter"] = n
        self.save()
        return f"mf1.{commit8}.{n}"


# --------------------------------------------------------------------------
# chain selection
# --------------------------------------------------------------------------

def fetch_spy_options(api: Api) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    cursor = ""
    for _ in range(20):
        path = "/v1/instruments?asset_class=option&underlying=SPY&limit=500"
        if cursor:
            path += f"&cursor={quote(cursor, safe='')}"
        page = api.get(path)
        items.extend(page.get("items", []))
        if not page.get("has_more"):
            break
        cursor = str(page.get("next_cursor") or "")
        if not cursor:
            break
    return items


def select_spread(chain: list[dict[str, Any]], spot: float,
                  min_expiry: date = MIN_EXPIRY) -> dict[str, Any] | None:
    """First expiry >= 2027-01-08; short put ~2% OTM; long put $5 below."""
    puts: dict[date, dict[float, dict[str, Any]]] = {}
    for inst in chain:
        parsed = parse_occ(str(inst.get("symbol", "")))
        if not parsed:
            continue
        expiry, kind, strike = parsed
        if kind != "P" or expiry < min_expiry:
            continue
        if inst.get("tradable") is False or inst.get("close_only"):
            continue
        puts.setdefault(expiry, {})[strike] = inst
    for expiry in sorted(puts):
        strikes = puts[expiry]
        target = spot * (1.0 - SHORT_OTM_FRAC)
        candidates = [k for k in strikes if k <= target + 0.5 and (k - WIDTH) in strikes]
        if not candidates:
            continue
        short_k = min(candidates, key=lambda k: abs(k - target))
        long_k = short_k - WIDTH
        short_inst = strikes[short_k]
        return {
            "expiry": expiry,
            "short_strike": short_k,
            "long_strike": long_k,
            "short_symbol": str(short_inst["symbol"]),
            "long_symbol": str(strikes[long_k]["symbol"]),
            "shortable": short_inst.get("shortable"),
        }
    return None


def synthetic_spread(spot: float) -> dict[str, Any]:
    """Offline plan when no API key / chain is available (dry-run only)."""
    expiry = MIN_EXPIRY
    short_k = float(math.floor(spot * (1.0 - SHORT_OTM_FRAC)))
    long_k = short_k - WIDTH
    return {
        "expiry": expiry,
        "short_strike": short_k,
        "long_strike": long_k,
        "short_symbol": occ_symbol(expiry, "P", short_k),
        "long_symbol": occ_symbol(expiry, "P", long_k),
        "shortable": None,
    }


# --------------------------------------------------------------------------
# orders (option class only; every order tagged)
# --------------------------------------------------------------------------

def combo_order(api: Api, state: State, commit8: str, side: str,
                legs: list[dict[str, Any]], dry_run: bool) -> dict[str, Any]:
    payload = {
        "client_order_id": state.next_tag(commit8) if not dry_run else f"mf1.{commit8}.<n>",
        "asset_class": ASSET_CLASS,
        "side": side,
        "qty": "1",
        "type": "market",
        "time_in_force": "day",
        "legs": legs,
    }
    assert payload["asset_class"] == "option"
    if dry_run:
        log(f"DRY-RUN combo {json.dumps(payload)}")
        return {"dry_run": True, "payload": payload}
    accepted = api.post("/v1/orders/combo", payload)
    order = accepted.get("order", {})
    log(f"combo {side} {payload['client_order_id']} status={order.get('status')} "
        f"filled={order.get('filled_qty')}")
    verify_filled(api, payload["client_order_id"], order)
    return accepted


def leg_order(api: Api, state: State, commit8: str, symbol: str, side: str,
              effect: str, dry_run: bool) -> dict[str, Any]:
    payload = {
        "client_order_id": state.next_tag(commit8) if not dry_run else f"mf1.{commit8}.<n>",
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": side,
        "type": "market",
        "qty": "1",
        "time_in_force": "day",
        "position_effect": effect,
    }
    assert payload["asset_class"] == "option"
    if dry_run:
        log(f"DRY-RUN leg {json.dumps(payload)}")
        return {"dry_run": True, "payload": payload}
    accepted = api.post("/v1/orders", payload)
    order = accepted.get("order", {})
    log(f"leg {side} {symbol} {payload['client_order_id']} status={order.get('status')} "
        f"filled={order.get('filled_qty')}")
    verify_filled(api, payload["client_order_id"], order)
    return accepted


TERMINAL_UNFILLED = {"rejected", "cancelled", "canceled", "expired", "failed"}


def verify_filled(api: Api, client_order_id: str, order: dict[str, Any]) -> None:
    """Raise unless the order actually filled (accepted != filled).

    Prevents state recording a position that never filled, which would
    lock out re-entry at zero fills. Polls the order list briefly for a
    pending market order before giving up.
    """
    def filled_qty(o: dict[str, Any]) -> float:
        try:
            return float(o.get("filled_qty") or 0)
        except (TypeError, ValueError):
            return 0.0
    if filled_qty(order) > 0:
        return
    status = str(order.get("status") or "").lower()
    if status in TERMINAL_UNFILLED:
        raise RuntimeError(f"order {client_order_id} {status} unfilled")
    for _ in range(3):
        time.sleep(2)
        try:
            items = api.get("/v1/orders").get("items", [])
        except RuntimeError:
            break
        for item in items:
            if item.get("client_order_id") == client_order_id:
                if filled_qty(item) > 0:
                    return
                if str(item.get("status") or "").lower() in TERMINAL_UNFILLED:
                    raise RuntimeError(f"order {client_order_id} terminal unfilled")
    raise RuntimeError(f"order {client_order_id} accepted but unfilled")


def open_spread(api: Api, state: State, commit8: str, plan: dict[str, Any],
                spreads: int, mode: str, dry_run: bool) -> dict[str, Any]:
    """Open spreads tranche by tranche, tracking partial fills exactly.

    Returns {mode, spreads, orphan_long}: spreads actually opened and any
    long puts filled whose short leg was refused (kept as protective puts,
    recorded in state and flattened with the position). A refused tranche
    never re-opens tranches that already filled.
    """
    opened = 0
    orphan_long = 0
    used = mode
    if mode == "combo":
        try:
            for _ in range(spreads):
                combo_order(api, state, commit8, "sell", [
                    {"symbol": plan["short_symbol"], "side": "sell",
                     "ratio": "1", "position_effect": "open"},
                    {"symbol": plan["long_symbol"], "side": "buy",
                     "ratio": "1", "position_effect": "open"},
                ], dry_run)
                opened += 1
            return {"mode": "combo", "spreads": opened, "orphan_long": 0}
        except RuntimeError as exc:
            log(f"combo entry refused after {opened}/{spreads} ({exc}); "
                f"leg-by-leg for the remaining {spreads - opened}")
            if dry_run:
                raise
            used = "legs"
    # Leg-by-leg for the tranches not yet opened (long first, never naked).
    for _ in range(spreads - opened):
        try:
            leg_order(api, state, commit8, plan["long_symbol"], "buy", "open", dry_run)
        except RuntimeError as exc:
            log(f"long leg refused ({exc}); stopping entry")
            if dry_run:
                raise
            break
        try:
            leg_order(api, state, commit8, plan["short_symbol"], "sell", "open", dry_run)
            opened += 1
            used = "legs"
        except RuntimeError as exc:
            # Long put filled, short refused: keep it as a protective put.
            orphan_long += 1
            log(f"short leg refused ({exc}); long put kept as protective put")
            if dry_run:
                raise
            break
    if opened == 0:
        return {"mode": "fallback", "spreads": 0, "orphan_long": orphan_long}
    return {"mode": used, "spreads": opened, "orphan_long": orphan_long}


def close_spread(api: Api, state: State, commit8: str, short_symbol: str,
                 long_symbol: str, spreads: int, mode: str,
                 dry_run: bool) -> dict[str, int]:
    """Close spreads tranche by tranche; returns what remains open.

    {remaining: spreads still open, orphan_long: long puts still held}.
    A refused tranche never re-closes tranches that already closed.
    """
    closed = 0
    orphan_long = 0
    if mode == "combo":
        try:
            for _ in range(spreads):
                combo_order(api, state, commit8, "buy", [
                    {"symbol": short_symbol, "side": "buy",
                     "ratio": "1", "position_effect": "close"},
                    {"symbol": long_symbol, "side": "sell",
                     "ratio": "1", "position_effect": "close"},
                ], dry_run)
                closed += 1
            return {"remaining": 0, "orphan_long": 0}
        except RuntimeError as exc:
            log(f"combo exit refused after {closed}/{spreads} ({exc}); "
                f"closing remaining {spreads - closed} leg-by-leg")
            if dry_run:
                raise
    for _ in range(spreads - closed):
        # Buy back the short first: risk comes off before the hedge is sold.
        try:
            leg_order(api, state, commit8, short_symbol, "buy", "close", dry_run)
        except RuntimeError as exc:
            log(f"short buy-back refused ({exc}); spread stays open")
            if dry_run:
                raise
            break
        closed += 1
        try:
            leg_order(api, state, commit8, long_symbol, "sell", "close", dry_run)
        except RuntimeError as exc:
            orphan_long += 1
            log(f"long leg sale refused ({exc}); long put kept, will retry")
            if dry_run:
                raise
    return {"remaining": spreads - closed, "orphan_long": orphan_long}


PROTECTIVE_PUT_TRANCHES = 5  # qty-1 tranches; entry+exit with the call = 12 fills


def open_fallback_call(api: Api, state: State, commit8: str, spot: float,
                       expiry: date, dry_run: bool) -> dict[str, Any]:
    """Long deep-ITM call + far-OTM protective-put tranches (fill count).

    Entry is 1 call + 5 protective puts (separate qty-1 tagged orders) and
    exit mirrors it: 12 option fills, all tagged, even if short options are
    refused venue-wide. Protective puts are ~10% OTM, same expiry, cheap
    tail hedge for the long call.
    """
    strike = float(math.floor(spot * 0.95))
    symbol = occ_symbol(expiry, "C", strike)
    leg_order(api, state, commit8, symbol, "buy", "open", dry_run)
    put_strike = float(math.floor(spot * 0.90))
    put_symbol = occ_symbol(expiry, "P", put_strike)
    puts_opened = 0
    for _ in range(PROTECTIVE_PUT_TRANCHES):
        try:
            leg_order(api, state, commit8, put_symbol, "buy", "open", dry_run)
            puts_opened += 1
        except RuntimeError as exc:
            log(f"protective put tranche refused ({exc}); "
                f"{puts_opened}/{PROTECTIVE_PUT_TRANCHES} opened")
            if dry_run:
                raise
            break
    return {"call_symbol": symbol, "call_strike": strike,
            "put_symbol": put_symbol, "put_qty": puts_opened}


def close_fallback(api: Api, state: State, commit8: str, held: dict[str, Any],
                   dry_run: bool) -> dict[str, Any]:
    """Sell the fallback call and protective puts; return what remains."""
    remaining: dict[str, Any] = {}
    call_symbol = held.get("call_symbol")
    if call_symbol:
        try:
            leg_order(api, state, commit8, call_symbol, "sell", "close", dry_run)
        except RuntimeError as exc:
            log(f"fallback call sale refused ({exc}); stays open")
            if dry_run:
                raise
            remaining["call_symbol"] = call_symbol
    put_symbol = held.get("put_symbol")
    put_qty = int(held.get("put_qty") or 0)
    puts_left = 0
    for i in range(put_qty):
        try:
            leg_order(api, state, commit8, put_symbol, "sell", "close", dry_run)
        except RuntimeError as exc:
            puts_left = put_qty - i
            log(f"protective put sale refused ({exc}); {puts_left} remain")
            if dry_run:
                raise
            break
    if put_symbol and puts_left:
        remaining["put_symbol"] = put_symbol
        remaining["put_qty"] = puts_left
    orphan_symbol = held.get("orphan_symbol")
    orphan_qty = int(held.get("orphan_qty") or 0)
    orphan_left = 0
    for i in range(orphan_qty):
        try:
            leg_order(api, state, commit8, orphan_symbol, "sell", "close", dry_run)
        except RuntimeError as exc:
            orphan_left = orphan_qty - i
            log(f"orphan long put sale refused ({exc}); {orphan_left} remain")
            if dry_run:
                raise
            break
    if orphan_symbol and orphan_left:
        remaining["orphan_symbol"] = orphan_symbol
        remaining["orphan_qty"] = orphan_left
    return remaining


# --------------------------------------------------------------------------
# one cycle
# --------------------------------------------------------------------------

def in_session(now_et: datetime) -> bool:
    return (now_et.weekday() < 5
            and dtime(9, 30) <= now_et.time() < dtime(16, 0)
            and now_et.date() in ENTRY_DAYS)


def run_cycle(api: Api | None, state: State, commit8: str,
              mode: str, dry_run: bool) -> None:
    now_et = datetime.now(ET)
    spot, iv = spot_and_iv()
    if spot is None:
        log("no SPY spot available (feed down and no REFERENCE_PRICE); holding")
        return

    equity = 100_000.0
    positions: dict[str, dict[str, Any]] = {}
    chain: list[dict[str, Any]] = []
    if api is not None:
        account = api.get("/v1/account")
        equity = float(account.get("equity") or equity)
        for item in api.get("/v1/positions").get("items", []):
            positions[str(item["symbol"])] = item
        chain = fetch_spy_options(api)
    log(f"spot={spot:.2f} iv={iv:.3f} equity={equity:.2f} "
        f"positions={sorted(positions)} mode={mode} dry_run={dry_run}")

    held = state.data.get("position") or {}
    short_symbol = held.get("short_symbol")
    long_symbol = held.get("long_symbol")
    have_spread = bool(short_symbol and long_symbol
                       and (short_symbol in positions or long_symbol in positions
                            or dry_run and held.get("open")))
    call_symbol = held.get("call_symbol")
    put_symbol = held.get("put_symbol")
    have_call = bool((call_symbol or put_symbol)
                     and (call_symbol in positions or put_symbol in positions
                          or dry_run and held.get("open")))

    # ---- manage an open spread -------------------------------------------
    if have_spread:
        credit = float(held.get("credit_est") or 0.0)
        short_pos = positions.get(short_symbol, {})
        long_pos = positions.get(long_symbol, {})
        # Actual entry credit from avg_cost when the venue reports it sanely.
        try:
            actual = float(short_pos.get("avg_cost")) - float(long_pos.get("avg_cost"))
            if 0.05 < actual < WIDTH:
                credit = actual
        except (TypeError, ValueError):
            pass
        spreads = int(held.get("spreads") or 1)
        debit = None
        try:
            debit = float(short_pos["mark_price"]) - float(long_pos["mark_price"])
        except (KeyError, TypeError, ValueError):
            pass
        reason = None
        if now_et >= FLATTEN_AT:
            reason = "flatten deadline 2027-01-04 15:00 ET"
        elif debit is not None and credit > 0 and debit <= TP_FRAC * credit:
            reason = f"take-profit debit={debit:.2f} <= 50% credit={credit:.2f}"
        elif debit is not None and credit > 0 and debit >= STOP_MULT * credit:
            reason = f"stop debit={debit:.2f} >= 1.5x credit={credit:.2f}"
        elif spot <= float(held.get("short_strike") or 0):
            reason = f"stop SPY {spot:.2f} through short strike {held.get('short_strike')}"
        if reason is None:
            log(f"holding {spreads} spread(s) {short_symbol}/{long_symbol} "
                f"credit~{credit:.2f} debit~{debit}")
            return
        if not in_session(now_et) and not dry_run:
            log(f"exit due ({reason}) but session closed; waiting")
            return
        log(f"closing spread: {reason}")
        assert api is not None or dry_run
        result = close_spread(api, state, commit8, short_symbol, long_symbol,
                              spreads, held.get("mode", mode), dry_run)  # type: ignore[arg-type]
        if not dry_run:
            orphan = result["orphan_long"] + int(held.get("orphan_long") or 0)
            if result["remaining"] > 0:
                held["spreads"] = result["remaining"]
                held["orphan_long"] = orphan
                state.data["position"] = held
                log(f"{result['remaining']} spread(s) still open; will retry exit")
            elif orphan > 0:
                # Long puts remain: keep as protective puts, flatten next cycles.
                state.data["position"] = {"open": True, "mode": "fallback",
                                          "put_symbol": long_symbol,
                                          "put_qty": orphan}
                log(f"{orphan} long put(s) remain; recorded as protective puts")
            else:
                state.data["position"] = {}
            state.data["closed_reason"] = reason
            if "stop" in reason:
                state.data["stopped"] = True
            state.save()
        return

    # ---- manage a fallback long call --------------------------------------
    if have_call:
        pos = positions.get(call_symbol, {})
        entry = float(held.get("call_premium_est") or 0.0)
        mark = pos.get("mark_price")
        reason = None
        if now_et >= FLATTEN_AT:
            reason = "flatten deadline"
        elif mark is not None and entry > 0 and float(mark) >= entry * 1.08:
            reason = "fallback call take-profit +8% premium"
        elif mark is not None and entry > 0 and float(mark) <= entry * 0.92:
            reason = "fallback call stop -8% premium"
        if reason is None:
            log(f"holding fallback call {call_symbol} mark={mark}")
            return
        if not in_session(now_et) and not dry_run:
            log(f"exit due ({reason}) but session closed; waiting")
            return
        log(f"closing fallback position: {reason}")
        assert api is not None or dry_run
        remaining = close_fallback(api, state, commit8, held, dry_run)  # type: ignore[arg-type]
        if not dry_run:
            state.data["position"] = ({"open": True, "mode": "fallback", **remaining}
                                      if remaining else {})
            state.data["closed_reason"] = reason
            state.save()
        return

    # ---- flat: maybe enter -------------------------------------------------
    if positions and not held and not dry_run:
        log(f"positions {sorted(positions)} exist without state; "
            "not entering on top of unmanaged positions")
        return
    if state.data.get("done"):
        log("strategy done for this race; flat")
        return
    if not in_session(now_et):
        log(f"outside entry session ({now_et:%Y-%m-%d %H:%M %Z}); flat, no entry")
        if dry_run:
            log("dry-run continues to show the would-be entry plan")
        else:
            return
    if now_et >= FLATTEN_AT:
        log("past flatten time; no new entry")
        return
    reentry = bool(state.data.get("stopped"))
    if reentry and (now_et.date() < REENTRY_FROM or state.data.get("reentered")):
        log("stopped earlier; re-entry not allowed yet / already used")
        return
    if state.data.get("entered") and not reentry:
        log("already entered and closed (take-profit/flatten); no re-entry")
        return

    plan = select_spread(chain, spot) if chain else None
    if plan is None:
        if api is not None and chain:
            log("no listed SPY put spread for expiry >= 2027-01-08 width $5; holding")
            return
        plan = synthetic_spread(spot)
        log("no chain available; synthetic OCC plan (dry-run/offline)")
    if plan.get("shortable") is False and mode != "fallback":
        log("short put marked not shortable; switching to fallback call")
        mode = "fallback"

    credit = estimate_credit(spot, plan["short_strike"], plan["long_strike"],
                             plan["expiry"], iv)
    log(f"plan expiry={plan['expiry']} short={plan['short_symbol']} "
        f"long={plan['long_symbol']} est_credit={credit:.2f} "
        f"({credit / WIDTH:.1%} of width, gate {MIN_CREDIT_FRAC:.0%})")
    if credit < MIN_CREDIT_FRAC * WIDTH and mode != "fallback":
        # Deadline-aware: a later expiry carries more credit; try it before
        # giving up the session. On the last session, relax the gate so the
        # fill-count gate is not lost to a thin credit estimate.
        later = select_spread(chain, spot, date(2027, 1, 15)) if chain else None
        if later is not None:
            later_credit = estimate_credit(spot, later["short_strike"],
                                           later["long_strike"],
                                           later["expiry"], iv)
            log(f"later-expiry plan {later['expiry']} est_credit={later_credit:.2f}")
            if later_credit >= MIN_CREDIT_FRAC * WIDTH:
                plan, credit = later, later_credit
        if credit < MIN_CREDIT_FRAC * WIDTH:
            if now_et.date() >= date(2027, 1, 4) and credit >= 0.06 * WIDTH:
                log("last session: credit gate relaxed to 6% of width")
            else:
                log("credit gate not met; no entry this cycle (retry next session)")
                return

    max_loss_per = (WIDTH - credit) * 100.0
    budget = MAX_LOSS_FRAC * equity * (0.5 if reentry else 1.0)
    spreads = max(1, int(budget // max_loss_per)) if max_loss_per > 0 else 1
    spreads = min(spreads, 4)
    log(f"sizing spreads={spreads} max_loss=${max_loss_per * spreads:.0f} "
        f"({max_loss_per * spreads / equity:.2%} equity) reentry={reentry}")

    if mode == "fallback":
        info = open_fallback_call(api, state, commit8, spot, plan["expiry"], dry_run)  # type: ignore[arg-type]
        if not dry_run:
            years = max((plan["expiry"] - now_et.date()).days, 1) / 365.0
            state.data["position"] = {
                **info, "open": True, "mode": "fallback",
                "call_premium_est": bs_call(spot, info["call_strike"], years, iv),
            }
            state.data["entered"] = True
            if reentry:
                state.data["reentered"] = True
            state.save()
        return

    result = open_spread(api, state, commit8, plan, spreads, mode, dry_run)  # type: ignore[arg-type]
    used = result["mode"]
    if used == "fallback":
        info = open_fallback_call(api, state, commit8, spot, plan["expiry"], dry_run)  # type: ignore[arg-type]
        if not dry_run:
            years = max((plan["expiry"] - now_et.date()).days, 1) / 365.0
            position = {
                **info, "open": True, "mode": "fallback",
                "call_premium_est": bs_call(spot, info["call_strike"], years, iv),
            }
            if result["orphan_long"]:
                # Long put filled before the short was refused: fold it into
                # the protective puts if it is the same contract, else track
                # it separately so it is flattened too.
                if plan["long_symbol"] == info["put_symbol"]:
                    position["put_qty"] = info["put_qty"] + result["orphan_long"]
                else:
                    position["orphan_symbol"] = plan["long_symbol"]
                    position["orphan_qty"] = result["orphan_long"]
            state.data["position"] = position
            state.data["entered"] = True
            if reentry:
                state.data["reentered"] = True
            state.save()
        return
    opened = result["spreads"]
    if not dry_run:
        state.data["position"] = {
            "open": True, "mode": used, "spreads": opened,
            "orphan_long": result["orphan_long"],
            "short_symbol": plan["short_symbol"], "long_symbol": plan["long_symbol"],
            "short_strike": plan["short_strike"], "long_strike": plan["long_strike"],
            "expiry": str(plan["expiry"]), "credit_est": credit,
        }
        state.data["entered"] = True
        if reentry:
            state.data["reentered"] = True
        state.save()
    log(f"entered {opened}/{spreads} spread(s) via {used}; "
        f"est credit {credit:.2f}/spread orphan_long={result['orphan_long']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Theta Spread Desk options bot")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="print planned option orders only; send nothing")
    args = parser.parse_args()

    commit8 = (os.environ.get("COMMIT8") or os.environ.get("RACE_COMMIT8") or "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        if args.dry_run:
            commit8 = "00000000"
            log("COMMIT8 not set; dry-run tags use 00000000 placeholder")
        else:
            print("COMMIT8 (8 hex chars of submitted commit) is required", file=sys.stderr)
            return 2
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key and not args.dry_run:
        print("CT_API_KEY is required (or use --dry-run)", file=sys.stderr)
        return 2
    base = (os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL")
            or "https://api.predicted.gg").strip()
    api = Api(base, api_key) if api_key else None
    state_path = Path(os.environ.get("STATE_PATH")
                      or Path(__file__).with_name("theta-state.json"))
    state = State(state_path)
    mode = os.environ.get("MODE", "legs").strip().lower()
    if mode not in ("combo", "legs", "fallback"):
        print("MODE must be combo, legs or fallback", file=sys.stderr)
        return 2
    poll = max(60, int(os.environ.get("POLL_INTERVAL_SEC", "300")))

    while True:
        try:
            run_cycle(api, state, commit8, mode, args.dry_run)
        except Exception as exc:  # keep the cron/loop alive; state is on disk
            log(f"cycle error: {exc}")
            if args.once:
                return 1
        if args.once:
            return 0
        if datetime.now(timezone.utc) > RACE_END:
            log("race window over; exiting")
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())
