# nidhogg-newswire

A small, free news and price watcher. Every 5 minutes cron-job.org starts the GitHub workflow,
which runs `poll.py` (it **reads** a few public websites, writes down anything that matches your
watchlist, and sends the most important matches to your phone through the free ntfy app) and then
`watch_prices.py` (it reads public Yahoo chart data and pushes big price moves).

It only reads public pages and sends phone alerts. There is **no trading code, no logins to any
exchange or brokerage, and no connection to any account.**

## What it reads

| Source | What it looks at |
|---|---|
| SEC EDGAR | the newest 100 8-K filings |
| Federal Register | the newest 20 documents (presidential documents, plus anything mentioning tariff, export control, sanction, gallium or germanium) |
| BBC Business, NYT Business | their business news RSS feeds (times converted from GMT to US Eastern) |
| FAA | airport status (ground stops, delays, closures) |
| National Weather Service | active alerts marked Extreme |
| Kalshi (public list only) | the names of companies that have a Kalshi earnings-mention series |

It never uses Cboe. It identifies itself honestly to every site. If a site says no (HTTP 403 or 429),
it skips that site for that run and writes that down. It never tries to get around a block.

## The two tiers

- **Tier 1: your phone buzzes.** An 8-K or news story naming Dell, Deere, Nvidia, Micron, ASE
  Technology, EMCOR, Analog Devices, Hewlett Packard Enterprise, HP Inc, Marvell, Lumentum, SanDisk
  or NetApp, or any item with the words tariff, export control, sanctions, gallium, germanium,
  ground stop, strike or outage.
- **Tier 2: written down quietly, no buzz.** Any 8-K or news story naming a company that has a
  Kalshi earnings-mention series, and any 8-K with item 2.02, 1.01, 5.02 or 8.01. Presidential
  documents and NWS Extreme alerts that don't hit a tier 1 word also land here.

If 3 or more sources fail in one run, you get one tier 1 push saying so (at most once an hour).

A tier 1 push reads: source and time, headline - [matched: keyword] - link.

## The price watcher

`watch_prices.py` runs right after `poll.py`. If it fails, it only writes one line in the log; the
news poll is never affected. It decides for itself when to do a full check: at most once every
10 minutes on weekdays from 4:00 AM to 8:00 PM ET, and at most once an hour otherwise (both with
1 minute of slack, because start times wobble). BTC-USD is checked on every workflow run, and so
are the S&P 500 and Nasdaq futures while US stock markets are closed (Sunday from 6 PM ET, and
weekdays 8 PM to 4 AM ET).

Symbols: SPY, QQQ, ^VIX, NVDA, MU, DELL, DE, ASX, EME, NTAP, USO, TLT, BTC-USD, CAT, HUBB, WMB, CENX, POWL,
ECVT, MP, plus three overnight gauges: ES=F (S&P 500 futures), NQ=F (Nasdaq futures) and ^N225 (Nikkei 225).
They push text like `ES=F -2.4% overnight (futures)`. ^N225 compares Yahoo's latest price with
Yahoo's own prior close.

ES=F and NQ=F are fetched as the dated quarterly contract (for example ESH27.CME), switching to the
next one on the Monday of expiry week (expiry is the third Friday of March, June, September and
December). The live price and the baseline come from the same 5-day, 5-minute request. The baseline
is the last 5-minute close before 4:00 PM ET in the last completed session (sessions start at 6 PM
ET; on a half day it is the last bar before the early close). If that session's baseline is missing,
the log says so and nothing is pushed; an older day is never used. A futures move is also not pushed
when its baseline is more than 4 days old.

It reads Yahoo's daily bars for each symbol except the gauges, and for stocks and ETFs also the 5-minute bars
including premarket and after-hours. Moves are labeled premarket, regular or after-hours.
It pushes when SPY moves 2% or more, QQQ 3%, ^VIX 15%, ES=F 2%, NQ=F 3%, ^N225 3%, anything else 8%. One push per symbol, per
kind of alert, per trading day; another only if the move grows by another full step (for example
SPY at 4%). Moves from data older than 20 hours are not pushed (so Friday's after-hours move is not
pushed again on Sunday).

**Kill lines** come only from the `KILL_LINES` repo secret (JSON, symbol to price). The numbers are
never written to this repo, the logs or the pushes. A regular close below a line pushes
`KILL LINE HIT: <symbol>`; a premarket or after-hours print below it pushes
`watch: kill line at risk: <symbol>`.

Yahoo is asked politely: honest User-Agent, one request at a time, 2 to 4 seconds apart. On HTTP
429 it waits 5 seconds and retries once; a 403 or a second 429 stops that run's price fetching.

## The chaos scanner (research log, no pushes)

`scan_chaos.py` runs after the price watcher. It never sends anything to the phone and never makes
the other steps fail. During US market hours (weekdays 9:30 AM to 4:00 PM ET) it reads Yahoo's
public **Day Gainers**, **Day Losers** and **Most Actives** lists (100 rows each), at most once
every 30 minutes (with 1 minute of slack). Yahoo's lists only include fairly large companies, so
this is not every US stock.

