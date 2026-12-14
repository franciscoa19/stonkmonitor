# deploy/

## `com.stonkmonitor.backend.plist` — keep the backend alive

The backend used to run as a bare `nohup` process. A macOS update rebooted the
machine on 2026-09-23 and it simply never came back — silently, for ~9 hours,
while a $4k COST condor sat open. Nothing alerted; the outage looked exactly
like a quiet day. Had it happened 24h later the monitor would have missed that
condor's post-print exit entirely.

This LaunchAgent fixes that: `RunAtLoad` starts it at login, `KeepAlive` restarts
it if it dies for any reason, `ThrottleInterval` stops a hot-loop when it dies on
startup (bad .env, port in use). `WorkingDirectory` is load-bearing — config.py
resolves `.env` relative to cwd.

Install:

    cp deploy/com.stonkmonitor.backend.plist ~/Library/LaunchAgents/
    launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.stonkmonitor.backend.plist

Check / restart / remove:

    launchctl print     gui/$(id -u)/com.stonkmonitor.backend
    launchctl kickstart -k gui/$(id -u)/com.stonkmonitor.backend
    launchctl bootout   gui/$(id -u)/com.stonkmonitor.backend

**Sleep.** The agent runs uvicorn under `/usr/bin/caffeinate -i`, which holds a
`PreventUserIdleSystemSleep` assertion while the backend is alive. This Mac's
power settings idle-sleep it after one minute (`pmset -g custom` → `sleep 1`,
on battery and on AC), and a sleeping Mac runs nothing: on 2026-10-05 it slept
through 208 of 390 market-hours minutes, and on 10-06 the PEP condor was only
entered because the lid happened to be opened at 09:51. Check with:

    pmset -g assertions | grep -A1 caffeinate     # the assertion is held
    pmset -g log | grep -E " (Sleep|Wake) " | tail # no idle sleeps since

