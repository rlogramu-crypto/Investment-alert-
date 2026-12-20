"""
stock_screener.py - ONE FILE: scans ALL NSE equities, runs the buy / hold / exit checklist,
cross-checks the top stocks with Upstox data, and sends everything to Telegram.

Data: NSE (stock list + ISIN), Yahoo Finance via yfinance (financials), Upstox (shareholding + cross-check).
Env:  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, UPSTOX_ANALYTICS_TOKEN (all optional; prints if missing)
"""
import io
import json
import os
import statistics
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import requests
import yfinance as yf

# ---- EDIT THESE -------------------------------------------------------------
MIN_MARKET_CAP_CR = 2000   # skip small/illiquid stocks (Rs crore)
TOP_N = 15                 # stocks listed in the summary message
DETAIL_N = 15              # stocks that get a full checklist message
WORKERS = 2                # keep low: Yahoo blocks heavy parallel requests
MIN_DATA = 300             # need at least this many stocks fetched to rank safely
CACHE_FILE = "info_cache.json"
CACHE_DAYS = 6             # reuse stage-1 data younger than this
POSITION_CAP_PCT = 10      # max % of portfolio in one stock (manual check reminder)
STOP_LOSS_PCT = 22         # exit review if price is this % below entry
ACCUMULATE_DROP = (10, 20) # add-more zone, % below entry
MAX_PEG = 1.5              # valuation: P/E divided by profit growth %. Above this = expensive
G_SEC_YIELD_PCT = 6.5      # UPDATE: current India 10-year government bond yield (%)
# -----------------------------------------------------------------------------


# ======================= CHECKLIST (one stock) =======================
PASS, FAIL, NA = "PASS", "FAIL", "MANUAL"


def series(df, names):
    """Return a row from a yfinance statement as a float Series, oldest -> newest."""
    if df is None or df.empty:
        return None
    for n in names:
        if n in df.index:
            s = df.loc[n].dropna().astype(float)
            return s.sort_index() if len(s) else None
    return None


def cagr(s):
    if s is None or len(s) < 2 or s.iloc[0] <= 0 or s.iloc[-1] <= 0:
        return None
    years = len(s) - 1
    return (s.iloc[-1] / s.iloc[0]) ** (1 / years) - 1


def check(label, ok, detail=""):
    status = NA if ok is None else (PASS if ok else FAIL)
    return (label, status, detail)


