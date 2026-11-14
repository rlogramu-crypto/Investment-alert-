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
        if r.status_code != 200:  # retry as plain text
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