`caffeinate -i` does **not** override a closed lid ("Clamshell Sleep"), and on
battery it drains until the machine shuts down. Keep the lid open (or use an
external display) and stay on AC. For a lid-closed, headless setup the system
setting has to change instead (System Settings → Battery → Options → "Prevent
automatic sleeping on power adapter when the display is off").

**Limit:** a LaunchAgent starts at *login*, not at boot. If the Mac reboots and
nobody logs in, the backend stays down. Covering that needs a LaunchDaemon in
/Library/LaunchDaemons, which requires sudo — do that by hand if the machine is
ever expected to run headless.

## `com.stonkmonitor.frontend.plist` — keep the dashboard alive

Same shape as the backend agent, serving the dashboard on 127.0.0.1:3000. It runs
`next start` against the production build, not `next dev`, so it does **not**
pick up source changes on its own. Build first, and rebuild after edits:

    (cd frontend && npm run build)
    cp deploy/com.stonkmonitor.frontend.plist ~/Library/LaunchAgents/
    launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.stonkmonitor.frontend.plist

After a frontend change: `npm run build`, then
`launchctl kickstart -k gui/$(id -u)/com.stonkmonitor.frontend`.

`ProgramArguments` calls node by absolute path (`~/.local/node/bin/node`) because
launchd's PATH doesn't include it. Update that path if node is reinstalled
elsewhere (e.g. Homebrew).

## One database per broker account

`DB_PATH` (in `backend/.env`) selects the SQLite file; blank means
`backend/stonkmonitor.db`, and a relative name is taken from `backend/`. On its
first run an empty account ledger records a hash of the broker account ID. Every later start
checks it, and the backend aborts with `REFUSING TO START` if the keys in `.env`
belong to a different account. If identity cannot be read, startup retries every
10 seconds before serving HTTP/WebSocket routes or starting any trading tasks.
Account verification also guards entries, exits, cancellations, manual requests,
and broker-ledger reconciliation. Check the backend log if startup is waiting;
HTTP health checks become available after verification succeeds.

A populated ledger or restored backup from before account binding was added
must **not** automatically adopt the connected account. Stop the backend and
make a SQLite backup first. Verify the original broker account against its
historical orders/positions in the broker dashboard. Using that original
account's credentials, obtain its fingerprint with the read-only probe from
`backend/` (this mode does not open the database):

```sh
venv/bin/python bind_account.py --show-fingerprint
```

Then explicitly bind that legacy ledger with:

```sh
venv/bin/python bind_account.py --expected-fingerprint 'paper:VERIFIED_FINGERPRINT'
```

Use the independently verified full fingerprint in place of the placeholder
(`live:` for an original live ledger). `DB_PATH` selects the existing ledger.
The tool checks the connected account against the supplied fingerprint before
recording the binding; it cannot replace an existing different binding and
does not send broker orders. Do not derive an override from unfamiliar new
credentials simply to bypass a mismatch. A different account needs a new DB.

To run a different account (for example a live one), give it its own file
(`DB_PATH=live.db`) rather than reusing the paper ledger. The paper database
keeps its own history. Note that `backend/reports/` and `REPORT_GIT_PUSH` are
not per-account: with a live account they would publish its balances and trades
to this repository.

## Entry readiness after sleep

New condors require `IV_EXEC_REQUIRE_AWAKE_MINUTES` of uninterrupted running
(default 60; 0 explicitly disables the guard). macOS and Linux use paired host
clocks that include/exclude suspension. Their difference resets the wait even
for short sleeps; one second of cumulative divergence is tolerated for sampling
jitter. A missing clock or a heartbeat stalled for over five minutes also
blocks readiness. Other platforms block guarded entries until supported.

Readiness is checked again inside the submission worker. A plan from an earlier
awake period is discarded, even if another full hour has since elapsed. An
already-saved reservation that was never sent is voided and can retry after
the next warmup. A real/ambiguous POST stays tracked. Existing-position exits
never wait for this guard. `/health` reports `awake_minutes`.

This does not keep the host awake or guarantee future availability. Use an
always-on host and an external trading-loop heartbeat. Preserve the intended
local risk settings when moving hosts; code defaults can differ from `.env`.

## Monitoring condor management from another host

`GET /health` checks whether the web server is responding. For an outside
monitor, use `GET /health/trading-loop` to check condor management progress.
It returns HTTP 200 after a successful pass (including a flat ledger), and
HTTP 503 until the first success or when no pass has succeeded for 15 minutes.
A ledger read failure or an exception managing a condor does not refresh the
timestamp. It measures loop progress; it does not certify quote availability.

After deployment, verify it locally:

    curl --fail --silent --show-error --max-time 5 http://127.0.0.1:8000/health/trading-loop

Like every route, it answers only on this machine: the API binds 127.0.0.1 and
rejects any client that is not loopback or a Host header that is not localhost.
Another host cannot poll it without a relay. The simplest outside monitor is a
push: a small job on the trading host checks this route every few minutes and,
on HTTP 200, pings an outside heartbeat service that alerts when the pings stop.
A sleeping, powered-off or offline host sends nothing, so it alerts on those
too. Verify that it alerts with the host offline. The endpoint itself sends no
alerts; keep the trading API on its existing private bind address.

### Daily report check on GitHub (in place since 2026-11-25)

`.github/workflows/heartbeat.yml` is a coarser outside check that needs nothing
on the trading host. The bot pushes `backend/reports/latest.json` to this
repository every weekday, holidays included, from 08:00 ET; each weekday's
report is due by 10:00 ET. Every four hours (`17 */4 * * *`, every day) GitHub
runs `.github/scripts/report_heartbeat.py`, which works out the latest report
due at that moment — the most recent weekday whose 10:00 ET has passed — and
fails if the published one is older. GitHub then emails a "Run failed" notice to
whoever last edited the schedule, if email is on for Actions at
github.com/settings/notifications.

**One email per missed report.** Before failing, the run looks up when the
latest failed *scheduled* run started (`gh run list … --status failure`, which is
why the workflow has `actions: read`); if that was after the missing report fell
due, the outage has already been reported and the run passes with a warning. A
failed lookup counts as no earlier alert, so it errs toward emailing.
An alert timestamp later than the check's current time is also ignored: it
cannot establish that an alert has already happened. A report timestamp more
than five minutes in the future fails the check rather than hiding an outage;
the five-minute allowance tolerates small clock differences between hosts.

**GitHub starts scheduled runs late.** In the week of 2026-11-30 the old
once-a-day schedule (15:15 UTC) started 8 to 22 hours late, and a run at 00:49
ET looked for that day's report before it was due — a false alarm. The check is
now right whenever it runs, and six runs a day keep an alert within hours of an
outage even when some start late or are dropped. Replayed on the report history
since 11-20, on-time runs would have emailed once each for 11-23, 11-24, 12-02
and 12-03 (11:17 ET) and never otherwise.

It catches a Mac that is asleep, out of battery or offline at report time, and a
report push that failed; it does not see a trading loop that stops after 10:00,
which is what the push heartbeat above is for. To check that the email arrives,
run the workflow by hand with **test_alert** ticked (Actions → Bot heartbeat →
Run workflow, or `gh workflow run heartbeat.yml -f test_alert=true`): it checks
four days ahead and fails on purpose; manual runs never count as an earlier
alert. GitHub disables scheduled workflows after 60 days without a commit (the
daily reports prevent that while the bot runs).

## Options quotes for live condor entries

When live condor entry is enabled, the planner explicitly requests `feed=opra`
from Alpaca. All four legs must have usable current-session OPRA quotes before
the bot can save or send the entry. Missing entitlement (HTTP 403), an
incomplete book, or a failed quote response skips the entry; there is no
fallback to indicative data. The skip log mentions OPRA. Successful submission
logs include `quote feed=opra`.

`ALPACA_OPTIONS_FEED` remains the default for paper entries, research, and
existing-position exits. Paper settings that use `auto` can keep running;
entry logs show `unverified` when Alpaca selected the source automatically.
Before enabling live entries, verify OPRA access with the intended account
using a read-only [latest-quotes request](https://docs.alpaca.markets/us/reference/optionlatestquotes).
An OPRA quote is not a promise that all four legs will fill at the quoted price.

## Broker SDK network timeouts

`backend/sdk_timeouts.py` gives every Alpaca SDK client (trading, stock data,
option data) its own HTTP adapters with a five-second connection timeout and a
20-second read inactivity timeout. These cover account, position and contract
reads, stock prices, daily closes and option chains, plus SDK
order/cancellation calls, in paper and live mode. They do not change other
requests sessions or the raw REST path, which already has its own timeout.

Existing read retry limits and order identity/reconciliation behavior remain
in place; the adapters add no automatic request retries. An account timeout
does not supply a balance for sizing, a price timeout is no price (an
expiry-day decision waits for the next cycle; a forced close goes ahead), and a
submission timeout remains ambiguous until reconciled. These are socket
timeouts, not an overall operation deadline: retries, rate-limit waits, OS name
resolution, and responses that keep sending data can take longer. New backend
processes use the fix after deployment; an existing process needs a restart.

## Account-wide limits

Two settings in `backend/.env` bound the whole account, whatever the per-trade
settings say. Both are fractions of **current** equity and are checked at every
automated entry (condors and flow trades):

    ACCOUNT_MAX_RISK_PCT=0.30       # most the account may have at risk at once
    ACCOUNT_CASH_RESERVE_PCT=0.20   # free cash a new entry must leave (0 = off)

"At risk" is the remaining max loss of every open or pending condor, the unfilled
commitment of flow, dashboard, and externally placed opening orders, and the
current value of any other holding. Filled quantities count in holdings once;
contingent bracket/OCO exits add no opening risk. "Free cash" is the lower of cash and the buying power
that funds the entry. A new entry is made smaller to fit, or skipped; nothing is
ever closed to get back under a limit. If a balance or a position cannot be
read, the entry is skipped.

Unlisted pending condors reserve their full wider-wing collateral, separately
from max loss. Accepted dashboard orders missing from the open-order list are
looked up by their saved broker ID and reserve unfilled commitments locally.
Unresolved manual submissions, unpriceable opening market/stop orders, opening
short orders, and unavailable entry-order evidence defer automated entries.
Manual requests share the entry lock but remain user-directed orders.

Entry-order status is read before positions and balance on both entry paths and
in risk views. Reports and `GET /api/risk/account` do not retire reservations;
periodic reconciliation persists terminal statuses after all snapshots validate.
Deployment adds nullable `manual_order_requests.broker_order_status` automatically
on database connection. Back up the ledger first; existing request identities
and broker order IDs remain intact.

**When the limits cannot be read, entries are skipped.** `GET /api/risk/account`
then answers 503 with the reason, the daily report shows a red "Risk limits:
unreadable" tile, and the log says `IV-exec skip: account limits unavailable (…)`.
Most causes clear by themselves: a manual market order waiting for the open is
counted once it fills, and a dashboard order still being confirmed is re-checked
by the backend every 15 minutes whether or not the dashboard is open.

One does not clear by itself: a dashboard order whose submission timed out and
that the broker never received stays `pending`, because a missing order is not
proof it was never accepted. Look for it in the broker's own order list (the
request's client ID is `sm-manual-…`). Only if it is not there, mark it:

    sqlite3 backend/stonkmonitor.db "UPDATE manual_order_requests SET status='rejected', error='never reached the broker (checked by hand)' WHERE status IN ('submitting','pending');"

If the order does exist at the broker, do nothing: the next 15-minute pass will
pick it up.

The defaults match what `IV_EXEC_RISK_PCT` (10%) x `IV_EXEC_MAX_POSITIONS` (3)
already allowed, so they only bite after a drawdown or withdrawal, or when
something else is using the budget. Lower them for a tighter account-wide limit.
Current use, without touching anything:

    curl -s http://localhost:8000/api/risk/account

The daily report shows the same two figures. Log lines to look for:
`IV-exec skip …: account risk cap reached`, `cash reserve reached`, and
`size reduced to xN by the account risk cap / cash reserve`.

## Closing a condor that worked

A winning condor's protective wings are worthless and nobody bids for them, so
they cannot be sold. The close therefore buys back the two short legs and leaves
any wing with a $0.00 bid in the account, where it expires on its own. The log
line says so:

    IV-exec condor #N TICKER closing (TP) … — short legs only, 2 worthless wing(s) left to expire: …

The condor is then closed in the ledger (profit booked, risk and slot freed) and
the leftover wings show up as two lone long options until expiry. That is
expected: the bot knows they are its own and will not sell, exit or count them
as an unknown holding. If one ever gains a real bid the log says
`Leftover wing … now has a $X bid`; it is not sold automatically.

A condor that lost still closes as one four-leg order, because its wings have
value and can be sold.

**Close price.** The first close order bids a little over the quoted cost. Each
retry that goes unfilled (about every ten minutes) bids a step higher, reaching
a ceiling by the fourth attempt: the profit-target price for a take-profit, or
the cost of the two short legs alone (plus a cushion) for a close that has to
happen. The log shows `limit $X (attempt N today)`. A take-profit that keeps
retrying at the same price means the market is not actually selling at the
target yet.

## The first minutes after the bell

Opening option quotes are not prices, and the stock feed's quote is often
one-sided at the open. Until `IV_EXEC_OPEN_DELAY_MINUTES` (default 15) have
passed since 09:30 ET the bot neither opens a condor nor closes one by choice.
A forced close at the expiry-day deadline is never delayed. Set it to 0 to turn
the wait off.

The stock price used to decide whether to hold a condor to expiry is the last
trade, not a quote midpoint. If there is no recent trade and no tight quote, the
log says `no reliable stock price yet; hold-or-close decision deferred` and the
decision is taken on a later cycle.

## Tagging a market-event day

To mark a day the whole market moved on news (nothing is deleted; the daily
report then shows its figures with and without records open that day):

    curl -s -X POST http://localhost:8000/api/market-events \
         -H 'Content-Type: application/json' -H 'Origin: http://localhost:3000' \
         -d '{"date": "2026-10-14", "label": "CPI", "note": "hot print"}'

`GET /api/market-events` lists them and `DELETE /api/market-events/2026-10-14`
removes one.

## Flow-entry sizing (flow trading is off by default)

Flow entries floor quantities to the percentage budget and revalidate them
at confirmation using fresh equity, cash, and options/non-marginable buying
power. Orders only shrink from the suggested quantity. Missing buying power or
unresolved manual orders block submission. Unlisted pending flow/condor entries
reserve funds locally; listed broker orders are already included in available
buying power. `AUTO_TRADE_MAX_RISK_USD` is optional and unset by default; an old
explicit value in `.env` remains an intentional ceiling until removed.

## SQLite backup and recovery

The execution database contains ownership, pending order IDs, fill history and
risk state. Reports alone cannot restore those records. From `backend/`, use a
fresh destination name for each snapshot:

    venv/bin/python backup_db.py stonkmonitor.db backups/stonkmonitor-20261006.db

This uses SQLite's online backup API while the source stays open, includes
committed WAL data, and reopens the snapshot to verify integrity and required
execution tables before publishing it. It refuses to overwrite any destination
and sets file permissions to 0600. Copy verified snapshots off the trading
machine; `backend/backups/` is ignored by Git.

Before restoring, stop the backend and preserve the current database and its
WAL/SHM files together. Restore into a separate location and check strategy
ownership, namespace, pending requests and fills before replacing the live DB.
Do not combine a restored database with WAL/SHM files from a different snapshot.
Reconcile the restored ledger with the broker before arming entries. Unknown
option holdings are quarantined from automatic single-leg exits and block new
automated entries until their ownership is resolved. The regression suite tests
a live WAL backup/restore plus the missing-ledger protective-wing case.
