#!/usr/bin/env python3
"""Fafnir source reachability probe. Log only. See SOURCES_TEST.md.

Honest User-Agent, no cookies, no retries, at most 1 request per 3 s. A 403/429 is recorded and
that host is left alone for the rest of the run.

Usage: python3 -I sources_probe.py --where pc|runner --out results.json [--yt ID,ID,ID]
"""
import argparse
import datetime as dt
import gzip
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

UA = "nidhogg-research"
GAP = 3.0
BURST = 10
SUBS = ["selfhosted", "smallbusiness", "sweatystartup", "SaaS"]


def gh_search_url():
    since = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    q = f'"alternative to" created:>={since}'
    return ("https://api.github.com/search/repositories?"
            + urllib.parse.urlencode({"q": q, "sort": "stars", "order": "desc", "per_page": 30}))


def build_groups(where, yt_ids):
    g = [
        ("github_search", "json:items", [gh_search_url()], {}),
        ("hn_front_page", "json:hits", ["https://hn.algolia.com/api/v1/search?tags=front_page"], {}),
        ("hn_show_hn", "json:hits", ["https://hn.algolia.com/api/v1/search_by_date?tags=show_hn"], {}),
        ("google_trends_rss", "xml", ["https://trends.google.com/trending/rss?geo=US"], {}),
        ("google_trends_rss_legacy", "xml",
         ["https://trends.google.com/trends/trendingsearches/daily/rss?geo=US"], {"burst": False}),
        ("reddit_rss", "xml", [f"https://www.reddit.com/r/{s}/.rss" for s in SUBS], {}),
        ("producthunt_home", "ph", ["https://www.producthunt.com/"], {}),
        ("reddit_json", "json:reddit", [f"https://www.reddit.com/r/{s}/.json" for s in SUBS], {}),
        ("youtube_rss", "xml",
         [f"https://www.youtube.com/feeds/videos.xml?channel_id={c}" for c in yt_ids], {}),
    ]
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if where == "runner" and tok:
        g.insert(1, ("github_search_with_GITHUB_TOKEN", "json:items", [gh_search_url()],
                     {"auth": tok}))
    return g


def parse(kind, body):
    """Return (parsable, item_count, note)."""
    try:
        if kind.startswith("json"):
            d = json.loads(body)
            if kind == "json:reddit":
                items = d.get("data", {}).get("children", [])
            else:
                items = d.get(kind.split(":")[1], [])
            return (len(items) > 0, len(items), "")
        if kind == "xml":
            root = ET.fromstring(body)
            n = sum(1 for e in root.iter() if e.tag.split("}")[-1] in ("item", "entry"))
            return (n > 0, n, "")
        if kind == "ph":
            t = body.decode("utf-8", "replace")
            low = t.lower()
            if "just a moment" in low or "cf-chl" in low or "challenge-platform" in low:
                return (False, 0, "bot challenge page")
            n = len(set(re.findall(r'/products/([a-z0-9-]+)', t)))
            n2 = len(set(re.findall(r'/posts/([a-z0-9-]+)', t)))
            has_data = "__NEXT_DATA__" in t or "__APOLLO" in t or "ApolloSSRDataTransport" in t
            return (has_data and (n + n2) > 0, n + n2,
                    f"embedded data={'yes' if has_data else 'no'}, product/post links={n + n2}")
    except Exception as e:  # noqa: BLE001
        return (False, 0, f"parse error: {type(e).__name__}: {str(e)[:80]}")
    return (False, 0, "unknown kind")


