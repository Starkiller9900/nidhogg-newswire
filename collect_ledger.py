#!/usr/bin/env python3
"""nidhogg-newswire ledger collector: append raw news-ledger rows every 4 hours. Log only, no pushes.

See LEDGER_COLLECT.md. Rows go to ledger_raw/YYYY-MM-DD.jsonl (ET date of the run) with exactly the fields
type, time_et, source, title, url, extra. ledger_raw/heartbeat.json has per-source status and row counts.
Every run also rebuilds ledger_raw/digest-YYYY-MM-DD.md, a compact summary of the day for the daily Claude run.
A failed source never stops the others; a 403/429 is recorded, never worked around.

    python3 -I collect_ledger.py                 append rows, update state and heartbeat
    python3 -I collect_ledger.py --dry-run       fetch and print; write nothing
    python3 -I collect_ledger.py --out DIR       write to DIR instead of ledger_raw/ (testing)
    python3 -I collect_ledger.py --slot SLOT     scheduled slot id; a slot already in the heartbeat is skipped
    python3 -I collect_ledger.py --digest-only YYYY-MM-DD   rebuild that day's digest from its raw file; fetch nothing
"""
import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))   # python -I leaves the script's folder off sys.path
import poll           # noqa: E402  reuse the poller's polite fetcher and feed parsers
import watch_prices   # noqa: E402  reuse the price watcher's Yahoo fetcher

UA = "nidhogg-research"
CONTACT_UA = "nidhogg-research belmontnexussystems@gmail.com"   # sec.gov and bls.gov ask for a contact
TITLE_MAX = 200
EXTRA_TEXT_MAX = 200
MAX_DAY_BYTES = 300_000
DROPPABLE = {"FR public inspection"}   # the only rows the size cap may drop
DIGEST_TARGET = 15_000
DIGEST_FILINGS_MAX = 40
# Digest filing watch list: tickers, plus name patterns for filings that come without a ticker.
WATCH_TICKERS = {"DELL", "DE", "NVDA", "MU", "ASX", "EME", "NTAP", "ADI", "CAT", "HUBB", "WMB", "CENX"}
WATCH_NAMES = re.compile(r"\b(dell|deere|nvidia|micron|ase technology|emcor|netapp|analog devices|caterpillar|"
                         r"hubbell|williams companies|century aluminum)\b", re.I)
KEY_ITEMS = {"1.01", "1.02", "2.02", "2.05", "5.02", "8.01"}
PI_WORDS = re.compile(r"\b(tariffs?|exports?|sanctions?|critical minerals?|semiconductors?|energy|trade)\b", re.I)
MIN_LOOKBACK = timedelta(hours=4)
MAX_LOOKBACK = timedelta(hours=24)
OVERLAP = timedelta(minutes=30)
SEEN_DAYS = 3
DUE_HOURS = 48
SEC_PAGES = 5

TAPE = ["SPY", "QQQ", "^VIX", "NVDA", "MU", "DELL", "USO", "TLT", "BTC-USD"]
SEC_URL = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=8-K&count=100&start={}&output=atom"
SEC_TICKERS = "https://www.sec.gov/files/company_tickers.json"
FR_PRES = ("https://www.federalregister.gov/api/v1/documents.json?per_page=20&order=newest"
           "&conditions[type][]=PRESDOCU" + "".join(f"&fields[]={f}" for f in (
               "document_number", "title", "html_url", "publication_date", "subtype", "signing_date",
               "executive_order_number", "presidential_document_number")))
FR_PI = "https://www.federalregister.gov/api/v1/public-inspection-documents/current.json"
FED_RSS = "https://www.federalreserve.gov/feeds/press_all.xml"
BLS_ICS = "https://www.bls.gov/schedule/news_release/bls.ics"
BEA_ICS = "https://www.bea.gov/news/schedule/ics/online-calendar-subscription.ics"
NWS_URL = "https://api.weather.gov/alerts/active?status=actual&message_type=alert&severity=Severe,Extreme"

