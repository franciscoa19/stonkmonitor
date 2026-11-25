"""Outside check that the trading bot published today's daily report.

Runs from .github/workflows/heartbeat.yml on GitHub's machines, so it still runs
when the Mac that hosts the bot is asleep, out of battery or offline — the case a
check on that Mac can never report. The bot pushes backend/reports/latest.json
every weekday, holidays included, from 08:00 ET. If the copy on GitHub was not
generated today (Eastern time), this exits 1 and GitHub emails a "Run failed"
notice to whoever last edited the workflow's schedule.

Usage: python report_heartbeat.py backend/reports/latest.json [--now ISO-TIME]
"""
import argparse
import json
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def problems(report: object, now: datetime) -> list[str]:
    """Why the published report does not show the bot alive today (empty if it does)."""
    now = _aware(now)
    today = now.astimezone(ET).date()
    try:
        generated = _aware(datetime.fromisoformat(report["generated"]))
    except (KeyError, TypeError, ValueError):
        return ["the published report has no readable 'generated' time"]
    made = generated.astimezone(ET)
    if made.date() != today:
        hours = (now - generated).total_seconds() / 3600
        return [f"no daily report for {today:%a %Y-%m-%d} yet. The last one was generated "
                f"{made:%a %Y-%m-%d %H:%M} ET, {hours:.0f} h ago. The bot, the Mac running it, "
                f"or its push to GitHub is down."]
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("report", help="path to latest.json")
    parser.add_argument("--now", help="ISO time to check against instead of the clock")
    args = parser.parse_args(argv)
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(timezone.utc)
    try:
        with open(args.report, encoding="utf-8") as f:
            report = json.load(f)
    except (OSError, ValueError) as exc:
        found = [f"cannot read {args.report} ({exc.__class__.__name__})"]
    else:
        found = problems(report, now)
    for message in found:
        print(f"::error title=Trading bot not reporting::{message}")
    if not found:
        made = _aware(datetime.fromisoformat(report["generated"])).astimezone(ET)
        print(f"OK: today's report was generated {made:%H:%M} ET.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
