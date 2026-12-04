"""
SMA44 Setup -> Telegram alerts (MGC, 15m). Port of your Pine indicator.

Setup:
  pip install yfinance requests pandas
  set TELEGRAM_TOKEN and TELEGRAM_CHAT_ID (see instructions), then:
  python sma44_alerts.py
"""
import os
import sys
import json
import math
import time

# ---------------- SETTINGS (same as your Pine inputs) ----------------
SYMBOL       = "MGC=F"     # Micro Gold futures on Yahoo (try "GC=F" if no data)
SMA_LEN      = 44
RISK_AMT     = 200.0       # $ risk per account
RR_A, RR_B   = 1.0, 2.0
ENT_TICKS    = 1.0         # entry offset beyond candle high/low (ticks)
SL_BUF       = 0.0         # points beyond candle for SL
MAX_WAIT     = 0           # cancel pending setup after N candles (0 = never)
POINT_VALUE  = 10.0        # $ per 1.0 point per lot (MGC = 10 oz)
MINTICK      = 0.1
NEED_SWEEP   = False
NEED_COLOR   = False
POLL_SECONDS = 60
STATE_FILE   = "sma44_state.json"

TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TG_CHAT  = os.environ.get("TELEGRAM_CHAT_ID", "")


# ---------------- helpers ----------------
def notify(msg):
    print(time.strftime("%H:%M:%S"), msg.replace("\n", " | "), flush=True)
    if not TG_TOKEN or not TG_CHAT:
        return
    try:
        import requests
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            data={"chat_id": TG_CHAT, "text": msg},
            timeout=15,
        )
    except Exception as e:
        print("Telegram error:", e)


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {"last_bar": None, "forming": None, "trades": []}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)


def fetch_bars():
    import yfinance as yf
    df = yf.Ticker(SYMBOL).history(period="7d", interval="15m", auto_adjust=False)
    df = df.dropna(subset=["Open", "High", "Low", "Close"])
    df["sma"] = df["Close"].rolling(SMA_LEN).mean()
    bars = []
    for ts, r in df.iterrows():
        bars.append({
            "t": int(ts.timestamp()),
            "o": float(r["Open"]), "h": float(r["High"]),
            "l": float(r["Low"]), "c": float(r["Close"]),
            "sma": float(r["sma"]),
        })
    return bars


def setup_dir(b, prev):
    """1 = long setup, -1 = short setup, 0 = none (same rules as Pine)."""
    mid = (b["h"] - b["l"]) / 2 + b["l"]
    long_ok = (b["c"] > b["sma"]
               and (not NEED_COLOR or b["c"] > b["o"])
               and b["h"] <= prev["h"]
               and b["c"] >= mid
               and (not NEED_SWEEP or b["l"] < prev["l"]))
    short_ok = (b["c"] < b["sma"]
                and (not NEED_COLOR or b["c"] < b["o"])
                and b["l"] >= prev["l"]
                and b["c"] <= mid
                and (not NEED_SWEEP or b["h"] > prev["h"]))
    return 1 if long_ok else -1 if short_ok else 0


def levels(d, b):
    off = ENT_TICKS * MINTICK
    entry = b["h"] + off if d == 1 else b["l"] - off
    sl = b["l"] - SL_BUF if d == 1 else b["h"] + SL_BUF
    risk = max(abs(entry - sl), MINTICK)
    rpl = risk * POINT_VALUE
    return {
        "entry": entry, "sl": sl,
        "tpA": entry + d * risk * RR_A,
        "tpB": entry + d * risk * RR_B,
        "lots": math.floor(RISK_AMT / rpl), "rpl": rpl,
    }


def can_open(state):
    # allowed only if nothing is pending and every open trade already hit 1:1
    return all(t["state"] == 2 and t["stage"] == 1 for t in state["trades"])


def lot_text(lv):
    return f"{lv['lots']} lots per account" if lv["lots"] >= 1 else f"SKIP (1 lot risks ${lv['rpl']:.0f})"


def level_text(lv):
    return (f"Entry {lv['entry']:.1f} | SL {lv['sl']:.1f}\n"
            f"TP A {lv['tpA']:.1f} | TP B {lv['tpB']:.1f}\n{lot_text(lv)}")


def name(d):
    return "LONG" if d == 1 else "SHORT"