def run_checks(ticker, cfg):
    t = yf.Ticker(ticker + ".NS")
    info = t.info or {}
    inc, bs, cf = t.income_stmt, t.balance_sheet, t.cashflow
    qinc = t.quarterly_income_stmt

    price = info.get("currentPrice") or info.get("regularMarketPrice")
    rev = series(inc, ["Total Revenue", "Operating Revenue"])
    ni = series(inc, ["Net Income", "Net Income Common Stockholders"])
    ebit = series(inc, ["EBIT", "Operating Income"])
    interest = series(inc, ["Interest Expense"])
    ocf = series(cf, ["Operating Cash Flow", "Cash Flow From Continuing Operating Activities"])
    debt = series(bs, ["Total Debt"])
    q_ni = series(qinc, ["Net Income", "Net Income Common Stockholders"])
    q_rev = series(qinc, ["Total Revenue", "Operating Revenue"])

    entry = []   # buy-entry checks
    hold = []    # hold checks: is the business still healthy?
    exits = []   # exit checks: has any exit trigger fired?
    chg = None   # % move vs your entry price (only if you own it)
    if cfg.get("entry") and price:
        chg = (price / cfg["entry"] - 1) * 100
    is_bank = cfg["is_bank"]

    # ---- 1. BUY ENTRY ----
    g = cagr(rev)
    entry.append(check("Sales growth >=10%/yr", None if g is None else g >= 0.10,
                       "n/a" if g is None else f"{g:.1%} CAGR ({len(rev)-1}y)"))
    g = cagr(ni)
    entry.append(check("Profit growth >=10%/yr", None if g is None else g >= 0.10,
                       "n/a" if g is None else f"{g:.1%} CAGR ({len(ni)-1}y)"))

    roe = info.get("returnOnEquity")
    if is_bank:
        roa = info.get("returnOnAssets")
        entry.append(check("Bank: ROA >=1%", None if roa is None else roa >= 0.01,
                           "n/a" if roa is None else f"{roa:.2%}"))
        entry.append(check("Bank: NPAs (check quarterly deck)", None, "manual"))
    else:
        entry.append(check("ROE >=15%", None if roe is None else roe >= 0.15,
                           "n/a" if roe is None else f"{roe:.1%}"))
        de = info.get("debtToEquity")  # yfinance gives percent
        cover = None
        if ebit is not None and interest is not None and abs(interest.iloc[-1]) > 0:
            cover = ebit.iloc[-1] / abs(interest.iloc[-1])
        ok = None
        if de is not None:
            ok = de / 100 < 1 or (cover is not None and cover > 3)
        detail = "n/a" if de is None else f"D/E {de/100:.2f}"
        if cover:
            detail += f", cover {cover:.1f}x"
        entry.append(check("Debt/Equity <1 or interest cover >3x", ok, detail))

    if ocf is not None and ni is not None and ni.iloc[-1] > 0:
        ratio = ocf.iloc[-1] / ni.iloc[-1]
        entry.append(check("Op. cash flow positive & ~ profit", ocf.iloc[-1] > 0 and ratio >= 0.7,
                           f"OCF/profit {ratio:.2f}"))
    else:
        entry.append(check("Op. cash flow positive & ~ profit", None, "n/a"))

    promoter = info.get("heldPercentInsiders")
    entry.append(check("Promoter holding stable, no pledging", None,
                       f"holding ~{promoter:.1%}; pledge/trend: manual (NSE shareholding)"
                       if promoter else "manual (NSE shareholding)"))

    pe = info.get("trailingPE")
    peer = cfg.get("peer_pe")
    if pe:
        pe_detail = f"P/E {pe:.1f}" + (f" vs sector {peer:.1f}" if peer else " (no peer data)")
    else:
        pe_detail = "n/a"
    entry.append(check("P/E in line with peers", None if (pe is None or not peer) else pe <= peer * 1.1,
                       pe_detail))
    entry.append(check("5-yr avg P/E comparison", None, "manual (Screener/Trendlyne)"))

    # ---- valuation: is the price too high for the growth? ----
    ni_g = cagr(ni)
    if pe and ni_g and ni_g > 0:
        peg = pe / (ni_g * 100)
        entry.append(check(f"Valuation: PEG <= {MAX_PEG}", peg <= MAX_PEG,
                           f"PEG {peg:.2f} (P/E {pe:.1f} / profit growth {ni_g:.0%})"))
    else:
        entry.append(check(f"Valuation: PEG <= {MAX_PEG}", None, "n/a (no P/E or profit growth)"))
    if pe and pe > 0:
        ey = 100 / pe
        entry.append(check("Earnings yield vs bond yield", ey >= G_SEC_YIELD_PCT * 0.6,
                           f"earnings yield {ey:.1f}% vs 10y bond {G_SEC_YIELD_PCT}% (needs >= 60% of bond)"))
    else:
        entry.append(check("Earnings yield vs bond yield", None, "n/a"))

    if q_ni is not None and len(q_ni) >= 3:
        last3 = q_ni.iloc[-3:]
        ok = last3.is_monotonic_increasing or last3.iloc[-1] >= last3.mean()
        entry.append(check("Last 2-3 quarters stable/improving", ok,
                           "profit: " + ", ".join(f"{x/1e7:.0f}cr" for x in last3)))
    else:
        entry.append(check("Last 2-3 quarters stable/improving", None, "n/a"))
    entry.append(check("One-line growth thesis written", None, "manual"))
    entry.append(check(f"Position <= {POSITION_CAP_PCT}% of portfolio; first tranche 30-50%", None, "manual"))

    # ---- 2. HOLD: is the business still healthy? (review quarterly) ----
    if q_ni is not None and len(q_ni) >= 5 and q_ni.iloc[-5] > 0:
        yoy = q_ni.iloc[-1] / q_ni.iloc[-5] - 1
        hold.append(check("Latest quarter profit up YoY", yoy > 0, f"{yoy:+.0%} vs same quarter last year"))
    else:
        hold.append(check("Latest quarter profit up YoY", None, "n/a (needs 5 quarters of data)"))

    if q_ni is not None and q_rev is not None and len(q_ni) >= 3 and len(q_rev) >= 3:
        m = (q_ni / q_rev).dropna().iloc[-3:]
        ok = not (len(m) == 3 and m.iloc[-1] < m.iloc[-2] < m.iloc[-3])
        hold.append(check("Margins not falling 2+ qtrs", ok,
                          "net margin: " + ", ".join(f"{x:.1%}" for x in m)))
    else:
        hold.append(check("Margins not falling 2+ qtrs", None, "n/a"))

    if debt is not None and ni is not None and len(debt) >= 2 and len(ni) >= 2 and debt.iloc[-2] > 0 and ni.iloc[-2] > 0:
        dg = debt.iloc[-1] / debt.iloc[-2] - 1
        ng = ni.iloc[-1] / ni.iloc[-2] - 1
        hold.append(check("Debt not rising faster than earnings", dg <= max(ng, 0),
                          f"debt {dg:+.0%} vs profit {ng:+.0%}"))
    else:
        hold.append(check("Debt not rising faster than earnings", None, "n/a"))

    hold.append(check("Mgmt commentary matches results", None, "manual (read latest earnings call)"))
    hold.append(check("Original thesis still intact", None, "manual"))

    # ---- 3. EXIT: has any exit trigger fired? ----
    if q_ni is not None and len(q_ni) >= 4:
        d = q_ni.diff().dropna().iloc[-3:]
        falling = int((d < 0).sum())
        exits.append(check("Thesis break: profit not down 3 qtrs in a row",
                           falling < 3 if len(d) == 3 else falling < 2,
                           f"{falling} of last {len(d)} qtrs down"))
    else:
        exits.append(check("Thesis break: profit not down 3 qtrs in a row", None, "n/a"))

    if debt is not None and ocf is not None and len(debt) >= 2 and len(ocf) >= 2:
        d_up = debt.iloc[-1] > debt.iloc[-2]
        o_dn = ocf.iloc[-1] < ocf.iloc[-2]
        exits.append(check("Debt rising while cash flow falling", not (d_up and o_dn),
                           f"debt {'up' if d_up else 'down'}, cash flow {'down' if o_dn else 'up'}"))
    else:
        exits.append(check("Debt rising while cash flow falling", None, "n/a"))

    if pe and peer:
        exits.append(check("Valuation not stretched (P/E <= 1.5x sector)", pe <= peer * 1.5,
                           f"P/E {pe:.1f} vs sector {peer:.1f}"))
    else:
        exits.append(check("Valuation not stretched (P/E <= 1.5x sector)", None, "n/a (no peer data)"))

    exits.append(check("No governance red flags (auditor, RPTs, filings)", None, "manual"))
    if chg is not None:
        exits.append(check(f"Stop-loss ({STOP_LOSS_PCT}% below entry)", chg > -STOP_LOSS_PCT,
                           f"{chg:+.1f}% vs your entry"))
    else:
        exits.append(check(f"Stop-loss decided ({STOP_LOSS_PCT}% below entry)", None, "manual (set before buying)"))
    exits.append(check(f"Position not above {POSITION_CAP_PCT}% of portfolio", None, "manual"))

    # ---- price vs entry: accumulate / stop-loss ----
    action = "WATCH"
    price_line = f"Price Rs {price:,.2f}" if price else "Price n/a"
    if cfg.get("entry") and price:
        chg = (price / cfg["entry"] - 1) * 100
        price_line += f" ({chg:+.1f}% vs entry {cfg['entry']})"
        if chg <= -STOP_LOSS_PCT:
            action = "STOP-LOSS REVIEW"
        elif -ACCUMULATE_DROP[1] <= chg <= -ACCUMULATE_DROP[0]:
            action = "ACCUMULATE ZONE (only if thesis intact)"

    all_fails = [c for c in entry + hold + exits if c[1] == FAIL]
    hold_fails = [c for c in hold + exits if c[1] == FAIL]
    if cfg.get("entry"):
        if action == "WATCH":
            action = "REVIEW / TRIM" if len(hold_fails) >= 2 else "HOLD"
    else:
        passed = sum(c[1] == PASS for c in entry)
        auto = sum(c[1] != NA for c in entry)
        action = "BUY CANDIDATE" if auto and passed / auto >= 0.8 and not hold_fails else "NOT YET"

    return {"ticker": ticker, "price_line": price_line, "action": action,
            "entry": entry, "hold": hold, "exit": exits, "fails": all_fails}


