"""Weekly Telegram report of your watchlist vs your checklist price levels.

Uses the Upstox Analytics Token (read-only, valid 1 year) for prices.
Never paste your tokens into chats or commit them to GitHub. Set them as
environment variables (or GitHub Actions secrets):

  UPSTOX_TOKEN   Analytics Token from account.upstox.com/developer/apps
  TG_TOKEN       Telegram bot token from @BotFather
  TG_CHAT_ID     Your Telegram chat id

Install: pip install requests
Schedule: once a week, e.g. Saturday 9:00 IST (prices will be Friday's close).
"""
import os
import requests

UPSTOX_TOKEN = os.environ["UPSTOX_TOKEN"]
TG_TOKEN = os.environ["TG_TOKEN"]
TG_CHAT_ID = os.environ["TG_CHAT_ID"]

# name: ISIN (check on NSE/Screener), plus your levels in rupees
WATCHLIST = {
    "SBI":     {"isin": "INE062A01020", "buy": 800,  "review": 720,  "stop": 600,  "trim": 1100},
    "Infosys": {"isin": "INE009A01021", "buy": 1500, "review": 1350, "stop": 1200, "trim": None},
}

def get_prices():
    keys = ",".join(f"NSE_EQ|{w['isin']}" for w in WATCHLIST.values())
    r = requests.get(
        "https://api.upstox.com/v3/market-quote/ltp",
        params={"instrument_key": keys},
        headers={"Authorization": f"Bearer {UPSTOX_TOKEN}", "Accept": "application/json"},
        timeout=20,
    )
    r.raise_for_status()
    out = {}
    for item in r.json().get("data", {}).values():
        # match by ISIN contained in the instrument token, e.g. NSE_EQ|INE062A01020
        out[item.get("instrument_token", "")] = item.get("last_price")
    return out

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
    for name, lv in WATCHLIST.items():
        price = prices.get(f"NSE_EQ|{lv['isin']}")
        if price is None:
            lines.append(f"{name}: price not found, check ISIN")
            continue
        gap = (price / lv["buy"] - 1) * 100
        lines.append(f"{name}: Rs {price:.2f} ({gap:+.1f}% vs buy level {lv['buy']})\n  {status(price, lv)}")
    lines.append("\nRescore any stock that reported results this week.")
    requests.post(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        data={"chat_id": TG_CHAT_ID, "text": "\n".join(lines)},
        timeout=20,
    )

if __name__ == "__main__":
    main()
