"""The outside check that the bot published its daily report (.github/scripts/report_heartbeat.py).

It runs on GitHub's machines, not here. GitHub starts scheduled runs hours late,
so the check must be right whenever it runs; the run times below include the
real late starts of the week of 2026-11-30.
"""
import importlib.util
import json
from datetime import datetime, timedelta

import pytest

from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / ".github" / "scripts" / "report_heartbeat.py"
_spec = importlib.util.spec_from_file_location("report_heartbeat", SCRIPT)
heartbeat = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(heartbeat)

FRI = "2026-11-27T13:02:05+00:00"       # reports as generated (08:0x ET)
MON = "2026-11-30T13:03:06+00:00"
TUE = "2026-12-01T13:05:58+00:00"
WED = "2026-12-02T13:02:00+00:00"


def at(iso):
    return datetime.fromisoformat(iso)


@pytest.mark.parametrize("now,due", [
    ("2026-12-01T05:49:26+00:00", "2026-11-30"),   # 00:49 ET Tue: Monday's is the latest due
    ("2026-12-02T13:07:19+00:00", "2026-12-01"),   # 08:07 ET Wed: Wednesday's not due until 10:00
    ("2026-12-02T15:00:00+00:00", "2026-12-02"),   # 10:00:00 ET exactly: due now
    ("2026-12-02T14:59:59+00:00", "2026-12-01"),   # one second earlier
    ("2026-11-28T16:17:00+00:00", "2026-11-27"),   # Saturday: Friday's
    ("2026-11-30T13:17:00+00:00", "2026-11-27"),   # Monday 08:17 ET: still Friday's
    ("2026-11-30T15:17:00+00:00", "2026-11-30"),   # Monday 10:17 ET
    ("2026-11-26T16:17:00+00:00", "2026-11-26"),   # Thanksgiving: the bot reports on holidays too
    ("2026-07-15T14:00:00+00:00", "2026-07-15"),   # 10:00 EDT in summer
    ("2026-07-15T13:59:00+00:00", "2026-07-14"),
    ("2026-12-02T15:17:00", "2026-12-02"),         # no offset: read as UTC
])
def test_latest_report_due(now, due):
    assert heartbeat.latest_due(at(now)).isoformat() == due


@pytest.mark.parametrize("generated,now,alive", [
    (MON, "2026-12-01T05:49:26+00:00", True),     # the false alarm of 12-01, now quiet
    (TUE, "2026-12-02T13:07:19+00:00", True),     # Wednesday's not due yet at 08:07 ET
    (TUE, "2026-12-02T16:17:00+00:00", False),    # Mac dead since Tuesday 18:52: alert at 11:17 ET
    (TUE, "2026-12-03T16:30:00+00:00", False),    # still nothing Thursday
    (WED, "2026-12-02T16:17:00+00:00", True),
    ("2026-12-02T14:51:00+00:00", "2026-12-02T16:17:00+00:00", True),   # late, after a wake at 09:40
    (FRI, "2026-11-28T16:17:00+00:00", True),     # weekend: Friday's is enough
    (FRI, "2026-11-30T13:17:00+00:00", True),     # Monday before 10:00 ET
    (FRI, "2026-11-30T15:17:00+00:00", False),    # Monday after 10:00 ET
    ("2026-11-26T13:02:02+00:00", "2026-11-28T16:17:00+00:00", False),  # Friday's missing
    ("2026-12-02T03:30:00+00:00", "2026-12-02T16:17:00+00:00", False),  # 22:30 ET Tuesday is not Wednesday's
    ("2026-12-02T13:02:00", "2026-12-02T16:17:00+00:00", True),         # no offset: read as UTC
])
def test_alive_when_the_latest_report_due_is_published(generated, now, alive):
    assert (heartbeat.problems({"generated": generated}, at(now)) == []) is alive


@pytest.mark.parametrize("generated", [
    "2026-12-02T16:22:01+00:00",   # more than five minutes ahead
    "2026-12-03T13:02:00+00:00",   # tomorrow cannot prove today's liveness
    "2027-01-01T13:00:00+00:00",
])
def test_future_report_does_not_hide_an_outage(generated):
    found = heartbeat.problems({"generated": generated}, at("2026-12-02T16:17:00+00:00"))
    assert found and "future" in found[0]


@pytest.mark.parametrize("generated", ["2026-12-02T16:17:01+00:00", "2026-12-02T16:22:00+00:00"])
def test_small_report_clock_skew_is_tolerated(generated):
    assert heartbeat.problems({"generated": generated}, at("2026-12-02T16:17:00+00:00")) == []


def test_the_alert_names_the_missing_report_and_the_last_one_seen():
    [message] = heartbeat.problems({"generated": TUE}, at("2026-12-03T16:30:00+00:00"))
    assert "no daily report for Thu 2026-12-03 (due by 10:00 ET)" in message
    assert "Tue 2026-12-01 08:05 ET, 51 h ago" in message
    # A timestamp without an offset is UTC, and still gives a message, not a crash.
    [message] = heartbeat.problems({"generated": "2026-12-01T13:05:58"}, at("2026-12-03T16:30:00+00:00"))
    assert "Tue 2026-12-01 08:05 ET, 51 h ago" in message


