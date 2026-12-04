#!/usr/bin/env python3
"""Wrapper around maker.py (whose logic is never edited; see MAKER_PORT.md).

Runs maker.py --full against maker/log.jsonl, applies its NEW lines (appended) and UPD lines
(replace the line with the same id) to the log, writes maker/heartbeat.json, and with --tally
writes maker/tally.txt. Sends the one-time "maker check reached" ntfy push when the milestone is met.

  python3 -I maker/run.py [--dry-run] [--tally] [--slot SLOT]

--dry-run prints everything it would write and writes nothing.
--slot is the scheduled slot id (e.g. 2026-12-03T22:23-05:00); a slot already in the heartbeat is skipped.
"""
import datetime, hashlib, json, os, statistics, subprocess, sys, tempfile, urllib.parse, urllib.request
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
MAKER = os.path.join(HERE, "maker.py")
LOG = os.path.join(HERE, "log.jsonl")
HEARTBEAT = os.path.join(HERE, "heartbeat.json")
TALLY = os.path.join(HERE, "tally.txt")
MILESTONE = os.path.join(HERE, "milestone.json")
NY = ZoneInfo("America/New_York")
START = datetime.date(2026, 11, 22)
GOAL_FILLS, GOAL_EVENTS, GOAL_DAYS = 150, 100, 14
ERR_PREFIXES = {"403 (not circumvented):": "http_403", "HTTP ": "http_errors", "EXC ": "exceptions"}
MAX_ERR_LINES = 50


def is_order_line(ln):
    # Same filter maker.py uses to load the log.
    return ln.startswith("{") and ln.endswith("}")


def load_log():
    raw = open(LOG, encoding="utf-8").read().splitlines()
    orders = []
    for ln in raw:
        s = ln.strip()
        if is_order_line(s):
            try:
                orders.append(json.loads(s))
            except Exception:
                pass
    return raw, orders


def run_maker():
    with tempfile.TemporaryDirectory() as tmp:   # maker.py writes active_series_new.txt to its cwd
        p = subprocess.run([sys.executable, "-I", MAKER, LOG, "--full"], cwd=tmp,
                           capture_output=True, text=True, timeout=45 * 60)
    return p.returncode, p.stdout, p.stderr


def parse(stdout):
    """Split maker.py output into (pre-lines, NEW dicts+lines, UPD dicts+lines, TALLY line). None if malformed."""
    lines = stdout.splitlines()
    try:
        i_new = lines.index("NEW")
        i_upd = lines.index("UPD", i_new)
    except ValueError:
        return None
    tally = [ln for ln in lines[i_upd:] if ln.startswith("TALLY:")]
    if len(tally) != 1:
        return None
    i_tally = lines.index(tally[0], i_upd)

    def objs(seg):
        out = []
        for ln in seg:
            ln = ln.strip()
            if not ln:
                continue
            if not is_order_line(ln):
                raise ValueError("unexpected line in NEW/UPD section: " + ln[:200])
            out.append((json.loads(ln), ln))
        return out

    try:
        new, upd = objs(lines[i_new + 1:i_upd]), objs(lines[i_upd + 1:i_tally])
    except ValueError:
        return None
    return lines[:i_new], new, upd, tally[0]


def errors_from(lines):
    errs = {v: [] for v in ERR_PREFIXES.values()}
    for ln in lines:
        for pre, key in ERR_PREFIXES.items():
            if ln.startswith(pre):
                errs[key].append(ln)
                break
    return {k: {"count": len(v), "lines": v[:MAX_ERR_LINES]} for k, v in errs.items()}


