#!/usr/bin/env python3
"""nidhogg-newswire price watcher: read public Yahoo chart data for a short list of
symbols, and push big moves (and kill-line breaks) to the phone through ntfy.sh.

Read-only. No trading, no logins, no accounts. Python standard library only.
Runs after poll.py in the same GitHub workflow. It never makes the poller fail.

    python watch_prices.py              normal run (the script decides whether it is time)
    python watch_prices.py --dry-run    fetch all symbols and print the moves; send nothing, write nothing
    python watch_prices.py --test       send ONE clearly labeled fake alert; write nothing

Kill lines come from the KILL_LINES setting (a GitHub repo secret, JSON such as
{"ABC": 12.5}). Kill-line numbers are never written to this repo, the logs or the pushes.
"""
import argparse
import json
import math
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE = HERE / "prices_state.json"
HEARTBEAT = HERE / "heartbeat.json"
ALERTS = HERE / "alerts.jsonl"

UA = "nidhogg-research"
TIMEOUT = 20
CHART = "https://query1.finance.yahoo.com/v8/finance/chart/"
QUOTE_PAGE = "https://finance.yahoo.com/quote/"
NTFY_URL = "https://ntfy.sh/"

SYMBOLS = ["SPY", "QQQ", "^VIX", "NVDA", "MU", "DELL", "DE", "ASX", "EME", "NTAP",
           "USO", "TLT", "BTC-USD", "CAT", "HUBB", "WMB", "CENX", "POWL", "ECVT", "MP",
           "ES=F", "NQ=F", "^N225"]   # the last three are overnight gauges
NO_INTRADAY = {"^VIX", "BTC-USD"}    # index and crypto: daily bars only, no premarket/after-hours
ALWAYS = "BTC-USD"                    # trades around the clock: checked on every workflow run
FUTURES = ["ES=F", "NQ=F"]            # checked on every workflow run while US stock markets are closed
GAUGES = {"ES=F", "NQ=F", "^N225"}    # overnight gauges: Yahoo's live price vs its own prior settlement/close
THRESHOLDS = {"SPY": 2.0, "QQQ": 3.0, "^VIX": 15.0, "ES=F": 2.0, "NQ=F": 3.0, "^N225": 3.0}
DEFAULT_THRESHOLD = 8.0

BUSY_EVERY = 600       # weekdays 4:00 AM - 8:00 PM ET: at most once every 10 minutes
QUIET_EVERY = 3600     # otherwise: at most once an hour
SLACK = 60             # workflow start times jitter; without this a 5-minute trigger turns 10 min into 15
HEARTBEAT_EVERY = 3600
STALE_HOURS = 20       # don't push a move (or an at-risk print) from data older than this
BASELINE_MAX_DAYS = 3  # futures: never push a move measured against a baseline older than this
KEEP_DAYS = 7          # forget dedupe entries older than this


# ---------- time (same US Eastern rules as poll.py) ----------

def _nth_sunday_utc(year, month, n):
    first = datetime(year, month, 1, tzinfo=timezone.utc)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))


def to_eastern(dt):
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    u = dt.astimezone(timezone.utc)
    dst_start = _nth_sunday_utc(u.year, 3, 2) + timedelta(hours=7)
    dst_end = _nth_sunday_utc(u.year, 11, 1) + timedelta(hours=6)
    return u.astimezone(timezone(timedelta(hours=-4 if dst_start <= u < dst_end else -5)))


def et(ts):
    return to_eastern(datetime.fromtimestamp(ts, timezone.utc))


def iso_et(dt):
    return to_eastern(dt).isoformat(timespec="seconds")


def now_utc():
    return datetime.now(timezone.utc)


# ---------- fetching ----------

class Blocked(Exception):
    pass


