# Maker paper test: port from the Claude scheduled task to GitHub Actions

## The question

The question here is not whether the maker strategy works. It is this: **can GitHub Actions run the pre-registered maker paper test exactly as the Claude scheduled task runs it, so that the log continues without a break?**
Only the runner changes. The test logic, the rules and the log format stay the same.

## What counts as pass

The port passes when all of these hold:

1. `maker/maker.py` is byte-identical to the `maker.py` the Claude task runs
   (sha256 `739576346e3b1d630259d751d63aa819bac79bf75ffe48c0fcd60caeddc6cdea`, which every heartbeat records).
2. The dry run against the seed log (`MAKER_DRYRUN.txt`) agrees with the Claude task's next run of its own:
   - the same UPD set: the same orders move to F, S or X, with the same `tfill`, `res`, `pnl0` and `pnl1`. A fill or settlement that happened between the two runs may show up in only one of them, and the comparison allows for that.
   - the NEW orders follow the same rules. They can differ only in three ways: the books moved between the two runs, the two runs scanned different series (deviation D4, below), or the Claude log had already gone past M0128.
3. When it goes live, each run writes `maker/heartbeat.json`, and every 403 or HTTP error is recorded there, never worked around.
4. The Claude task is switched off only after the user has compared the two runs, and the user does that step. Before go-live, `maker/log.jsonl` is re-seeded from the Claude task's latest log, not from this seed snapshot.

This document does not compute a verdict on the strategy, and neither does any file in `maker/`.

## What will NOT change

- **Window:** the call date in the event ticker is 1 to 10 ET days out. If a ticker has no date, its expected expiration must be more than 1 hour and at most 10 days away.
- **Price band:** an order is posted only when the best NO bid is 30 to 65c, inclusive. The NO order is posted at that best bid, joining the queue rather than improving the price.
- **Caps:** at most 3 NO orders per event, counting the whole log. At most 30 NO orders per ET day. Once that day's cap is reached, the scan stops.
- **Fill rule:** only trades after `tpost` count, and only trades whose taker is on the opposite side. A trade at a price better than ours fills the order at once. Trades at our price fill it only once their cumulative count is more than the queue ahead at posting (`qa`).
- **One order per market per arm:** a ticker that already has a NO order gets no new one.
- **Control:** every 3rd eligible market also gets a CONTROL YES order at the best YES bid, unless that market already has a YES order.
- **Settlement and P&L:** `pnl0` is 1-c for a win and -c for a loss, per contract. `pnl1` is `pnl0` minus 1c. An unfilled order closes as X, with `ww` showing whether it would have won.
- **The TALLY line:** it is unchanged.

## What changes (the allowed changes)

| Change | Detail |
|---|---|
| Input and output paths | The log moves to `maker/log.jsonl`. `maker.py` runs from a temporary folder, so its `active_series_new.txt` side file is never committed. None of `maker.py`'s code is edited. |
| Wrapper `maker/run.py` | Runs `maker.py`, then applies its NEW lines (appended) and UPD lines (each replaces the line with the same `id`; the other lines stay byte-for-byte) to `maker/log.jsonl`. It writes the heartbeat, the tally and the one-time milestone push. If `maker.py` fails, or its output does not parse, the log is left untouched. |
| `--full` series scan on every run | The old `active_series.txt` list is missing 7 series. Scanning every Mentions series on every run is logged as **part of deviation D4**. |
| Runner and schedule | `.github/workflows/maker.yml`, started at 06:23, 14:23 and 22:23 America/New_York (see "Trigger" below). |
| Heartbeat | `maker/heartbeat.json`: last run time, orders loaded, new orders, new fills, newly settled, and every 403, HTTP error and exception line. |
| Daily tally | The 22:23 run also writes `maker/tally.txt`, as descriptive counts only. |
| Milestone push | When 150 NO orders are filled and settled, across 100 or more events, and 14 or more days have passed since 22 Nov 2026, the wrapper sends one ntfy push reading "maker check reached". `maker/milestone.json` records that it was sent, so it is never sent twice. |

## Known quirk kept on purpose: ET is hard-coded as UTC-5

`maker.py` sets `ET = UTC-5` and does not follow daylight saving time. It is left as it is.
From **14 Mar 2027**, when DST starts, the script's day boundary falls at 01:00 local time instead of midnight, which is one hour later. That moves the 30-a-day cap, the "posted today" count and the 1-to-10-day call-date window by one hour. The runs themselves stay at 06:23, 14:23 and 22:23 local time all year, because the workflow and the dispatcher compute ET with `zoneinfo`. Only `maker.py`'s own date arithmetic shifts.

## Trigger

`poll.yml`, which cron-job.org already starts every 5 minutes, gains one step, `maker/dispatch.py`. It uses `zoneinfo` to find the latest 06:23, 14:23 or 22:23 America/New_York slot. If that slot started within the last 90 minutes and no maker run has been created since it started, the step dispatches `maker.yml` with `GITHUB_TOKEN`. This needs no new secret and no change on cron-job.org. A `workflow_dispatch` sent with `GITHUB_TOKEN` is one of the events allowed to start a workflow.
`maker.yml` checks again on its own: it skips a slot that the heartbeat already records as done.

**Off until switched on:** the dispatch step runs only when the repo variable `MAKER_SCHEDULE` is `on`. To set it, open Settings, then Secrets and variables, then Actions, then Variables.
`maker.yml` has no `schedule:` trigger of its own.