def fmt(res):
    icon = {PASS: "✅", FAIL: "❌", NA: "📝"}
    lines = [f"*{res['ticker']}* - {res['action']}", res["price_line"], "", "ENTRY (is it worth buying?)"]
    lines += [f"{icon[s]} {l} - {d}" for l, s, d in res["entry"]]
    lines += ["", "HOLD (is the business still healthy?)"]
    lines += [f"{icon[s]} {l} - {d}" for l, s, d in res["hold"]]
    lines += ["", "EXIT (has any sell trigger fired?)"]
    lines += [f"{icon[s]} {l} - {d}" for l, s, d in res["exit"]]
    return "\n".join(lines)


def send_telegram(text):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("TELEGRAM NOT SENT: token or chat id is blank (secret names do not match).")
        print(text)
        return False
    ok = True
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    for i in range(0, len(text), 4000):
        chunk = text[i:i + 4000]
        r = requests.post(url, data={"chat_id": chat, "text": chunk, "parse_mode": "Markdown"}, timeout=20)
        if r.status_code != 200:  # retry as plain text (Markdown can be rejected)
            r = requests.post(url, data={"chat_id": chat, "text": chunk}, timeout=20)
        if r.status_code != 200:
            print("TELEGRAM ERROR", r.status_code, r.text[:200])
            ok = False
    return ok


