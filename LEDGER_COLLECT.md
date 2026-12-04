# News ledger collector

## The question

Can a free GitHub Actions job collect the raw news-ledger inputs every 4 hours, completely and on time, so that the once-a-day Claude ledger run only has to **judge** the rows, never **collect** them?

This is log only. It sends no pushes, no alerts and no ntfy messages.

## Pass criteria

1. Each run happens at :31 past 00, 04, 08, 12, 16 and 20 America/New_York, and appends rows to `ledger_raw/YYYY-MM-DD.jsonl`, named by the ET date.
2. Every row has exactly these fields: `type`, `time_et`, `source`, `title` (200 characters at most), `url` and `extra`. `type` is one of TAPE, FILING, POLICY, DATA, NEWS or SHOCK.
3. All six types are collected on every run. A source that fails is recorded in the heartbeat and never stops the other sources.
4. `ledger_raw/heartbeat.json` shows the last run and, for each source, its status (`OK`, `HTTP <code>` or the error) and its row count.
5. A day's file stays under about 300 KB. Any rows dropped to stay under that cap are counted in the heartbeat, never dropped silently.
6. The same item is not logged twice on consecutive runs (see "Dedupe").
7. The collector never touches anything under `maker/`, and never touches the maker dispatch step in `poll.yml`.

## Blocks are recorded, never worked around

When a host answers 403, 429 or any other error, the collector records the status in the heartbeat and moves on to the next source. It does not retry with a different identity, add browser headers, switch to a mirror or use a proxy.
Each host gets one honest User-Agent, fixed in the code before the first request. sec.gov and bls.gov get `nidhogg-research belmontnexussystems@gmail.com`, the contact form both of them ask for; every other host gets `nidhogg-research`. A 403 or 429 skips that host for the rest of the run.

## Sources and rows

| type | source | what is logged |
|---|---|---|
| TAPE | Yahoo chart data | SPY, QQQ, ^VIX, NVDA, MU, DELL, USO, TLT and BTC-USD: last price and percent change against the previous close. This is one daily-chart request per symbol, using the price watcher's own fetch code (`watch_prices.Yahoo`): the same User-Agent, 2 to 4 seconds between requests, and a stop on 403 or 429. That adds 9 requests per run, 54 per day. |
| FILING | SEC EDGAR current 8-K atom feed | Each 8-K since the last run: company, ticker (looked up in sec.gov's `company_tickers.json`), CIK, item numbers and form. It reads at most 5 pages of 100, keeping at least 0.5 s between requests (under 2 per second). |
| POLICY | Federal Register | Presidential documents (by publication date), plus every document on the public-inspection list, timed by `filed_at`. |
| DATA | Fed press-release RSS; BLS and BEA `.ics` calendars | Fed press releases since the last run. BLS and BEA releases due in the next 48 hours. Each release is logged once, the first time it comes into that window. |
| NEWS | BBC Business and NYT Business RSS | Items published since the last run. `pubDate` is in GMT and is converted to ET. |
| SHOCK | FAA airport status; NWS alerts | FAA ground stops and airport closures, plus NWS active alerts of Severe or Extreme severity. |

**Window:** each run looks back to the previous successful run, minus a 30-minute overlap. The lookback is at least 4 hours and at most 24 hours; the first run looks back 4 hours.
**Dedupe:** `ledger_raw/state.json` keeps the keys seen in the last 3 days, so the overlap never logs an item twice. An FAA event or NWS alert that is still active on the next run is not logged again. The one exception is an FAA ground stop whose end time changes: it is logged again with the new end time, so the ledger shows the extension.
**Size cap:** the sources are written in this order: TAPE, DATA, POLICY presidential documents, FILING, NEWS, SHOCK, then the public-inspection list. A row that would take the day's file past 300,000 bytes is dropped, and the drop is counted.

## Trigger

This works like the maker. `poll.yml`, which cron-job.org already starts every 5 minutes, gains one **separate** new step that runs `ledger_dispatch.py`. That step starts `ledger.yml` with `GITHUB_TOKEN` when one of the :31 slots has started within the last 90 minutes and no ledger run has been created since it started.
The step runs only while the repo variable `LEDGER_SCHEDULE` is `on`, so it is off until that variable is set. The step sits after the maker dispatch step, and that step is not changed.
