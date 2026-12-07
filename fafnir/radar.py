#!/usr/bin/env python3
"""FÁFNIR RADAR: catch "change events" within hours, for the Fáfnir project (new
money-making ideas). Separate from Nidhogg: its own files in fafnir/ and its own ntfy topic.

Change events: a product or service shutting down and stranding paying users, a big price
hike, a new platform or app store opening to outside developers, a new rule with a
compliance deadline.

Read-only. No logins, no accounts. Python standard library only. Honest User-Agent
"fafnir-radar". A source that fails or says no (403/429) is logged and skipped, never worked around.

    python fafnir/radar.py                normal run: does work at most once per clock hour
    python fafnir/radar.py --dry-run      fetch now and print; send nothing, write nothing
    python fafnir/radar.py --test-push    send ONE labeled test push to FAFNIR_NTFY_TOPIC
    python fafnir/radar.py --backtest --start 2026-11-15 --end 2026-12-06 --out report.json
                                          replay HN, Google News and the Federal Register for a
                                          past window; sends nothing, writes only --out

Files (all in fafnir/): radar.jsonl (every item, tier 1 and tier 2), radar_state.json (hour gate,
dedupe, push counts), heartbeat.json (last_radar_run), archive/ (rows older than 30 days).
"""
import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOG = HERE / "radar.jsonl"
STATE = HERE / "radar_state.json"
HEARTBEAT = HERE / "heartbeat.json"
ARCHIVE = HERE / "archive"

UA = "fafnir-radar"
TIMEOUT = 20
PAUSE = 1.0                 # seconds between any two requests
NTFY_URL = "https://ntfy.sh/"

HN_URL = "https://hn.algolia.com/api/v1/search_by_date"
HN_TERMS = ["shutting down", "shut down", "sunset", "end of life", "discontinued", "winding down",
            "no longer support", "price increase", "new pricing", "acquired by",
            "now open to developers", "developer platform", "app store", "marketplace",
            "connectors", "deprecat", "sunsetting", "will stop processing", "closing down", "discontinuing"]
HN_LOOKBACK_H = 24          # re-read HN stories up to 24 h old, so a story that reaches 100 points later still counts
HN_POINTS = 100
# The same event submitted to HN twice (different posts) within 24 h is tier 1 (Bradley, 2026-12-06).
# In the Nov 15 - Dec 6 backtest it caught Lemon Squeezy on day one.
HN_REPOST_RULE = True
GN_PAUSE = 8.0              # Google News answers 429 when asked quickly: at least 8 s between its requests

# VentureBeat was dropped 2026-12-06: it answers automated readers with a security-checkpoint page (HTTP 429).
RSS_FEEDS = [
    ("TechCrunch", "https://techcrunch.com/feed/"),
    ("The Verge", "https://www.theverge.com/rss/index.xml"),
    ("Ars Technica", "https://feeds.arstechnica.com/arstechnica/index"),
    ("Engadget", "https://www.engadget.com/rss.xml"),
]
RSS_MAX_AGE_H = 24

GN_URL = "https://news.google.com/rss/search"
# The five extra shutdown phrases share ONE Google News search (joined with OR), because Google News
# starts refusing after about 10 quick requests; paired with app/software words like the first two
# searches, so it is not flooded with shops and restaurants closing.
GN_QUERIES = ['"shutting down" app', '"shutting down" startup', '"opens to developers"',
              '"price increase" software', '"compliance deadline" 2027',
              '("winding down" OR "sunsetting" OR "will stop processing" OR "closing down" OR "discontinuing")'
              ' (app OR software OR startup OR platform OR service)']

DIGEST_HOUR_ET = 20         # 8 PM Eastern: one push with the top tier 2 items since the last digest
DIGEST_TOP = 5
# Digest ranking: these come before Federal Register / Deathwatch, which come before Google News.
PREFERRED_SOURCES = {"Hacker News", "TechCrunch", "The Verge", "Ars Technica", "Engadget"}
# A Google News item needs one of these words in its headline to be in the digest (Bradley, 2026-12-06).
TECH_WORDS = re.compile(r"\b(?:apps?|software|platforms?|apis?|saas|start-?ups?|developers?|ai|cloud"
                        r"|subscription services?|plug-?ins?|extensions?)\b", re.I)
# Weather, shops and restaurants are never wanted: dropped from Google News when fetched and from the
# digest for every source. 'App Store', 'Play Store', 'Kindle Store', 'data store' etc. are not shops.
JUNK = re.compile(
    r"\b(?:weather|forecasts?|storms?|snow|snowfall|snowstorm|rain|rainfall|blizzard|hurricanes?|tornado(?:es)?"
    r"|heat ?wave|cold front|temperatures?|wind chill|flood(?:s|ing)?)\b"
    r"|closing[- ]down sales?|\b(?:shops?|malls?|retail(?:ers?)?|outlets?|supermarkets?|grocery|groceries"
    r"|department stores?)\b"
    r"|(?<!app )(?<!play )(?<!web )(?<!kindle )(?<!online )(?<!chrome )(?<!data )(?<!vector )(?<!microsoft )"
    r"(?<!steam )(?<!epic games )(?<!extension )(?<!plugin )(?<!google play )\bstores?\b"
    r"|\b(?:restaurants?|diners?|cafes?|café|bakery|bakeries|eatery|eateries|pizzeria|bistro|brewery"
    r"|steakhouse|fast[- ]food|waffles?|burgers?|pizza|chicken|tacos?|bbq|coffee shops?)\b", re.I)
MAX_BODY_BYTES = 3800       # ntfy turns a message body over 4096 bytes into a file attachment

FR_URL = "https://www.federalregister.gov/api/v1/documents.json"
FR_FIELDS = ["document_number", "title", "abstract", "dates", "effective_on", "html_url",
             "publication_date", "agencies"]
FR_KEYWORDS = re.compile(r"\bsmall business(?:es)?\b|\bweb ?sites?\b|\bsoftware\b|\baccessib(?:le|ility)\b", re.I)
FR_COMPLIANCE = re.compile(r"complian\w*\s+(?:date|deadline)|must comply|comply (?:with [^.]{0,80} )?by", re.I)
FR_LOOKBACK_D = 3

DEATHWATCH_URL = "https://wiki.archiveteam.org/index.php?title=Deathwatch&action=raw"
DEATHWATCH_PAGE = "https://wiki.archiveteam.org/index.php/Deathwatch"
DEATHWATCH_MAX_NEW = 60     # more "new" lines than this means the page was reorganised: rebaseline, log one note

PUSH_CAP = 4                # tier 1 pushes per Eastern day
CORROBORATE_H = 24
KEEP_RECENT_H = 48
KEEP_SEEN_D = 14
KEEP_PUSHED_D = 30
LOG_KEEP_D = 30
LOG_MAX_BYTES = 300_000