def send_telegram_file(path, caption=""):
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat or not os.path.exists(path):
        print("TELEGRAM FILE NOT SENT: missing secrets or file.")
        return False
    with open(path, "rb") as f:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendDocument",
                          data={"chat_id": chat, "caption": caption},
                          files={"document": f}, timeout=60)
    if r.status_code != 200:
        print("TELEGRAM FILE ERROR", r.status_code, r.text[:200])
    return r.status_code == 200


# ======================= SCREENER (all NSE stocks) =======================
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
    auto = [c for c in res["entry"] if c[1] != NA]
    passed = sum(c[1] == PASS for c in auto)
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
        return ("Promoter holding stable (Upstox)", PASS if chg > -1.0 else FAIL, detail)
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
                r["entry"].insert(idx + 1, ("Promoter pledging", NA, "manual (Screener.in / NSE)"))
                break
        if res[1] == FAIL:
            r["fails"].append(res)


UPX_BASE = "https://api.upstox.com/v2/fundamentals"
UPX_ERR = {"code": None}


def upx_get(isin, path, params=None):
    """One Upstox fundamentals call. Returns the 'data' field or None."""
    try:
        r = requests.get(f"{UPX_BASE}/{isin}/{path}", params=params,
                         headers={"Accept": "application/json", "Authorization": f"Bearer {UPSTOX_TOKEN}"},
                         timeout=20)
        time.sleep(0.3)
        if r.status_code != 200:
            UPX_ERR["code"] = r.status_code
            print(f"Upstox {path} {isin}: HTTP {r.status_code}", flush=True)
            return None
        j = r.json()
        return j.get("data") if j.get("status") == "success" else None
    except Exception as e:
        print(f"Upstox {path} {isin}: {e}", flush=True)
        return None


