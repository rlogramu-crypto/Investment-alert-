"""
stock_screener.py - scans ALL NSE equities, ranks buy candidates with the checklist,
then sends a summary, a full checklist message for the top 15, and the CSV to Telegram.

Put this file in the same folder as stock_checklist.py.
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
TOP_N = 15                 # stocks listed in the summary message
DETAIL_N = 15              # stocks that get a full checklist message
WORKERS = 2                # keep low: Yahoo blocks heavy parallel requests
MIN_DATA = 300             # need at least this many stocks fetched to rank safely
CACHE_FILE = "info_cache.json"
CACHE_DAYS = 6             # reuse stage-1 data younger than this
# -----------------------------------------------------------------------------

NSE_URL = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
UPSTOX_TOKEN = os.getenv("UPSTOX_ANALYTICS_TOKEN", "")
ISIN_MAP = {}   # symbol -> ISIN, filled from the NSE list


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
    if "ISIN NUMBER" in df.columns:
        ISIN_MAP.update(dict(zip(df["SYMBOL"].str.strip(), df["ISIN NUMBER"].astype(str).str.strip())))
    return df["SYMBOL"].str.strip().tolist()


def load_cache():
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE) as f:
            return json.load(f)
    return {}


def fetch_info(sym):
    for attempt in range(4):
        try:
            i = yf.Ticker(sym + ".NS").info or {}
            keep = ["marketCap", "returnOnEquity", "returnOnAssets", "debtToEquity", "revenueGrowth",
                    "earningsGrowth", "operatingCashflow", "trailingPE", "sector", "industry"]
            if not i.get("marketCap") and not i.get("trailingPE"):
                raise ValueError("empty data")
            return {k: i.get(k) for k in keep}
        except Exception:
            time.sleep(5 * (attempt + 1))  # back off when Yahoo pushes back
    return None


def stage1_data(symbols):
    cache = load_cache()
    now = time.time()
    todo = [s for s in symbols if s not in cache or now - cache[s]["ts"] > CACHE_DAYS * 86400]
    print(f"Stage 1: {len(symbols)} stocks, fetching {len(todo)} (rest cached)", flush=True)

    def work(s):
        time.sleep(0.5)
        return s, fetch_info(s)

    with ThreadPoolExecutor(WORKERS) as ex:
        for n, (s, info) in enumerate(ex.map(work, todo), 1):
            if info:
                cache[s] = {"ts": now, "info": info}
            if n % 100 == 0:  # save progress so nothing is lost
                json.dump(cache, open(CACHE_FILE, "w"))
                print(f"  {n}/{len(todo)} done, {len(cache)} cached", flush=True)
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


def promoter_check(sym):
    """Promoter trend from Upstox share-holdings API. Returns a check tuple, or None if unavailable."""
    isin = ISIN_MAP.get(sym)
    if not isin or not UPSTOX_TOKEN:
        return None
    try:
        r = requests.get(f"https://api.upstox.com/v2/fundamentals/{isin}/share-holdings",
                         headers={"Accept": "application/json", "Authorization": f"Bearer {UPSTOX_TOKEN}"},
                         timeout=20)
        if r.status_code != 200:
            print(f"Upstox share-holdings {sym}: HTTP {r.status_code}", flush=True)
            return None
        data = {d["category"]: d.get("history") or [] for d in r.json().get("data", [])}

        def newest_first(h):
            try:
                return sorted(h, key=lambda x: pd.to_datetime(x["period"], format="%b %Y"), reverse=True)
            except Exception:
                return h

        p = newest_first(data.get("promoters", []))
        if len(p) < 2:
            return None
        old = p[min(len(p) - 1, 4)]
        n = min(len(p) - 1, 4)
        chg = p[0]["value"] - old["value"]
        detail = f"promoters {p[0]['value']:.1f}% ({p[0]['period']}), {chg:+.2f}pp over {n} qtrs"
        for key, name in (("fii", "FII"), ("mutual_funds", "MF")):
            h = newest_first(data.get(key, []))
            if len(h) >= 2:
                o = h[min(len(h) - 1, 4)]
                detail += f"; {name} {h[0]['value']:.1f}% ({h[0]['value'] - o['value']:+.1f}pp)"
        return ("Promoter holding stable (Upstox)", sc.PASS if chg > -1.0 else sc.FAIL, detail)
    except Exception as e:
        print(f"Upstox share-holdings {sym}: {e}", flush=True)
        return None


def add_promoter_checks(top):
    """Replace the manual promoter line with a real check for the top stocks; pledging stays manual."""
    for s_, n_, r in top:
        res = promoter_check(r["ticker"])
        time.sleep(0.4)
        if not res:
            continue
        for idx, c in enumerate(r["entry"]):
            if c[0].startswith("Promoter holding"):
                r["entry"][idx] = res
                r["entry"].insert(idx + 1, ("Promoter pledging", sc.NA, "manual (Screener.in / NSE)"))
                break
        if res[1] == sc.FAIL:
            r["fails"].append(res)


def stage2(survivors, infos, peers):
    print(f"Stage 2: running full checklist on {len(survivors)} stocks", flush=True)
    results = []

    def work(sym):
        i = infos[sym]
        cfg = {"entry": None, "is_bank": is_bank(i), "peer_pe": peers.get(i.get("sector"))}
        for attempt in range(3):
            try:
                time.sleep(0.7)
                return sc.run_checks(sym, cfg)
            except Exception:
                time.sleep(5 * (attempt + 1))
        return None

    with ThreadPoolExecutor(WORKERS) as ex:
        for r in ex.map(work, survivors):
            if r:
                results.append(r)
    return results


def main():
    universe = load_universe()
    infos = stage1_data(universe)

    if len(infos) < MIN_DATA:
        msg = (f"NSE screen incomplete: only {len(infos)} of {len(universe)} stocks fetched "
               f"(Yahoo is rate-limiting). Progress is saved; the next run will continue.")
        print(msg)
        sc.send_telegram(msg)
        return  # exit cleanly so the cache is saved

    peers = sector_pe(infos)
    survivors = [s for s, i in infos.items() if passes_stage1(i)]
    print(f"{len(survivors)} passed stage 1", flush=True)

    results = stage2(survivors, infos, peers)
    ranked = []
    for r in results:
        hold_fail = [c for c in r["hold"] if c[1] == sc.FAIL]
        s, n = score(r)
        if not hold_fail and n >= 5:
            ranked.append((s, n, r))
    ranked.sort(key=lambda x: (-x[0], -x[1]))
    top = ranked[:TOP_N]
    add_promoter_checks(top)

    rows = [{"symbol": r["ticker"], "score": round(s, 2), "checks_run": n, "action": r["action"],
             "price": r["price_line"], "fails": "; ".join(c[0] for c in r["fails"])} for s, n, r in ranked]
    pd.DataFrame(rows).to_csv("screener_results.csv", index=False)

    # 1) summary message
    lines = [f"*NSE screen* - {len(infos)} scanned, {len(survivors)} passed filters, {len(ranked)} clean",
             f"Top {len(top)} candidates (score = share of auto checks passed):", ""]
    for s, n, r in top:
        lines.append(f"*{r['ticker']}* {s:.0%} of {n} - {r['price_line']}")
        if r["fails"]:
            lines.append("   fails: " + ", ".join(c[0] for c in r["fails"]))
    lines += ["", "Detailed checklist for each stock follows, then the full CSV.",
              "Still do the manual checks (pledging, governance, thesis, 5-yr P/E) before buying."]
    sc.send_telegram("\n".join(lines))

    # 2) full checklist report for each shortlisted stock
    for s, n, r in top[:DETAIL_N]:
        sc.send_telegram(sc.fmt(r))
        time.sleep(1)  # avoid Telegram flood limits

    # 3) the full CSV
    sc.send_telegram_file("screener_results.csv",
                          f"Full list: {len(ranked)} stocks that passed the hold/exit checks")


if __name__ == "__main__":
    main()
