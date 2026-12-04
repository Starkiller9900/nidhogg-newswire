#!/usr/bin/env python3
"""Called from poll.yml every few minutes. Starts ledger.yml once per slot (:31 past 00, 04, 08, 12, 16, 20
America/New_York). See LEDGER_COLLECT.md.

Dispatches only when the latest slot began within the last WINDOW_MIN minutes and no ledger.yml run has been
created since it began. Uses GITHUB_TOKEN (needs actions: write). Never raises: prints one line and exits 0.
"""
import datetime, json, os, sys, urllib.parse, urllib.request
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
SLOTS = tuple((h, 31) for h in (0, 4, 8, 12, 16, 20))
WINDOW_MIN = 90
WORKFLOW = "ledger.yml"


def latest_slot(now):
    cands = []
    for d in (now.date() - datetime.timedelta(days=1), now.date()):
        for h, m in SLOTS:
            t = datetime.datetime(d.year, d.month, d.day, h, m, tzinfo=NY)
            if t <= now:
                cands.append(t)
    return max(cands)


def api(method, path, body=None):
    req = urllib.request.Request(
        os.environ.get("GITHUB_API_URL", "https://api.github.com") + path,
        data=json.dumps(body).encode() if body is not None else None, method=method,
        headers={"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
                 "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = r.read()
        return json.loads(data) if data else None


def main():
    now = datetime.datetime.now(NY)
    slot = latest_slot(now)
    age = (now - slot).total_seconds() / 60
    if age > WINDOW_MIN:
        print(f"ledger dispatch: no slot due (last slot {slot:%Y-%m-%d %H:%M %Z}, {age:.0f} min ago)")
        return
    repo = os.environ["GITHUB_REPOSITORY"]
    since = slot.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    runs = api("GET", f"/repos/{repo}/actions/workflows/{WORKFLOW}/runs?"
               + urllib.parse.urlencode({"created": ">=" + since, "per_page": 5}))
    if runs.get("total_count", 0) > 0:
        print(f"ledger dispatch: slot {slot:%H:%M %Z} already has a run")
        return
    slot_id = slot.isoformat(timespec="minutes")
    api("POST", f"/repos/{repo}/actions/workflows/{WORKFLOW}/dispatches",
        {"ref": os.environ.get("LEDGER_REF") or "main", "inputs": {"mode": "live", "slot": slot_id}})
    print(f"ledger dispatch: started ledger.yml for slot {slot_id}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"ledger dispatch: error {type(e).__name__}: {e}")
    sys.exit(0)
