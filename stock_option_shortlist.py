#!/usr/bin/env python3
"""
stock_option_shortlist.py
Automated intraday STOCK-OPTION shortlist  ->  Telegram alerts.

* Data: Upstox API using the read-only ANALYTICS TOKEN (cannot place orders).
* Analysis only. It never places, modifies or simulates orders.
* Funnel (same as the manual checklist):
    A. Universe  : all F&O stocks (from Upstox instrument file)
    B. Movers    : gap / % change / relative volume vs 20-day average
    C. Price act.: opening-range or prior-day break + VWAP side + not chasing
    D. Option chain: spread, OI, volume, IV percentile, OI-vs-price alignment
    E. Score 0-6 and alert if score >= MIN_SCORE (breakout gate is mandatory)

Setup:
    pip install requests            (Windows also: pip install tzdata)
    export UPSTOX_ANALYTICS_TOKEN=...
    export TELEGRAM_BOT_TOKEN=...
    export TELEGRAM_CHAT_ID=...
    export MAX_LOSS_PER_TRADE=1500  # Rs, YOUR limit (needed for lot sizing)
    export MAX_ORDER_VALUE=30000    # Rs, YOUR limit (needed for lot sizing)

Run:
    python stock_option_shortlist.py --test-telegram
    python stock_option_shortlist.py --dry-run --once     # print, no Telegram
    python stock_option_shortlist.py                      # loop 09:15 -> 15:15 IST

Not financial advice. Intraday option buying carries a high risk of loss.
"""
import os
import sys
import io
import gzip
import json
import time
import math
import argparse
import logging
from datetime import datetime, date, timedelta, time as dtime
from zoneinfo import ZoneInfo
from urllib.parse import quote

import requests

IST = ZoneInfo("Asia/Kolkata")
BASE = "https://api.upstox.com"
INSTR_URL = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
NIFTY_KEY = "NSE_INDEX|Nifty 50"
STATE_DIR = os.environ.get("STATE_DIR", ".")

log = logging.getLogger("shortlist")


# ----------------------------------------------------------------------------
# TUNABLE PARAMETERS (override any of them with an environment variable)
# ----------------------------------------------------------------------------
def cfg(name, default):
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    try:
        return type(default)(v)
    except (TypeError, ValueError):
        return default


SCAN_EVERY_MIN = cfg("SCAN_EVERY_MIN", 5)           # minutes between scans
OR_MINUTES = cfg("OR_MINUTES", 15)                  # opening range: 09:15 + this
MIN_ABS_CHANGE_PCT = cfg("MIN_ABS_CHANGE_PCT", 0.7)  # stage B: move vs prev close
MIN_REL_VOL = cfg("MIN_REL_VOL", 1.3)               # volume vs expected-by-now
TOP_N_DEEP = cfg("TOP_N_DEEP", 20)                  # stocks that get candle checks
RS_MARGIN_PCT = cfg("RS_MARGIN_PCT", 0.2)           # stock vs Nifty margin
NIFTY_TOL_PCT = cfg("NIFTY_TOL_PCT", 0.3)           # allowed Nifty move against trade
MAX_EXTENSION_PCT = cfg("MAX_EXTENSION_PCT", 1.0)   # do not chase beyond broken level
STOP_BUFFER_PCT = cfg("STOP_BUFFER_PCT", 0.10)      # buffer beyond stop level
RR_MIN = cfg("RR_MIN", 1.5)                         # min reward:risk to first target
MIN_SCORE = cfg("MIN_SCORE", 5)                     # out of 6
MAX_SPREAD_PCT = cfg("MAX_SPREAD_PCT", 2.0)         # option bid-ask spread
MIN_OPT_OI_LOTS = cfg("MIN_OPT_OI_LOTS", 200)       # strike OI, in lots
MIN_OPT_VOL_LOTS = cfg("MIN_OPT_VOL_LOTS", 100)     # strike volume today, in lots
MIN_PREMIUM = cfg("MIN_PREMIUM", 2.0)               # Rs, ignore sub-Rs2 options
IV_MAX_PCTILE = cfg("IV_MAX_PCTILE", 80.0)          # skip if IV above this pctile
IV_MIN_HISTORY = cfg("IV_MIN_HISTORY", 10)          # days of IV history needed
MIN_DAYS_TO_EXPIRY = cfg("MIN_DAYS_TO_EXPIRY", 2)   # avoid expiry-week decay
def _time_env(name, default):
    v = os.environ.get(name) or default
    try:
        h, m = v.strip().split(":")
        return dtime(int(h), int(m))
    except (ValueError, AttributeError):
        h, m = default.split(":")
        return dtime(int(h), int(m))