# Order matters: the first type that matches the title wins (then the summary is tried).
TYPES = [
    ("SHUTDOWN", re.compile(
        r"shutting down|\bshut(?:s|ting)?\s+down|\bsunset(?:s|ting|ted)?\b|end[- ]of[- ](?:life|support)"
        r"|discontinu\w*|wind(?:s|ing)? down|no longer support\w*|deprecat(?:es|ing|ion of)"
        r"|(?:is|are|being|be|been) deprecated|cease(?:s)? operations|suspend(?:s|ing)? [\w ]{0,30}operations"
        r"|(?:is|are|will be) closing\b|closing down|will stop processing", re.I)),
    ("PRICE-HIKE", re.compile(
        r"price (?:increase|hike|rise)s?|new pricing|rais(?:es|ing|ed) (?:its |their )?prices|pricing change", re.I)),
    ("PLATFORM-OPENING", re.compile(
        # an OPENING, not every mention of an app store or marketplace (those fall to OTHER)
        r"open(?:s|ing|ed)? (?:up )?(?:its |their )?(?:[\w-]+ ){0,3}to (?:third[- ]party |outside |all |external )?developers"
        r"|now open to developers|opens? (?:up )?(?:its |their )?(?:app ?store|marketplace|api|platform)"
        r"|(?:launch(?:es|ed)?|introduc(?:es|ed)|unveil(?:s|ed)|debut(?:s|ed)|rolls? out|opens?) (?:a |an |its |the |new )*"
        r"(?:[\w-]+ ){0,2}(?:developer platform|app ?store|marketplace|connectors?|developer program|plugin store|extension store)"
        r"|developer platform|third[- ]party app stores?|accepting (?:app )?submissions", re.I)),
    ("RULE-DEADLINE", re.compile(r"compliance (?:deadline|date)|must comply", re.I)),
    ("OTHER", re.compile(r"acquired by|acquires|acquisition", re.I)),
]
TYPE_BASE = {"SHUTDOWN": 50, "PLATFORM-OPENING": 40, "RULE-DEADLINE": 40, "PRICE-HIKE": 30, "OTHER": 10}
# The keyword list from the brief; an item must match one of these (title + summary) to be logged.
KEYWORDS = re.compile(
    r"shutting down|shut down|shuts down|sunset|end of life|discontinued|winding down|no longer support"
    r"|price increase|new pricing|acquired by|now open to developers|opens to developers|developer platform"
    r"|app store|marketplace|connectors|deprecat|compliance deadline"
    r"|sunsetting|will stop processing|closing down|discontinuing", re.I)

MONTHS = (r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
          r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)")
DATE_RE = re.compile(
    r"(?:\b(until|by|on|from|before|after|stops?|ends?|closes?|effective|in|through)\s+)?"
    r"(" + MONTHS + r"\.?\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?|\d{1,2}(?:st|nd|rd|th)?\s+" + MONTHS
    + r"\.?(?:\s+\d{4})?|" + MONTHS + r"\s+\d{4}|\d{4}-\d{2}-\d{2})\b")

# Words that never identify WHO the event is about (for "same event in two sources").
STOP = set("""
a an the and or of to in on at for from by with without as is are was were be been being will would
can could should may might must has have had do does did not no its it this that these those their
there here after before about over into than then them they you your our we us his her he she i
new now just still also more most very all any some many few one two three first last year years
month months week weeks day days today tomorrow yesterday time end life support supported longer
shutting shut shuts down sunset sunsets sunsetting sunsetted discontinued discontinues discontinue
winding wind winds deprecated deprecates deprecating deprecation price prices pricing increase
increases hike hikes raise raises raising acquired acquires acquisition open opens opening developers
developer platform platforms app apps store stores marketplace connector connectors compliance
deadline rule rules final service services product products company companies startup startups
users user customers customer people business businesses software website websites online digital
tech technology ai data cloud free paid plan plans subscription subscriptions version update
updates support says said report reports announces announced announcement official officially
plans planned set sets after amid due why how what when who which where show ask tell hn news
closing close closes closed operations goodbye saying stop stops stopping keep building build
builder vibe coding code soon later early late big small major global india indian us uk eu
january february march april may june july august september october november december jan feb
mar apr jun jul aug sep sept oct nov dec my until via next soon coming ahead forever permanently completely entire entirely monday tuesday wednesday thursday friday saturday sunday
""".split())
# Names too big to identify one event on their own (Google shutting down X vs Google raising prices on Y).
BIG = {"google", "apple", "microsoft", "amazon", "aws", "meta", "facebook", "openai", "anthropic",
       "nvidia", "stripe", "github", "x", "twitter", "netflix", "spotify", "adobe", "samsung",
       "intel", "amd", "tesla", "ibm", "oracle", "salesforce", "youtube", "instagram", "whatsapp",
       "chrome", "android", "ios", "windows", "linux", "steam", "valve", "sony", "nintendo", "xbox"}


# ---------- time ----------

def _nth_sunday_utc(year, month, n):
    first = datetime(year, month, 1, tzinfo=timezone.utc)
    return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))