class Yahoo:
    """One request at a time, honest User-Agent, 2-4 s between requests.
    On a 429: wait 5 s and retry once. A 403, or a second 429, stops this run's fetching."""

    def __init__(self):
        self.last = None
        self.blocked = None

    def _get(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read())

    def chart(self, symbol, query):
        if self.blocked:
            raise Blocked(f"skipped: Yahoo returned HTTP {self.blocked} earlier this run")
        if self.last is not None:
            time.sleep(random.uniform(2, 4))
        url = CHART + urllib.parse.quote(symbol, safe="") + "?" + query
        try:
            for attempt in (1, 2):
                try:
                    data = self._get(url)
                    break
                except urllib.error.HTTPError as e:
                    if e.code == 429 and attempt == 1:
                        print(f"  {symbol}: HTTP 429, waiting 5 s and retrying once")
                        time.sleep(5)
                        continue
                    if e.code in (403, 429):
                        self.blocked = e.code
                        raise Blocked(f"HTTP {e.code} from Yahoo; no more Yahoo requests this run") from None
                    raise RuntimeError(f"HTTP {e.code}") from None
                except urllib.error.URLError as e:
                    raise RuntimeError(f"network error: {e.reason}") from None
        finally:
            self.last = time.monotonic()
        result = (data.get("chart") or {}).get("result")
        if not result:
            err = (data.get("chart") or {}).get("error")
            raise RuntimeError(f"no data ({err})" if err else "no data")
        return result[0]


def bars(res):
    """[(timestamp, close)] with null closes dropped."""
    ts = res.get("timestamp") or []
    closes = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    return [(t, c) for t, c in zip(ts, closes) if c is not None]


# ---------- moves ----------

def pct(price, ref):
    return (price / ref - 1) * 100


def regular_window(intraday_meta, day):
    """(start, end) of the regular session on ET date `day`, from Yahoo's own trading
    periods (handles half days); falls back to 9:30-16:00 ET."""
    periods = []
    tp = (intraday_meta or {}).get("tradingPeriods") or {}
    for group in tp.get("regular") or []:
        periods.extend(group if isinstance(group, list) else [group])
    ctp = ((intraday_meta or {}).get("currentTradingPeriod") or {}).get("regular")
    if ctp:
        periods.append(ctp)
    for p in periods:
        if p.get("start") and et(p["start"]).date() == day:
            return p["start"], p["end"]
    off = to_eastern(datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc)).utcoffset()
    base = datetime(day.year, day.month, day.day, tzinfo=timezone(off))
    return (base + timedelta(hours=9, minutes=30)).timestamp(), (base + timedelta(hours=16)).timestamp()


def trading_day(ts):
    """CME trading day of a timestamp: sessions start at 6 PM ET the evening before."""
    return to_eastern(datetime.fromtimestamp(ts, timezone.utc) + timedelta(hours=6)).date()


def contract(symbol, now):
    """Yahoo's dated quarterly contract for ES=F / NQ=F, e.g. ESH27.CME. Rolls to the next one
    with the session of the Monday of expiry week (expiry = third Friday of H, M, U, Z)."""
    day = trading_day(now.timestamp())
    year, month = day.year, (day.month + 2) // 3 * 3
    first = date(year, month, 1)
    expiry = first + timedelta(days=(4 - first.weekday()) % 7 + 14)
    if day >= expiry - timedelta(days=4):
        year, month = (year + 1, 3) if month == 12 else (year, month + 3)
    return f"{symbol[:2]}{'HMUZ'[month // 3 - 1]}{year % 100:02d}.CME"


