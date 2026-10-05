"""Capture test: how many Nifty points do simple rules actually capture on big days?

Uses 12 months of Upstox 5-minute Nifty candles. Tests an opening-range breakout
(with and without the daily-trend filter) plus buy-all-days and sell-all-days
baselines. Results are INDEX POINTS, not option profit. A random-direction test
shows whether the breakout direction beats guessing. Education only, not financial advice.
"""
import os
import time
import urllib.parse
import datetime as dt
from zoneinfo import ZoneInfo
import numpy as np
import pandas as pd
import requests

# ---- Edit these ----
MONTHS_BACK = 12
BIG_RANGE = 150        # a "big day" has a high-to-low range of at least this many points
COST_POINTS = 5        # cost per trade in index points (about Rs 150 per lot as an option)
OR_CANDLES = 3         # opening range = first 3 candles (9:15 to 9:30)
MIN_RISK = 30          # minimum stop distance in points
LAST_ENTRY = dt.time(14, 30)
EXIT_TIME = dt.time(15, 15)
N_RANDOM = 2000
SEED = 3
# --------------------

IST = ZoneInfo("Asia/Kolkata")
TOKEN = os.environ.get("UPSTOX_TOKEN")
NIFTY = "NSE_INDEX|Nifty 50"
COLS = ["Date", "Open", "High", "Low", "Close", "Volume", "OI"]


def api(path):
    r = requests.get("https://api.upstox.com" + path, timeout=30, headers={
        "Accept": "application/json", "Authorization": f"Bearer {TOKEN}"})
    r.raise_for_status()
    return r.json()["data"]["candles"]


def q(k):
    return urllib.parse.quote(k, safe="")


def fetch_5min(start, end):
    frames, cur = [], start
    while cur <= end:
        to = min(cur + dt.timedelta(days=27), end)
        rows = api(f"/v3/historical-candle/{q(NIFTY)}/minutes/5/{to}/{cur}")
        if rows:
            frames.append(pd.DataFrame(rows, columns=COLS))
        cur = to + dt.timedelta(days=1)
        time.sleep(0.3)
    df = pd.concat(frames)
    df["Date"] = pd.to_datetime(df["Date"], utc=True).dt.tz_convert(IST)
    df = df.set_index("Date").sort_index()
    return df[~df.index.duplicated()].astype(float)


def fetch_daily(start, end):
    df = pd.DataFrame(api(f"/v2/historical-candle/{q(NIFTY)}/day/{end}/{start}"), columns=COLS)
    df["Date"] = pd.to_datetime(df["Date"], utc=True).dt.date
    return df.set_index("Date").sort_index().astype(float)


def trade(d, e, O, H, L, C, ts, dist):
    """Enter at the open of candle e, direction d (+1 long, -1 short), trailing stop."""
    entry = O[e]
    stop = entry - d * dist
    extreme = entry
    for j in range(e, len(C)):
        t_end = ts[j] + pd.Timedelta(minutes=5)
        if d > 0 and L[j] <= stop:
            return min(O[j], stop) - entry - COST_POINTS
        if d < 0 and H[j] >= stop:
            return entry - max(O[j], stop) - COST_POINTS
        extreme = max(extreme, H[j]) if d > 0 else min(extreme, L[j])
        stop = max(stop, extreme - dist) if d > 0 else min(stop, extreme + dist)
        if t_end.time() >= EXIT_TIME:
            return d * (C[j] - entry) - COST_POINTS
    return d * (C[-1] - entry) - COST_POINTS


def build_days(n5, daily):
    days = []
    for D in sorted(set(n5.index.date)):
        ni = n5[n5.index.date == D]
        prior = daily[daily.index < D]
        if len(ni) < 60 or len(prior) < 60:
            continue
        O, H, L, C = (ni[x].to_numpy() for x in ("Open", "High", "Low", "Close"))
        ts = list(ni.index)
        c = prior["Close"]
        pc, e20, e50 = float(c.iloc[-1]), float(c.ewm(span=20, adjust=False).mean().iloc[-1]), float(c.ewm(span=50, adjust=False).mean().iloc[-1])
        bias = -1 if pc < e20 and pc < e50 else (1 if pc > e20 and pc > e50 else 0)
        orh, orl = H[:OR_CANDLES].max(), L[:OR_CANDLES].min()
        dist = max(orh - orl, MIN_RISK)
        sig = None
        for k in range(OR_CANDLES, len(C) - 1):
            if (ts[k] + pd.Timedelta(minutes=5)).time() > LAST_ENTRY:
                break
            if C[k] > orh:
                sig = (1, k + 1)
                break
            if C[k] < orl:
                sig = (-1, k + 1)
                break
        day = {"date": D, "range": float(H.max() - L.min()), "bias": bias}
        day["big"] = day["range"] >= BIG_RANGE
        if sig:
            d, e = sig
            day["dir"] = d
            day["pnl_long"] = trade(1, e, O, H, L, C, ts, dist)
            day["pnl_short"] = trade(-1, e, O, H, L, C, ts, dist)
        # baselines: enter at 9:30 open, exit at 15:15 close
        e0 = OR_CANDLES
        ex = next((j for j in range(e0, len(C)) if (ts[j] + pd.Timedelta(minutes=5)).time() >= EXIT_TIME), len(C) - 1)
        day["hold_long"] = C[ex] - O[e0] - COST_POINTS
        day["hold_short"] = O[e0] - C[ex] - COST_POINTS
        days.append(day)
    return days


