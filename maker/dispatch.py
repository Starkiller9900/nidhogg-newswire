#!/usr/bin/env python3
"""Called from poll.yml every few minutes. Starts maker.yml once per slot (06:23, 14:23, 22:23 America/New_York).

Dispatches only when the latest slot began within the last WINDOW_MIN minutes and no maker.yml run has been
created since it began. Uses GITHUB_TOKEN (needs actions: write). Never raises: prints one line and exits 0.
"""
import datetime, json, os, sys, urllib.parse, urllib.request
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
SLOTS = ((6, 23), (14, 23), (22, 23))
WINDOW_MIN = 90
WORKFLOW = "maker.yml"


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
        print(f"maker dispatch: no slot due (last slot {slot:%Y-%m-%d %H:%M %Z}, {age:.0f} min ago)")
        return
    repo = os.environ["GITHUB_REPOSITORY"]
    since = slot.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    runs = api("GET", f"/repos/{repo}/actions/workflows/{WORKFLOW}/runs?"
               + urllib.parse.urlencode({"created": ">=" + since, "per_page": 5}))
    if runs.get("total_count", 0) > 0:
        print(f"maker dispatch: slot {slot:%H:%M %Z} already has a run")
        return
    slot_id = slot.isoformat(timespec="minutes")
    api("POST", f"/repos/{repo}/actions/workflows/{WORKFLOW}/dispatches",
        {"ref": os.environ.get("MAKER_REF", "main"), "inputs": {"mode": "live", "slot": slot_id}})
    print(f"maker dispatch: started maker.yml for slot {slot_id}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"maker dispatch: error {type(e).__name__}: {e}")
    sys.exit(0)