def may_be_closed(day):
    """Weekdays when CME stock-index futures can have no session at all: New Year's Day, Good
    Friday, Christmas. (On other US holidays they trade a short session.)"""
    if (day.month, day.day) in ((1, 1), (12, 25)):
        return True
    if day.weekday() == 0 and (day.month, day.day) in ((1, 2), (12, 26)):   # holiday fell on Sunday
        return True
    if day.weekday() == 4 and (day.month, day.day) == (12, 24):             # Christmas on Saturday
        return True
    y = day.year                                                            # Easter (Gregorian)
    a, b, c = y % 19, y // 100, y % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    k = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * k) // 451
    n = h + k - 7 * m + 114
    return day == date(y, n // 31, n % 31 + 1) - timedelta(days=2)


def futures_baseline(five_min, day):
    """(session day, bar timestamp, close): the last 5-minute close before 4:00 PM ET in the session
    before trading day `day`. On a half day that is simply the last bar before the early close."""
    sessions = {}
    for ts, c in five_min:
        sessions.setdefault(trading_day(ts), []).append((ts, c))
    prev = day - timedelta(days=1)
    while prev.weekday() >= 5 or (may_be_closed(prev) and prev not in sessions):
        prev -= timedelta(days=1)
    # 9 AM or later on the day itself: if only evening or overnight bars exist, the baseline is missing
    usable = [(ts, c) for ts, c in sessions.get(prev, []) if et(ts).date() == prev and 9 <= et(ts).hour < 16]
    if not usable:
        raise RuntimeError(f"no 5-minute baseline for the {prev.isoformat()} session; not pushing")
    return (prev, *usable[-1])


def measure_gauge(symbol, res, now):
    """Overnight gauge. ^N225: Yahoo's latest price vs Yahoo's prior close (meta.previousClose).
    ES=F / NQ=F: `res` is the dated contract's 5-day, 5-minute chart. Latest price vs the last
    5-minute close before 4:00 PM ET in the last session completed before that price. Both numbers
    come from the same contract and the same request. If that session has no usable bar this raises,
    so nothing is pushed; it never uses an older day."""
    meta = res.get("meta") or {}
    price, t = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
    yahoo_prev = meta.get("previousClose") or meta.get("chartPreviousClose")
    if not (price and t):
        raise RuntimeError("no usable price in Yahoo's data")
    if symbol in FUTURES:
        day = trading_day(t)
        base_day, bar_ts, ref = futures_baseline(bars(res), day)
        source = (f"{meta.get('symbol') or symbol} 5-min close {fmt(ref)}, "
                  f"bar starting {et(bar_ts).strftime('%a %d %b %I:%M %p')} ET")
        e = to_eastern(now)
        us_open = e.weekday() < 5 and (9, 30) <= (e.hour, e.minute) < (16, 0)
        label = "(futures)" if us_open else "overnight (futures)"
    else:
        if not yahoo_prev:
            raise RuntimeError("no usable prior close in Yahoo's data")
        ref, base_day, source = yahoo_prev, None, f"Yahoo previousClose {fmt(yahoo_prev)}"
        day = datetime.fromtimestamp(t + (meta.get("gmtoffset") or 0), timezone.utc).date()  # exchange date
        label = "overnight (Tokyo)"
    return {"live": {"price": price, "ref": ref, "move": pct(price, ref), "label": label,
                     "type": "overnight", "ts": t, "day": day.isoformat(),
                     "base_day": base_day.isoformat() if base_day else None, "source": source,
                     "ref_day": base_day.isoformat() if base_day else None},
            "close": None}


def measure(symbol, daily, intraday, now):
    """Return a dict with:
    live:  {price, ref, move, label, ts, day}  newest print vs the last regular close before it
    close: {price, ref, move, ts, day}         last completed regular session vs the one before
    """
    out = {"live": None, "close": None}
    meta = daily.get("meta") or {}
    d = bars(daily)
    if not d:
        raise RuntimeError("no daily closes")

    if symbol == "BTC-USD":
        # daily bars start at 00:00 UTC; compare the live price with the previous UTC day's close
        t = meta.get("regularMarketTime") or d[-1][0]
        price = meta.get("regularMarketPrice") or d[-1][1]
        day = datetime.fromtimestamp(t, timezone.utc).date()
        prev = [(datetime.fromtimestamp(ts, timezone.utc).date(), c) for ts, c in d
                if datetime.fromtimestamp(ts, timezone.utc).date() < day]
        if prev:
            out["live"] = {"price": price, "ref": prev[-1][1], "move": pct(price, prev[-1][1]),
                           "label": "since 00:00 UTC", "type": "regular", "ts": t, "day": day.isoformat(),
                           "ref_day": prev[-1][0].isoformat()}
        return out

    dated = [(et(ts).date(), ts, c) for ts, c in d]

    if symbol in NO_INTRADAY:   # ^VIX: latest daily value vs the previous close
        t = meta.get("regularMarketTime") or dated[-1][1]
        price = meta.get("regularMarketPrice") or dated[-1][2]
        day = et(t).date()
        prev = [(dd, c) for dd, _, c in dated if dd < day]
        if prev:
            out["live"] = {"price": price, "ref": prev[-1][1], "move": pct(price, prev[-1][1]),
                           "label": "regular", "type": "regular", "ts": t, "day": day.isoformat(),
                           "ref_day": prev[-1][0].isoformat()}
        return out

    imeta = (intraday or {}).get("meta") or {}

    # last completed regular session close vs the one before it
    done = [(dd, ts, c) for dd, ts, c in dated if regular_window(imeta, dd)[1] <= now.timestamp()]
    if len(done) >= 2:
        dd, ts, c = done[-1]
        ref = done[-2][2]
        out["close"] = {"price": c, "ref": ref, "move": pct(c, ref), "ts": regular_window(imeta, dd)[1],
                        "day": dd.isoformat(), "ref_day": done[-2][0].isoformat()}

    # newest 5-minute print (pre, regular or post) vs the last regular close before it
    ib = bars(intraday) if intraday else []
    if ib:
        t, price = ib[-1]
        day = et(t).date()
        start, end = regular_window(imeta, day)
        if t < start:
            label, prev = "premarket", [(dd, c) for dd, _, c in dated if dd < day]
        elif t < end:
            label, prev = "regular", [(dd, c) for dd, _, c in dated if dd < day]
        else:
            label, prev = "after-hours", [(dd, c) for dd, _, c in dated if dd == day]
            if not prev and meta.get("regularMarketTime") and et(meta["regularMarketTime"]).date() == day:
                prev = [(day, meta.get("regularMarketPrice"))]
        if prev and prev[-1][1]:
            out["live"] = {"price": price, "ref": prev[-1][1], "move": pct(price, prev[-1][1]),
                           "label": label, "type": label, "ts": t, "day": day.isoformat(),
                           "ref_day": prev[-1][0].isoformat()}
    return out


# ---------- alert rules ----------

def threshold(symbol):
    return THRESHOLDS.get(symbol, DEFAULT_THRESHOLD)


def move_text(symbol, move, label):
    s = f"{symbol} {move:+.1f}% {label}"
    if label in ("premarket", "after-hours"):
        s += " (thin trading)"
    return s


def day_label(iso_day):
    return datetime.fromisoformat(iso_day).strftime("%a %d %b")


def move_push(symbol, x, th, closing):
    """(title, body) for a move alert: current price, baseline price and when each was measured.
    Prices only; a kill line never appears here."""
    title = f"{symbol} {x['move']:+.1f}% (threshold {th:g}%)"
    if closing:
        now_line = f"Close: {fmt(x['price'])} (regular session {day_label(x['day'])})"
    else:
        label = x["label"].replace("(", "").replace(")", "")
        if x["label"] in ("premarket", "after-hours"):
            label += ", thin trading"
        now_line = f"Now: {fmt(x['price'])} ({label}), {et(x['ts']).strftime('%a %d %b, %H:%M')} ET"
    if x.get("ref_day"):
        base = f"close {day_label(x['ref_day'])}" + (" (UTC day)" if symbol == "BTC-USD" else "")
    else:
        base = "Yahoo's prior close"
    return title, f"{now_line}\nBaseline: {fmt(x['ref'])}, {base}"


def find_alerts(symbol, m, kill_line, now):
    """Return candidate alerts: (dedupe_type, day, steps, text, rule, ts, push_title, push_body)."""
    out = []
    th = threshold(symbol)
    fresh = lambda x: now.timestamp() - x["ts"] <= STALE_HOURS * 3600

    live, close = m.get("live"), m.get("close")
    if live and fresh(live):
        steps = math.floor(abs(live["move"]) / th)
        if steps >= 1:
            out.append((live["type"], live["day"], steps, move_text(symbol, live["move"], live["label"]),
                        f"{symbol} move >= {th:g}%", live["ts"], *move_push(symbol, live, th, False)))
    if close and fresh(close):
        steps = math.floor(abs(close["move"]) / th)
        if steps >= 1:
            out.append(("regular", close["day"], steps, move_text(symbol, close["move"], "regular close"),
                        f"{symbol} move >= {th:g}%", close["ts"], *move_push(symbol, close, th, True)))
    if kill_line is not None:
        # never put the line itself in the text, the rule name, the push or the log
        if close and close["price"] < kill_line:
            text = f"KILL LINE HIT: {symbol}"
            out.append(("kill", close["day"], 1, text,
                        "kill line: regular close below line", close["ts"], "Nidhogg prices", text))
        if live and live["label"] in ("premarket", "after-hours") and fresh(live) and live["price"] < kill_line:
            text = f"watch: kill line at risk: {symbol}"
            out.append(("kill-risk", live["day"], 1, text,
                        "kill line: extended-hours print below line", live["ts"], "Nidhogg prices", text))
    return out


# ---------- files and push ----------

def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return default


def write_json(path, data):
    path.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def push(topic, title, body, link=""):
    headers = {"User-Agent": UA, "Title": title.encode("ascii", "ignore").decode()[:80]}
    if link:
        headers["Click"] = link
    req = urllib.request.Request(NTFY_URL + urllib.parse.quote(topic, safe=""),
                                 data=body.encode("utf-8"), headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        r.read()


def load_kill_lines():
    raw = os.environ.get("KILL_LINES", "").strip()
    if not raw:
        print("KILL_LINES is not set; kill-line checks skipped.")
        return {}
    try:
        d = json.loads(raw)
        return {str(k).upper(): float(v) for k, v in d.items()}
    except Exception:
        print("KILL_LINES is not valid JSON of symbol: number; kill-line checks skipped.")  # never echo it
        return {}


# ---------- one run ----------

def is_night(now):
    """US stock markets closed but futures trading: Sunday from 6 PM ET, and weekdays
    8 PM to 4 AM ET (Monday to Thursday evenings, through Friday 4 AM)."""
    e = to_eastern(now)
    wd = e.weekday()   # Monday = 0, Sunday = 6
    return (wd == 6 and e.hour >= 18) or (wd <= 3 and e.hour >= 20) or (wd <= 4 and e.hour < 4)


def is_busy(now):
    e = to_eastern(now)
    return e.weekday() < 5 and 4 <= e.hour < 20


def fmt(x):
    return f"{x:,.2f}" if x is not None else "-"


def run(dry_run):
    now = now_utc()
    state = load_json(STATE, {"last_run": None, "alerts": {}})
    state.setdefault("alerts", {})
    before = json.dumps(state, sort_keys=True)

    every = BUSY_EVERY if is_busy(now) else QUIET_EVERY
    last = datetime.fromisoformat(state["last_run"]) if state.get("last_run") else None
    full = dry_run or last is None or (now - last).total_seconds() >= every - SLACK
    symbols = SYMBOLS if full else [ALWAYS] + (FUTURES if is_night(now) else [])
    print(f"price watcher at {iso_et(now)}: "
          + ("all symbols" if full else f"{', '.join(symbols)} only (full check at most every {every // 60} min)")
          + (" (dry run)" if dry_run else ""))

    kill = load_kill_lines()
    yahoo = Yahoo()
    fetched, failed, results = [], [], {}
    for sym in symbols:
        try:
            if sym in GAUGES:
                if sym in FUTURES:   # dated contract; live price and baseline from this one request
                    res = yahoo.chart(contract(sym, now), "range=5d&interval=5m&includePrePost=true")
                else:
                    res = yahoo.chart(sym, "range=1d&interval=5m&includePrePost=true")
                results[sym] = measure_gauge(sym, res, now)
                fetched.append(sym)
                continue
            daily = yahoo.chart(sym, "range=5d&interval=1d")
            intraday = None
            if sym not in NO_INTRADAY:
                intraday = yahoo.chart(sym, "range=1d&interval=5m&includePrePost=true")
            results[sym] = measure(sym, daily, intraday, now)
            fetched.append(sym)
        except Exception as e:
            failed.append(sym)
            print(f"  FAIL  {sym}: {e}")

    # table of moves
    print(f"  {'symbol':<8} {'last':>11} {'session':<20} {'move':>7} {'vs close':>11}   {'regular close move':<26}")
    for sym in symbols:
        m = results.get(sym)
        if m is None:
            continue
        lv, cl = m["live"], m["close"]
        cl_txt = f"{cl['move']:+.2f}% ({cl['day']})" if cl else "-"
        if lv:
            print(f"  {sym:<8} {fmt(lv['price']):>11} {lv['label']:<20} {lv['move']:>+6.2f}% {fmt(lv['ref']):>11}   {cl_txt}")
        else:
            print(f"  {sym:<8} {'-':>11} {'-':<20} {'-':>7} {'-':>11}   {cl_txt}")

    for sym in symbols:
        lv = (results.get(sym) or {}).get("live")
        if sym in GAUGES and lv:
            print(f"  baseline {sym}: {lv['source']}")

    # alerts with dedupe: one push per symbol per type per trading day, again only if the move
    # has grown by another full threshold step
    to_send = []
    for sym, m in results.items():
        for typ, day, steps, text, rule, ts, p_title, p_body in find_alerts(sym, m, kill.get(sym.upper()), now):
            key = f"{sym}|{typ}|{day}"
            if steps > state["alerts"].get(key, {}).get("steps", 0):
                base_day = (m.get("live") or {}).get("base_day")
                if sym in FUTURES and base_day:
                    age = (to_eastern(now).date() - datetime.fromisoformat(base_day).date()).days
                    if age > BASELINE_MAX_DAYS:
                        print(f"  baseline stale: {sym} baseline is from {base_day} ({age} days old); "
                              f"not pushing '{text}'")
                        continue
                state["alerts"][key] = {"steps": steps, "day": day}
                to_send.append((sym, text, rule, ts, p_title, p_body))

    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if dry_run:
        for sym, text, rule, ts, p_title, p_body in to_send:
            print(f"  would push: {text}")
            print(f"    push title: {p_title}")
            print("    push body:  " + p_body.replace("\n", "\n                "))
        print(f"{len(fetched)} fetched, {len(failed)} failed{': ' + ', '.join(failed) if failed else ''}. "
              f"{len(to_send)} alerts. Nothing sent, nothing written.")
        return 0

    if to_send and not topic:
        print("WARNING: NTFY_TOPIC is not set, so price alerts are logged but not pushed.")
    records = []
    for sym, text, rule, ts, p_title, p_body in to_send:
        print(f"  ALERT {text}")
        link = QUOTE_PAGE + urllib.parse.quote(sym, safe="")
        if topic:
            try:
                push(topic, p_title, p_body, link)
            except Exception as e:
                print(f"  push failed: {e}")
        records.append({"item_time": iso_et(datetime.fromtimestamp(ts, timezone.utc)), "detected": iso_et(now),
                        "tier": 1, "source": "prices", "title": text, "url": link, "match": rule})
    if records:
        with ALERTS.open("a", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")

    cutoff = (to_eastern(now) - timedelta(days=KEEP_DAYS)).date().isoformat()
    state["alerts"] = {k: v for k, v in state["alerts"].items() if v.get("day", "") >= cutoff}
    if full:
        state["last_run"] = iso_et(now)
    if json.dumps(state, sort_keys=True) != before:
        write_json(STATE, state)

    if full:
        hb = load_json(HEARTBEAT, {})
        hb_last = datetime.fromisoformat(hb["last_price_run"]) if hb.get("last_price_run") else None
        if hb_last is None or (now - hb_last).total_seconds() >= HEARTBEAT_EVERY - SLACK:
            write_json(HEARTBEAT, {"last_price_run": iso_et(now), "symbols_fetched": fetched,
                                   "symbols_failed": failed})
    print(f"price watcher done: {len(fetched)} fetched, {len(failed)} failed, {len(to_send)} alerts.")
    return 0


def test_mode():
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        print("NTFY_TOPIC is not set, so no test push was sent.")
        return 1
    fake = move_text("SPY", -2.3, "premarket")
    now = now_utc()
    title, body = move_push("SPY", {"move": -2.3, "price": 97.70, "ref": 100.00, "label": "premarket",
                                    "ts": now.timestamp(),
                                    "ref_day": (to_eastern(now) - timedelta(days=1)).date().isoformat()},
                            threshold("SPY"), False)
    push(topic, "TEST: " + title, "TEST: fake alert, not a real move.\n" + body, QUOTE_PAGE + "SPY")
    print(f"Sent ONE test push (fake alert: {fake}). Nothing written.")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="fetch all symbols and print; send nothing, write nothing")
    g.add_argument("--test", action="store_true", help="send ONE clearly labeled fake alert; write nothing")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        return test_mode() if a.test else run(dry_run=a.dry_run)
    except Exception as e:  # the price watcher must never break the news poller
        print(f"price watcher failed: {type(e).__name__}: {e}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