# Write order: when the day's file nears the size cap, sources later in this list lose rows first.
ORDER = ["TAPE", "BLS calendar", "BEA calendar", "Fed press releases", "FR presidential", "SEC 8-K",
         "BBC Business", "NYT Business", "FAA", "NWS", "FR public inspection"]


def clip(text, n):
    text = " ".join(unescape(str(text or "")).split())
    return text if len(text) <= n else text[:n - 1] + "…"


def row(typ, when, source, title, url, extra):
    return {"type": typ, "time_et": poll.iso_et(when) if when else None, "source": source,
            "title": clip(title, TITLE_MAX), "url": url or "", "extra": extra}


# ---------- sources: each returns [(dedupe key or None, row)] ----------

def tape(yahoo, since, now):
    out, failed = [], []
    for sym in TAPE:
        try:
            res = yahoo.chart(sym, "range=5d&interval=1d")
        except watch_prices.Blocked:
            raise
        except Exception as e:
            failed.append(f"{sym}: {e}")
            continue
        meta, d = res.get("meta") or {}, watch_prices.bars(res)
        if not d:
            failed.append(f"{sym}: no daily closes")
            continue
        t = meta.get("regularMarketTime") or d[-1][0]
        price = meta.get("regularMarketPrice") or d[-1][1]
        if sym == "BTC-USD":   # daily bars start 00:00 UTC
            day = datetime.fromtimestamp(t, timezone.utc).date()
            prev = [c for ts, c in d if datetime.fromtimestamp(ts, timezone.utc).date() < day]
            basis = "previous UTC daily close"
        else:
            day = watch_prices.et(t).date()
            prev = [c for ts, c in d if watch_prices.et(ts).date() < day]
            basis = "previous regular close"
        if not prev:
            failed.append(f"{sym}: no previous close")
            continue
        chg = watch_prices.pct(price, prev[-1])
        when = datetime.fromtimestamp(t, timezone.utc)
        out.append((None, row("TAPE", when, "Yahoo", f"{sym} {price:,.2f} ({chg:+.2f}% vs {basis})",
                              watch_prices.QUOTE_PAGE + sym,
                              {"symbol": sym, "price": round(price, 4), "prev_close": round(prev[-1], 4),
                               "pct_change": round(chg, 3), "basis": basis})))
    if failed and not out:
        raise RuntimeError("; ".join(failed))
    return out, ({"failed": failed} if failed else {})


SEC_TITLE = re.compile(r"^(\S+)\s*-\s*(.*?)\s*\((\d{10})\)\s*\((\w+)\)")


def sec_filings(f, since, now):
    items, seen, pages = [], set(), 0
    for p in range(SEC_PAGES):
        got = poll.parse_sec(f.request(SEC_URL.format(p * 100), ua=CONTACT_UA))
        pages += 1
        items += [i for i in got if i["id"] not in seen]
        seen |= {i["id"] for i in got}
        if len(got) < 100 or min(i["ts"] for i in got) < since:
            break
    items = [i for i in items if i["ts"] >= since]
    note = {"pages": pages}
    tickers = {}
    if items:
        try:
            raw = json.loads(f.request(SEC_TICKERS, ua=CONTACT_UA))
            for v in raw.values():
                tickers.setdefault(int(v["cik_str"]), v["ticker"])
            note["ticker_map"] = "OK"
        except Exception as e:
            note["ticker_map"] = str(e)
    out = []
    for i in items:
        m = SEC_TITLE.match(i["title"])
        form, company, cik = (m.group(1), m.group(2), m.group(3)) if m else ("8-K", i["text"], None)
        ticker = tickers.get(int(cik)) if cik else None
        title = f"{form} {company}" + (f" ({ticker})" if ticker else "") + \
                (f" Items {', '.join(i['items'])}" if i["items"] else "")
        out.append((i["id"], row("FILING", i["ts"], "SEC 8-K", title, i["url"],
                                 {"company": company, "ticker": ticker, "cik": cik, "form": form,
                                  "items": i["items"], "accession": i["id"].split(":", 1)[1]})))
    return out, note