def upx_get_any(isin, path, params=None):
    """Try consolidated first, then standalone."""
    params = dict(params or {})
    for t in ("consolidated", "standalone"):
        params["type"] = t
        d = upx_get(isin, path, params)
        if d:
            return d
    return None


def hist_vals(items, cat):
    """Values for one category, newest first."""
    for it in items or []:
        if it.get("category") == cat:
            return [h["value"] for h in it.get("history", []) if h.get("value") is not None]
    return []


def upx_cagr(v):  # v is newest first
    if len(v) >= 2 and v[0] > 0 and v[-1] > 0:
        return (v[0] / v[-1]) ** (1 / (len(v) - 1)) - 1
    return None


def pct(x):
    try:
        return float(str(x).replace("%", "").replace(",", ""))
    except Exception:
        return None


def upstox_verify(sym, bank):
    """Run the same checks using only Upstox data. Returns a list of (label, status, detail) or None."""
    isin = ISIN_MAP.get(sym)
    if not isin or not UPSTOX_TOKEN:
        return None
    inc_y = upx_get_any(isin, "income-statement", {"time_period": "yearly"})
    inc_q = upx_get_any(isin, "income-statement", {"time_period": "quarterly"})
    cf = upx_get_any(isin, "cash-flow")
    kr = upx_get(isin, "key-ratios")
    if not any([inc_y, inc_q, cf, kr]):
        return None

    mk = check
    out = []
    rev = hist_vals((inc_y or {}).get("income_statement"), "revenue")
    npf = hist_vals((inc_y or {}).get("income_statement"), "net_profit")

    g = upx_cagr(rev)
    out.append(mk("Sales growth >=10%/yr", None if g is None else g >= 0.10,
                  "n/a" if g is None else f"{g:.1%} CAGR ({len(rev)-1}y)"))
    g = upx_cagr(npf)
    out.append(mk("Profit growth >=10%/yr", None if g is None else g >= 0.10,
                  "n/a" if g is None else f"{g:.1%} CAGR ({len(npf)-1}y)"))

    ratios = {d.get("name"): d for d in (kr or [])}
    if bank:
        roa = pct(ratios.get("ROA", {}).get("company_value"))
        out.append(mk("Bank: ROA >=1%", None if roa is None else roa >= 1.0,
                      "n/a" if roa is None else f"{roa:.2f}%"))
    else:
        roe = pct(ratios.get("ROE", {}).get("company_value"))
        out.append(mk("ROE >=15%", None if roe is None else roe >= 15.0,
                      "n/a" if roe is None else f"{roe:.1f}% (sector {ratios['ROE'].get('sector_value')})"))

    ocf = hist_vals((cf or {}).get("cash_flow"), "operating")
    if ocf and npf and npf[0] > 0:
        ratio = ocf[0] / npf[0]
        out.append(mk("Op. cash flow positive & ~ profit", ocf[0] > 0 and ratio >= 0.7, f"OCF/profit {ratio:.2f}"))
    else:
        out.append(mk("Op. cash flow positive & ~ profit", None, "n/a"))

    pe = pct(ratios.get("P/E", {}).get("company_value"))
    sec = pct(ratios.get("P/E", {}).get("sector_value"))
    if pe and sec:
        out.append(mk("P/E in line with peers", pe <= sec * 1.1, f"P/E {pe:.1f} vs Upstox sector {sec:.1f}"))
    else:
        out.append(mk("P/E in line with peers", None, "n/a"))

    q_np = hist_vals((inc_q or {}).get("income_statement"), "net_profit")    # newest first
    q_rv = hist_vals((inc_q or {}).get("income_statement"), "revenue")
    if len(q_np) >= 3:
        last3 = [q_np[2], q_np[1], q_np[0]]                                    # oldest -> newest
        ok = (last3[0] <= last3[1] <= last3[2]) or last3[2] >= sum(last3) / 3
        out.append(mk("Last 2-3 quarters stable/improving", ok,
                      "profit: " + ", ".join(f"{x:,.0f}cr" for x in last3)))
    else:
        out.append(mk("Last 2-3 quarters stable/improving", None, "n/a"))

    if len(q_np) >= 5 and q_np[4] > 0:
        yoy = q_np[0] / q_np[4] - 1
        out.append(mk("Latest quarter profit up YoY", yoy > 0, f"{yoy:+.0%} vs same quarter last year"))
    else:
        out.append(mk("Latest quarter profit up YoY", None, "n/a (needs 5 quarters)"))

    if len(q_np) >= 3 and len(q_rv) >= 3 and all(x > 0 for x in q_rv[:3]):
        m = [q_np[i] / q_rv[i] for i in range(3)]                              # newest first
        out.append(mk("Margins not falling 2+ qtrs", not (m[0] < m[1] < m[2]),
                      "net margin: " + ", ".join(f"{x:.1%}" for x in reversed(m))))
    else:
        out.append(mk("Margins not falling 2+ qtrs", None, "n/a"))

    if len(q_np) >= 4:
        seq = [q_np[3], q_np[2], q_np[1], q_np[0]]
        falling = sum(seq[i + 1] < seq[i] for i in range(3))
        out.append(mk("Thesis break: profit not down 3 qtrs in a row", falling < 3, f"{falling} of last 3 qtrs down"))
    else:
        out.append(mk("Thesis break: profit not down 3 qtrs in a row", None, "n/a"))

    if pe and sec:
        out.append(mk("Valuation not stretched (P/E <= 1.5x sector)", pe <= sec * 1.5,
                      f"P/E {pe:.1f} vs sector {sec:.1f}"))
    else:
        out.append(mk("Valuation not stretched (P/E <= 1.5x sector)", None, "n/a"))

    pc = promoter_check(sym)
    if pc:
        out.append(pc)
    return out


