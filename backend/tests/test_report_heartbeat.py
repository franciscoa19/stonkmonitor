"""The outside check that the bot published today's report (.github/scripts/report_heartbeat.py).

It runs on GitHub's machines, not here; these tests keep it honest about Eastern
dates, since GitHub's clock and the report's timestamps are both UTC.
"""
import importlib.util
import json
from datetime import datetime
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "report_heartbeat.py"
_spec = importlib.util.spec_from_file_location("report_heartbeat", SCRIPT)
heartbeat = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(heartbeat)

WED_CHECK = "2026-11-25T15:15:00+00:00"      # Wednesday 10:15 EST, when the schedule runs


@pytest.mark.parametrize("generated,now,alive", [
    ("2026-11-25T13:00:03+00:00", WED_CHECK, True),                 # 08:00 ET report
    ("2026-11-25T14:51:00+00:00", WED_CHECK, True),                 # late, after a wake at 09:40
    ("2026-11-20T13:00:03+00:00", WED_CHECK, False),                # last report on Friday
    ("2026-11-25T03:30:00+00:00", WED_CHECK, False),                # UTC today, but 22:30 ET Tuesday
    ("2026-11-25T05:30:00+00:00", WED_CHECK, True),                 # 00:30 ET Wednesday
    ("2026-11-25T13:00:03+00:00", "2026-11-26T02:00:00+00:00", True),   # 21:00 ET, UTC already Thursday
    ("2026-07-15T12:00:05+00:00", "2026-07-15T15:15:00+00:00", True),   # 08:00 EDT in summer
    ("2026-11-25T13:00:03", WED_CHECK, True),                       # no offset: read as UTC
])
def test_alive_only_with_a_report_generated_today_in_eastern_time(generated, now, alive):
    found = heartbeat.problems({"generated": generated}, datetime.fromisoformat(now))
    assert (found == []) is alive


def test_the_alert_says_when_the_bot_was_last_heard_from():
    [message] = heartbeat.problems({"generated": "2026-11-20T13:00:03+00:00"},
                                   datetime.fromisoformat(WED_CHECK))
    assert "no daily report for Wed 2026-11-25" in message
    assert "Fri 2026-11-20 08:00 ET, 122 h ago" in message
    # A timestamp without an offset is UTC, and still gives a message, not a crash.
    [message] = heartbeat.problems({"generated": "2026-11-20T13:00:03"},
                                   datetime.fromisoformat(WED_CHECK))
    assert "Fri 2026-11-20 08:00 ET, 122 h ago" in message


@pytest.mark.parametrize("report", [{}, {"generated": None}, {"generated": "yesterday"}, [], "x"])
def test_an_unreadable_report_is_an_alert(report):
    assert heartbeat.problems(report, datetime.fromisoformat(WED_CHECK))


def test_exit_status_and_output(tmp_path, capsys):
    report = tmp_path / "latest.json"
    report.write_text(json.dumps({"generated": "2026-11-25T13:00:03+00:00"}))
    assert heartbeat.main([str(report), "--now", WED_CHECK]) == 0
    assert "OK: today's report was generated 08:00 ET." in capsys.readouterr().out

    assert heartbeat.main([str(report), "--now", "2026-11-26T15:15:00+00:00"]) == 1
    assert "::error title=Trading bot not reporting::no daily report for Thu 2026-11-26" in capsys.readouterr().out

    report.write_text("{not json")
    assert heartbeat.main([str(report), "--now", WED_CHECK]) == 1
    assert "cannot read" in capsys.readouterr().out
    assert heartbeat.main([str(tmp_path / "missing.json"), "--now", WED_CHECK]) == 1
