# lz-web-monitor

Availability and version monitor for <https://www.leteckezazitky.sk>, running on GitHub Actions.
Plain Python (stdlib only), no AI, no third-party actions except `actions/checkout` pinned to a commit SHA.

## What it checks

All requests use an iPhone Safari User-Agent, a 30 s timeout, no redirects (a 301/302 counts as a non-200 page,
a timeout or connection error is code `000`) and a cache-busting query parameter on HTML pages.
Assets are found with the regex `/_nuxt/[a-z0-9/]*\.(js|css)` (lower-case only, same as the original scripts;
it would miss mixed-case file names if the site ever moves to a build that uses them).

### Hourly check (`hourly`)
- Pages `/`, `/produkty/letecky-simulator-bratislava`, `/nakupny-kosik`, `/vianocny-darcek`, 2 rounds.
- Every `/_nuxt/` file of every page is requested; the product page must contain `Vložiť do košíka`.
- Result type, first match wins: `nedostupny` (a page not 200) → `verzie` (a `/_nuxt/` file not 200, or more than
  one asset set for a page) → `obsah` (a 200 page without `/_nuxt/` files, or no cart button) → `pomaly`
  (at least 3 page loads over 10 s) → OK.
- A problem is confirmed by a second run 180 s later; only the second run is reported.
- Runs 7:00–23:59 Europe/Bratislava, all year. Repository variable `HOURLY_UNTIL` (`YYYY-MM-DD`, empty = no end)
  stops the scheduled hourly check after that date (manual runs still work).

### Daily deep check (`deep`)
- Pages `/`, `/nakupny-kosik`, `/kategorie/akrobaticke-lety`, 5 rounds, every `/_nuxt/` file each round
  (samples intermittent 404s of assets).
- If the first pass has a page that is not 200 or has no `/_nuxt/` files, the whole check is rerun after 120 s
  and only the rerun is classified.
- Types: `nedostupny` → `verzie` → `obsah` → OK.
- Once a day at 6:39 local time; the later cron fires (until 9:59 local) are retries if a run was dropped, aborted or
  its e-mail could not be sent. Manual deep runs do not mark the day as done.

### Time budget
Every request has a hard 30 s limit (whole request, DNS included, like `curl -m 30`). Within one pass the script stops
requesting new assets and pages after 9 minutes. Skipped assets count as failing only if no asset at all could be
checked; skipped pages are only reported (`budget_skipped_pages`), not treated as down. Worst case for a job is about
24 minutes; the job timeout is 30 minutes.

## Alerts

Plain-text e-mails in Slovak, sent via SMTP (STARTTLS) from secret `SMTP_USER` to secret `ALERT_TO`.

- **Problem**: sent unless the same type is already open and was alerted less than 3 h ago. A different type is
  alerted immediately and replaces the open problem.
- **Recovery**: a problem opened by the hourly check closes after 2 consecutive OK hourly runs; a problem opened
  by the deep check (or confirmed by it while open) closes only on the next OK deep run (scheduled or manual). At most one OK e-mail per 3 h.
- **Weekly summary**: the first scheduled run on Monday from 6:00 local (or later in the week if Monday was
  missed) sends run counts vs. expected, problems, alerts, aborted runs and the longest gap between hourly runs
  (night 0:00–7:00 not counted). The incident start is kept when the problem type changes, so the duration in the OK
  e-mail covers the whole incident. This proves the monitor is alive.
- No internet on the runner (two failed requests to google.com, 30 s apart), an SMTP failure (after one retry)
  or a crash fail the job, so GitHub sends its standard "failed workflow" notification to the repository owner.
  An e-mail that was not sent is never recorded as sent.

State (`state.json`) lives on the orphan branch `state` and is committed by `github-actions[bot]`.
Runs outside the active window do not commit.

## Schedules

GitHub cron is UTC and can be delayed (top of the hour is the busiest), so the crons use odd minutes and the script
decides by Europe/Bratislava time; no change is needed for daylight saving time.

| cron (UTC) | mode |
|---|---|
| `17 * * * *` | hourly |
| `39 4,5,6,7 * * *` | deep |
| `23 3 1 * *` | keepalive |

After the repository is created, GitHub can take a few hours before the first scheduled run fires.

The mode is chosen by the exact cron string; a deep fire never runs the hourly check and vice versa.
The monitor job uses the concurrency group `lz-monitor` without cancelling: runs never overlap, but GitHub keeps
only one pending run, so a newer pending run replaces an older queued one.

### Keepalive
GitHub disables scheduled workflows of a public repository after 60 days without repository activity, and the docs do
not say whether commits pushed with `GITHUB_TOKEN` count. To be safe, a monthly job calls
`PUT /repos/{owner}/{repo}/actions/workflows/monitor.yml/enable` with `actions: write`, which resets the timer.

## Run manually

Actions → *LZ web monitor* → *Run workflow*:

- `mode`: `hourly`, `deep` or `weekly` (sends the weekly summary as a test, counters are not reset),
- `simulate`: `down` adds the non-existing page `/lz-monitor-test-404` (real alert path, real e-mail),
- `dry_run`: no e-mail, no state write,
- `ignore_hours`: run the hourly check outside 7:00–23:59.

Locally (Python 3.9+):

```bash
python3 monitor.py --mode hourly --dry-run --ignore-hours
python3 monitor.py --mode deep --dry-run
python3 -m unittest discover -s tests
```

On macOS with the python.org build, set `SSL_CERT_FILE=/etc/ssl/cert.pem` if HTTPS fails with a certificate error.

## Configuration

Settings → Secrets and variables → Actions:

| name | kind | meaning |
|---|---|---|
| `SMTP_USER` | secret | sender account and login |
| `SMTP_PASS` | secret | app password of the sender |
| `ALERT_TO` | secret | recipient(s), comma-separated |
| `SMTP_HOST` | variable | default `smtp.gmail.com` |
| `SMTP_PORT` | variable | default `587` |
| `HOURLY_UNTIL` | variable | last day of the hourly check, empty = all year |

To change the recipient, edit the `ALERT_TO` secret. To change a schedule, edit the cron in
`.github/workflows/monitor.yml` **and** the matching constant (`CRON_HOURLY`, `CRON_DEEP`) in `monitor.py`.
