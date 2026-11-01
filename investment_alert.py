"""Investment Alert: weekly Telegram report of your watchlist vs checklist levels.

Prices come from NSE's website data, with Yahoo Finance as backup.
Set these as environment variables / GitHub secrets (never paste in chats):
  TG_TOKEN     Telegram bot token from @BotFather
  TG_CHAT_ID   Your Telegram chat id
Install: pip install requests yfinance
"""
import os
import requests

TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]

# NSE symbol and your levels in rupees (from the Alerts tab)
WATCHLIST = {
    "SBIN":    {"buy": 800,  "review": 720,  "stop": 600,  "trim": 1100},
    "INFY":    {"buy": 1500, "review": 1350, "stop": 1200, "trim": None},
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json,text/html,*/*",
    "Accept-Language": "en-US,en;q=0.9",
}

def nse_prices(symbols):
    """Unofficial NSE endpoint. Needs a cookie from the home page first."""
    s = requests.Session()
    s.headers.update(HEADERS)
    s.get("https://www.nseindia.com", timeout=20)
    out = {}
    for sym in symbols:
        try:
            r = s.get(f"https://www.nseindia.com/api/quote-equity?symbol={sym}", timeout=20)
            r.raise_for_status()
            out[sym] = float(r.json()["priceInfo"]["lastPrice"])
        except Exception:
            pass
    return out

def yahoo_prices(symbols):
    import yfinance as yf
    out = {}
    for sym in symbols:
        try:
            hist = yf.Ticker(f"{sym}.NS").history(period="5d")
            if not hist.empty:
                out[sym] = float(hist["Close"].iloc[-1])
        except Exception:
            pass
    return out

def get_prices():
    syms = list(WATCHLIST)
    prices = nse_prices(syms)
    missing = [s for s in syms if s not in prices]
    if missing:
        prices.update(yahoo_prices(missing))
    return prices

def status(price, lv):
    if price <= lv["stop"]:
        return "STOP-LOSS zone: check if thesis broke"
    if price <= lv["review"]:
        return "REVIEW zone: rescore now"
    if price <= lv["buy"]:
        return "BUY zone: next tranche if thesis intact"
    if lv.get("trim") and price >= lv["trim"]:
        return "TRIM zone: check valuation"
    return "Hold, no level hit"

def main():
    prices = get_prices()
    lines = ["Investment Alert: weekly stock check"]
    for sym, lv in WATCHLIST.items():
        price = prices.get(sym)
        if price is None:
            lines.append(f"{sym}: price not found, check the symbol")
            continue
        gap = (price / lv["buy"] - 1) * 100
        lines.append(f"{sym}: Rs {price:.2f} ({gap:+.1f}% vs buy level {lv['buy']})\n  {status(price, lv)}")
    lines.append("\nRescore any stock that reported results this week.")
    requests.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        data={"chat_id": TG_CHAT_ID, "text": "\n".join(lines)},
        timeout=20,
    )

if __name__ == "__main__":
    main()