FIRST_ENTRY = dtime(9, 30)
SQUARE_OFF = _time_env("RUN_UNTIL", "15:15")   # bot stops here (use earlier to save Actions minutes)
LAST_ENTRY = min(dtime(14, 45), SQUARE_OFF)

# Self-stop before GitHub kills the job (workflow timeout is 358 min), so the
# end-of-run Telegram summary always gets sent. Counted from script start.
MAX_RUNTIME_MIN = cfg("MAX_RUNTIME_MIN", 350)
START_MONO = time.monotonic()

# Running stats for the end-of-run Telegram summary
STATS = {"scans": 0, "movers_min": None, "movers_max": 0, "movers_last": 0,
         "api_warnings": 0, "scan_errors": 0, "seen": {}}

# YOUR risk limits in Rs. Not invented: if unset, lot sizing is skipped.
MAX_LOSS_PER_TRADE = cfg("MAX_LOSS_PER_TRADE", 0.0)
MAX_ORDER_VALUE = cfg("MAX_ORDER_VALUE", 0.0)

# Comma-separated symbols to always skip (results/ex-date/news today, ban list)
SKIP_SYMBOLS = {s.strip().upper() for s in os.environ.get("SKIP_SYMBOLS", "").split(",") if s.strip()}


# ----------------------------------------------------------------------------
# HTTP helpers
# ----------------------------------------------------------------------------
class Upstox:
    """Thin GET client with throttle, retry and backoff."""

    def __init__(self, token, min_gap=0.15):
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json"})
        self.min_gap = min_gap
        self.last = 0.0

    def get(self, path, params=None, tries=4):
        for i in range(tries):
            wait = self.min_gap - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            try:
                r = self.s.get(BASE + path, params=params, timeout=25)
            except requests.RequestException as e:
                log.warning("network error %s (try %d)", e, i + 1)
                STATS["api_warnings"] += 1
                time.sleep(2 ** i)
                continue
            if r.status_code == 401:
                raise SystemExit("Upstox rejected the token (401). Generate a new Analytics Token.")
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(1.5 * 2 ** i)
                continue
            if r.status_code != 200:
                log.warning("GET %s -> %s %s", path, r.status_code, r.text[:200])
                return None
            try:
                return r.json().get("data")
            except ValueError:
                return None
        return None


def send_telegram(text, dry_run=False):
    if dry_run:
        print("\n----- TELEGRAM (dry run) -----\n" + text + "\n------------------------------")
        return True
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not tok or not chat:
        log.error("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set")
        return False
    ok = True
    for i in range(0, len(text), 3900):
        try:
            r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                              data={"chat_id": chat, "text": text[i:i + 3900],
                                    "disable_web_page_preview": "true"}, timeout=20)
            ok = ok and r.status_code == 200
            if r.status_code != 200:
                log.warning("telegram %s %s", r.status_code, r.text[:200])
        except requests.RequestException as e:
            log.warning("telegram error %s", e)
            ok = False
    return ok


# ----------------------------------------------------------------------------
# Data parsing / indicator helpers (pure functions: easy to test)
# ----------------------------------------------------------------------------
def parse_candles(raw):
    """Upstox candle row: [iso_time, o, h, l, c, volume, oi] (newest first)."""
    out = []
    for c in raw or []:
        try:
            out.append({"t": datetime.fromisoformat(c[0]).astimezone(IST),
                        "o": float(c[1]), "h": float(c[2]), "l": float(c[3]),
                        "c": float(c[4]), "v": float(c[5] or 0)})
        except (TypeError, ValueError, IndexError):
            continue
    out.sort(key=lambda x: x["t"])
    return out


def vwap(candles):
    pv = sum(((c["h"] + c["l"] + c["c"]) / 3.0) * c["v"] for c in candles)
    v = sum(c["v"] for c in candles)
    return pv / v if v > 0 else None