def apply(raw, orders, new, upd):
    """Returns (new log text, stats). Untouched lines keep their exact bytes."""
    by_id = {o["id"]: o for o in orders}
    upd_map = {}
    for o, ln in upd:
        if o["id"] not in by_id:
            raise ValueError("UPD for unknown id " + o["id"])
        upd_map[o["id"]] = (o, ln)
    for o, _ in new:
        if o["id"] in by_id:
            raise ValueError("NEW id already in log " + o["id"])
    out = []
    for ln in raw:
        s = ln.strip()
        if is_order_line(s):
            try:
                oid = json.loads(s)["id"]
            except Exception:
                oid = None
            if oid in upd_map:
                out.append(upd_map[oid][1])
                continue
        out.append(ln)
    out += [ln for _, ln in new]
    fills = sum(1 for o, _ in upd if by_id[o["id"]]["tfill"] is None and o.get("tfill") is not None)
    settled = sum(1 for o, _ in upd if by_id[o["id"]]["st"] not in ("S", "X") and o["st"] == "S")
    closed = sum(1 for o, _ in upd if by_id[o["id"]]["st"] not in ("S", "X") and o["st"] == "X")
    stats = {
        "new_orders": len(new),
        "new_orders_no": sum(1 for o, _ in new if o["arm"] == "NO"),
        "new_orders_yes_control": sum(1 for o, _ in new if o["arm"] == "YES"),
        "updated_orders": len(upd),
        "new_fills": fills,
        "newly_settled_filled": settled,
        "newly_closed_unfilled": closed,
        "newly_settled": settled + closed,
    }
    return "\n".join(out) + "\n", stats


def merged(orders, new, upd):
    u = {o["id"]: o for o, _ in upd}
    return [u.get(o["id"], o) for o in orders] + [o for o, _ in new]


def progress(allo, today):
    ns = [o for o in allo if o["arm"] == "NO" and o["st"] == "S"]
    return len(ns), len({o["ev"] for o in ns}), (today - START).days


def tally_text(allo, tally_line, now_et):
    today = now_et.date()

    def pct(a, b):
        return f"{a}/{b} ({100 * a / b:.1f}%)" if b else f"{a}/0"

    out = [f"Maker paper test tally, {now_et:%Y-%m-%d %H:%M %Z}. Descriptive counts only, no verdict.", "",
           tally_line, ""]
    for arm, name in (("NO", "NO arm"), ("YES", "YES control")):
        a = [o for o in allo if o["arm"] == arm]
        filled = [o for o in a if o.get("tfill") is not None]
        s = [o for o in a if o["st"] == "S"]
        x = [o for o in a if o["st"] == "X"]
        waits = [(o["tfill"] - o["tpost"]) / 3600 for o in filled]
        wins = sum(1 for o in s if o["pnl0"] > 0)
        out += [f"{name}:",
                f"  fill rate, all posted:            {pct(len(filled), len(a))}",
                f"  fill rate, closed orders (S/S+X): {pct(len(s), len(s) + len(x))}",
                f"  median wait to fill:              " + (f"{statistics.median(waits):.1f} h (n={len(waits)})" if waits else "n/a"),
                f"  win rate of filled+settled:       {pct(wins, len(s))}",
                f"  unfilled, would have won:         {sum(o.get('ww', 0) for o in x)} of {len(x)} closed unfilled",
                ""]
    out.append("NO arm by series (filled and settled):")
    for label, test in (("earnings calls (EARNINGSMENTION)", lambda t: "EARNINGSMENTION" in t),
                        ("other", lambda t: "EARNINGSMENTION" not in t)):
        a = [o for o in allo if o["arm"] == "NO" and test(o["tkr"])]
        s = [o for o in a if o["st"] == "S"]
        wins = sum(1 for o in s if o["pnl0"] > 0)
        out.append(f"  {label}: posted {len(a)}, settled fills {len(s)}, wins {pct(wins, len(s))}, "
                   f"cost {sum(o['p'] / 100 for o in s):.4f}, profit0 {sum(o['pnl0'] for o in s):.4f}, "
                   f"profit1 {sum(o['pnl1'] for o in s):.4f}")
    no = [o for o in allo if o["arm"] == "NO"]
    nfill, nev, days = progress(allo, today)
    out += ["",
            f"Distinct events with a NO order:            {len({o['ev'] for o in no})}",
            f"Distinct events with a settled NO fill:     {nev}",
            f"Days since 22 Nov 2026 (ET):                {days}",
            f"Check progress: settled NO fills {nfill}/{GOAL_FILLS}, events {nev}/{GOAL_EVENTS}, days {days}/{GOAL_DAYS}",
            ""]
    return "\n".join(out)