def upx_compare(r, upx):
    """Compare Upstox statuses with the Yahoo-based result for the same labels."""
    icon = {PASS: "✅", FAIL: "❌", NA: "📝"}
    yahoo = {c[0]: c[1] for c in r["entry"] + r["hold"] + r["exit"] if c[1] != NA}
    agree, diffs, fails, lines = 0, [], [], []
    for label, st, det in upx:
        line = f"{icon[st]} {label} - {det}"
        y = yahoo.get(label)
        if st != NA and y is not None:
            if y == st:
                agree += 1
            else:
                diffs.append(label)
                line += f"   ⚠️ Yahoo says {icon[y]}"
        if st == FAIL:
            fails.append(label)
        lines.append(line)
    return agree, diffs, fails, lines


def upstox_cross_check(top, infos):
    """After the Yahoo-based detail messages: re-run the checks on Upstox data for each top stock."""
    if not UPSTOX_TOKEN:
        print("Upstox cross-check skipped: no token.", flush=True)
        return
    confirmed, review = [], []
    for s_, n_, r in top:
        sym = r["ticker"]
        up = upstox_verify(sym, is_bank(infos.get(sym, {})))
        if not up:
            continue
        agree, diffs, fails, lines = upx_compare(r, up)
        total = agree + len(diffs)
        head = [f"*{sym}* - UPSTOX CROSS-CHECK",
                f"Yahoo and Upstox agree on {agree} of {total} comparable checks", ""]
        foot = ["", "Not on Upstox: debt / interest cover (use the Yahoo numbers above). "
                    "Pledging, governance, thesis: manual."]
        send_telegram("\n".join(head + lines + foot))
        time.sleep(1)
        r["upx_note"] = f"agree {agree}/{total}" + (f"; differs: {', '.join(diffs)}" if diffs else "") + \
                        (f"; Upstox fails: {', '.join(fails)}" if fails else "")
        if not fails and not diffs:
            confirmed.append(sym)
        else:
            why = []
            if diffs:
                why.append("sources differ on " + ", ".join(diffs))
            if fails:
                why.append("Upstox fails " + ", ".join(fails))
            review.append(f"{sym} ({'; '.join(why)})")

    if not confirmed and not review:
        msg = (f"Upstox cross-check skipped: no data returned (last HTTP status: {UPX_ERR['code']}). "
               "Check that the Upstox token is valid.")
    else:
        msg = "*Upstox cross-check summary*\n"
        msg += "✅ Confirmed (no fails, both sources agree): " + (", ".join(confirmed) or "none") + "\n"
        if review:
            msg += "⚠️ Review before buying:\n" + "\n".join("- " + x for x in review)
    send_telegram(msg)


