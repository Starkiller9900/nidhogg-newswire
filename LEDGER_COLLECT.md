# News ledger collector

## The question

Can a free GitHub Actions job collect the raw news-ledger inputs every 4 hours, completely and on time, so that the once-a-day Claude ledger run only has to **judge** the rows, never **collect** them?

This is log only. It sends no pushes, no alerts and no ntfy messages.

## Pass criteria

1. Each run happens at :31 past 00, 04, 08, 12, 16 and 20 America/New_York, and appends rows to `ledger_raw/YYYY-MM-DD.jsonl`, named by the ET date.
2. Every row has exactly these fields: `type`, `time_et`, `source`, `title` (200 characters at most), `url` and `extra`. `type` is one of TAPE, FILING, POLICY, DATA, NEWS or SHOCK.
3. All six types are collected on every run. A source that fails is recorded in the heartbeat and never stops the other sources.
4. `ledger_raw/heartbeat.json` shows the last run and, for each source, its status (`OK`, `HTTP <code>` or the error) and its row count.
5. A day's file stays under about 300 KB. Only public-inspection rows can be dropped to stay under that cap, and every drop is counted in the heartbeat.
6. The same item is not logged twice on consecutive runs (see "Dedupe").
7. Every run rebuilds `ledger_raw/digest-YYYY-MM-DD.md` (target under 15 KB, see "Daily digest").
8. The collector never touches anything under `maker/`, and never touches the maker dispatch step in `poll.yml`.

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
**Size cap:** only public-inspection rows can be dropped. A public-inspection row that would take the day's file past 300,000 bytes is dropped, and the heartbeat counts it in `rows_dropped_for_size`, for this run and for the day. TAPE, FILING, SHOCK and DATA rows are never dropped, and neither are presidential documents or news. They are always written, even past the cap.

## Daily digest

Every run also rebuilds `ledger_raw/digest-YYYY-MM-DD.md` from all of that day's raw rows, so the daily Claude run can read the digest instead of the raw file. The target is under 15 KB. The digest never deletes or changes raw rows. Its sections, in order:

1. **TAPE:** the latest sample for each symbol, with its percent change against the previous close, plus the high and low of the day's sampled moves. There are 6 samples a day, so the high and low are of the samples, not true intraday extremes.
2. **SHOCK:** every FAA and NWS row.
3. **FILING:**
   - every 8-K from the watch list: Dell, Deere, Nvidia, Micron, ASE Technology, EMCOR, NetApp, Analog Devices, CAT, Hubbell, Williams and Century Aluminum. Each is matched by ticker, or by name when the filing has no ticker.
   - then any 8-K from a company with a ticker that has item 1.01, 1.02, 2.02, 2.05, 5.02 or 8.01.
   - at most 40 lines, with a count of the 8-Ks left out.
4. **POLICY:** every presidential document in full. From the public-inspection list, only the titles containing tariff, export, sanction, critical mineral, semiconductor, energy or trade, plus a count of the rest.
5. **DATA:** every Fed, BLS and BEA row.
6. **NEWS:** all BBC and NYT titles, with duplicates removed.
7. **Footer:** a count of everything left out, per source, including any raw rows the cap dropped that day, so nothing is dropped silently.

Nothing is cut to meet the 15 KB target. If a digest goes over it, the digest ends with a note saying so, and the heartbeat sets `digest_over_target`. The heartbeat also records `digest_bytes`.
`python3 -I collect_ledger.py --digest-only YYYY-MM-DD` rebuilds a day's digest from its raw file without fetching anything.

## Trigger

This works like the maker. `poll.yml`, which cron-job.org already starts every 5 minutes, gains one **separate** new step that runs `ledger_dispatch.py`. That step starts `ledger.yml` with `GITHUB_TOKEN` when one of the :31 slots has started within the last 90 minutes and no ledger run has been created since it started.
The step runs only while the repo variable `LEDGER_SCHEDULE` is `on`, so it is off until that variable is set. The step sits after the maker dispatch step, and that step is not changed.
