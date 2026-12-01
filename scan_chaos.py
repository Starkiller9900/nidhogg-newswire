#!/usr/bin/env python3
"""nidhogg-newswire chaos scanner: read Yahoo's public "day gainers", "day losers" and
"most active" lists, and write down US stocks making very big moves. Research log only.

Read-only. No trading, no logins, no accounts, no phone pushes. Python standard library only.
Runs after poll.py and watch_prices.py in the same GitHub workflow; it never makes them fail.

    python scan_chaos.py              normal run (the script decides whether it is time)
    python scan_chaos.py --dry-run    fetch now (even outside market hours) and print the rows
                                      it would log; writes nothing

The rows go to chaos.jsonl, NOT alerts.jsonl. They are an exploratory log and are not part
of the pre-registered drop-fade test (large-cap stocks falling 8%+); don't count them there.
"""
import argparse
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG = HERE / "chaos.jsonl"
STATE = HERE / "chaos_state.json"
HEARTBEAT = HERE / "chaos_heartbeat.json"
ALERTS = HERE / "alerts.jsonl"     # read only: headlines poll.py already matched

UA = "nidhogg-research"
TIMEOUT = 20
SCREENER = "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?count=100&scrIds="
LISTS = ["day_gainers", "day_losers", "most_actives"]

EVERY = 1800            # at most once every 30 minutes
SLACK = 60              # workflow start times wobble; without this a 5-minute trigger turns 30 min into 35
MIN_PRICE = 10.0        # dollars
MIN_VOLUME = 500_000    # shares traded today so far
MIN_AVG_VOLUME = 250_000  # 3-month average daily volume
BIG_MOVE = 15.0         # percent, on any volume
VOL_MOVE = 10.0         # percent, ...
VOL_RATIO = 3.0         # ... when today's volume is at least 3x the 3-month average
REGROW = 5.0            # log a symbol again the same day only if its move grows by 5 more points
HEADLINE_HOURS = 36
KEEP_DAYS = 7
HEARTBEAT_EVERY = 3600  # while skipping, refresh the heartbeat at most once an hour
US_EXCHANGES = {"NMS", "NGM", "NCM", "NAS", "NYQ", "ASE", "PCX", "BTS", "NYS"}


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


def iso_et(dt):
    return to_eastern(dt).isoformat(timespec="seconds")


def now_utc():
    return datetime.now(timezone.utc)


def market_hours(now):
    e = to_eastern(now)
    return e.weekday() < 5 and (9, 30) <= (e.hour, e.minute) < (16, 0)


# ---------- fetching ----------

class Blocked(Exception):
    pass


def fetch_lists():
    """Return ({list_name: [quotes]}, {list_name: error}). Honest User-Agent, no cookies,
    2-4 s between requests; on a 429 wait 5 s and retry once; a 403 or second 429 stops."""
    got, failed, first, blocked = {}, {}, True, None
    for name in LISTS:
        if blocked:
            failed[name] = f"skipped: Yahoo returned HTTP {blocked} earlier this run"
            continue
        if not first:
            time.sleep(random.uniform(2, 4))
        first = False
        req = urllib.request.Request(SCREENER + name, headers={"User-Agent": UA})
        for attempt in (1, 2):
            try:
                with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                    d = json.loads(r.read())
                res = ((d.get("finance") or {}).get("result") or [None])[0]
                if not res:
                    raise RuntimeError("no result in Yahoo's answer")
                got[name] = res.get("quotes") or []
                break
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt == 1:
                    print(f"  {name}: HTTP 429, waiting 5 s and retrying once")
                    time.sleep(5)
                    continue
                if e.code in (403, 429):
                    blocked = e.code
                failed[name] = f"HTTP {e.code}"
                break
            except Exception as e:
                failed[name] = str(e) or type(e).__name__
                break
    return got, failed


# ---------- rules ----------

def qualifies(q):
    """Return the rule that fired, or None."""
    if q.get("quoteType") != "EQUITY" or q.get("market") != "us_market" or q.get("currency") not in (None, "USD"):
        return None
    if q.get("exchange") not in US_EXCHANGES:
        return None
    price, move = q.get("regularMarketPrice"), q.get("regularMarketChangePercent")
    vol, avg = q.get("regularMarketVolume") or 0, q.get("averageDailyVolume3Month") or 0
    if price is None or move is None or price <= MIN_PRICE or vol < MIN_VOLUME or avg < MIN_AVG_VOLUME:
        return None
    ratio = vol / avg if avg else 0
    if abs(move) >= BIG_MOVE:
        return f"move >= {BIG_MOVE:g}%"
    if abs(move) >= VOL_MOVE and ratio >= VOL_RATIO:
        return f"move >= {VOL_MOVE:g}% on >= {VOL_RATIO:g}x volume"
    return None


# ---------- headline match (from alerts.jsonl only: no new fetching) ----------

SUFFIX = re.compile(r"(?i)[,\s]+(inc|incorporated|corp|corporation|co|company|ltd|limited|plc|holdings?|"
                    r"group|sa|nv|ag|se|lp|llc|class [a-c]|common stock|ordinary shares|the)\.?$")


def company_core(q):
    name = (q.get("longName") or q.get("shortName") or "").strip()
    for _ in range(4):
        name = SUFFIX.sub("", name).strip(" .,")
    return name if len(name) >= 4 else ""


def recent_headlines(now):
    out = []
    if not ALERTS.exists():
        return out
    cutoff = now - timedelta(hours=HEADLINE_HOURS)
    for line in ALERTS.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
            if r.get("source") == "prices" or r.get("tier") == "error":
                continue
            if datetime.fromisoformat(r["detected"]) >= cutoff:
                out.append(r)
        except Exception:
            continue
    return out