def stage2(survivors, infos, peers):
    print(f"Stage 2: running full checklist on {len(survivors)} stocks", flush=True)
    results = []

    def work(sym):
        i = infos[sym]
        cfg = {"entry": None, "is_bank": is_bank(i), "peer_pe": peers.get(i.get("sector"))}
        for attempt in range(3):
            try:
                time.sleep(0.7)
                return run_checks(sym, cfg)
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
        send_telegram(msg)
        return  # exit cleanly so the cache is saved

    peers = sector_pe(infos)
    survivors = [s for s, i in infos.items() if passes_stage1(i)]
    print(f"{len(survivors)} passed stage 1", flush=True)

    results = stage2(survivors, infos, peers)
    ranked = []
    for r in results:
        hold_fail = [c for c in r["hold"] + r["exit"] if c[1] == FAIL]
        s, n = score(r)
        if not hold_fail and n >= 5:
            ranked.append((s, n, r))
    ranked.sort(key=lambda x: (-x[0], -x[1]))
    top = ranked[:TOP_N]
    add_promoter_checks(top)

    # 1) summary message
    lines = [f"*NSE screen* - {len(infos)} scanned, {len(survivors)} passed filters, {len(ranked)} clean",
             f"Top {len(top)} candidates (score = share of auto checks passed):", ""]
    for s, n, r in top:
        pricey = any(c[0].startswith("Valuation: PEG") and c[1] == FAIL for c in r["entry"])
        tag = " ⚠️ EXPENSIVE" if pricey else ""
        lines.append(f"*{r['ticker']}* {s:.0%} of {n} - {r['price_line']}{tag}")
        if r["fails"]:
            lines.append("   fails: " + ", ".join(c[0] for c in r["fails"]))
    lines += ["", "Detailed checklist for each stock follows, then an Upstox cross-check, then the full CSV.",
              "Still do the manual checks (pledging, governance, thesis, 5-yr P/E) before buying."]
    send_telegram("\n".join(lines))

    # 2) full checklist report for each shortlisted stock
    for s, n, r in top[:DETAIL_N]:
        send_telegram(fmt(r))
        time.sleep(1)  # avoid Telegram flood limits

    # 3) Upstox cross-check of the same top stocks
    upstox_cross_check(top[:DETAIL_N], infos)

    # 4) the full CSV (written after the cross-check so it includes the notes)
    rows = [{"symbol": r["ticker"], "score": round(s, 2), "checks_run": n, "action": r["action"],
             "price": r["price_line"], "expensive": any(c[0].startswith("Valuation: PEG") and c[1] == FAIL for c in r["entry"]), "fails": "; ".join(c[0] for c in r["fails"]),
             "upstox_cross_check": r.get("upx_note", "")} for s, n, r in ranked]
    pd.DataFrame(rows).to_csv("screener_results.csv", index=False)
    send_telegram_file("screener_results.csv",
                          f"Full list: {len(ranked)} stocks that passed the hold/exit checks")


if __name__ == "__main__":
    main()