def expected_volume_fraction(now):
    """Rough share of a normal day's volume done by `now` (front-loaded curve).
    Approximation, tune if needed."""
    mins = (now.hour * 60 + now.minute) - (9 * 60 + 15)
    mins = max(1, min(375, mins))
    return (mins / 375.0) ** 0.65


def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def pct(a, b):
    return (a - b) / b * 100.0 if b else 0.0


# ----------------------------------------------------------------------------
# Upstox data fetchers
# ----------------------------------------------------------------------------
def load_instruments():
    log.info("downloading instrument master ...")
    r = requests.get(INSTR_URL, timeout=90)
    r.raise_for_status()
    return json.loads(gzip.GzipFile(fileobj=io.BytesIO(r.content)).read().decode("utf-8"))


def ms_to_date(ms):
    return datetime.fromtimestamp(float(ms) / 1000.0, IST).date()


def build_universe(instruments, today, only_symbols=None):
    """F&O stocks that have an NSE equity listing + nearest usable expiry + lot size."""
    eq, fo = {}, {}
    for r in instruments:
        seg, it = r.get("segment"), r.get("instrument_type")
        if seg == "NSE_EQ" and it == "EQ":
            eq[r.get("trading_symbol")] = r.get("instrument_key")
        elif seg == "NSE_FO" and it in ("CE", "PE") and r.get("expiry"):
            us = r.get("underlying_symbol")
            d = fo.setdefault(us, {"lot": r.get("lot_size"), "exp": set()})
            d["exp"].add(ms_to_date(r["expiry"]))
    uni = []
    for sym, d in fo.items():
        if sym not in eq or sym in SKIP_SYMBOLS:
            continue
        if only_symbols and sym not in only_symbols:
            continue
        exps = sorted(e for e in d["exp"] if (e - today).days >= MIN_DAYS_TO_EXPIRY)
        if not exps or not d["lot"]:
            continue
        uni.append({"sym": sym, "key": eq[sym], "lot": int(d["lot"]), "expiry": exps[0]})
    return sorted(uni, key=lambda u: u["sym"])


def daily_stats(api, key, today):
    """Previous close/high/low and 20-day average volume."""
    path = (f"/v3/historical-candle/{quote(key, safe='')}/days/1/"
            f"{today:%Y-%m-%d}/{(today - timedelta(days=45)):%Y-%m-%d}")
    data = api.get(path) or {}
    cs = [c for c in parse_candles(data.get("candles")) if c["t"].date() < today]
    if len(cs) < 5:
        return None
    last = cs[-1]
    vols = [c["v"] for c in cs[-20:]]
    return {"pc": last["c"], "ph": last["h"], "pl": last["l"], "avgv": sum(vols) / len(vols)}


def get_quotes(api, keys):
    out = {}
    for i in range(0, len(keys), 100):
        data = api.get("/v2/market-quote/quotes", {"instrument_key": ",".join(keys[i:i + 100])}) or {}
        for k, v in data.items():
            if isinstance(v, dict):
                out[v.get("instrument_token") or k] = v
    return out


def intraday_candles(api, key, today):
    data = api.get(f"/v3/historical-candle/intraday/{quote(key, safe='')}/minutes/1") or {}
    return [c for c in parse_candles(data.get("candles")) if c["t"].date() == today]


