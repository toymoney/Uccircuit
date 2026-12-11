import os, sys, time, subprocess
from datetime import datetime
from pathlib import Path
import requests
from .config import IST

SIM = os.getenv("RADAR_SIM") == "1"   # offline simulation: no waiting, no network side-effects


def now_ist():
    return datetime.now(IST)


def today_str():
    return now_ist().strftime("%Y-%m-%d")


def at(hms, base=None):
    base = base or now_ist()
    p = [int(x) for x in hms.split(":")]
    while len(p) < 3:
        p.append(0)
    return base.replace(hour=p[0], minute=p[1], second=p[2], microsecond=0)


def past(hms):
    return now_ist() >= at(hms)


def wait_until(hms):
    if SIM:
        return
    t = at(hms)
    while True:
        rem = (t - now_ist()).total_seconds()
        if rem <= 0:
            return
        time.sleep(min(15, rem))


def day_dir(date=None):
    p = Path("data") / (date or today_str())
    p.mkdir(parents=True, exist_ok=True)
    return p


def log(msg):
    print(f"[{now_ist().strftime('%H:%M:%S')}] {msg}", flush=True)


def tg(text):
    """Telegram is the only status channel. Always echoes to the console too."""
    print("\n" + text + "\n", flush=True)
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if SIM or not token or not chat:
        return
    for i in range(0, len(text), 3800):
        try:
            r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                              json={"chat_id": chat, "text": text[i:i + 3800]}, timeout=15)
            if r.status_code != 200:
                print("telegram error", r.status_code, r.text[:200], flush=True)
        except Exception as e:
            print("telegram error", e, flush=True)


def tg_doc(path, caption=""):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if SIM or not token or not chat or not Path(path).exists():
        return
    try:
        with open(path, "rb") as f:
            requests.post(f"https://api.telegram.org/bot{token}/sendDocument",
                          data={"chat_id": chat, "caption": caption[:900]},
                          files={"document": f}, timeout=60)
    except Exception as e:
        print("telegram doc error", e, flush=True)


def git_sync(msg):
    """Commit + push everything under data/. Only runs inside GitHub Actions."""
    if os.getenv("GITHUB_ACTIONS", "").lower() != "true":
        return
    run = lambda *a: subprocess.run(a, capture_output=True, text=True)
    run("git", "config", "user.name", "github-actions[bot]")
    run("git", "config", "user.email", "github-actions[bot]@users.noreply.github.com")
    run("git", "add", "data")
    if run("git", "diff", "--staged", "--quiet").returncode == 0:
        return
    run("git", "commit", "-m", msg)
    for _ in range(3):
        run("git", "pull", "--rebase", "--autostash")
        if run("git", "push").returncode == 0:
            return
        time.sleep(3)
    print("git push failed after retries", flush=True)
