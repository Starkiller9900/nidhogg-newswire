import json, sys, time, datetime, re, urllib.request, urllib.error
MO = {"JAN":1,"FEB":2,"MAR":3,"APR":4,"MAY":5,"JUN":6,"JUL":7,"AUG":8,"SEP":9,"OCT":10,"NOV":11,"DEC":12}
B = "https://api.elections.kalshi.com/trade-api/v2"
ET = datetime.timezone(datetime.timedelta(hours=-5))
def g(p):
    for i in range(6):
        try:
            r = urllib.request.urlopen(urllib.request.Request(B + p, headers={"User-Agent": "nidhogg-maker/1"}), timeout=30)
            time.sleep(0.3); return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429: time.sleep(2 + 2 * i); continue
            if e.code == 403: print("403 (not circumvented):", p); return None
            print("HTTP", e.code, p); return None
        except Exception as e:
            print("EXC", e, p); time.sleep(1)
    return None
def ts(s): return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
def cents(d): return round(float(d) * 100, 2)
def best(levels): return (cents(levels[-1][0]), float(levels[-1][1])) if levels else (None, 0.0)
def size_at(levels, pc): return sum(float(s) for p, s in levels if abs(cents(p) - pc) < 1e-6)
files = [a for a in sys.argv[1:] if not a.startswith("--")]
full = "--full" in sys.argv
orders = []
for f in files:
    for ln in open(f):
        ln = ln.strip()
        if ln.startswith("{") and ln.endswith("}"):
            try: orders.append(json.loads(ln))
            except Exception: pass
now = time.time()
seen_tkr = {(o["tkr"], o["arm"]) for o in orders}
maxid = max([int(o["id"][1:]) for o in orders] + [0])
today = datetime.datetime.fromtimestamp(now, ET).date()
def day(t): return datetime.datetime.fromtimestamp(t, ET).date()
posted_today = sum(1 for o in orders if o["arm"] == "NO" and day(o["tpost"]) == today)
ev_count = {}
for o in orders:
    if o["arm"] == "NO": ev_count[o["ev"]] = ev_count.get(o["ev"], 0) + 1
if full:
    series = [x["ticker"] for x in (g("/series?category=Mentions") or {}).get("series", [])]
else:
    series = open("active_series.txt").read().split()
mk = []
for s in series:
    cur = None
    while True:
        m = g(f"/markets?series_ticker={s}&status=open&limit=200" + (f"&cursor={cur}" if cur else ""))
        if not m: break
        mk += m["markets"]; cur = m.get("cursor")
        if not cur: break
print("series scanned", len(series), "open markets", len(mk))
if full: open("active_series_new.txt", "w").write(" ".join(sorted({x["event_ticker"].split("-")[0] for x in mk})))
def calldate(x):
    r = re.search(r"-(\d{2})([A-Z]{3})(\d{2})", x["event_ticker"])
    return datetime.date(2000 + int(r[1]), MO[r[2]], int(r[3])) if r and r[2] in MO else None
cand = []
for x in mk:
    d = calldate(x)
    if d is None:
        if 3600 < ts(x["expected_expiration_time"]) - now <= 10 * 86400: cand.append((datetime.date(2100, 1, 1), x))
    elif 1 <= (d - today).days <= 10: cand.append((d, x))