def fr_presidential(f, since, now):
    out = []
    since_day = poll.to_eastern(since).date().isoformat()
    for r in json.loads(f.request(FR_PRES)).get("results", []):
        if (r.get("publication_date") or "") < since_day:
            continue
        extra = {k: r.get(k) for k in ("document_number", "subtype", "signing_date", "publication_date",
                                        "executive_order_number", "presidential_document_number") if r.get(k)}
        out.append(("fr:" + r.get("document_number", ""),
                    row("POLICY", poll.eastern_midnight(r["publication_date"]), "Federal Register",
                        r.get("title"), r.get("html_url"), extra)))
    return out, {}


def fr_public_inspection(f, since, now):
    out = []
    for r in json.loads(f.request(FR_PI)).get("results", []):
        try:
            filed = datetime.fromisoformat(r["filed_at"])
        except Exception:
            filed = None
        if filed is not None and filed < since:
            continue
        out.append(("pi:" + r.get("document_number", ""),
                    row("POLICY", filed, "FR public inspection", r.get("title"), r.get("html_url"),
                        {"document_number": r.get("document_number"), "doc_type": r.get("type"),
                         "agencies": (r.get("agency_names") or [])[:3], "filing_type": r.get("filing_type"),
                         "publication_date": r.get("publication_date")})))
    return out, {}


def rss_items(raw):
    for it in ET.fromstring(raw).iter("item"):
        pub = it.findtext("pubDate")
        yield it, (parsedate_to_datetime(pub) if pub else None)


def fed(f, since, now):
    out = []
    for it, ts in rss_items(f.request(FED_RSS)):
        if ts is None or ts < since:
            continue
        link = (it.findtext("link") or "").strip()
        out.append(("fed:" + ((it.findtext("guid") or "").strip() or link),
                    row("DATA", ts, "Federal Reserve", it.findtext("title"), link,
                        {"category": (it.findtext("category") or "").strip()})))
    return out, {}


def news(url, source):
    def job(f, since, now):
        out = []
        for i in poll.parse_rss(f.request(url), source):   # pubDate is GMT; time_et converts it
            if i["ts"] < since:
                continue
            out.append((poll.dedupe_key(i["id"]),
                        row("NEWS", i["ts"], source, i["title"], i["url"], {"summary": clip(i["text"], EXTRA_TEXT_MAX)})))
        return out, {}
    return job


