"""ETH 15-minute PAPER bot for Kalshi. It places no orders and needs no API key.

Run:   pip install requests
       python eth15_paper_bot.py
Stop:  Ctrl+C. Results are saved in paper_log.csv.
"""
import csv
import math
import os
import time
from datetime import datetime, timezone

import requests

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
COINBASE = "https://api.exchange.coinbase.com/products/{}/candles"
LOG = "paper_log.csv"
MIN_EDGE = 0.05   # required gap between our probability and price + fee
FIELDS = ["ticker", "time", "p_yes", "yes_ask", "no_ask", "call", "cost",
          "result", "pnl", "btc_move"]


def get(url, **params):
    r = requests.get(url, params=params, timeout=10)
    r.raise_for_status()
    return r.json()


def notify(text):
    # Phone alert through the free ntfy app. Skipped if no topic is set.
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    try:
        requests.post(f"https://ntfy.sh/{topic}", data=text.encode(), timeout=10)
    except requests.RequestException as e:
        print("Alert failed:", e)


def ts(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def fee(price):
    # Assumed fee for 1 contract. Check Kalshi's current fee schedule.
    return math.ceil(7 * price * (1 - price) - 1e-9) / 100


def candles(product="ETH-USD"):
    # Rows are [time, low, high, open, close, volume], newest first.
    return sorted(get(COINBASE.format(product), granularity=60))


def prob_yes(rows, open_ts, minutes_left):
    """Chance the final price ends at or above the starting reference."""
    before = [r for r in rows if r[0] == int(open_ts) - 60]
    recent = rows[-61:]
    if not before or len(recent) < 30:
        return None
    ref = sum(before[0][1:5]) / 4   # rough 60-second average
    now = recent[-1][4]
    rets = [math.log(b[4] / a[4]) for a, b in zip(recent, recent[1:])]
    vol = math.sqrt(sum(x * x for x in rets) / len(rets))  # per minute
    if vol == 0:
        return None
    z = math.log(now / ref) / (vol * math.sqrt(max(minutes_left - 2 / 3, 0.1)))
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def btc_move(open_ts):
    """BTC % change since the window began. Recorded only, not used in calls."""
    try:
        rows = candles("BTC-USD")
        before = [r for r in rows if r[0] == int(open_ts) - 60]
        if not before:
            return ""
        ref = sum(before[0][1:5]) / 4
        return round((rows[-1][4] / ref - 1) * 100, 4)
    except requests.RequestException:
        return ""


def load():
    if not os.path.exists(LOG):
        return []
    with open(LOG, newline="") as f:
        return list(csv.DictReader(f))


def save(log):
    with open(LOG, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(log)


def make_call(log):
    markets = get(f"{KALSHI}/markets", series_ticker="KXETH15M",
                  status="open")["markets"]
    now = time.time()
    for m in markets:
        left = (ts(m["close_time"]) - now) / 60
        # One decision per window, about 5 to 6 minutes after it opens.
        if not 9 <= left <= 10:
            continue
        if any(row["ticker"] == m["ticker"] for row in log):
            continue
        p = prob_yes(candles(), ts(m["open_time"]), left)
        if p is None:
            continue
        yes, no = float(m["yes_ask_dollars"]), float(m["no_ask_dollars"])
        call, cost = "SKIP", 0.0
        for side, chance, price in (("YES", p, yes), ("NO", 1 - p, no)):
            if 0 < price < 1 and chance - price - fee(price) >= MIN_EDGE:
                call, cost = side, price + fee(price)
        log.append(dict(ticker=m["ticker"],
                        time=datetime.now(timezone.utc).isoformat(),
                        p_yes=round(p, 3), yes_ask=yes, no_ask=no, call=call,
                        cost=round(cost, 2), result="", pnl="",
                        btc_move=btc_move(ts(m["open_time"]))))
        save(log)
        text = (f"{m['ticker']}: {call} (paper)  model={p:.0%}  "
                f"yes={yes:.2f} no={no:.2f}")
        print(text)
        if call != "SKIP":
            notify(text)


def score(log):
    changed = False
    for row in log:
        if row["result"]:
            continue
        result = get(f"{KALSHI}/markets/{row['ticker']}")["market"].get("result")
        if result not in ("yes", "no"):
            continue
        pnl = 0.0
        if row["call"] != "SKIP":
            won = row["call"].lower() == result
            pnl = (1 if won else 0) - float(row["cost"])
        row.update(result=result, pnl=round(pnl, 2))
        changed = True
    if changed:
        save(log)
        trades = [r for r in log if r["result"] and r["call"] != "SKIP"]
        if trades:
            wins = sum(float(r["pnl"]) > 0 for r in trades)
            total = sum(float(r["pnl"]) for r in trades)
            print(f"Paper trades: {len(trades)}  win rate: "
                  f"{wins / len(trades):.0%}  P/L per 1 contract: ${total:.2f}")


if __name__ == "__main__":
    log = load()
    print("Paper mode. Waiting for the next decision point...")
    # RUN_MINUTES stops the bot so a cloud job can save the log. 0 = forever.
    minutes = float(os.environ.get("RUN_MINUTES", 0))
    end = time.time() + minutes * 60 if minutes else math.inf
    while time.time() < end:
        try:
            make_call(log)
            score(log)
        except (requests.RequestException, KeyError, ValueError) as e:
            print("Data error, retrying:", e)
        time.sleep(20)
