"""Outside check that the trading bot published its latest daily report.

Runs from .github/workflows/heartbeat.yml on GitHub's machines, so it still runs
when the Mac that hosts the bot is asleep, out of battery or offline — the case a
check on that Mac can never report. The bot pushes backend/reports/latest.json
every weekday, holidays included, from 08:00 ET.

GitHub starts scheduled runs late, by up to a day in practice (8 to 22 hours in
the week of 2026-11-30), so the check never assumes it runs on the morning it was
scheduled for. It works out the latest report that should exist at the moment it
runs — that of the most recent weekday whose DUE_BY time (ET) has passed — and
fails if the published report is older than that. GitHub then emails a "Run
failed" notice to whoever last edited the workflow's schedule.

Runs are frequent, so an outage would fail many in a row. --last-alert takes
when the latest failed scheduled run started; if that was already after the
missing report fell due, the outage has been reported and this run passes with a
warning instead, so each missed report sends one email. Anything unreadable
there counts as no earlier alert.

Usage: python report_heartbeat.py backend/reports/latest.json
           [--now ISO-TIME] [--last-alert ISO-TIME]
"""
import argparse
import json
import sys
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
DUE_BY = time(10, 0)        # the report is generated from 08:00 ET; allow two hours
MAX_REPORT_CLOCK_SKEW = timedelta(minutes=5)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _deadline(day: date) -> datetime:
    return datetime.combine(day, DUE_BY, tzinfo=ET)


def latest_due(now: datetime) -> date:
    """The most recent weekday whose report should have been published by `now`."""
    day = _aware(now).astimezone(ET).date()
    while day.weekday() >= 5 or _deadline(day) > _aware(now):
        day -= timedelta(days=1)
    return day


def problems(report: object, now: datetime) -> list[str]:
    """Why the published report shows the bot down (empty when it is current)."""
    now = _aware(now)
    try:
        generated = _aware(datetime.fromisoformat(report["generated"]))
    except (KeyError, TypeError, ValueError):
        return ["the published report has no readable 'generated' time"]
    if generated - now > MAX_REPORT_CLOCK_SKEW:
        return ["the published report's 'generated' time is in the future "
                "(more than five minutes); check the trading host's clock"]
    due = latest_due(now)
    made = generated.astimezone(ET)
    if made.date() < due:
        hours = (now - generated).total_seconds() / 3600
        return [f"no daily report for {due:%a %Y-%m-%d} (due by {DUE_BY:%H:%M} ET). "
                f"The last one was generated {made:%a %Y-%m-%d %H:%M} ET, {hours:.0f} h ago. "
                f"The bot, the Mac running it, or its push to GitHub is down."]
    return []


def already_alerted(last_alert: str | None, now: datetime) -> bool:
    """True when a failed scheduled run started after the missing report fell due."""
    now = _aware(now)
    try:
        alerted = _aware(datetime.fromisoformat(last_alert))
    except (TypeError, ValueError):
        return False
    return _deadline(latest_due(now)) <= alerted <= now


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("report", help="path to latest.json")
    parser.add_argument("--now", help="ISO time to check against instead of the clock")
    parser.add_argument("--last-alert", help="start of the latest failed scheduled run, if any")
    args = parser.parse_args(argv)
    now = _aware(datetime.fromisoformat(args.now)) if args.now else datetime.now(timezone.utc)
    try:
        with open(args.report, encoding="utf-8") as f:
            report = json.load(f)
    except (OSError, ValueError) as exc:
        found = [f"cannot read {args.report} ({exc.__class__.__name__})"]
    else:
        found = problems(report, now)
    if found and already_alerted(args.last_alert, now):
        for message in found:
            print(f"::warning title=Trading bot still not reporting (already alerted)::{message}")
        return 0
    for message in found:
        print(f"::error title=Trading bot not reporting::{message}")
    if not found:
        made = _aware(datetime.fromisoformat(report["generated"])).astimezone(ET)
        print(f"OK: the report due {latest_due(now):%a %Y-%m-%d} is published "
              f"(latest generated {made:%a %Y-%m-%d %H:%M} ET).")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
