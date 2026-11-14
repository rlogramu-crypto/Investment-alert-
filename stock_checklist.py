"""
stock_checklist.py - automatic buy / hold / accumulate / exit checklist for NSE stocks.
Data: yfinance (free). Alerts: Telegram.

Used by stock_screener.py. Can also be run alone on specific tickers (edit WATCHLIST).
Env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (optional; prints to console if missing)
"""
import os
import sys
import requests
import pandas as pd
import yfinance as yf

# ---- EDIT THIS (only used when you run this file alone) ---------------------
# entry   = your buy price (None if you haven't bought yet)
# is_bank = True for banks/NBFCs
# peer_pe = rough peer-average P/E (None to skip)
WATCHLIST = {
    "NESTLEIND": {"entry": None, "is_bank": False, "peer_pe": None},
}
POSITION_CAP_PCT = 10      # max % of portfolio in one stock (manual check reminder)
STOP_LOSS_PCT = 22         # exit review if price is this % below entry
ACCUMULATE_DROP = (10, 20) # add-more zone, % below entry
# ----------------------------------------------------------------------------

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
    hold = []    # hold / exit checks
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

    if q_ni is not None and len(q_ni) >= 3:
        last3 = q_ni.iloc[-3:]
        ok = last3.is_monotonic_increasing or last3.iloc[-1] >= last3.mean()
        entry.append(check("Last 2-3 quarters stable/improving", ok,
                           "profit: " + ", ".join(f"{x/1e7:.0f}cr" for x in last3)))
    else:
        entry.append(check("Last 2-3 quarters stable/improving", None, "n/a"))
    entry.append(check("One-line growth thesis written", None, "manual"))
    entry.append(check(f"Position <= {POSITION_CAP_PCT}% of portfolio; first tranche 30-50%", None, "manual"))

    # ---- 2/4. HOLD & EXIT ----
    if q_ni is not None and len(q_ni) >= 4:
        d = q_ni.diff().dropna().iloc[-3:]
        falling = int((d < 0).sum())
        hold.append(check("Profit not falling 2-3 qtrs in a row", falling < 3 if len(d) == 3 else falling < 2,
                          f"{falling} of last {len(d)} qtrs down"))
    else:
        hold.append(check("Profit not falling 2-3 qtrs in a row", None, "n/a"))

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

    hold.append(check("No governance red flags (auditor, RPTs, filings)", None, "manual"))
    hold.append(check("Mgmt commentary matches results", None, "manual"))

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

    all_fails = [c for c in entry + hold if c[1] == FAIL]
    hold_fails = [c for c in hold if c[1] == FAIL]
    if cfg.get("entry"):
        if action == "WATCH":
            action = "REVIEW / TRIM" if len(hold_fails) >= 2 else "HOLD"
    else:
        passed = sum(c[1] == PASS for c in entry)
        auto = sum(c[1] != NA for c in entry)
        action = "BUY CANDIDATE" if auto and passed / auto >= 0.8 and not hold_fails else "NOT YET"

    return {"ticker": ticker, "price_line": price_line, "action": action,
            "entry": entry, "hold": hold, "fails": all_fails}


def fmt(res):
    icon = {PASS: "✅", FAIL: "❌", NA: "📝"}
    lines = [f"*{res['ticker']}* - {res['action']}", res["price_line"], "", "Entry checks"]
    lines += [f"{icon[s]} {l} - {d}" for l, s, d in res["entry"]]
    lines += ["", "Hold / exit checks"]
    lines += [f"{icon[s]} {l} - {d}" for l, s, d in res["hold"]]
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


def main():
    out = []
    for tk, cfg in WATCHLIST.items():
        try:
            out.append(fmt(run_checks(tk, cfg)))
        except Exception as e:
            out.append(f"*{tk}* - check failed: {e}")
    send_telegram("\n\n------\n\n".join(out))


if __name__ == "__main__":
    sys.exit(main())