cand.sort(key=lambda z: (z[0], z[1]["ticker"]))
cand = [z[1] for z in cand]
new = []; elig = 0
for x in cand:
    t = x["ticker"]
    if (t, "NO") in seen_tkr: continue
    if posted_today + len([n for n in new if n["arm"] == "NO"]) >= 30: break
    if ev_count.get(x["event_ticker"], 0) >= 3: continue
    ob = g(f"/markets/{t}/orderbook")
    if not ob: continue
    o = ob["orderbook_fp"]; yb, yq = best(o.get("yes_dollars", [])); nb, nq = best(o.get("no_dollars", []))
    if yb is None or nb is None: continue
    if not (30 <= nb <= 65): continue
    elig += 1; maxid += 1
    ev_count[x["event_ticker"]] = ev_count.get(x["event_ticker"], 0) + 1
    new.append({"id": f"M{maxid:04d}", "tkr": t, "ev": x["event_ticker"], "arm": "NO", "tpost": int(time.time()),
                "p": nb, "qa": size_at(o["no_dollars"], nb), "bidtop": nb, "asktop": round(100 - yb, 2),
                "st": "P", "tfill": None, "res": None, "pnl0": None, "pnl1": None})
    if elig % 3 == 0 and (t, "YES") not in seen_tkr:
        maxid += 1
        new.append({"id": f"M{maxid:04d}", "tkr": t, "ev": x["event_ticker"], "arm": "YES", "tpost": int(time.time()),
                    "p": yb, "qa": size_at(o["yes_dollars"], yb), "bidtop": yb, "asktop": round(100 - nb, 2),
                    "st": "P", "tfill": None, "res": None, "pnl0": None, "pnl1": None})
print("candidates in window", len(cand), "new NO+control orders", len(new))
def trades_since(t, t0):
    out = []; cur = None
    while True:
        r = g(f"/markets/trades?ticker={t}&min_ts={int(t0)}&limit=1000" + (f"&cursor={cur}" if cur else ""))
        if not r: return None
        out += r["trades"]; cur = r.get("cursor")
        if not cur or not r["trades"]: break
    return sorted(out, key=lambda z: z["created_time"])
upd = {}
for o in orders:
    if o["st"] in ("S", "X"): continue
    o2 = dict(o)
    if o["st"] == "P":
        tr = trades_since(o["tkr"], o["tpost"])
        if tr is not None:
            cum = 0.0
            for z in tr:
                if ts(z["created_time"]) < o["tpost"]: continue
                if o["arm"] == "NO":
                    if z["taker_side"] != "yes": continue
                    px = cents(z["no_price_dollars"])
                else:
                    if z["taker_side"] != "no": continue
                    px = cents(z["yes_price_dollars"])
                if px > o["p"] + 1e-6: hit = True
                elif abs(px - o["p"]) < 1e-6:
                    cum += float(z["count_fp"]); hit = cum > o["qa"]
                else: hit = False
                if hit:
                    o2["st"] = "F"; o2["tfill"] = int(ts(z["created_time"])); break
    m = g(f"/markets/{o['tkr']}")
    if m:
        m = m["market"]; res = m.get("result")
        if m["status"] in ("finalized", "settled") and res in ("yes", "no"):
            o2["res"] = res
            win = (res == "no") if o["arm"] == "NO" else (res == "yes")
            if o2["st"] == "F":
                o2["st"] = "S"; c = o["p"] / 100
                o2["pnl0"] = round((1 - c) if win else -c, 4); o2["pnl1"] = round(o2["pnl0"] - 0.01, 4)
            else:
                o2["st"] = "X"; o2["ww"] = 1 if win else 0
    if o2 != o: upd[o["id"]] = o2
print("NEW")
for n in new: print(json.dumps(n, separators=(",", ":")))
print("UPD")
for k, v in upd.items(): print(json.dumps(v, separators=(",", ":")))
allo = [upd.get(o["id"], o) for o in orders] + new
no = [o for o in allo if o["arm"] == "NO"]
ns = [o for o in no if o["st"] == "S"]
cost = sum(o["p"] / 100 for o in ns)
print("TALLY: orders %d, filled %d, settled %d, NO-arm filled-and-settled %d, cost %.4f, profit0 %.4f, profit1 %.4f" % (
    len(allo), len([o for o in allo if o["st"] in ("F", "S")]), len([o for o in allo if o["st"] == "S"]), len(ns), cost,
    sum(o["pnl0"] for o in ns), sum(o["pnl1"] for o in ns)))