It writes a row to `chaos.jsonl` for a US-listed stock priced over $10, with at least 500,000
shares traded today and a 3-month average of at least 250,000, that is moving **15% or more**,
or **10% or more on at least 3x its normal volume** (today's volume so far vs the 3-month
average). One row per stock per day, plus another only if the move grows by 5 more points.
"Volume vs normal" is unreliable for new listings (under about 3 months of history) and early in the day.
If the feeds poll.py already reads produced a matching headline in `alerts.jsonl` in the last
36 hours, the row includes it. No article pages are fetched.

`chaos_heartbeat.json` is rewritten after every scan, and about once an hour while the scanner is
skipping (outside market hours), so a health check can see it is alive. To switch the scanner off
without touching code, set the repo variable `CHAOS_SCAN` to `off` (Settings, Secrets and variables,
Actions, Variables); delete the variable to switch it back on.

These rows are exploratory. They are **not** part of the pre-registered drop-fade test (large-cap
stocks falling 8%+) and must not be counted toward it.

## The files

| File | What it is |
|---|---|
| `poll.py` | the program. Runs once and stops. |
| `watchlist.json` | your lists of companies, keywords and 8-K items. Edit this to change what it watches. |
| `test_items.json` | 10 real items from 25 Nov 2026, used only by the test mode |
| `watch_prices.py` | the price watcher. Runs once and stops. |
| `.github/workflows/poll.yml` | the workflow cron-job.org starts every 5 minutes; also has a backstop schedule (every 10 minutes) |
| `seen.json` | made automatically. Remembers what was already reported so you never get the same alert twice. |
| `alerts.jsonl` | made automatically. One line per match: the item's own time, the time we saw it, tier, source, title, link. Failed sources are logged here too, with tier `error`. Price alerts have source `prices`. |
| `prices_state.json` | made automatically. The price watcher's last full run and which alerts it already sent. |
| `heartbeat.json` | made automatically, updated about once an hour: last full price run, symbols fetched, symbols failed. |
| `scan_chaos.py` | the chaos scanner. Runs once and stops. |
| `chaos.jsonl` | made automatically. One line per big mover found by the chaos scanner. |
| `chaos_state.json` | made automatically. The chaos scanner's last scan and which stocks it already logged today. |
| `chaos_heartbeat.json` | made automatically after every chaos scan: time, which lists worked or failed, rows logged. |

The very first run only remembers what is already out there. It does not send alerts or log those
items, so you won't get a flood of old news.

## Commands (if you ever run it on a computer)

```
python3 poll.py              # normal run
python3 poll.py --dry-run    # fetch and print only; sends nothing, writes nothing
python3 poll.py --test       # runs the 10 test items through the rules and sends ONE test push
python3 poll.py --last24h    # prints the last 24 hours of tier 2 matches
python3 watch_prices.py --dry-run   # fetch all 23 symbols and print the moves; sends and writes nothing
python3 watch_prices.py --test      # sends ONE fake alert labeled "TEST: price watcher"
python3 scan_chaos.py --dry-run     # read the mover lists now and print what it would log; writes nothing
```

On GitHub, the same modes are in **Actions**, **poll**, **Run workflow**: `dry-run` runs all three
programs in print-only mode, `prices-test` sends only the fake price alert.

The phone push needs the topic name in the `NTFY_TOPIC` setting. On GitHub, that's a repo secret.
The topic name is never written in this repo.

sec.gov asks every visitor to include a contact email in its User-Agent. That text comes from the
`SEC_USER_AGENT` setting, a GitHub repo secret, so no email is written in this repo. Without it,
the program sends just `nidhogg-research`, and sec.gov may refuse. That refusal shows up as a failed
source in the log.

## How to add a company

Open `watchlist.json` on GitHub, click the pencil (Edit), and:

- **For a phone alert (tier 1):** add a line inside `"companies"`, for example
  `"Intel": ["Intel"],`. The list holds every spelling to look for, e.g. `["Hewlett Packard Enterprise", "HPE"]`.
- **For the quiet log (tier 2):** add the name inside `"extra_companies"`, for example
  `"extra_companies": ["Intel", "Texas Instruments"]`.
- **A new keyword:** add it to `"keywords"`. Plurals are matched automatically (tariff matches tariffs).

Watch the commas: every line in a list except the last needs one. Click **Commit changes**, and the
next run uses the new list.

## How to turn it off

- **Pause:** on GitHub, open the **Actions** tab, click **poll** on the left, then click the **...**
  button and choose **Disable workflow**. Choose **Enable workflow** to start it again.
- **Stop phone alerts only:** delete the `NTFY_TOPIC` secret (Settings, then Secrets and variables, then Actions).
  It keeps logging quietly.
- **Remove it completely:** Settings, scroll to the bottom, **Delete this repository**.

Note that GitHub often starts its own scheduled jobs late, sometimes by 10 to 30 minutes when it's
busy. GitHub also pauses scheduled jobs in a repo that has had no commits for 60 days. If that
happens, re-enable it in the Actions tab.