def headline_for(q, headlines):
    core = company_core(q)
    pats = [re.compile(r"\(" + re.escape(q["symbol"]) + r"\)")]
    if core:
        pats.append(re.compile(r"(?i)\b" + re.escape(core).replace(r"\ ", r"\s+") + r"\b"))
    for r in reversed(headlines):   # newest first
        if any(p.search(r.get("title", "")) for p in pats):
            return {"title": r["title"], "source": r.get("source"), "url": r.get("url")}
    return None


# ---------- one run ----------

def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return default


def write_json(path, data):
    path.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def skip_heartbeat(now, state, status):
    """While skipping, refresh chaos_heartbeat.json at most once an hour, so a health check can
    see the scanner is alive without a commit every 5 minutes."""
    hb = load_json(HEARTBEAT, {})
    last = datetime.fromisoformat(hb["last_check"]) if hb.get("last_check") else None
    if last is None or (now - last).total_seconds() >= HEARTBEAT_EVERY - SLACK:
        hb.update({"last_check": iso_et(now), "status": status, "last_scan": state.get("last_run")})
        write_json(HEARTBEAT, hb)


def run(dry_run):
    now = now_utc()
    state = load_json(STATE, {"last_run": None, "logged": {}})
    state.setdefault("logged", {})
    if not dry_run:
        if not market_hours(now):
            print("chaos scan: market closed (scans weekdays 9:30 AM - 4:00 PM ET); nothing to do.")
            skip_heartbeat(now, state, "skipped: market closed")
            return 0
        last = datetime.fromisoformat(state["last_run"]) if state.get("last_run") else None
        if last and (now - last).total_seconds() < EVERY - SLACK:
            print(f"chaos scan: last scan {int((now - last).total_seconds() // 60)} min ago; at most every 30 min. Nothing to do.")
            skip_heartbeat(now, state, "skipped: waiting for the 30-minute interval")
            return 0

    print(f"chaos scan at {iso_et(now)}{' (dry run)' if dry_run else ''}")
    got, failed = fetch_lists()
    for name in LISTS:
        print(f"  {'ok  ' if name in got else 'FAIL'}  {name}: "
              + (f"{len(got[name])} rows" if name in got else failed[name]))

    quotes = {}   # symbol -> (quote, [lists])
    for name, qs in got.items():
        for q in qs:
            s = q.get("symbol")
            if s:
                quotes.setdefault(s, (q, []))[1].append(name)

    states = sorted({q.get("marketState") for q, _ in quotes.values() if q.get("marketState")})
    closed = not dry_run and quotes and "REGULAR" not in states
    if closed:
        print(f"chaos scan: Yahoo says the market is not in regular trading ({', '.join(states)}); "
              f"probably a holiday. Nothing logged.")

    headlines = recent_headlines(now)
    day = to_eastern(now).date().isoformat()
    rows = []
    for sym, (q, lists) in sorted(quotes.items()):
        if closed:
            break
        rule = qualifies(q)
        if not rule:
            continue
        move = q["regularMarketChangePercent"]
        key = f"{sym}|{day}"
        prev = state["logged"].get(key)
        if prev is not None and abs(move) < prev + REGROW:
            continue
        avg = q.get("averageDailyVolume3Month") or 0
        t = q.get("regularMarketTime")
        rows.append({
            "time": iso_et(now),
            "quote_time": iso_et(datetime.fromtimestamp(t, timezone.utc)) if t else None,
            "symbol": sym,
            "name": q.get("shortName") or q.get("longName"),
            "move_pct": round(move, 2),
            "price": q.get("regularMarketPrice"),
            "volume": q.get("regularMarketVolume"),
            "avg_volume_3m": avg,
            "volume_vs_normal": round(q["regularMarketVolume"] / avg, 2) if avg else None,
            "market_cap": q.get("marketCap"),
            "exchange": q.get("fullExchangeName") or q.get("exchange"),
            "lists": lists,
            "rule": rule,
            "headline": headline_for(q, headlines),
            "study": "chaos-scan (exploratory; not counted in the drop-fade test)",
        })
        state["logged"][key] = abs(move)

    rows.sort(key=lambda r: -abs(r["move_pct"]))
    for r in rows:
        h = f" | headline: {r['headline']['title'][:80]}" if r["headline"] else ""
        print(f"  {'would log' if dry_run else 'logged'}: {r['symbol']:<6} {r['move_pct']:+7.2f}%  ${r['price']:<9,.2f} "
              f"vol {r['volume_vs_normal']}x  [{', '.join(r['lists'])}] {r['rule']}{h}")

    if dry_run:
        print(f"{len(rows)} rows. Nothing written.")
        for r in rows[:5]:
            print("  ROW " + json.dumps(r, ensure_ascii=False))
        return 0

    if rows:
        with LOG.open("a", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    cutoff = (to_eastern(now) - timedelta(days=KEEP_DAYS)).date().isoformat()
    state["logged"] = {k: v for k, v in state["logged"].items() if k.split("|")[1] >= cutoff}
    state["last_run"] = iso_et(now)
    write_json(STATE, state)
    write_json(HEARTBEAT, {"last_check": iso_et(now), "status": "scanned", "last_scan": iso_et(now),
                           "lists_ok": sorted(got), "lists_failed": failed,
                           "market_state": states, "rows_logged": len(rows)})
    print(f"chaos scan done: {len(rows)} rows logged, {len(failed)} lists failed.")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="fetch now and print; write nothing")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        return run(dry_run=a.dry_run)
    except Exception as e:  # the scanner must never break the poller or the price watcher
        print(f"chaos scan failed: {type(e).__name__}: {e}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