class Fetcher:
    def __init__(self):
        self.last = 0.0
        self.blocked_hosts = {}

    def get(self, url, auth=None):
        wait = GAP - (time.monotonic() - self.last)
        if wait > 0:
            time.sleep(wait)
        hdrs = {"User-Agent": UA, "Accept-Encoding": "gzip"}
        if auth:
            hdrs["Authorization"] = f"Bearer {auth}"
        req = urllib.request.Request(url, headers=hdrs)
        t0 = time.monotonic()
        rec = {"url": url if not auth else url + "  [GITHUB_TOKEN]", "at": dt.datetime.utcnow().isoformat() + "Z"}
        body = b""
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                rec["status"] = r.status
                h = r.headers
                body = r.read()
        except urllib.error.HTTPError as e:
            rec["status"] = e.code
            h = e.headers
            try:
                body = e.read()
            except Exception:  # noqa: BLE001
                body = b""
        except Exception as e:  # noqa: BLE001
            rec["status"] = None
            rec["error"] = f"{type(e).__name__}: {str(e)[:120]}"
            h = {}
        self.last = time.monotonic()
        if h and (h.get("Content-Encoding") or "").lower() == "gzip":
            try:
                body = gzip.decompress(body)
            except Exception:  # noqa: BLE001
                pass
        rec["ms"] = int((self.last - t0) * 1000)
        rec["bytes"] = len(body)
        if h:
            rec["content_type"] = h.get("Content-Type")
            keep = {}
            for k in ("Retry-After", "X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset",
                      "x-ratelimit-remaining", "x-ratelimit-used", "x-ratelimit-reset", "Server",
                      "cf-mitigated"):
                v = h.get(k)
                if v is not None:
                    keep[k] = v
            rec["headers"] = keep
        return rec, body


def host(url, auth=None):
    h = urllib.parse.urlparse(url).hostname
    return h + " (with token)" if auth else h


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--where", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--yt", default=os.environ.get("YT_CHANNELS", ""))
    a = ap.parse_args()
    yt = [c.strip() for c in a.yt.split(",") if c.strip()]
    groups = build_groups(a.where, yt)
    f = Fetcher()
    out = {"where": a.where, "ua": UA, "gap_s": GAP, "burst": BURST,
           "started": dt.datetime.utcnow().isoformat() + "Z", "groups": {}}

    # Phase A: first contact, one request per endpoint.
    for name, kind, urls, opt in groups:
        G = out["groups"].setdefault(name, {"kind": kind, "first": [], "burst": [], "note": ""})
        if not urls:
            G["note"] = "not tested: no channel IDs given"
            continue
        for u in urls:
            rec, body = f.get(u, opt.get("auth"))
            rec["parsable"], rec["items"], rec["parse_note"] = parse(kind, body)
            G["first"].append(rec)
            print(f"[A] {name:32s} {rec.get('status')} {rec['bytes']:>8}B items={rec['items']} {rec['parse_note']}",
                  flush=True)
            if rec.get("status") in (403, 429):
                f.blocked_hosts.setdefault(host(u, opt.get("auth")), f"{rec['status']} on first contact ({name})")

    # Phase B: sustained 1 per 3 s.
    for name, kind, urls, opt in groups:
        G = out["groups"][name]
        if not urls or opt.get("burst") is False:
            G["burst_note"] = "no burst (not applicable)"
            continue
        if any(r.get("status") in (403, 429) for r in G["first"]):
            G["burst_note"] = "skipped: 403/429 on first contact"
            continue
        hk = host(urls[0], opt.get("auth"))
        if hk in f.blocked_hosts:
            G["burst_note"] = f"skipped: host already refused ({f.blocked_hosts[hk]})"
            continue
        for i in range(BURST):
            u = urls[i % len(urls)]
            rec, body = f.get(u, opt.get("auth"))
            rec["parsable"], rec["items"], _ = parse(kind, body)
            rec["n"] = i + 1
            G["burst"].append(rec)
            print(f"[B] {name:32s} #{i + 1:<2} {rec.get('status')} {rec['bytes']:>8}B", flush=True)
            if rec.get("status") in (403, 429):
                f.blocked_hosts[host(u, opt.get("auth"))] = f"{rec['status']} at burst request {i + 1} ({name})"
                G["burst_note"] = f"stopped at request {i + 1}: HTTP {rec['status']}"
                break
        else:
            G["burst_note"] = f"{BURST}/{BURST} done, no 403/429"

    out["finished"] = dt.datetime.utcnow().isoformat() + "Z"
    out["blocked_hosts"] = f.blocked_hosts
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump(out, fh, indent=1)
    print("wrote", a.out)


if __name__ == "__main__":
    main()