@pytest.mark.parametrize("report", [{}, {"generated": None}, {"generated": "yesterday"}, [], "x"])
def test_an_unreadable_report_is_an_alert(report):
    assert heartbeat.problems(report, at("2026-12-02T16:17:00+00:00"))


NOW = "2026-12-02T20:17:00+00:00"           # 15:17 ET Wed; Wednesday's report due at 10:00 ET


@pytest.mark.parametrize("last_alert,repeat", [
    ("2026-12-02T16:17:43Z", True),             # GitHub's format: this outage already reported
    ("2026-12-02T15:00:00+00:00", True),        # exactly at the deadline
    ("2026-12-02T14:59:59+00:00", False),       # before Wednesday's report was due
    ("2026-12-01T16:17:00Z", False),            # Tuesday's outage, not this one
    ("2026-12-02T20:17:00Z", True),             # at the check's own time
    ("2026-12-02T20:17:01Z", False),            # cannot already have alerted in the future
    ("2027-01-01T16:17:00Z", False),
    ("", False), (None, False), ("garbage", False),
])
def test_one_email_per_missed_report(last_alert, repeat):
    assert heartbeat.already_alerted(last_alert, at(NOW)) is repeat


def test_a_clock_time_without_an_offset_is_utc():
    """main() always passes a dated time; a direct call with an undated one must
    mean UTC, not crash comparing it with the dated report and alert times."""
    naive_now = datetime(2026, 12, 2, 20, 17)           # NOW without its offset
    assert heartbeat.already_alerted("2026-12-02T16:17:43Z", naive_now) is True
    assert heartbeat.already_alerted("2026-12-02T20:17:01Z", naive_now) is False
    assert heartbeat.problems({"generated": TUE}, naive_now)
    assert heartbeat.problems({"generated": WED}, naive_now) == []
    assert heartbeat.problems({"generated": "2026-12-02T20:22:01Z"}, naive_now)   # future


def _report(tmp_path, generated):
    path = tmp_path / "latest.json"
    path.write_text(json.dumps({"generated": generated}))
    return str(path)


def test_future_last_alert_does_not_silence_a_missing_report(tmp_path, capsys):
    stale = _report(tmp_path, TUE)
    assert heartbeat.main([stale, "--now", NOW, "--last-alert", "2027-01-01T16:17:00Z"]) == 1
    assert "::error title=Trading bot not reporting::" in capsys.readouterr().out


def test_future_report_fails_until_a_valid_report_replaces_it(tmp_path, capsys):
    report = _report(tmp_path, "2027-01-01T13:00:00Z")
    assert heartbeat.main([report, "--now", NOW]) == 1
    assert "future" in capsys.readouterr().out
    report = _report(tmp_path, WED)
    assert heartbeat.main([report, "--now", NOW]) == 0
    assert "OK:" in capsys.readouterr().out


def test_exit_status_and_output(tmp_path, capsys):
    fresh = _report(tmp_path, WED)
    assert heartbeat.main([fresh, "--now", NOW]) == 0
    assert "OK: the report due Wed 2026-12-02 is published (latest generated Wed 2026-12-02 08:02 ET)." \
        in capsys.readouterr().out

    stale = _report(tmp_path, TUE)
    assert heartbeat.main([stale, "--now", NOW, "--last-alert", ""]) == 1
    assert "::error title=Trading bot not reporting::no daily report for Wed 2026-12-02" in capsys.readouterr().out

    assert heartbeat.main([stale, "--now", NOW, "--last-alert", "2026-12-02T16:17:43Z"]) == 0
    out = capsys.readouterr().out
    assert "::warning title=Trading bot still not reporting (already alerted)::no daily report" in out
    assert "::error" not in out

    assert heartbeat.main([stale, "--now", NOW, "--last-alert", "2026-12-01T16:17:00Z"]) == 1

    (tmp_path / "latest.json").write_text("{not json")
    assert heartbeat.main([str(tmp_path / "latest.json"), "--now", NOW]) == 1
    assert "cannot read" in capsys.readouterr().out
    assert heartbeat.main([str(tmp_path / "missing.json"), "--now", NOW]) == 1


@pytest.mark.parametrize("day", range(7))
@pytest.mark.parametrize("et_hour", [0, 9, 23])
def test_the_workflow_test_alert_always_fails(tmp_path, day, et_hour):
    """The workflow's test_alert checks four days ahead of now. Whatever day and
    hour it is run, against the freshest report possible, that must fail."""
    from zoneinfo import ZoneInfo
    now = datetime(2026, 11, 30, et_hour, 30, tzinfo=ZoneInfo("America/New_York")) + timedelta(days=day)
    generated = now - timedelta(minutes=1)          # a report published just before the run
    report = _report(tmp_path, generated.isoformat())
    assert heartbeat.main([report, "--now", (now + timedelta(days=4)).isoformat()]) == 1