# ---------------- trade tracking on a CLOSED candle ----------------
def track(state, b):
    for tr in list(state["trades"]):
        if b["t"] <= tr["bar"]:
            continue
        tr["age"] += 1
        d = tr["dir"]
        adv = b["l"] <= tr["sl"] if d == 1 else b["h"] >= tr["sl"]
        trig = b["h"] >= tr["entry"] if d == 1 else b["l"] <= tr["entry"]
        h1 = b["h"] >= tr["tpA"] if d == 1 else b["l"] <= tr["tpA"]
        h2 = b["h"] >= tr["tpB"] if d == 1 else b["l"] <= tr["tpB"]
        res = ""

        if tr["state"] == 1:
            if trig:
                tr["state"] = 2
                if not tr["entry_alerted"]:
                    tr["entry_alerted"] = True
                    notify(f"SMA44 {name(d)}: ENTRY triggered at {tr['entry']:.1f}")
            elif adv:
                res = "INVALID"
            elif MAX_WAIT > 0 and tr["age"] >= MAX_WAIT:
                res = "EXPIRED"

        if tr["state"] == 2 and res == "":
            if tr["stage"] == 0:
                if adv:
                    res = "SL"
                else:
                    if h1:
                        tr["stage"] = 1
                        tr["sl"] = tr["entry"]
                        notify(f"SMA44 {name(d)}: 1:1 hit, move SL to break-even ({tr['entry']:.1f})")
                    if h2:
                        res = "TP"
            else:
                if adv:
                    res = "BE"
                elif h2:
                    res = "TP"

        if res:
            state["trades"].remove(tr)
            if res in ("INVALID", "EXPIRED"):
                if not tr["inval_alerted"]:
                    notify(f"SMA44 {name(d)}: setup {res} (never triggered)")
            else:
                notify(f"SMA44 {name(d)}: trade closed - {res}")


# ---------------- one check ----------------
def run_once(state):
    bars = fetch_bars()
    if len(bars) < SMA_LEN + 3:
        print("Not enough data yet")
        return
    confirmed, cur = bars[:-1], bars[-1]

    if state["last_bar"] is None:
        state["last_bar"] = confirmed[-1]["t"]       # don't replay old history
        notify(f"SMA44 alert bot started on {SYMBOL} 15m")
    else:
        for i, b in enumerate(confirmed):
            if i == 0 or b["t"] <= state["last_bar"]:
                continue
            track(state, b)
            d = setup_dir(b, confirmed[i - 1])
            if d and can_open(state):
                lv = levels(d, b)
                state["trades"].append({
                    "dir": d, "bar": b["t"], "state": 1, "stage": 0, "age": 0,
                    "entry": lv["entry"], "sl": lv["sl"],
                    "tpA": lv["tpA"], "tpB": lv["tpB"],
                    "entry_alerted": False, "inval_alerted": False,
                })
                notify(f"SMA44 {name(d)} setup CONFIRMED - waiting for break\n{level_text(lv)}")
            state["last_bar"] = b["t"]

    # live checks on the still-forming candle (skip if market looks closed)
    if time.time() - cur["t"] < 30 * 60:
        for tr in state["trades"]:
            if tr["state"] != 1 or cur["t"] <= tr["bar"]:
                continue
            d = tr["dir"]
            trig = cur["h"] >= tr["entry"] if d == 1 else cur["l"] <= tr["entry"]
            adv = cur["l"] <= tr["sl"] if d == 1 else cur["h"] >= tr["sl"]
            if trig and not tr["entry_alerted"]:
                tr["entry_alerted"] = True
                notify(f"SMA44 {name(d)}: ENTRY level broken at {tr['entry']:.1f}")
            elif adv and not trig and not tr["inval_alerted"]:
                tr["inval_alerted"] = True
                notify(f"SMA44 {name(d)}: setup INVALID (SL side hit before entry)")

        d = setup_dir(cur, confirmed[-1])
        if d and can_open(state):
            key = [cur["t"], d]
            if state["forming"] != key:
                state["forming"] = key
                notify(f"SMA44 {name(d)} setup FORMING (candle still open)\n{level_text(levels(d, cur))}")

    save_state(state)


if __name__ == "__main__":
    if not TG_TOKEN or not TG_CHAT:
        print("Note: TELEGRAM_TOKEN / TELEGRAM_CHAT_ID not set - printing to console only.")
    st = load_state()
    if "--once" in sys.argv:          # used by GitHub Actions
        run_once(st)
        sys.exit(0)
    while True:
        try:
            run_once(st)
        except Exception as e:
            print("Error:", e)
        time.sleep(POLL_SECONDS)