def stats(label, pnls, bigs, ranges_all_big, extra=""):
    p = np.array(pnls, dtype=float)
    if len(p) == 0:
        return [f"{label}: no trades."]
    big = np.array(bigs, dtype=bool)
    cum = p.cumsum()
    dd = (np.maximum.accumulate(cum) - cum).max()
    gw, gl = p[p > 0].sum(), -p[p <= 0].sum()
    pf = gw / gl if gl > 0 else float("inf")
    bavg = p[big].mean() if big.any() else 0.0
    qavg = p[~big].mean() if (~big).any() else 0.0
    cap = p[big].sum() / ranges_all_big * 100 if ranges_all_big > 0 else 0.0
    L = [label,
         f"  Trades {len(p)} | win {np.mean(p > 0) * 100:.0f}% | avg {p.mean():+.1f} pts | total {p.sum():+,.0f} pts",
         f"  Profit factor {pf:.2f} | max drawdown {dd:,.0f} pts",
         f"  Big days: {int(big.sum())} traded, avg {bavg:+.1f} pts | other days: {int((~big).sum())} traded, avg {qavg:+.1f} pts",
         f"  Captured {cap:.0f}% of the total big-day range available"]
    if extra:
        L.append("  " + extra)
    return L


def report(days):
    rng = np.random.default_rng(SEED)
    big_all = [d for d in days if d["big"]]
    big_range_sum = sum(d["range"] for d in big_all)
    out = [f"CAPTURE TEST: Nifty {days[0]['date']} to {days[-1]['date']} ({len(days)} days)",
           f"Big day = range of {BIG_RANGE}+ points: {len(big_all)} days ({len(big_all) / len(days) * 100:.0f}%), "
           f"avg range {np.mean([d['range'] for d in days]):.0f} pts, big-day avg {np.mean([d['range'] for d in big_all]) if big_all else 0:.0f} pts.",
           f"Opening range breakout, trailing stop, exit by 3:15 PM, cost {COST_POINTS} pts/trade. INDEX POINTS, not option profit.", ""]
    sigd = [d for d in days if "dir" in d]
    A = [(d["pnl_long"] if d["dir"] > 0 else d["pnl_short"], d["big"], d) for d in sigd]
    B = [x for x in A if x[2]["dir"] == x[2]["bias"]]

    def rand_p(sub):
        if not sub:
            return ""
        actual = sum(x[0] for x in sub)
        pl = np.array([x[2]["pnl_long"] for x in sub])
        ps = np.array([x[2]["pnl_short"] for x in sub])
        ch = rng.integers(0, 2, size=(N_RANDOM, len(sub)))
        tot = np.where(ch == 1, pl, ps).sum(axis=1)
        return (f"Random direction at the same entries: avg total {tot.mean():+,.0f} pts. "
                f"Chance random does as well: {(np.sum(tot >= actual) + 1) / (N_RANDOM + 1):.0%}")
    out += stats("A. Breakout, every day", [x[0] for x in A], [x[1] for x in A], big_range_sum, rand_p(A)) + [""]
    out += stats("B. Breakout only with the daily trend", [x[0] for x in B], [x[1] for x in B], big_range_sum, rand_p(B)) + [""]
    allb = [d["big"] for d in days]
    out += stats("C. Always buy 9:30 to 3:15", [d["hold_long"] for d in days], allb, big_range_sum) + [""]
    out += stats("D. Always sell 9:30 to 3:15", [d["hold_short"] for d in days], allb, big_range_sum) + [""]
    out += ["How to read: 'Captured' compares points won on big days with all the points those days offered.",
            "If breakouts do not beat random direction (chance above about 10%), there is no proven edge.",
            "Rough option translation: 1 index point is about Rs 32 per lot gross (delta 0.5, 65 units), before time decay.",
            "Not financial advice."]
    text = "\n".join(out)
    print(text)
    return text


def telegram(text):
    t, c = os.environ.get("TG_TOKEN"), os.environ.get("TG_CHAT_ID")
    if t and c:
        for i in range(0, len(text), 3800):
            requests.post(f"https://api.telegram.org/bot{t}/sendMessage",
                          data={"chat_id": c, "text": text[i:i + 3800]}, timeout=20).raise_for_status()


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("UPSTOX_TOKEN is missing.")
    end = dt.datetime.now(IST).date() - dt.timedelta(days=1)
    start = end - dt.timedelta(days=int(MONTHS_BACK * 30.5))
    n5 = fetch_5min(start, end)
    daily = fetch_daily(start - dt.timedelta(days=150), end)
    telegram(report(build_days(n5, daily)))
