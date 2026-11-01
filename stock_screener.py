"""
stock_screener.py - scans ALL NSE equities and ranks buy candidates using the checklist.

Put this file in the same folder as stock_checklist.py.
Run:  python stock_screener.py
Env:  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (optional; prints if missing)

Stage 1: fast filter on every NSE stock using one yfinance call each (cached to disk).
Stage 2: full checklist (financial statements) only on the survivors.
Sector-median P/E is computed from the whole universe and used as the peer P/E.
"""
import io
import json
import os
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict

import pandas as pd
import requests
import yfinance as yf

import stock_checklist as sc

# ---- EDIT THESE -------------------------------------------------------------
MIN_MARKET_CAP_CR = 2000   # skip small/illiquid stocks (Rs crore)
TOP_N = 15                 # how many candidates to report
WORKERS = 6                # parallel requests; lower if Yahoo rate-limits you
CACHE_FILE = "info_cache.json"
CACHE_DAYS = 6             # reuse stage-1 data younger than this
# -----------------------------------------------------------------------------

NSE_URL = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"


def load_universe():
    """All NSE EQ-series symbols. If NSE blocks the download, save the CSV as EQUITY_L.csv beside this file."""
    if os.path.exists("EQUITY_L.csv"):
        df = pd.read_csv("EQUITY_L.csv")
    else:
        r = requests.get(NSE_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
        r.raise_for_status()
        df = pd.read_csv(io.StringIO(r.text))
    df.columns = [c.strip() for c in df.columns]
    df = df[df["SERIES"].str.strip() == "EQ"]
    return df["SYMBOL"].str.strip().tolist()


def load_cache():
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE) as f:
            return json.load(f)
    return {}


def fetch_info(sym):
    for attempt in range(3):
        try:
            i = yf.Ticker(sym + ".NS").info or {}
            keep = ["marketCap", "returnOnEquity", "returnOnAssets", "debtToEquity", "revenueGrowth",
                    "earningsGrowth", "operatingCashflow", "trailingPE", "sector", "industry"]
            return {k: i.get(k) for k in keep}
        except Exception:
            time.sleep(2 * (attempt + 1))
    return None


def stage1_data(symbols):
    cache = load_cache()
    now = time.time()
    todo = [s for s in symbols if s not in cache or now - cache[s]["ts"] > CACHE_DAYS * 86400]
    print(f"Stage 1: {len(symbols)} stocks, fetching {len(todo)} (rest cached)")

    def work(s):
        time.sleep(0.2)
        return s, fetch_info(s)

    with ThreadPoolExecutor(WORKERS) as ex:
        for n, (s, info) in enumerate(ex.map(work, todo), 1):
            if info:
                cache[s] = {"ts": now, "info": info}
            if n % 200 == 0:  # save progress so a crash doesn't lose it
                json.dump(cache, open(CACHE_FILE, "w"))
    json.dump(cache, open(CACHE_FILE, "w"))
    return {s: cache[s]["info"] for s in symbols if s in cache}


def is_bank(info):
    ind = (info.get("industry") or "").lower()
    return "bank" in ind or "credit services" in ind or "mortgage" in ind


def passes_stage1(info):
    mc = info.get("marketCap")
    if not mc or mc / 1e7 < MIN_MARKET_CAP_CR:
        return False
    if (info.get("revenueGrowth") or -1) < 0.10 or (info.get("earningsGrowth") or -1) <= 0:
        return False
    pe = info.get("trailingPE")
    if not pe or pe <= 0:
        return False
    if is_bank(info):
        return (info.get("returnOnAssets") or 0) >= 0.01
    if (info.get("returnOnEquity") or 0) < 0.15:
        return False
    de = info.get("debtToEquity")
    return de is None or de < 100  # yfinance reports percent


def sector_pe(infos):
    by = defaultdict(list)
    for i in infos.values():
        pe = i.get("trailingPE")
        if i.get("sector") and pe and 0 < pe < 200:
            by[i["sector"]].append(pe)
    return {k: statistics.median(v) for k, v in by.items() if len(v) >= 5}


def score(res):
    auto = [c for c in res["entry"] if c[1] != sc.NA]
    passed = sum(c[1] == sc.PASS for c in auto)
    return passed / len(auto) if auto else 0, len(auto)


def stage2(survivors, infos, peers):
    print(f"Stage 2: running full checklist on {len(survivors)} stocks")
    results = []

    def work(sym):
        i = infos[sym]
        cfg = {"entry": None, "is_bank": is_bank(i), "peer_pe": peers.get(i.get("sector"))}
        try:
            time.sleep(0.3)
            return sc.run_checks(sym, cfg)
        except Exception:
            return None

    with ThreadPoolExecutor(WORKERS) as ex:
        for r in ex.map(work, survivors):
            if r:
                results.append(r)
    return results


def main():
    infos = stage1_data(load_universe())
    peers = sector_pe(infos)
    survivors = [s for s, i in infos.items() if passes_stage1(i)]
    print(f"{len(survivors)} passed stage 1")

    results = stage2(survivors, infos, peers)
    ranked = []
    for r in results:
        hold_fail = [c for c in r["hold"] if c[1] == sc.FAIL]
        s, n = score(r)
        if not hold_fail and n >= 5:
            ranked.append((s, n, r))
    ranked.sort(key=lambda x: (-x[0], -x[1]))
    top = ranked[:TOP_N]

    # full CSV for your own sorting
    rows = [{"symbol": r["ticker"], "score": round(s, 2), "checks_run": n, "action": r["action"],
             "price": r["price_line"], "fails": "; ".join(c[0] for c in r["fails"])} for s, n, r in ranked]
    pd.DataFrame(rows).to_csv("screener_results.csv", index=False)

    lines = [f"*NSE screen* - {len(infos)} scanned, {len(survivors)} passed filters, {len(ranked)} clean",
             "Top candidates (score = share of auto checks passed):", ""]
    for s, n, r in top:
        lines.append(f"*{r['ticker']}* {s:.0%} of {n} - {r['price_line']}")
        if r["fails"]:
            lines.append("   fails: " + ", ".join(c[0] for c in r["fails"]))
    lines += ["", "Still do the manual checks (pledging, governance, thesis, 5-yr P/E) before buying.",
              "Run stock_checklist.py with a ticker for the full detail."]
    sc.send_telegram("\n".join(lines))


if __name__ == "__main__":
    main()