def ics_events(raw):
    """[(uid, start datetime, summary)] from an iCalendar file. TZID times are US Eastern."""
    text = raw.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n[ \t]", "", text)   # unfold continuation lines
    out, ev = [], None
    for ln in text.split("\n"):
        if ln == "BEGIN:VEVENT":
            ev = {}
        elif ln == "END:VEVENT" and ev is not None:
            out.append(ev)
            ev = None
        elif ev is not None and ":" in ln:
            k, v = ln.split(":", 1)
            ev[k] = v
    events = []
    for ev in out:
        key = next((k for k in ev if k.split(";")[0] == "DTSTART"), None)
        if not key:
            continue
        v = ev[key].strip()
        try:
            if v.endswith("Z"):
                start = datetime.strptime(v, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            elif "T" in v:
                naive = datetime.strptime(v, "%Y%m%dT%H%M%S")
                off = poll.to_eastern(naive.replace(tzinfo=timezone.utc) + timedelta(hours=5)).utcoffset()
                start = naive.replace(tzinfo=timezone(off))
            else:
                start = poll.eastern_midnight(f"{v[:4]}-{v[4:6]}-{v[6:8]}")
        except ValueError:
            continue
        summary = ev.get("SUMMARY", "").replace("\\,", ",").replace("\\;", ";").replace("\\n", " ")
        events.append((ev.get("UID", ""), start, summary))
    return events


def calendar(url, source, ua, page):
    def job(f, since, now):
        events = ics_events(f.request(url, ua=ua))
        if not events:
            raise RuntimeError("calendar parsed but has no events")
        last = max(e[1] for e in events)
        due = [e for e in events if now <= e[1] <= now + timedelta(hours=DUE_HOURS)]
        out = [(f"{source}:{uid or summary}:{start.isoformat()}",
                row("DATA", start, source, summary, page,
                    {"due_in_hours": round((start - now).total_seconds() / 3600, 1), "status": "scheduled"}))
               for uid, start, summary in due]
        return out, {"events_in_calendar": len(events), "calendar_last_event_et": poll.iso_et(last)}
    return job


def faa(f, since, now):
    out = []
    for i in poll.parse_faa(f.request(poll.FAA_URL)):
        name = i["delay_type"].lower()
        if "ground stop" not in name and "closure" not in name:
            continue
        fields = {k: clip(v, 120) for k, v in i["fields"].items() if v}
        start = fields.get("Start") or fields.get("End_Time") or ""
        out.append((f"{i['id']}|{start}", row("SHOCK", i["ts"], "FAA", i["title"], i["url"],
                                                {"delay_type": i["delay_type"], "fields": fields})))
    return out, {}


def nws(f, since, now):
    out = []
    for feat in json.loads(f.request(NWS_URL)).get("features", []):
        p = feat.get("properties", {})
        try:
            sent = datetime.fromisoformat(p["sent"])
        except Exception:
            sent = None
        out.append(("nws:" + (p.get("id") or feat.get("id", "")),
                    row("SHOCK", sent, "NWS", p.get("headline") or p.get("event"), p.get("@id") or feat.get("id"),
                        {"event": p.get("event"), "severity": p.get("severity"),
                         "area": clip(p.get("areaDesc"), EXTRA_TEXT_MAX), "expires": p.get("expires")})))
    return out, {}


# ---------- digest ----------

def read_rows(path):
    try:
        return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    except FileNotFoundError:
        return []


def hhmm(t, day=None):
    """HH:MM, with the date in front when the time is not on `day`."""
    if not t:
        return "--:--"
    return t[11:16] if day is None or t[:10] == day else f"{t[5:10]} {t[11:16]}"


def by_time(rows):
    return sorted(rows, key=lambda r: r["time_et"] or "")


def build_digest(rows, day, dropped_today, built_at):
    """Compact markdown summary of one day's raw rows. Never changes the raw file."""
    by = {}
    for r in rows:
        by.setdefault(r["type"], []).append(r)
    left = {}   # what the digest leaves out, per source (shown in the footer)
    out = [f"# Ledger digest {day}", f"Built {built_at} from {len(rows)} raw rows in {day}.jsonl "
           "(the raw file has every row with its url and extra fields). Times are ET.", ""]

    # 1. TAPE: latest sample per symbol, plus the high and low of the day's sampled moves.
    out.append("## 1. TAPE (last sample, % vs previous close; high/low of today's samples)")
    samples = {}
    for r in by_time(by.get("TAPE", [])):
        samples.setdefault(r["extra"]["symbol"], []).append(r)
    for sym in TAPE:
        s = samples.get(sym)
        if not s:
            out.append(f"- {sym}: no sample today")
            continue
        last = s[-1]["extra"]
        moves = [x["extra"]["pct_change"] for x in s]
        out.append(f"- {sym} {last['price']:,.2f} {last['pct_change']:+.2f}% at {hhmm(s[-1]['time_et'], day)} "
                   f"(day high {max(moves):+.2f}%, low {min(moves):+.2f}%, n={len(s)})")
    if by.get("TAPE"):
        left["TAPE"] = f"{len(by['TAPE']) - len(samples)} earlier samples summarized as high/low"
    out.append("")

    # 2. SHOCK: every FAA and NWS row.
    out.append("## 2. SHOCK")
    shock = by_time(by.get("SHOCK", []))
    for r in shock:
        if r["source"] == "FAA":
            f = r["extra"].get("fields", {})
            end = f.get("End_Time") or f.get("Reopen") or ""
            out.append(f"- {hhmm(r['time_et'], day)} FAA {clip(r['title'], 90)}" + (f" until {end}" if end else ""))
        else:
            e = r["extra"]
            out.append(f"- {hhmm(r['time_et'], day)} NWS {e.get('severity')} {e.get('event')}: {clip(e.get('area'), 70)}")
    if not shock:
        out.append("- none")
    out.append("")

    # 3. FILING: watch-list companies, then key items from companies with a ticker; at most 40 lines.
    out.append("## 3. FILING (8-K)")
    filings = by_time(by.get("FILING", []))
    watch, keyed = [], []
    for r in filings:
        e = r["extra"]
        if (e.get("ticker") or "").upper() in WATCH_TICKERS or WATCH_NAMES.search(e.get("company") or ""):
            watch.append(r)
        elif e.get("ticker") and KEY_ITEMS & set(e.get("items") or []):
            keyed.append(r)
    shown = (watch + keyed)[:DIGEST_FILINGS_MAX]
    for r in shown:
        e = r["extra"]
        tag = "WATCH " if r in watch else ""
        out.append(f"- {hhmm(r['time_et'], day)} {tag}{e.get('ticker') or '-'} {clip(e.get('company'), 45)}: "
                   f"{e.get('form')} {', '.join(e.get('items') or []) or 'no items'}")
    if not shown:
        out.append("- none on the watch list or with key items")
    left["FILING"] = f"{len(filings) - len(shown)} of {len(filings)} 8-Ks left out"
    out.append(f"({len(filings) - len(shown)} of {len(filings)} 8-Ks left out: no watch-list company and no key item "
               f"{', '.join(sorted(KEY_ITEMS))}" + (", or past the 40-line cap" if len(watch + keyed) > len(shown) else "") + ")")
    out.append("")

    # 4. POLICY: presidential documents in full; public inspection only on key words.
    out.append("## 4. POLICY")
    pres = [r for r in by.get("POLICY", []) if r["source"] == "Federal Register"]
    pi = [r for r in by_time(by.get("POLICY", [])) if r["source"] == "FR public inspection"]
    for r in pres:
        e = r["extra"]
        extra = ", ".join(f"{k} {v}" for k, v in e.items() if k != "document_number")
        out.append(f"- PRESIDENTIAL {r['title']} ({extra}) {r['url']}")
    if not pres:
        out.append("- no presidential documents published today")
    pi_hit = [r for r in pi if PI_WORDS.search(r["title"])]
    for r in pi_hit:
        out.append(f"- PUBLIC INSPECTION {hhmm(r['time_et'], day)} {r['title']} ({', '.join(r['extra'].get('agencies') or [])})")
    left["FR public inspection"] = f"{len(pi) - len(pi_hit)} of {len(pi)} titles without a key word"
    out.append(f"({len(pi) - len(pi_hit)} of {len(pi)} public-inspection documents left out: no key word in the title)")
    out.append("")

    # 5. DATA: Fed press releases and BLS/BEA releases due.
    out.append("## 5. DATA")
    data = by_time(by.get("DATA", []))
    for r in data:
        if r["source"] == "Federal Reserve":
            out.append(f"- {hhmm(r['time_et'], day)} Fed: {r['title']} [{r['extra'].get('category', '')}]")
        else:
            out.append(f"- DUE {r['time_et'][5:10]} {hhmm(r['time_et'])} {r['source']}: {r['title']}")
    if not data:
        out.append("- none")
    out.append("")

    # 6. NEWS: all BBC and NYT titles, de-duplicated.
    out.append("## 6. NEWS")
    seen_t, dup = set(), 0
    for r in by_time(by.get("NEWS", [])):
        k = re.sub(r"\W+", " ", r["title"].lower()).strip()
        if k in seen_t:
            dup += 1
            continue
        seen_t.add(k)
        out.append(f"- {hhmm(r['time_et'], day)} {'BBC' if r['source'].startswith('BBC') else 'NYT'}: {r['title']}")
    if not seen_t:
        out.append("- none")
    left["NEWS"] = f"{dup} duplicate titles"
    out.append("")

    # 7. Footer: everything left out, per source.
    out.append("## 7. Left out of this digest (all of it is still in the raw file)")
    for k, v in left.items():
        out.append(f"- {k}: {v}")
    out.append(f"- Raw rows dropped by the 300 KB cap today (public inspection only): {dropped_today}")
    text = "\n".join(out) + "\n"
    n = len(text.encode("utf-8"))
    if n > DIGEST_TARGET:
        text += f"\nNOTE: digest is {n:,} bytes, over the {DIGEST_TARGET:,}-byte target; nothing was cut.\n"
    return text


# ---------- run ----------

def status_of(err):
    m = re.search(r"HTTP (\d{3})", err)
    return f"HTTP {m.group(1)}" if m else "error"


def load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--out", default=str(HERE / "ledger_raw"))
    ap.add_argument("--slot", default="")
    ap.add_argument("--digest-only", metavar="YYYY-MM-DD", help="rebuild that day's digest from its raw file; fetch nothing")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    out_dir = Path(a.out)
    if a.digest_only:
        return digest_only(out_dir, a.digest_only)
    state_p, hb_p = out_dir / "state.json", out_dir / "heartbeat.json"
    hb_old = load(hb_p, {})
    if a.slot and hb_old.get("slot") == a.slot:
        print(f"slot {a.slot} already done at {hb_old.get('last_run_et')}; skipping")
        return 0

    now = poll.now_utc()
    state = load(state_p, {"source_ok": {}, "seen": {}})
    seen = state.setdefault("seen", {})
    source_ok = state.setdefault("source_ok", {})
    f, yahoo = poll.Fetcher(), watch_prices.Yahoo()
    jobs = {
        "TAPE": lambda s, n: tape(yahoo, s, n),
        "BLS calendar": lambda s, n: calendar(BLS_ICS, "BLS", CONTACT_UA,
                                              "https://www.bls.gov/schedule/news_release/")(f, s, n),
        "BEA calendar": lambda s, n: calendar(BEA_ICS, "BEA", UA, "https://www.bea.gov/news/schedule")(f, s, n),
        "Fed press releases": lambda s, n: fed(f, s, n),
        "FR presidential": lambda s, n: fr_presidential(f, s, n),
        "SEC 8-K": lambda s, n: sec_filings(f, s, n),
        "BBC Business": lambda s, n: news(poll.BBC_URL, "BBC Business")(f, s, n),
        "NYT Business": lambda s, n: news(poll.NYT_URL, "NYT Business")(f, s, n),
        "FAA": lambda s, n: faa(f, s, n),
        "NWS": lambda s, n: nws(f, s, n),
        "FR public inspection": lambda s, n: fr_public_inspection(f, s, n),
    }
    day_file = out_dir / f"{poll.to_eastern(now).date().isoformat()}.jsonl"
    size = day_file.stat().st_size if day_file.exists() else 0
    lines, sources = [], {}
    print(f"ledger collector at {poll.iso_et(now)}" + (" (dry run)" if a.dry_run else "") + f" -> {day_file}")
    for name in ORDER:
        last_ok = source_ok.get(name)
        since = now - MIN_LOOKBACK
        if last_ok:
            since = min(since, max(now - MAX_LOOKBACK, datetime.fromisoformat(last_ok) - OVERLAP))
        try:
            got, note = jobs[name](since, now)
        except Exception as e:
            err = str(e) or type(e).__name__
            sources[name] = {"status": status_of(err), "rows": 0, "error": clip(err, 300)}
            print(f"  FAIL  {name}: {err}")
            continue
        new = dropped = dup = 0
        for key, r in got:
            if key is not None and key in seen:
                dup += 1
                continue
            line = json.dumps(r, ensure_ascii=False, separators=(",", ":"))
            nbytes = len(line.encode("utf-8")) + 1
            # Size cap: only public-inspection rows are ever dropped. TAPE, FILING, SHOCK, DATA (and
            # presidential documents and news) are always written, even past the cap.
            if name in DROPPABLE and size + nbytes > MAX_DAY_BYTES:
                dropped += 1
                continue
            size += nbytes
            lines.append(line)
            new += 1
            if key is not None:
                seen[key] = poll.to_eastern(now).date().isoformat()
        source_ok[name] = poll.iso_et(now)
        sources[name] = {"status": "OK", "rows": new, "already_logged": dup, "window_since_et": poll.iso_et(since),
                         **({"dropped_for_size": dropped} if dropped else {}), **note}
        print(f"  ok    {name}: {new} rows" + (f", {dup} already logged" if dup else "")
              + (f", {dropped} DROPPED (size cap)" if dropped else ""))

    today = poll.to_eastern(now).date().isoformat()
    cutoff = (poll.to_eastern(now) - timedelta(days=SEEN_DAYS)).date().isoformat()
    state["seen"] = {k: v for k, v in seen.items() if v >= cutoff}
    run_dropped = sum(s.get("dropped_for_size", 0) for s in sources.values())
    dropped_day = state.setdefault("dropped_for_size", {})
    dropped_day[today] = dropped_day.get(today, 0) + run_dropped
    state["dropped_for_size"] = {k: v for k, v in dropped_day.items() if k >= cutoff}

    rows = read_rows(day_file) + [json.loads(ln) for ln in lines]
    digest = build_digest(rows, today, dropped_day[today], poll.iso_et(now))
    digest_p = out_dir / f"digest-{today}.md"
    hb = {"last_run_et": poll.iso_et(now), "last_run_utc": now.isoformat(timespec="seconds"),
          "slot": a.slot or "manual", "dry_run": a.dry_run, "file": day_file.name,
          "file_bytes": size, "rows_written": len(lines),
          "rows_dropped_for_size": {"this_run": run_dropped, "today": dropped_day[today]},
          "digest": digest_p.name, "digest_bytes": len(digest.encode("utf-8")),
          "digest_over_target": len(digest.encode("utf-8")) > DIGEST_TARGET,
          "sources_ok": sum(1 for s in sources.values() if s["status"] == "OK"), "sources_total": len(ORDER),
          "sources": sources}
    print(f"{len(lines)} rows, file would be {size:,} bytes" if a.dry_run else f"{len(lines)} rows, file {size:,} bytes")
    print(f"digest {digest_p.name}: {hb['digest_bytes']:,} bytes")
    if a.dry_run:
        for ln in lines:
            print("  " + ln)
        print("=== digest (dry run, not written) ===\n" + digest)
        print(json.dumps(hb, indent=1, ensure_ascii=False))
        return 0
    out_dir.mkdir(parents=True, exist_ok=True)
    with day_file.open("a", encoding="utf-8", newline="\n") as fh:
        for ln in lines:
            fh.write(ln + "\n")
    digest_p.write_text(digest, encoding="utf-8", newline="\n")
    state_p.write_text(json.dumps(state, indent=0, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    hb_p.write_text(json.dumps(hb, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return 0


def digest_only(out_dir, day):
    """Rebuild one day's digest from its raw file, without fetching anything."""
    state = load(out_dir / "state.json", {})
    rows = read_rows(out_dir / f"{day}.jsonl")
    digest = build_digest(rows, day, state.get("dropped_for_size", {}).get(day, 0), poll.iso_et(poll.now_utc()))
    (out_dir / f"digest-{day}.md").write_text(digest, encoding="utf-8", newline="\n")
    print(f"digest-{day}.md: {len(digest.encode('utf-8')):,} bytes from {len(rows)} raw rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