def fetch_ban_list():
    """Best effort. NSE often blocks cloud IPs, so failure just means 'check manually'."""
    try:
        r = requests.get("https://nsearchives.nseindia.com/content/fo/fo_secban.csv",
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        if r.status_code == 200:
            return {ln.split(",")[-1].strip().upper() for ln in r.text.splitlines()[1:] if ln.strip()
                    } | {ln.split(",")[0].strip().upper() for ln in r.text.splitlines()[1:] if ln.strip()}
    except requests.RequestException:
        pass
    return None


# ----------------------------------------------------------------------------
# Evaluation
# ----------------------------------------------------------------------------
def eval_price_action(side, candles, ds, nchg, now):
    """Criteria 1,2,3 (+ stop/target levels). Returns dict or None if not ready."""
    if not candles or ds is None:
        return None
    or_end = datetime.combine(candles[0]["t"].date(), dtime(9, 15), IST) + timedelta(minutes=OR_MINUTES)
    or_c = [c for c in candles if c["t"] < or_end]
    if not or_c or candles[-1]["t"] < or_end:
        return None
    orh, orl = max(c["h"] for c in or_c), min(c["l"] for c in or_c)
    last = candles[-1]["c"]
    vw = vwap(candles)
    if vw is None:
        return None
    chg = pct(last, ds["pc"])
    vol_today = sum(c["v"] for c in candles)
    relvol = vol_today / (ds["avgv"] * expected_volume_fraction(now)) if ds["avgv"] else 0.0

    if side == "CALL":
        c1 = nchg is not None and nchg > -NIFTY_TOL_PCT and (chg - nchg) >= RS_MARGIN_PCT
        broken = [lv for lv in (orh, ds["ph"]) if last > lv]
        level = max(broken) if broken else None   # nearest broken level
        c3 = bool(broken) and last > vw and pct(last, level) <= MAX_EXTENSION_PCT
        stop = min(orh, vw) * (1 - STOP_BUFFER_PCT / 100.0)
        wall = ds["ph"] if ds["ph"] > last else None
    else:
        c1 = nchg is not None and nchg < NIFTY_TOL_PCT and (nchg - chg) >= RS_MARGIN_PCT
        broken = [lv for lv in (orl, ds["pl"]) if last < lv]
        level = min(broken) if broken else None   # nearest broken level
        c3 = bool(broken) and last < vw and pct(level, last) <= MAX_EXTENSION_PCT
        stop = max(orl, vw) * (1 + STOP_BUFFER_PCT / 100.0)
        wall = ds["pl"] if ds["pl"] < last else None

    risk = abs(last - stop)
    if risk <= 0 or (side == "CALL" and stop >= last) or (side == "PUT" and stop <= last):
        c6_room, target = False, None
    else:
        target = last + RR_MIN * risk if side == "CALL" else last - RR_MIN * risk
        c6_room = wall is None or abs(wall - last) >= RR_MIN * risk
    return {"last": last, "chg": chg, "nchg": nchg, "relvol": relvol, "vwap": vw, "orh": orh,
            "orl": orl, "stop": stop, "risk": risk, "target": target, "wall": wall,
            "c1": c1, "c2": relvol >= MIN_REL_VOL, "c3": c3, "c6_room": c6_room}


def eval_chain(side, rows, spot, lot, key_prev_total=True):
    """Criteria 4 (OI alignment) and 5 (option liquidity/quality)."""
    rows = [r for r in (rows or []) if fnum(r.get("strike_price"))]
    if not rows:
        return None
    rows.sort(key=lambda r: float(r["strike_price"]))
    atm_i = min(range(len(rows)), key=lambda i: abs(float(rows[i]["strike_price"]) - spot))
    leg_name = "call_options" if side == "CALL" else "put_options"

    # --- OI alignment over ATM +/- 3 strikes -------------------------------
    win = rows[max(0, atm_i - 3): atm_i + 4]
    dce = dpe = 0.0
    have_prev = False
    for r in win:
        for nm, acc in (("call_options", "ce"), ("put_options", "pe")):
            md = (r.get(nm) or {}).get("market_data") or {}
            oi, po = fnum(md.get("oi")), fnum(md.get("prev_oi"))
            if oi is not None and po:
                have_prev = True
                if acc == "ce":
                    dce += oi - po
                else:
                    dpe += oi - po
    if not have_prev:
        c4 = None
    elif side == "CALL":
        c4 = dpe > dce and dpe > 0       # put writing dominates = support
    else:
        c4 = dce > dpe and dce > 0       # call writing dominates = resistance

    # --- liquidity at ATM, else one strike ITM -----------------------------
    itm_i = atm_i - 1 if side == "CALL" else atm_i + 1
    picks = [atm_i] + ([itm_i] if 0 <= itm_i < len(rows) else [])
    best, best_fail = None, None
    for idx in picks:
        r = rows[idx]
        leg = r.get(leg_name) or {}
        md, gk = leg.get("market_data") or {}, leg.get("option_greeks") or {}
        bid, ask, ltp = fnum(md.get("bid_price")), fnum(md.get("ask_price")), fnum(md.get("ltp"))
        oi, vol = fnum(md.get("oi")) or 0.0, fnum(md.get("volume")) or 0.0
        spread = None
        if bid and ask and bid > 0 and ask > 0:
            spread = (ask - bid) / ((ask + bid) / 2.0) * 100.0
        info = {"strike": float(r["strike_price"]), "moneyness": "ATM" if idx == atm_i else "ITM1",
                "ltp": ltp, "bid": bid, "ask": ask, "spread": spread, "oi_lots": oi / lot,
                "vol_lots": vol / lot, "delta": fnum(gk.get("delta")), "iv": fnum(gk.get("iv")),
                "key": leg.get("instrument_key")}
        ok = (spread is not None and spread <= MAX_SPREAD_PCT and ltp and ltp >= MIN_PREMIUM
              and info["oi_lots"] >= MIN_OPT_OI_LOTS and info["vol_lots"] >= MIN_OPT_VOL_LOTS)
        if ok:
            best = info
            break
        best_fail = best_fail or info
    return {"c4": c4, "liquid": best is not None, "opt": best or best_fail,
            "dce": dce, "dpe": dpe}


def iv_percentile(hist, sym, today_iso, iv):
    vals = [v for d, v in hist.get(sym, {}).items() if d != today_iso and v]
    if iv is None or len(vals) < IV_MIN_HISTORY:
        return None
    return sum(1 for v in vals if v <= iv) / len(vals) * 100.0


def size_position(opt, risk, lot):
    """Approximate lots from delta. Returns (lots, max_loss, order_value) or None."""
    if not MAX_LOSS_PER_TRADE or not MAX_ORDER_VALUE:
        return None
    if not opt or not opt.get("delta") or not opt.get("ask"):
        return None
    loss_unit = min(abs(opt["delta"]) * risk, opt["ltp"] or opt["ask"])
    if loss_unit <= 0:
        return None
    lots = min(int(MAX_LOSS_PER_TRADE // (loss_unit * lot)),
               int(MAX_ORDER_VALUE // (opt["ask"] * lot)))
    if lots < 1:
        return (0, loss_unit * lot, opt["ask"] * lot)
    return (lots, lots * loss_unit * lot, lots * opt["ask"] * lot)


# ----------------------------------------------------------------------------
# State (dedupe alerts, daily cache, IV history)
# ----------------------------------------------------------------------------
def _path(name):
    return os.path.join(STATE_DIR, name)


def load_json(name, default):
    try:
        with open(_path(name), "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(name, obj):
    try:
        with open(_path(name), "w", encoding="utf-8") as f:
            json.dump(obj, f)
    except OSError as e:
        log.warning("cannot write %s: %s", name, e)


# ----------------------------------------------------------------------------
# One scan
# ----------------------------------------------------------------------------
def fmt_rs(x):
    return "n/a" if x is None else f"\u20b9{x:,.2f}"


def scan(api, ctx, now):
    uni, daily = ctx["universe"], ctx["daily"]
    today = now.date()
    qs = get_quotes(api, [u["key"] for u in uni] + [NIFTY_KEY])
    nq, nds = qs.get(NIFTY_KEY), ctx.get("nifty_ds")
    nchg = None
    if nq and nds and fnum(nq.get("last_price")):
        nchg = pct(float(nq["last_price"]), nds["pc"])

    # ---- Stage B: movers ---------------------------------------------------
    cands = []
    frac = expected_volume_fraction(now)
    for u in uni:
        ds, q = daily.get(u["key"]), qs.get(u["key"])
        if not ds or not q or not fnum(q.get("last_price")) or u["sym"] in ctx["banned"]:
            continue
        chg = pct(float(q["last_price"]), ds["pc"])
        relvol = (fnum(q.get("volume")) or 0) / (ds["avgv"] * frac) if ds["avgv"] else 0
        if abs(chg) >= MIN_ABS_CHANGE_PCT and relvol >= MIN_REL_VOL:
            cands.append((abs(chg) * min(relvol, 3.0), u, "CALL" if chg > 0 else "PUT"))
            r = STATS["seen"].setdefault(u["sym"], {"n": 0, "chg": 0.0, "relvol": 0.0, "side": "", "top": 0})
            r["n"] += 1
            r["side"] = "CALL" if chg > 0 else "PUT"
            if abs(chg) >= abs(r["chg"]):
                r["chg"] = chg
            r["relvol"] = max(r["relvol"], relvol)
    cands.sort(key=lambda x: -x[0])
    for _, u, _side in cands[:TOP_N_DEEP]:
        STATS["seen"][u["sym"]]["top"] += 1
    log.info("%s movers passed stage B; deep-checking top %d", len(cands), TOP_N_DEEP)
    STATS["scans"] += 1
    STATS["movers_last"] = len(cands)
    STATS["movers_max"] = max(STATS["movers_max"], len(cands))
    STATS["movers_min"] = len(cands) if STATS["movers_min"] is None else min(STATS["movers_min"], len(cands))

    alerts = []
    for _, u, side in cands[:TOP_N_DEEP]:
        ds = daily[u["key"]]
        pa = eval_price_action(side, intraday_candles(api, u["key"], today), ds, nchg, now)
        if not pa or not pa["c3"]:
            continue                      # breakout gate is mandatory
        non_chain = sum([pa["c1"], pa["c2"], pa["c3"], pa["c6_room"]])
        if non_chain < MIN_SCORE - 2:
            continue
        data = api.get("/v2/option/chain", {"instrument_key": u["key"],
                                            "expiry_date": u["expiry"].isoformat()})
        ch = eval_chain(side, data, pa["last"], u["lot"])
        if not ch or not ch["opt"]:
            continue
        opt = ch["opt"]
        ivp = iv_percentile(ctx["iv_hist"], u["sym"], today.isoformat(), opt.get("iv"))
        if opt.get("iv"):
            ctx["iv_hist"].setdefault(u["sym"], {})[today.isoformat()] = opt["iv"]
        iv_ok = ivp is None or ivp <= IV_MAX_PCTILE
        c5 = ch["liquid"] and iv_ok
        sizing = size_position(opt, pa["risk"], u["lot"])
        if sizing is not None and sizing[0] < 1:
            continue                      # one lot breaks your per-trade limit: no alert
        c6 = pa["c6_room"]
        score = sum([bool(pa["c1"]), bool(pa["c2"]), bool(pa["c3"]), bool(ch["c4"]), bool(c5), bool(c6)])
        if score < MIN_SCORE:
            continue
        alerts.append(build_alert(u, side, pa, ch, opt, ivp, sizing, score, now))
    save_json("iv_history.json", ctx["iv_hist"])
    return alerts


def build_alert(u, side, pa, ch, opt, ivp, sizing, score, now):
    cp = "CE" if side == "CALL" else "PE"
    icon = "\U0001F7E2" if side == "CALL" else "\U0001F534"
    tick = lambda b: "\u2714" if b else ("\u2716" if b is False else "?")
    lines = [
        f"{icon} {side} setup: {u['sym']}  (score {score}/6)  [{now:%H:%M} IST]",
        f"Underlying: entry ~{fmt_rs(pa['last'])} | stop {fmt_rs(pa['stop'])} | "
        f"T1 {fmt_rs(pa['target'])} ({RR_MIN:g}R)",
        f"Option: {u['sym']} {u['expiry']:%d %b %Y} {opt['strike']:g} {cp} ({opt['moneyness']}) | lot {u['lot']}",
        f"LTP {fmt_rs(opt['ltp'])} bid/ask {opt['bid']}/{opt['ask']} "
        f"(spread {opt['spread']:.1f}%)" if opt["spread"] is not None else
        f"LTP {fmt_rs(opt['ltp'])} bid/ask unavailable",
        f"Delta {opt['delta']} | IV {opt['iv']}" + (f" (pctile {ivp:.0f})" if ivp is not None else " (pctile: building history)"),
    ]
    if opt.get("delta") and opt.get("ltp"):
        d = abs(opt["delta"])
        lines.append(f"~Premium at stop {fmt_rs(max(opt['ltp'] - d * pa['risk'], 0))} / at T1 "
                     f"{fmt_rs(opt['ltp'] + d * RR_MIN * pa['risk'])} (delta estimate only)")
    if sizing is None:
        lines.append("Size: set MAX_LOSS_PER_TRADE and MAX_ORDER_VALUE to get lots")
    elif sizing[0] == 0:
        lines.append(f"Size: 1 lot risks ~{fmt_rs(sizing[1])}, above your limit. SKIP")
    else:
        lines.append(f"Size: {sizing[0]} lot(s) | max loss ~{fmt_rs(sizing[1])} | order value ~{fmt_rs(sizing[2])}")
    oi_txt = {True: "OI supports", False: "OI does not support", None: "OI n/a"}[ch["c4"]]
    lines.append(
        f"Checks: {tick(pa['c1'])} vs Nifty ({pa['chg']:+.2f}% vs {pa['nchg']:+.2f}%)  "
        f"{tick(pa['c2'])} RelVol {pa['relvol']:.1f}x  {tick(pa['c3'])} breakout + VWAP {pa['vwap']:.2f}  "
        f"{tick(ch['c4'])} {oi_txt}  {tick(ch['liquid'])} option liquidity  "
        f"{tick(pa['c6_room'])} room to prior-day level")
    lines.append(f"Cancel if price closes back beyond {fmt_rs(pa['stop'])}. No new entries after 14:45. "
                 f"Exit by 15:15.")
    lines.append("Analysis only, not a recommendation. Check ban list, results/news and net P&L after "
                 "charges yourself.")
    return {"sym": u["sym"], "side": side, "text": "\n".join(lines)}


def morning_watchlist(api, ctx, now):
    qs = get_quotes(api, [u["key"] for u in ctx["universe"]])
    rows = []
    for u in ctx["universe"]:
        ds, q = ctx["daily"].get(u["key"]), qs.get(u["key"])
        if ds and q and fnum((q.get("ohlc") or {}).get("open")):
            gap = pct(float(q["ohlc"]["open"]), ds["pc"])
            rows.append((gap, u["sym"]))
    rows.sort()
    if not rows:
        return None
    gu = ", ".join(f"{s} {g:+.1f}%" for g, s in reversed(rows[-6:]) if g > 0) or "none"
    gd = ", ".join(f"{s} {g:+.1f}%" for g, s in rows[:6] if g < 0) or "none"
    return (f"\U0001F305 Watchlist {now:%d %b %H:%M} IST (gap vs prev close)\n"
            f"Gap up: {gu}\nGap down: {gd}\n"
            f"Alerts start at {FIRST_ENTRY:%H:%M} after the opening range forms.")


# ----------------------------------------------------------------------------
# Main loop
# ----------------------------------------------------------------------------
def prepare(api, today, only_symbols):
    uni = build_universe(load_instruments(), today, only_symbols)
    log.info("universe: %d F&O stocks", len(uni))
    cache_name = f"daily_cache_{today}.json"
    daily = load_json(cache_name, {})
    for u in uni + [{"key": NIFTY_KEY}]:
        if u["key"] not in daily:
            daily[u["key"]] = daily_stats(api, u["key"], today)
    save_json(cache_name, daily)
    ban = fetch_ban_list()
    if ban is None:
        log.warning("F&O ban list unavailable: check manually")
    return {"universe": uni, "daily": daily, "nifty_ds": daily.get(NIFTY_KEY),
            "banned": ban or set(), "ban_known": ban is not None,
            "iv_hist": load_json("iv_history.json", {})}


def send_summary(reason, sent, dry_run):
    """Day-end screener report to Telegram."""
    alerts = sorted((v, k) for k, v in sent.items() if "|" in k)
    mins = (time.monotonic() - START_MONO) / 60
    ms = STATS["movers_min"] if STATS["movers_min"] is not None else "n/a"
    lines = [f"\U0001F4CA Screener day-end report ({datetime.now(IST):%d %b %Y})",
             f"\u23F1 Stopped: {reason} | ran {int(mins // 60)}h {int(mins % 60)}m, {STATS['scans']} scans",
             f"Movers passing Stage B: min {ms} / max {STATS['movers_max']} / last {STATS['movers_last']}",
             ""]
    lines.append(f"\U0001F514 Alerts sent: {len(alerts)}")
    for t, k in alerts:
        sym, side = k.split("|")
        lines.append(f"  \u2022 {t} {sym} {side}")
    seen = sorted(STATS["seen"].items(), key=lambda kv: (-kv[1]["top"], -abs(kv[1]["chg"])))
    if seen:
        lines += ["", "\U0001F525 Most persistent movers (scans in top list):"]
        for sym, r in seen[:10]:
            lines.append(f"  \u2022 {sym} {r['side']} {r['chg']:+.1f}% | relvol {r['relvol']:.1f}x | {r['top']}/{STATS['scans']} scans")
        lines.append(f"Total distinct movers today: {len(seen)}")
    if STATS["api_warnings"] or STATS["scan_errors"]:
        lines += ["", f"\u26A0\uFE0F Upstox network warnings: {STATS['api_warnings']} | scan errors: {STATS['scan_errors']}"]
    send_telegram("\n".join(lines), dry_run)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="single scan, then exit")
    ap.add_argument("--dry-run", action="store_true", help="print instead of sending to Telegram")
    ap.add_argument("--symbols", help="comma list to restrict the universe, e.g. RELIANCE,SBIN")
    ap.add_argument("--test-telegram", action="store_true")
    ap.add_argument("--ignore-time", action="store_true", help="skip time-of-day gates (for testing)")
    a = ap.parse_args()
    a.dry_run = a.dry_run or os.environ.get("DRY_RUN", "").strip().lower() == "true"
    a.symbols = a.symbols or os.environ.get("SYMBOLS", "").strip() or None
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if a.test_telegram:
        sys.exit(0 if send_telegram("Shortlist bot: Telegram test OK", a.dry_run) else 1)

    token = os.environ.get("UPSTOX_ANALYTICS_TOKEN")
    if not token:
        sys.exit("Set UPSTOX_ANALYTICS_TOKEN")
    api = Upstox(token)
    now = datetime.now(IST)
    if now.weekday() >= 5 and not a.ignore_time:
        sys.exit("Weekend: market closed.")
    only = {s.strip().upper() for s in a.symbols.split(",")} if a.symbols else None
    ctx = prepare(api, now.date(), only)

    state_name = f"alerts_{now.date()}.json"
    sent = load_json(state_name, {})
    watch_sent = sent.get("_watch", False)
    holiday_checked = False

    while True:
        now = datetime.now(IST)
        t = now.time()
        if t >= SQUARE_OFF and not a.ignore_time:
            send_telegram(f"\u23F0 Shortlist bot stopped for today ({SQUARE_OFF:%H:%M} IST). "
                          "Square off any open intraday positions by 15:15.", a.dry_run)
            send_summary(f"reached {SQUARE_OFF:%H:%M} IST", sent, a.dry_run)
            break
        if (time.monotonic() - START_MONO) / 60 >= MAX_RUNTIME_MIN and not a.ignore_time:
            send_telegram("\u26A0\uFE0F Shortlist bot stopping early: hit the GitHub job time limit "
                          f"({MAX_RUNTIME_MIN:.0f} min). Start a new run if the market is still open.", a.dry_run)
            send_summary("runtime limit", sent, a.dry_run)
            break
        if t < dtime(9, 15) and not a.ignore_time:
            time.sleep(30)
            continue
        if not holiday_checked and (t >= dtime(9, 20) or a.ignore_time):
            if not intraday_candles(api, NIFTY_KEY, now.date()):
                send_telegram("Market looks closed today (no Nifty candles). Shortlist bot stopped.", a.dry_run)
                break
            holiday_checked = True
        if t < FIRST_ENTRY and not a.ignore_time:
            if not watch_sent and t >= dtime(9, 20):
                msg = morning_watchlist(api, ctx, now)
                if msg:
                    send_telegram(msg, a.dry_run)
                watch_sent = sent["_watch"] = True
                save_json(state_name, sent)
            time.sleep(20)
            continue
        if t < LAST_ENTRY or a.ignore_time:
            try:
                for al in scan(api, ctx, now):
                    k = f"{al['sym']}|{al['side']}"
                    if k in sent:
                        continue
                    if send_telegram(al["text"], a.dry_run):
                        sent[k] = f"{now:%H:%M}"
                        save_json(state_name, sent)
                if not ctx["ban_known"] and not sent.get("_banwarn"):
                    send_telegram("Note: could not read NSE F&O ban list. Check it manually; set "
                                  "SKIP_SYMBOLS for any stock with results/news today.", a.dry_run)
                    sent["_banwarn"] = True
                    save_json(state_name, sent)
            except SystemExit:
                raise
            except Exception as e:  # keep the loop alive on a bad scan
                log.exception("scan failed: %s", e)
                STATS["scan_errors"] += 1
        if a.once:
            break
        time.sleep(SCAN_EVERY_MIN * 60)


if __name__ == "__main__":
    main()
