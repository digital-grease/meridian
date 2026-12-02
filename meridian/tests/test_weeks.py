"""The weekly slot and the late window (meridian.sampling.weeks).

Every consumer of the late-run rule (the site's late banners, the publish
workflow's pending/lost verdict, the EC2 wrapper's cutoff guard and, by
a copied constant, the orchestrator Lambda) reads these definitions, so
the dates they produce are pinned here against the calendar.
"""
from __future__ import annotations

import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from meridian.sampling import weeks as w

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
UTC = timezone.utc


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def test_slot_is_monday_0400_central_in_winter_and_summer():
    # 2026-W48 ends Sunday 2026-11-29; CST is UTC-6.
    assert w.scheduled_slot("2026-W48") == _t("2026-11-30T10:00:00Z")
    # 2026-W27 ends Sunday 2026-07-05; CDT is UTC-5.
    assert w.scheduled_slot("2026-W27") == _t("2026-07-06T09:00:00Z")


def test_slot_matches_the_real_scheduled_starts_in_the_run_log():
    # Starts recorded by the EC2 host, two to ten minutes after the slot.
    assert 0 < w.hours_after_slot("2026-W44", _t("2026-11-02T10:02:30Z")) < 0.2
    assert 0 < w.hours_after_slot("2026-W41", _t("2026-10-12T09:06:36Z")) < 0.2


def test_slot_across_the_year_boundary():
    # 2026 starts on a Thursday, so it has 53 ISO weeks: W52 ends Sunday
    # 2026-12-27 and W53 ends Sunday 2027-01-03.
    assert w.scheduled_slot("2026-W52") == _t("2026-12-28T10:00:00Z")
    assert w.scheduled_slot("2026-W53") == _t("2027-01-04T10:00:00Z")
    assert w.sampling_week_for(_t("2027-01-06T12:00:00Z")) == "2026-W53"
    # 2025 started on a Wednesday and was not a leap year: no W53.
    with pytest.raises(ValueError):
        w.scheduled_slot("2025-W53")


def test_cutoff_is_72_hours_after_the_slot():
    assert w.LATE_WINDOW_HOURS == 72
    assert w.late_cutoff("2026-W48") == _t("2026-12-03T10:00:00Z")
    assert w.publish_verdict_at("2026-W48") == _t("2026-12-03T22:00:00Z")


@pytest.mark.parametrize("bad", ["2026-48", "2026-W4", "W48", "2026-Wxx", ""])
def test_parse_week_rejects_malformed_labels(bad):
    with pytest.raises(ValueError):
        w.parse_week(bad)


def test_sampling_week_is_the_same_on_every_day_of_the_late_window():
    """The scheduled run and every late retry must label the same week.

    "Yesterday", the rule this replaced, gave W49 to a Tuesday retry for
    W48: the 2026-11-30 capacity failure could not have been retried
    under its own label after Monday ended in UTC.
    """
    slot = w.scheduled_slot("2026-W48")
    for hours in (0, 1, 13, 24, 47, 71.9):
        assert w.sampling_week_for(slot + timedelta(hours=hours)) == "2026-W48"
    assert w.sampling_week_for(_t("2026-12-07T10:00:00Z")) == "2026-W49"


def test_window_phase_runs_before_open_grace_closed():
    wk = "2026-W48"
    assert w.window_phase(wk, _t("2026-11-30T09:59:00Z")) == "before"
    assert w.window_phase(wk, _t("2026-11-30T10:00:00Z")) == "open"
    assert w.window_phase(wk, _t("2026-12-03T09:59:00Z")) == "open"
    assert w.window_phase(wk, _t("2026-12-03T10:00:00Z")) == "grace"
    assert w.window_phase(wk, _t("2026-12-03T21:59:00Z")) == "grace"
    assert w.window_phase(wk, _t("2026-12-03T22:00:00Z")) == "closed"


def test_is_late_threshold_is_one_hour():
    wk = "2026-W48"
    slot = w.scheduled_slot(wk)
    assert not w.is_late(wk, slot + timedelta(minutes=59))
    assert w.is_late(wk, slot + timedelta(minutes=61))
    assert not w.is_late(wk, slot - timedelta(days=3))  # early, not late


def test_fallback_dst_rule_agrees_with_zoneinfo(monkeypatch):
    """The orchestrator Lambda may run without tz data; the fallback must
    give the same answer as zoneinfo for every Monday slot for years."""
    from zoneinfo import ZoneInfo

    real = w._utc_offset_hours

    def fallback(local):
        import builtins

        orig_import = builtins.__import__

        def no_zoneinfo(name, *a, **k):
            if name == "zoneinfo":
                raise ImportError("simulated: no tz data")
            return orig_import(name, *a, **k)

        monkeypatch.setattr(builtins, "__import__", no_zoneinfo)
        try:
            return real(local)
        finally:
            monkeypatch.setattr(builtins, "__import__", orig_import)

    d = datetime(2020, 1, 6, 4)
    while d.year < 2036:
        want = int(d.replace(tzinfo=ZoneInfo("America/Chicago")).utcoffset().total_seconds() // 3600)
        assert fallback(d) == want, d
        d += timedelta(days=7)


def test_cli_window_output_is_github_output_shaped():
    out = subprocess.run(
        [sys.executable, str(REPO_ROOT / "meridian/sampling/weeks.py"),
         "window", "2026-W48", "--now", "2026-12-01T05:00:00Z"],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    assert out == [
        "week=2026-W48",
        "slot=2026-11-30T10:00:00Z",
        "cutoff=2026-12-03T10:00:00Z",
        "verdict_at=2026-12-03T22:00:00Z",
        "phase=open",
    ]


def test_cli_runs_without_the_project_installed(tmp_path):
    """The publish workflow and the EC2 wrapper call the file directly
    with a bare python3, so it must not import anything outside the
    standard library."""
    out = subprocess.run(
        [sys.executable, "-I", str(REPO_ROOT / "meridian/sampling/weeks.py"),
         "target", "--now", "2026-12-03T09:00:00Z"],
        capture_output=True, text=True, check=True, cwd=tmp_path,
    ).stdout.strip()
    assert out == "2026-W48"


def test_cli_rejects_a_bad_week():
    r = subprocess.run(
        [sys.executable, str(REPO_ROOT / "meridian/sampling/weeks.py"), "window", "2026-48"],
        capture_output=True, text=True,
    )
    assert r.returncode == 2