def to_eastern(dt):
    """Convert any datetime to US Eastern (EST/EDT, US rules since 2007), same as poll.py."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    u = dt.astimezone(timezone.utc)
    dst_start = _nth_sunday_utc(u.year, 3, 2) + timedelta(hours=7)
    dst_end = _nth_sunday_utc(u.year, 11, 1) + timedelta(hours=6)
    hours = -4 if dst_start <= u < dst_end else -5
    return u.astimezone(timezone(timedelta(hours=hours)))


def iso_et(dt):
    return to_eastern(dt).isoformat(timespec="seconds")


def ampm(dt, with_date=False):
    """12-hour Eastern time, e.g. '9:05 AM ET' or 'Sun Nov 29, 9:05 AM ET'."""
    e = to_eastern(dt)
    h = e.hour % 12 or 12
    t = f"{h}:{e.minute:02d} {'AM' if e.hour < 12 else 'PM'} ET"
    return f"{e:%a %b} {e.day}, {t}" if with_date else t


def now_utc():
    return datetime.now(timezone.utc)


def parse_iso(s):
    return datetime.fromisoformat(s)


# ---------- polite fetching ----------

class Fetcher:
    """One request at a time, honest User-Agent, timeout, pause between requests.
    A 403 or 429 means the host said no: skip it for the rest of this run."""

    def __init__(self, pause=PAUSE, gn_pause=None):
        self.blocked = {}
        self.last = 0.0
        self.pause = pause
        self.count = 0
        if gn_pause is not None:
            self.gn = Fetcher(pause=gn_pause)

    def request(self, url, data=None, headers=None):
        host = urllib.parse.urlsplit(url).hostname
        if host in self.blocked:
            raise RuntimeError(f"skipped: {host} said HTTP {self.blocked[host]} earlier this run")
        wait = self.pause - (time.monotonic() - self.last)
        if wait > 0:
            time.sleep(wait)
        hdrs = {"User-Agent": UA}
        hdrs.update(headers or {})
        req = urllib.request.Request(url, data=data, headers=hdrs)
        self.count += 1
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                self.blocked[host] = e.code
                raise RuntimeError(f"HTTP {e.code} from {host} (blocked); skipping this host for this run") from None
            raise RuntimeError(f"HTTP {e.code} from {host}") from None
        except urllib.error.URLError as e:
            raise RuntimeError(f"network error for {host}: {e.reason}") from None
        except TimeoutError:
            raise RuntimeError(f"timeout from {host}") from None
        finally:
            self.last = time.monotonic()


# ---------- text helpers ----------

def clean(text):
    text = re.sub(r"<[^>]+>", " ", unescape(text or ""))
    return " ".join(unescape(text).split())


def clip(text, limit):
    text = " ".join((text or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit - 1]
    if " " in cut:
        cut = cut[:cut.rfind(" ")]
    return cut.rstrip(" ,;:-") + "…"


def norm_title(title):
    t = re.sub(r"^(?:show|ask|tell|launch) hn:\s*", "", title.strip(), flags=re.I)
    t = re.sub(r"[^\w\s]", " ", t.lower())
    return " ".join(t.split())


def norm_url(url):
    try:
        p = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return url.strip().lower()
    host = (p.hostname or "").lower().removeprefix("www.")
    path = p.path.rstrip("/")
    query = p.query if "news.google.com" in host else ""   # Google News links differ only by query
    return f"{host}{path}{'?' + query if query else ''}"


def h12(s):
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:12]


def tokens(title):
    """Words that might say WHO the event is about, in headline order, no repeats."""
    t = re.sub(r"^(?:show|ask|tell|launch) hn:\s*", "", title, flags=re.I)
    out = []
    for w in re.findall(r"[A-Za-z][A-Za-z0-9.&'+-]*", t):
        w = w.lower().strip(".'-+&")
        w = re.sub(r"'s$", "", w)
        w = w.removesuffix(".new").removesuffix(".com").removesuffix(".io").removesuffix(".ai").removesuffix(".app")
        if len(w) >= 3 and w not in STOP and w not in out:
            out.append(w)
    return out


def same_event(a, b):
    """a, b: token lists from tokens(). Same event when they share two words, or share one word
    that is the FIRST distinctive word of one headline (usually the name: 'Rocket, a rival to
    Lovable...' and 'AI app builder Rocket.new to shut down...'), is not a giant like Google, and
    one headline is short. 'Acme Notes' and 'Beta Notes' share only 'notes', which leads neither."""
    shared = set(a) & set(b)
    if len(shared) >= 3:
        return True
    lead = {w for w in shared if (a and a[0] == w) or (b and b[0] == w)}
    if len(shared) == 2:
        return bool(lead)
    if len(shared) == 1 and lead:
        (w,) = shared
        return w not in BIG and len(w) >= 4 and min(len(a), len(b)) <= 4
    return False


def classify(title, summary=""):
    for text in (title, summary):
        for name, rx in TYPES:
            if rx.search(text or ""):
                return name
    return "OTHER"


def key_date(text):
    """First date in the text, with the word before it if that word says what the date means."""
    m = DATE_RE.search(text or "")
    if not m:
        return ""
    word, date = m.group(1), m.group(2)
    return f"{word.lower()} {date}" if word and word.lower() != "in" else date


def subject_of(title, typ):
    """Short 'who/what' for the push title; falls back to the clipped headline.
    'Lemon Squeezy is winding down' -> 'Lemon Squeezy'; 'Stripe to shut down Lemon Squeezy' ->
    'Lemon Squeezy (Stripe)'."""
    t = re.sub(r"^(?:show|ask|tell|launch) hn:\s*", "", title.strip(), flags=re.I)
    rx = dict(TYPES).get(typ)
    m = rx.search(t) if rx else None
    if m:
        actor = t[:m.start()].split(",")[0]
        for _ in range(3):
            actor = re.sub(r"\b(?:is|are|will|be|to|has|have|now|officially|quietly|finally|set|sets|plans|plan"
                           r"|announces|said|says|it|its|after|and|could|may|might|soon|opens|open)\s*$", "", actor.strip(),
                           flags=re.I).strip(" :-–—'\"")
        obj = re.match(r"((?:[A-Z0-9][\w.&'+-]*\s?){1,4})", t[m.end():].strip())
        obj = obj.group(1).strip() if obj else ""
        if obj.split(" ")[0].lower() in STOP:
            obj = ""

        def good(x):
            return 2 <= len(x) <= 40 and len(x.split()) <= 5 and not all(w.lower() in STOP for w in x.split())
        if good(obj):
            return f"{obj} ({actor})" if good(actor) and len(actor) <= 25 else obj
        if good(actor):
            return actor
    return clip(t, 60)


# ---------- sources -> items ----------
# item: source, family, title, summary, url, ts (datetime UTC), points, hn_id, extra fields

def hn_fetch(fetcher, start, end, per_page=200):
    """Stories created in [start, end) matching any HN term. One request per term (more if paging)."""
    items, seen_ids = [], set()
    for term in HN_TERMS:
        page = 0
        while True:
            q = {"query": f'"{term}"' if " " in term else term, "tags": "story", "advancedSyntax": "true",
                 "numericFilters": f"created_at_i>={int(start.timestamp())},created_at_i<{int(end.timestamp())}",
                 "hitsPerPage": str(per_page), "page": str(page)}
            data = json.loads(fetcher.request(HN_URL + "?" + urllib.parse.urlencode(q)))
            for h in data.get("hits", []):
                sid = h.get("objectID")
                if sid in seen_ids:
                    continue
                seen_ids.add(sid)
                title = h.get("title") or ""
                text = clean(h.get("story_text") or "")
                if not KEYWORDS.search(title + " " + text[:500]):
                    continue    # Algolia also matches inside URLs and author names: keep only real matches
                items.append({
                    "source": "Hacker News", "family": "Hacker News", "title": title,
                    "summary": text[:300], "url": h.get("url") or f"https://news.ycombinator.com/item?id={sid}",
                    "hn_url": f"https://news.ycombinator.com/item?id={sid}",
                    "ts": datetime.fromtimestamp(h["created_at_i"], timezone.utc),
                    "points": h.get("points") or 0, "hn_id": sid,
                })
            page += 1
            if page >= data.get("nbPages", 0) or page * per_page >= 1000:
                break
    return items


def parse_feed(raw, source, family=None, strip_publisher=False):
    """RSS 2.0 or Atom."""
    root = ET.fromstring(raw)
    out = []
    atom = "{http://www.w3.org/2005/Atom}"
    entries = list(root.iter("item")) or list(root.iter(atom + "entry"))
    for it in entries:
        if it.tag == "item":
            title = clean(it.findtext("title"))
            link = (it.findtext("link") or "").strip()
            summary = clean(it.findtext("description"))
            pub = it.findtext("pubDate")
            try:
                ts = parsedate_to_datetime(pub).astimezone(timezone.utc) if pub else None
            except (TypeError, ValueError):
                ts = None
            publisher = clean(it.findtext("source"))
        else:
            title = clean(it.findtext(atom + "title"))
            le = it.find(atom + "link[@rel='alternate']")
            if le is None:
                le = it.find(atom + "link")
            link = le.get("href", "") if le is not None else ""
            summary = clean(it.findtext(atom + "summary") or it.findtext(atom + "content"))
            pub = it.findtext(atom + "published") or it.findtext(atom + "updated")
            try:
                ts = datetime.fromisoformat(pub.replace("Z", "+00:00")).astimezone(timezone.utc) if pub else None
            except ValueError:
                ts = None
            publisher = ""
        if strip_publisher and publisher and title.endswith(" - " + publisher):
            title = title[: -len(" - " + publisher)]
        item = {"source": source, "family": family or source, "title": title,
                "summary": summary[:300], "url": link, "ts": ts or now_utc()}
        if publisher:
            item["publisher"] = publisher
        out.append(item)
    return out


def rss_fetch(fetcher, name, url, since):
    items = [i for i in parse_feed(fetcher.request(url), name) if i["ts"] >= since]
    return [i for i in items if KEYWORDS.search(i["title"] + " " + i["summary"])]


def gn_fetch(fetcher, query, since, day=None):
    fetcher = fetcher.gn if hasattr(fetcher, "gn") else fetcher
    """Google News search RSS. Live: 'when:1d', items since `since`. Backtest: one calendar day."""
    until = None
    if day is None:
        q = query + " when:1d"
    else:
        since, until = day, day + timedelta(days=1)
        q = f"{query} after:{since:%Y-%m-%d} before:{until + timedelta(days=1):%Y-%m-%d}"
    url = GN_URL + "?" + urllib.parse.urlencode({"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"})
    items = parse_feed(fetcher.request(url), "Google News", strip_publisher=True)
    out = []
    for i in items:
        if i["ts"] < since or (until and i["ts"] >= until):
            continue
        i["query"] = query
        if i.get("publisher"):
            i["source"] = f"Google News ({i['publisher']})"
        # Google News summaries are just the headline again; match on the headline only
        if KEYWORDS.search(i["title"]) and not JUNK.search(i["title"]):   # no weather, shops, restaurants
            out.append(i)
    return out


def fr_fetch(fetcher, start_date, end_date=None):
    q = [("conditions[type][]", "RULE"), ("conditions[publication_date][gte]", f"{start_date:%Y-%m-%d}"),
         ("per_page", "200"), ("order", "newest")] + [("fields[]", f) for f in FR_FIELDS]
    if end_date:
        q.append(("conditions[publication_date][lte]", f"{end_date:%Y-%m-%d}"))
    url = FR_URL + "?" + urllib.parse.urlencode(q)
    out = []
    while url:
        data = json.loads(fetcher.request(url))
        for r in data.get("results", []):
            title = r.get("title") or ""
            abstract = r.get("abstract") or ""
            if not FR_KEYWORDS.search(title + " " + abstract):
                continue
            dates = r.get("dates") or ""
            comp = FR_COMPLIANCE.search(dates)
            kd = ""
            if comp:
                m = DATE_RE.search(dates[comp.start():])
                kd = f"comply by {m.group(2)}" if m else "compliance date: see the notice"
            elif r.get("effective_on"):
                kd = f"effective {r['effective_on']}"
            y, m, d = (int(x) for x in r["publication_date"].split("-"))
            agencies = ", ".join(a.get("name", "") for a in (r.get("agencies") or []) if a.get("name"))
            out.append({
                "source": "Federal Register", "family": "Federal Register", "title": title,
                "summary": clip(abstract, 300), "url": r.get("html_url") or "",
                "ts": datetime(y, m, d, 11, tzinfo=timezone.utc),   # the API gives a date only; ~6 AM ET
                # RULE-DEADLINE only when the rule names a compliance date or takes effect later; else OTHER
                "type_hint": "RULE-DEADLINE" if comp or (r.get("effective_on") or "") > r["publication_date"] else "OTHER",
                "compliance": bool(comp), "key_date": kd,
                "agency": agencies,
            })
        url = data.get("next_page_url")
    return out


def deathwatch_lines(raw):
    out = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.startswith("*"):
            continue
        core = re.sub(r"<ref[^>]*/>|<ref[^>]*>.*?</ref>", "", line, flags=re.S).strip()
        out[h12(" ".join(core.split()))] = core
    return out


def deathwatch_render(line):
    """Wikitext line -> (plain text, first url)."""
    urls = re.findall(r"https?://[^\s|\]}]+", line)
    t = re.sub(r"\{\{datetime\|([^}|]+)[^}]*\}\}", r"\1", line, flags=re.I)
    t = re.sub(r"\{\{url\|(?:1=)?([^}|]+)\|(?:2=)?([^}]+)\}\}", r"\2", t, flags=re.I)
    t = re.sub(r"\{\{url\|(?:1=)?([^}|]+)\}\}", r"\1", t, flags=re.I)
    t = re.sub(r"\[\[[^\]|]*\|([^\]]+)\]\]", r"\1", t)
    t = re.sub(r"\[\[([^\]]+)\]\]", r"\1", t)
    t = re.sub(r"\[https?://\S+ ([^\]]+)\]", r"\1", t)
    t = re.sub(r"\{\{[^}]*\}\}|<[^>]+>|'''?", "", t)
    return clean(t.lstrip("* ")), (urls[0] if urls else DEATHWATCH_PAGE)


# ---------- state ----------

def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def fresh_state():
    return {"last_run_hour": "", "last_deathwatch_day": "", "deathwatch_keys": [],
            "seen": {}, "recent": [], "pushed": [], "push_days": {}, "hn_watch": {},
            "last_digest_day": "", "last_digest_at": 0, "digested": []}


def prune_state(st, now):
    ts_now = now.timestamp()
    st["seen"] = {k: v for k, v in st["seen"].items() if ts_now - v < KEEP_SEEN_D * 86400}
    st["recent"] = [r for r in st["recent"] if ts_now - r["t"] < KEEP_RECENT_H * 3600]
    st["pushed"] = [p for p in st["pushed"] if ts_now - p["t"] < KEEP_PUSHED_D * 86400]
    st["hn_watch"] = {k: v for k, v in st["hn_watch"].items() if ts_now - v < HN_LOOKBACK_H * 3600 + 3600}
    st["digested"] = [d for d in st.get("digested", []) if ts_now - d["t"] < 7 * 86400]
    keep_days = {f"{to_eastern(now - timedelta(days=d)):%Y-%m-%d}" for d in range(8)}
    st["push_days"] = {k: v for k, v in st["push_days"].items() if k in keep_days}


# ---------- deciding ----------

def score_of(item, typ, others):
    s = TYPE_BASE[typ] + min(item.get("points", 0), 500) // 10 + 30 * len(others)
    if item.get("key_date"):
        s += 10
    if item.get("compliance"):
        s += 20
    return s


def decide(new_items, upgrades, st, now, sink):
    """Score, tier and (via sink.push) push. new_items are not yet seen; upgrades are HN stories
    logged earlier as tier 2 that have now reached HN_POINTS. Returns the rows logged."""
    rows, candidates = [], []
    for it in sorted(new_items, key=lambda i: i["ts"]):
        typ = it.get("type_hint") or classify(it["title"], it.get("summary", ""))
        it["type"] = typ
        it["toks"] = tokens(it["title"])
        it.setdefault("key_date", key_date(it["title"] + " . " + it.get("summary", "")))
        reasons = []
        if it["family"] == "Hacker News" and it.get("points", 0) >= HN_POINTS and typ in ("SHUTDOWN", "PLATFORM-OPENING"):
            reasons.append(f"{it['points']} points on Hacker News")
        if it["family"] == "Federal Register" and it.get("compliance"):
            reasons.append("rule with a compliance date")
        others = []
        if typ != "OTHER" and it["toks"]:
            for r in st["recent"]:
                if (r["family"] != it["family"] and r["type"] == typ and abs(r["t"] - it["ts"].timestamp()) <= CORROBORATE_H * 3600
                        and same_event(r["toks"], it["toks"]) and r["family"] not in others):
                    others.append(r["family"])
                    if it["family"] == "Google News" and r["family"] != "Google News" and r.get("url") and not it.get("direct_url"):
                        it["direct_url"] = r["url"]   # a plain link beats a long Google News redirect
        if others:
            reasons.append("also in " + ", ".join(others))
        if HN_REPOST_RULE and it["family"] == "Hacker News" and typ != "OTHER" and it["toks"]:
            if any(r["family"] == "Hacker News" and r.get("hn_id") != it["hn_id"] and r["type"] == typ
                   and abs(r["t"] - it["ts"].timestamp()) <= CORROBORATE_H * 3600 and same_event(r["toks"], it["toks"])
                   for r in st["recent"]):
                reasons.append("posted more than once on Hacker News")
        it["also_in"] = others
        it["score"] = score_of(it, typ, others)
        it["reasons"] = reasons
        st["recent"].append({"t": it["ts"].timestamp(), "family": it["family"], "type": typ,
                             "toks": list(it["toks"]), "title": it["title"], "url": it["url"],
                             **({"hn_id": it["hn_id"]} if it.get("hn_id") else {})})
        if it["family"] == "Hacker News" and typ in ("SHUTDOWN", "PLATFORM-OPENING") and not reasons:
            st["hn_watch"][it["hn_id"]] = it["ts"].timestamp()
        (candidates if reasons else rows).append(it)
    for it in upgrades:
        it["type"] = classify(it["title"], it.get("summary", ""))
        it["toks"] = tokens(it["title"])
        it.setdefault("key_date", key_date(it["title"] + " . " + it.get("summary", "")))
        it["also_in"] = []
        it["score"] = score_of(it, it["type"], [])
        it["reasons"] = [f"reached {it['points']} points on Hacker News"]
        it["upgrade"] = True
        st["hn_watch"].pop(it["hn_id"], None)
        candidates.append(it)

    for it in sorted(candidates, key=lambda i: -i["score"]):
        day = f"{to_eastern(now):%Y-%m-%d}"
        dup = any(p["type"] == it["type"] and (p["u"] == h12(norm_url(it["url"])) or p["n"] == h12(norm_title(it["title"]))
                                              or same_event(p["toks"], it["toks"])) for p in st["pushed"])
        if dup:
            it["note"] = "same event was already pushed"
        elif st["push_days"].get(day, 0) >= PUSH_CAP:
            it["note"] = f"daily cap of {PUSH_CAP} pushes reached"
        else:
            for d in st.get("digested", []):
                if d["type"] == it["type"] and (d["n"] == h12(norm_title(it["title"])) or same_event(d["toks"], it["toks"])):
                    it["update_of"] = d["at"]     # already reached the phone in a digest: label the push "Update:"
                    break
            ok = sink.push(it, now)
            if ok:
                it["tier"] = 1
                st["push_days"][day] = st["push_days"].get(day, 0) + 1
                st["pushed"].append({"t": now.timestamp(), "type": it["type"], "u": h12(norm_url(it["url"])),
                                     "n": h12(norm_title(it["title"])), "toks": list(it["toks"])})
            else:
                it["note"] = getattr(sink, "fail_note", "push failed")
        rows.append(it)
    for it in rows:
        it.setdefault("tier", 2)
    return rows


def log_row(it, now):
    row = {"detected": iso_et(now), "source": it["source"], "type": it["type"], "score": it["score"],
           "tier": it["tier"], "title": it["title"], "url": it["url"]}
    if it.get("ts"):
        row["published"] = iso_et(it["ts"])
    for k in ("points", "key_date", "agency"):
        if it.get(k):
            row[k] = it[k]
    if it.get("hn_url") and it["hn_url"] != it["url"]:
        row["hn_url"] = it["hn_url"]
    if it.get("also_in"):
        row["also_in"] = it["also_in"]
    if it.get("direct_url"):
        row["direct_url"] = it["direct_url"]
    if it.get("reasons"):
        row["why"] = "; ".join(it["reasons"])
    if it.get("upgrade"):
        row["upgrade"] = True
    if it.get("note"):
        row["note"] = it["note"]
    if it.get("update_of") and it.get("tier") == 1:
        row["update_of_digest"] = it["update_of"]
    return row


# ---------- pushing ----------

def header_text(text):
    """ntfy reads the title from an HTTP header; non-ASCII ('Á') is sent RFC 2047 encoded."""
    text = " ".join(text.split())[:120]
    try:
        text.encode("ascii")
        return text
    except UnicodeEncodeError:
        return "=?UTF-8?B?" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "?="


def push_text(it, now):
    title = f"FÁFNIR: {it['type']}: {subject_of(it['title'], it['type'])}"
    lines = [clip(it["title"], 200)]
    if it.get("update_of"):
        title = "Update: " + title
        lines.insert(0, f"Update: this was already in the {it['update_of']} digest; now it is a tier 1 alert.")
    if it.get("key_date"):
        lines.append(f"Key date: {it['key_date']}")
    lines.append(f"Source: {it['source']}. Seen {ampm(now)}")
    if it.get("reasons"):
        lines.append("Why: " + "; ".join(it["reasons"]))
    lines.append(it.get("direct_url") or google_news_direct(it["url"]) or it["url"])
    return title, "\n".join(lines)


# ---------- daily digest ----------

def is_google_news(row):
    return row.get("source", "").startswith("Google News") or row.get("family") == "Google News"


def digest_rank(row):
    """0: Hacker News and the four tech feeds; 1: Federal Register and Deathwatch; 2: Google News."""
    if is_google_news(row):
        return 2
    return 0 if row.get("source") in PREFERRED_SOURCES else 1


def google_news_direct(url):
    """Older Google News links carry the article address inside the encoded id; newer ones are
    encrypted and can only be opened through Google's own internal service, which we do not use.
    Returns the real address when it can be read, else ''."""
    m = re.search(r"news\.google\.com/(?:rss/)?articles/([A-Za-z0-9_-]+)", url or "")
    if not m:
        return ""
    s = m.group(1)
    try:
        raw = base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except (ValueError, TypeError):
        return ""
    found = re.search(rb"https?://[\x21-\x7e]+", raw)
    return found.group(0).decode("ascii") if found else ""


def digest_link(row, rows):
    """The best link for a digest line: the row's own link unless it is a Google News redirect; then
    the same story's link from Hacker News or an RSS feed in the log, or the decoded address."""
    if not is_google_news(row):
        return row["url"]
    if row.get("direct_url"):
        return row["direct_url"]
    toks = tokens(row["title"])
    try:
        t = parse_iso(row["detected"]).timestamp()
    except (KeyError, ValueError):
        t = 0
    for r in rows:
        if is_google_news(r) or not r.get("url"):
            continue
        try:
            near = abs(parse_iso(r["detected"]).timestamp() - t) <= 2 * 86400
        except (KeyError, ValueError):
            near = False
        if near and same_event(tokens(r["title"]), toks):
            return r["url"]
    return google_news_direct(row["url"]) or row["url"]


def digest_pick(rows, since_ts, now_ts):
    """Top DIGEST_TOP tier 2 rows logged in (since, now]. Drops weather, shop and restaurant stories,
    and Google News items with no tech or software word. Order: change events (SHUTDOWN, PRICE-HIKE,
    PLATFORM-OPENING, RULE-DEADLINE) before OTHER; within each, Hacker News and the tech feeds, then
    Federal Register / Deathwatch, then Google News; then by score. Skips rows whose event already
    reached the phone and repeats of the same event. Returns (picked, number of tier 2 rows that
    passed the filters)."""
    cand, pushed = [], []
    for r in rows:
        try:
            t = parse_iso(r["detected"]).timestamp()
        except (KeyError, ValueError):
            continue
        if r.get("tier") == 1 and since_ts - 86400 < t <= now_ts:
            pushed.append(r)
        elif r.get("tier") == 2 and since_ts < t <= now_ts and "already pushed" not in (r.get("note") or ""):
            if JUNK.search(r["title"]):
                continue
            if is_google_news(r) and not TECH_WORDS.search(r["title"]):
                continue
            cand.append(r)
    cand.sort(key=lambda r: (r.get("type") == "OTHER", digest_rank(r), -r.get("score", 0), r["detected"]))
    picked = []
    for r in cand:
        toks = tokens(r["title"])
        if any(p["type"] == r["type"] and same_event(tokens(p["title"]), toks) for p in pushed):
            continue    # already reached the phone as a tier 1 push
        if any(p["type"] == r["type"] and (norm_title(p["title"]) == norm_title(r["title"])
                                           or same_event(tokens(p["title"]), toks)) for p in picked):
            continue
        picked.append(dict(r, link=digest_link(r, rows)))
        if len(picked) == DIGEST_TOP:
            break
    return picked, len(cand)


def digest_text(picked, total, now):
    """Text only, never an attachment: ntfy turns a body over 4096 bytes into a file, so items are
    left off the end if the body would pass MAX_BODY_BYTES."""
    foot = f"Tier 2 items since the last digest, best first. Sent {ampm(now, True)}"
    lines, shown = [], 0
    for i, r in enumerate(picked, 1):
        item = [f"{i}. {r['type']}: {clip(r['title'], 110)} ({clip(r['source'], 40)})", r.get("link") or r["url"]]
        if len("\n".join(lines + item + [foot]).encode("utf-8")) > MAX_BODY_BYTES:
            break
        lines += item
        shown += 1
    title = f"FÁFNIR: DAILY DIGEST: top {shown} of {total} logged"
    return title, "\n".join(lines + [foot])


def record_digest(st, picked, now):
    """Remember what a sent digest showed, so a later tier 1 push of the same event says 'Update:'."""
    for r in picked:
        st.setdefault("digested", []).append({"t": now.timestamp(), "type": r["type"], "toks": tokens(r["title"]),
                                              "n": h12(norm_title(r["title"])), "at": ampm(now, True)})


def digest_due(st, now):
    e = to_eastern(now)
    return e.hour >= DIGEST_HOUR_ET and st.get("last_digest_day") != f"{e:%Y-%m-%d}"


def read_log_rows():
    if not LOG.exists():
        return []
    rows = []
    for line in LOG.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    return rows


def digest_window(st, now):
    """Since the previous digest, but never more than 24 hours back."""
    return max(st.get("last_digest_at") or 0, now.timestamp() - 86400)


class NtfySink:
    def __init__(self, fetcher, topic):
        self.fetcher, self.topic = fetcher, topic

    def push(self, it, now):
        title, body = push_text(it, now)
        return self.send(title, body, it.get("direct_url") or google_news_direct(it["url"]) or it["url"])

    def send(self, title, body, link):
        """Plain UTF-8 text under MAX_BODY_BYTES, so ntfy never turns it into a file attachment."""
        headers = {"Title": header_text(title), "Tags": "dragon"}
        if link:
            headers["Click"] = link
        data = body.encode("utf-8")
        if len(data) > MAX_BODY_BYTES:
            data = data[:MAX_BODY_BYTES - 3].decode("utf-8", "ignore").encode("utf-8") + "…".encode("utf-8")
        try:
            self.fetcher.request(NTFY_URL + urllib.parse.quote(self.topic, safe=""), data=data, headers=headers)
            return True
        except RuntimeError as e:
            print(f"push failed: {e}", file=sys.stderr)
            return False


class NoTopicSink:
    """No topic set: tier 1 items stay tier 2 with a note; nothing counts toward the cap or dedupe."""
    fail_note = "would be tier 1, but FAFNIR_NTFY_TOPIC is not set"

    def push(self, it, now):
        return False

    def send(self, title, body, link):
        return False


class PrintSink:
    """Dry run and backtest: record what would be pushed."""

    def __init__(self, verbose=True):
        self.sent, self.verbose = [], verbose

    def push(self, it, now):
        title, body = push_text(it, now)
        return self.record(now, title, body, "tier1")

    def send(self, title, body, link, now=None):
        return self.record(now or now_utc(), title, body, "digest")

    def record(self, now, title, body, kind):
        self.sent.append({"at": iso_et(now), "kind": kind, "title": title, "body": body})
        if self.verbose:
            print(f"\n--- WOULD PUSH ({kind}) ---\n{title}\n{body}\n")
        return True


# ---------- log upkeep ----------

def append_log(rows):
    with LOG.open("a", encoding="utf-8", newline="\n") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def trim_log(now):
    """Move rows older than LOG_KEEP_D days to archive/radar-YYYY-MM.jsonl; if the log is still
    over LOG_MAX_BYTES, move the oldest rows too."""
    if not LOG.exists():
        return 0
    lines = [l for l in LOG.read_text(encoding="utf-8").splitlines() if l.strip()]
    cutoff = now - timedelta(days=LOG_KEEP_D)
    keep, move = [], []
    for l in lines:
        try:
            old = parse_iso(json.loads(l)["detected"]) < cutoff
        except (ValueError, KeyError):
            old = False
        (move if old else keep).append(l)
    size = sum(len(l.encode("utf-8")) + 1 for l in keep)
    while keep and size > LOG_MAX_BYTES:
        l = keep.pop(0)
        size -= len(l.encode("utf-8")) + 1
        move.append(l)
    if not move:
        return 0
    ARCHIVE.mkdir(exist_ok=True)
    by_month = {}
    for l in move:
        try:
            m = json.loads(l)["detected"][:7]
        except (ValueError, KeyError):
            m = "unknown"
        by_month.setdefault(m, []).append(l)
    for m, ls in by_month.items():
        with (ARCHIVE / f"radar-{m}.jsonl").open("a", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(ls) + "\n")
    LOG.write_text("\n".join(keep) + ("\n" if keep else ""), encoding="utf-8", newline="\n")
    return len(move)


# ---------- one live run ----------

def collect_live(fetcher, st, now, do_deathwatch):
    """Returns (items, ok_sources, failed_sources, deathwatch_new_keys or None)."""
    items, ok, failed = [], [], {}

    def attempt(name, job):
        try:
            got = job()
            items.extend(got)
            ok.append(f"{name}: {len(got)}")
        except Exception as e:      # one broken source never stops the others
            failed[name] = str(e)[:200]

    attempt("Hacker News", lambda: hn_fetch(fetcher, now - timedelta(hours=HN_LOOKBACK_H), now + timedelta(minutes=5), per_page=100))
    since = now - timedelta(hours=RSS_MAX_AGE_H)
    for name, url in RSS_FEEDS:
        attempt(name, lambda name=name, url=url: rss_fetch(fetcher, name, url, since))
    for q in GN_QUERIES:
        attempt(f"Google News {q}", lambda q=q: gn_fetch(fetcher, q, since))
    attempt("Federal Register", lambda: fr_fetch(fetcher, to_eastern(now) - timedelta(days=FR_LOOKBACK_D)))

    dw_keys = None
    if do_deathwatch:
        try:
            lines = deathwatch_lines(fetcher.request(DEATHWATCH_URL))
            dw_keys = list(lines)
            old = set(st.get("deathwatch_keys") or [])
            new = [k for k in lines if k not in old]
            if not old:
                ok.append(f"Deathwatch: baseline of {len(lines)} entries saved (nothing to compare yet)")
            elif len(new) > DEATHWATCH_MAX_NEW:
                ok.append(f"Deathwatch: {len(new)} changed lines (page reorganised?); rebaselined, not logged")
            else:
                for k in new:
                    text, url = deathwatch_render(lines[k])
                    items.append({"source": "Archive Team Deathwatch", "family": "Archive Team Deathwatch",
                                  "title": clip(text, 200), "summary": "", "url": url, "ts": now,
                                  "type_hint": classify(text) if classify(text) != "OTHER" else "SHUTDOWN"})
                ok.append(f"Deathwatch: {len(new)} new entries")
        except Exception as e:
            failed["Deathwatch"] = str(e)[:200]
    return items, ok, failed, dw_keys


def split_new(items, st, now):
    """Drop items this source already gave us (same URL or same normalized title); find HN upgrades.
    Keys are per source family: the same story on Hacker News AND TechCrunch is two sightings,
    which is what the "2+ sources" rule needs. Pushes are deduped across all sources in decide()."""
    new, upgrades, batch = [], [], set()
    for it in items:
        ku, kn = seen_keys(it)
        if it.get("hn_id") in st["hn_watch"]:
            if it.get("points", 0) >= HN_POINTS:
                upgrades.append(it)
            continue
        if ku in st["seen"] or kn in st["seen"] or ku in batch or kn in batch:
            continue
        batch.update((ku, kn))
        new.append(it)
    for it in new:
        for k in seen_keys(it):
            st["seen"][k] = now.timestamp()
    return new, upgrades


def seen_keys(it):
    fam = h12(it["family"])[:4]
    if it.get("hn_id"):
        # each HN submission is its own sighting (a repost is a signal); pushes still dedupe by URL and title
        return fam + "i" + str(it["hn_id"]), fam + "i" + str(it["hn_id"])
    return fam + "u" + h12(norm_url(it["url"])), fam + "n" + h12(norm_title(it["title"]))


def run_live(dry_run=False):
    now = now_utc()
    st = load_json(STATE, None) or fresh_state()
    if "digested" not in st and st.get("last_digest_at"):
        # state from before digests were remembered: rebuild what the last digest showed from the log
        last = st["last_digest_at"]
        picked, _ = digest_pick(read_log_rows(), last - 86400, last)
        record_digest(st, picked, datetime.fromtimestamp(last, timezone.utc))
    for k, v in fresh_state().items():
        st.setdefault(k, v)
    hour = f"{now:%Y-%m-%dT%H}"
    if not dry_run and st["last_run_hour"] == hour:
        print(f"fafnir radar: already ran this hour ({hour}:00 UTC); nothing to do")
        return 0
    topic = os.environ.get("FAFNIR_NTFY_TOPIC", "").strip()
    fetcher = Fetcher(gn_pause=GN_PAUSE)
    today = f"{to_eastern(now):%Y-%m-%d}"
    do_dw = dry_run or st["last_deathwatch_day"] != today
    prune_state(st, now)
    items, ok, failed, dw_keys = collect_live(fetcher, st, now, do_dw)
    new, upgrades = split_new(items, st, now)
    if dry_run:
        sink = PrintSink()
    elif topic:
        sink = NtfySink(fetcher, topic)
    else:
        print("FAFNIR_NTFY_TOPIC is not set: tier 1 items are logged but not pushed", file=sys.stderr)
        sink = NoTopicSink()
    rows = decide(new, upgrades, st, now, sink)
    out = [log_row(it, now) for it in rows]
    tier1 = sum(1 for r in out if r["tier"] == 1)
    print(f"fafnir radar {ampm(now, True)}: {len(items)} matching items fetched, {len(out)} new, {tier1} tier 1 pushed")
    for s in ok:
        print(f"  ok      {s}")
    for name, err in failed.items():
        print(f"  FAILED  {name}: {err}")
    if dry_run:
        for r in sorted(out, key=lambda r: -r["score"]):
            print(f"  [{r['tier']}] {r['score']:>3} {r['type']:<16} {r['source'][:28]:<28} {clip(r['title'], 90)}")
        picked, total = digest_pick(read_log_rows() + out, digest_window(st, now), now.timestamp())
        if picked:
            title, body = digest_text(picked, total, now)
            print(f"\n--- DIGEST PREVIEW (the real one goes out once a day at {DIGEST_HOUR_ET - 12} PM ET) ---\n{title}\n{body}")
        print("dry run: nothing written, nothing sent")
        return 0
    append_log(out)
    moved = trim_log(now)
    digest_note = ""
    if digest_due(st, now):
        picked, total = digest_pick(read_log_rows(), digest_window(st, now), now.timestamp())
        sent = False
        if picked:
            title, body = digest_text(picked, total, now)
            sent = sink.send(title, body, "")
        # mark the day done when sent, when there was nothing to send, or when there is no topic;
        # a failed push is tried again next hour
        if sent:
            record_digest(st, picked, now)
        if sent or not picked or isinstance(sink, NoTopicSink):
            st["last_digest_day"] = today
            st["last_digest_at"] = now.timestamp()
        digest_note = (f"sent, {len(picked)} items" if sent else "nothing logged; not sent" if not picked
                       else "no topic set; not sent" if isinstance(sink, NoTopicSink) else "push failed; retry next hour")
        print(f"  digest: {digest_note}")
    st["last_run_hour"] = hour
    if dw_keys is not None:
        st["deathwatch_keys"] = dw_keys
        st["last_deathwatch_day"] = today
    STATE.write_text(json.dumps(st, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    HEARTBEAT.write_text(json.dumps({
        "last_radar_run": iso_et(now), "sources_ok": ok, "sources_failed": failed,
        "new_items": len(out), "tier1_pushed": tier1,
        "pushes_today": st["push_days"].get(today, 0), "rows_archived": moved,
        "last_digest": iso_et(datetime.fromtimestamp(st["last_digest_at"], timezone.utc)) if st.get("last_digest_at") else "",
        "digest_this_run": digest_note,
        "push_topic_set": bool(topic),
    }, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


def run_test_push():
    topic = os.environ.get("FAFNIR_NTFY_TOPIC", "").strip()
    if not topic:
        print("FAFNIR_NTFY_TOPIC is not set", file=sys.stderr)
        return 2
    now = now_utc()
    sink = NtfySink(Fetcher(), topic)
    ok = sink.send("FÁFNIR: TEST: radar push check",
                   "This is a TEST push from the Fáfnir radar, not a real event. If you can read this, "
                   f"the topic works. Real pushes look like: 'FÁFNIR: SHUTDOWN: <who>'. Sent {ampm(now, True)}.",
                   "")
    print("test push sent" if ok else "test push FAILED")
    return 0 if ok else 1


# ---------- backtest ----------

def run_backtest(start_s, end_s, out_path, gn_days=None, cache=None):
    """Replay a past window hour by hour with the same rules. HN points are TODAY's totals (hindsight),
    so the HN rule is optimistic. RSS feeds only hold their latest items, so they cover only the
    last few days. Deathwatch has no history and is left out. cache: a file of fetched items; if it
    exists it is replayed without fetching anything, otherwise it is written after fetching."""
    s = datetime.fromisoformat(start_s).replace(tzinfo=timezone.utc)
    e = datetime.fromisoformat(end_s).replace(tzinfo=timezone.utc) + timedelta(days=1)
    e = min(e, now_utc())
    fetcher = Fetcher(pause=1.5, gn_pause=8.0)
    items, report = [], {"window": [start_s, end_s], "sources": {}, "failed": {}}
    if cache and Path(cache).exists():
        saved = json.loads(Path(cache).read_text(encoding="utf-8"))
        report["sources"], report["failed"] = saved["sources"], saved["failed"]
        items = [dict(i, ts=datetime.fromisoformat(i["ts"])) for i in saved["items"]]
        return replay(items, s, e, report, fetcher, out_path, start_s, end_s)

    def attempt(name, job):
        try:
            got = job()
            items.extend(got)
            report["sources"][name] = report["sources"].get(name, 0) + len(got)
        except Exception as ex:
            report["failed"].setdefault(name, []).append(str(ex)[:200])

    attempt("Hacker News", lambda: hn_fetch(fetcher, s, e, per_page=1000))
    for name, url in RSS_FEEDS:
        attempt(name, lambda name=name, url=url: rss_fetch(fetcher, name, url, s))
    d = s
    while d < e:
        if gn_days and f"{d:%Y-%m-%d}" not in gn_days:
            d += timedelta(days=1)
            continue
        for q in GN_QUERIES:
            attempt(f"Google News {q}", lambda q=q, d=d: gn_fetch(fetcher, q, d, day=d))
        d += timedelta(days=1)
    attempt("Federal Register", lambda: fr_fetch(fetcher, s, e))
    if cache:
        Path(cache).write_text(json.dumps({"sources": report["sources"], "failed": report["failed"],
                                           "items": [dict(i, ts=i["ts"].isoformat()) for i in items]},
                                          ensure_ascii=False), encoding="utf-8")
    return replay(items, s, e, report, fetcher, out_path, start_s, end_s)


def replay(items, s, e, report, fetcher, out_path, start_s, end_s):
    """Each item is seen by the first hourly run after it was published."""
    st = fresh_state()
    sink = PrintSink(verbose=False)
    by_hour = {}
    for it in items:
        if not (s <= it["ts"] < e):
            continue
        run_at = (it["ts"] + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
        by_hour.setdefault(run_at, []).append(it)
    all_rows = []
    run_at = s.replace(minute=0, second=0, microsecond=0)
    while run_at <= e:      # every hour, so the 8 PM digest runs even when that hour found nothing
        if run_at in by_hour:
            prune_state(st, run_at)
            new, _ = split_new(by_hour[run_at], st, run_at)
            rows = decide(new, [], st, run_at, sink)
            all_rows.extend(log_row(r, run_at) | {"family": r["family"]} for r in rows)
        if digest_due(st, run_at):
            picked, total = digest_pick(all_rows, digest_window(st, run_at), run_at.timestamp())
            if picked:
                title, body = digest_text(picked, total, run_at)
                sink.send(title, body, "", now=run_at)
                record_digest(st, picked, run_at)
            st["last_digest_day"] = f"{to_eastern(run_at):%Y-%m-%d}"
            st["last_digest_at"] = run_at.timestamp()
        run_at += timedelta(hours=1)
    report["rows"] = len(all_rows)
    report["tier1"] = [r for r in all_rows if r["tier"] == 1]
    report["held_back"] = [r for r in all_rows if r.get("why") and r["tier"] != 1]
    report["pushes"] = sink.sent
    report["all_rows"] = all_rows
    report["requests"] = fetcher.count + fetcher.gn.count
    Path(out_path).write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"backtest {start_s}..{end_s}: {len(all_rows)} rows, {len(report['tier1'])} tier 1, "
          f"{fetcher.count + fetcher.gn.count} requests; failed: {list(report['failed'])}; written to {out_path}")
    return 0


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except AttributeError:
            pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test-push", action="store_true")
    ap.add_argument("--backtest", action="store_true")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--out", default="backtest.json")
    ap.add_argument("--cache", help="backtest: file of fetched items to write, or to replay if it exists")
    ap.add_argument("--gn-days", help="backtest: comma-separated days to replay Google News for (default: all)")
    a = ap.parse_args()
    if a.test_push:
        return run_test_push()
    if a.backtest:
        return run_backtest(a.start, a.end, a.out, a.gn_days.split(",") if a.gn_days else None, a.cache)
    return run_live(dry_run=a.dry_run)


if __name__ == "__main__":
    sys.exit(main())