def milestone(allo, today, dry):
    nfill, nev, days = progress(allo, today)
    reached = nfill >= GOAL_FILLS and nev >= GOAL_EVENTS and days >= GOAL_DAYS
    if not reached:
        return "not reached"
    if os.path.exists(MILESTONE) and json.load(open(MILESTONE)).get("sent"):
        return "reached, push already sent"
    if dry:
        return "reached, push NOT sent (dry run)"
    topic = os.environ.get("NTFY_TOPIC", "")
    if not topic:
        return "reached, push NOT sent (NTFY_TOPIC missing)"
    try:
        req = urllib.request.Request("https://ntfy.sh/" + urllib.parse.quote(topic, safe=""),
                                     data=b"maker check reached", method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            ok = 200 <= r.status < 300
    except Exception as e:
        return f"reached, push failed ({type(e).__name__}), will retry next run"
    if not ok:
        return "reached, push failed, will retry next run"
    json.dump({"sent": True, "sent_at": datetime.datetime.now(NY).isoformat(timespec="seconds"),
               "settled_no_fills": nfill, "events": nev, "days": days}, open(MILESTONE, "w"), indent=1)
    return "reached, push sent"


def main():
    dry = "--dry-run" in sys.argv
    do_tally = "--tally" in sys.argv
    slot = sys.argv[sys.argv.index("--slot") + 1] if "--slot" in sys.argv else ""
    hb_old = json.load(open(HEARTBEAT)) if os.path.exists(HEARTBEAT) else {}
    if slot and hb_old.get("slot") == slot:
        print(f"slot {slot} already done at {hb_old.get('last_run_et')}; skipping")
        return 0

    started = datetime.datetime.now(datetime.timezone.utc)
    raw, orders = load_log()
    rc, stdout, stderr = run_maker()
    print(stdout, end="")
    if stderr:
        print("--- maker.py stderr ---\n" + stderr, end="")
    now_et = datetime.datetime.now(NY)
    hb = {"last_run_utc": started.isoformat(timespec="seconds"),
          "last_run_et": started.astimezone(NY).isoformat(timespec="seconds"),
          "slot": slot or "manual",
          "dry_run": dry,
          "maker_py_sha256": hashlib.sha256(open(MAKER, "rb").read()).hexdigest(),
          "orders_loaded": len(orders),
          "maker_exit_code": rc}
    parsed = parse(stdout) if rc == 0 else None
    hb.update(errors_from(stdout.splitlines()))
    status = 0
    if parsed is None:
        hb["ok"] = False
        hb["problem"] = f"maker.py exit {rc}" if rc else "maker.py output did not parse"
        hb["stderr_tail"] = stderr[-2000:]
        status = 2
    else:
        pre, new, upd, tally_line = parsed
        try:
            text, stats = apply(raw, orders, new, upd)
        except ValueError as e:
            hb["ok"] = False
            hb["problem"] = str(e)
            status = 2
        else:
            hb["ok"] = True
            hb.update(stats)
            hb["script_summary"] = [ln for ln in pre if ln.startswith(("series scanned", "candidates in window"))]
            hb["tally_line"] = tally_line
            allo = merged(orders, new, upd)
            hb["orders_after"] = len(allo)
            hb["milestone"] = milestone(allo, now_et.date(), dry)
            if not dry:
                tmp = LOG + ".tmp"
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    f.write(text)
                os.replace(tmp, LOG)
            if do_tally:
                t = tally_text(allo, tally_line, now_et)
                print("\n=== tally.txt" + (" (dry run, not written)" if dry else "") + " ===\n" + t, end="")
                if not dry:
                    open(TALLY, "w", encoding="utf-8", newline="\n").write(t)
    print("\n=== heartbeat.json" + (" (dry run, not written)" if dry else "") + " ===")
    print(json.dumps(hb, indent=1))
    if not dry:
        with open(HEARTBEAT, "w", encoding="utf-8", newline="\n") as f:
            json.dump(hb, f, indent=1)
            f.write("\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
