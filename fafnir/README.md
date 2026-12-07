# FÁFNIR RADAR

Part of the Fáfnir project (new money-making ideas). **Not Nidhogg.** It only shares the
workflow that already runs every 5 minutes; it has its own files and its own phone topic.

**What it is for:** hearing on day one about "change events" that open a gap someone can fill:

- **SHUTDOWN**: a product or service shutting down and stranding paying users
- **PRICE-HIKE**: a big price increase
- **PLATFORM-OPENING**: a new platform, app store or marketplace opening to outside developers
- **RULE-DEADLINE**: a new US federal rule with a compliance deadline
- **OTHER**: matched a keyword (e.g. "acquired by") but none of the above

## When it runs

`poll.yml` (started every 5 minutes by cron-job.org) has a step "Fafnir radar". The script does
real work at most once per clock hour: it writes the hour into `radar_state.json`, and the other
runs that hour stop straight away. No new timer, no new token.

## Sources (free, public, User-Agent `fafnir-radar`)

| Source | What is read |
|---|---|
| Hacker News (Algolia API) | stories from the last 24 h matching the keyword list (24 h, not 2 h, so a story that reaches 100 points a few hours later still counts) |
| RSS | TechCrunch, The Verge, Ars Technica, Engadget (VentureBeat was dropped: it blocks automated readers) |
| Google News RSS search | `"shutting down" app`, `"shutting down" startup`, `"opens to developers"`, `"price increase" software`, `"compliance deadline" 2027`, and one combined search: (`"winding down"` OR `"sunsetting"` OR `"will stop processing"` OR `"closing down"` OR `"discontinuing"`) with (app OR software OR startup OR platform OR service). 6 requests an hour, 8 s apart, because Google News refuses quick bursts. |
| Federal Register API | final rules (type RULE) from the last 3 days whose title or summary mentions small business, website, software or accessibility |
| Archive Team Deathwatch | once a day; new lines compared with yesterday's copy |

A source that fails or says no (HTTP 403/429) is written to `heartbeat.json` and skipped. It is
never worked around.

## Tiers

**Tier 1 = phone push**, only when one of these holds:

1. a Hacker News story has 100+ points and is a SHUTDOWN or PLATFORM-OPENING,
2. the same event shows up in 2+ different sources within 24 hours (not for OTHER),
3. a Federal Register rule (matching the keywords above) has a compliance date,
4. the same event was submitted to Hacker News twice (two different posts) within 24 hours
   (`HN_REPOST_RULE = True`, turned on by Bradley 2026-12-06; not for OTHER).

Everything else is **tier 2**: logged, no push. At most **4 pushes per day** (Eastern); the same
event (same link, same headline, or same company name and type) never pushes twice.

Push title: `FÁFNIR: <TYPE>: <who/what>`. Body: the headline, the key date if there is one, the
source, the time (12-hour, Eastern), which rule fired ("Why: ...") and the link. Pushes carry a
dragon icon so they look different from Nidhogg ones.

**Daily digest:** the first run at or after 8:00 PM ET sends one push, `FÁFNIR: DAILY DIGEST`,
with the top 5 tier 2 items logged since the previous digest (at most 24 hours back), each with
its type, source and link. Change events (SHUTDOWN, PRICE-HIKE, PLATFORM-OPENING, RULE-DEADLINE)
come before OTHER. Within each, Hacker News, TechCrunch, The Verge, Ars Technica and Engadget items
come first, then Federal Register and Deathwatch, then Google News; then by score. Weather,
shop and restaurant stories are left out (and are dropped from Google News as soon as they are
fetched), and so is any Google News item without a tech word (app, software, platform, API, SaaS,
startup, developer, AI, cloud, subscription service, plugin, extension). A Google News link is
replaced by the same story's link from Hacker News or an RSS feed when the log has one, or by the
address inside older-style Google links; newer Google links are encrypted and stay as they are. Items whose event already went out as a tier 1 push
are skipped, and so are repeats of one event. It does not count toward the 4-a-day cap. If nothing
was logged, nothing is sent.

If an event that was already shown in a digest later becomes a tier 1 alert, it still pushes,
but the title and the first line start with "Update:" and name that digest.

## Files

| File | What it is |
|---|---|
| `radar.py` | the script (Python standard library only) |
| `radar.jsonl` | every item, tier 1 and 2: detected time, source, type, score, tier, title, url (+ why, key date, points) |
| `radar_state.json` | hour gate, dedupe keys, recent items, push counts, yesterday's Deathwatch lines |
| `heartbeat.json` | `last_radar_run`, which sources worked or failed, pushes today |
| `archive/` | rows older than 30 days (or the oldest rows if `radar.jsonl` passes ~300 KB) |

## Switches and commands

- Off without a commit: repo variable `FAFNIR_RADAR` = `off`.
- Phone topic: repo secret `FAFNIR_NTFY_TOPIC`. If it is missing, tier 1 items are logged with a note and nothing is sent.
- `python fafnir/radar.py --dry-run`: fetch now and print; writes and sends nothing.
- `python fafnir/radar.py --test-push`: one labeled test push to the topic.
- `python fafnir/radar.py --backtest --start 2026-11-15 --end 2026-12-06 --out report.json`: replay
  HN, Google News and the Federal Register for a past window (HN points are today's totals, so that
  rule looks better in a backtest than it will live).

Pushes are always plain UTF-8 text with links, never file attachments: ntfy turns a body over
4096 bytes (or one that is not UTF-8) into a file, so bodies are kept under 3800 bytes.
