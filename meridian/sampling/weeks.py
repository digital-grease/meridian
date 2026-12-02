"""ISO-week helpers, and the one definition of the weekly sampling slot.

A run is labelled with the ISO week that ended just before it starts:
the scheduled run fires Monday 04:00 America/Chicago and samples under
the label of the week that ended the night before. That Monday time is
the week's *slot*.

The late-run rule (methodology, "Late runs") hangs off the slot. A run
that fails to start or finish for an operational reason (no EC2
capacity, an empty provider balance, a timeout, a busy host) may still
run, or be completed, until the *cutoff*, ``LATE_WINDOW_HOURS`` after
the slot. After the cutoff the week is lost and stays lost. Every sample
keeps its real capture time, and a run that began more than
``LATE_THRESHOLD_HOURS`` after the slot is marked late wherever its week
is published.

Everything that needs these numbers reads them from here: the site (late
banners), the publish workflow and the EC2 wrapper (via the command line
below, stdlib only so it runs without the project's dependencies). The
orchestrator Lambda ships as a standalone file and cannot import this
module, so it carries its own copy of the constants, and
meridian/tests/test_lambda_orchestrator.py asserts the two agree.

Command line (stdlib only, so ``python3 meridian/sampling/weeks.py``
works on a bare runner)::

    weeks.py window 2026-W48 [--now 2026-12-01T05:00:00Z]
    weeks.py target [--now ...]

``window`` prints ``key=value`` lines (week, slot, cutoff, verdict_at,
phase) suitable for ``>> "$GITHUB_OUTPUT"``. ``target`` prints the week
a run started at ``--now`` samples.
"""
from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone

#: The scheduled run: Monday, 04:00 in this zone (EventBridge Scheduler
#: cron in infra/terraform/ec2-cohabit/variables.tf, ``schedule_cron``).
SLOT_TIMEZONE = "America/Chicago"
SLOT_HOUR = 4

#: How long after the slot a failed run may still run or be completed.
LATE_WINDOW_HOURS = 72

#: A run that began more than this long after the slot is published as
#: late. Normal starts land 2 to 10 minutes after the slot (instance
#: boot), and an in-invocation capacity retry can add a few more.
LATE_THRESHOLD_HOURS = 1.0

#: The publish workflow does not declare a week lost until this long
#: after the cutoff, so a run dispatched just before the cutoff (about
#: 2.5 to 3.5 hours of sampling) has time to finish and upload.
PUBLISH_GRACE_HOURS = 12


def iso_week_for(d: date | datetime | None = None) -> str:
    """Format an ISO-week identifier like ``2026-W16`` for ``d``.

    Uses ISO 8601 week numbering (Monday-starting weeks; weeks belong to the
    year containing the Thursday). Defaults to today in UTC.
    """
    if d is None:
        d = datetime.now(timezone.utc).date()
    if isinstance(d, datetime):
        d = d.date()
    year, week, _ = d.isocalendar()
    return f"{year}-W{week:02d}"


def parse_week(week_id: str) -> tuple[int, int]:
    """``"2026-W48"`` -> ``(2026, 48)``. Raises ValueError otherwise."""
    year_s, sep, week_s = week_id.partition("-W")
    if not sep or len(week_s) != 2 or not (year_s.isdigit() and week_s.isdigit()):
        raise ValueError(f"not an ISO week label: {week_id!r}")
    year, week = int(year_s), int(week_s)
    date.fromisocalendar(year, week, 1)  # validates week 53 etc.
    return year, week


def sampling_week_for(now: datetime | None = None) -> str:
    """The week a run started at ``now`` samples.

    Seven days back from any moment of an ISO week lands in the previous
    ISO week, so this gives the scheduled Monday run its label and keeps
    giving the same label to a late run on Tuesday, Wednesday or
    Thursday. "Yesterday", the rule this replaced, only works on Monday:
    a Tuesday run would have labelled itself with the new week.
    """
    now = now or datetime.now(timezone.utc)
    return iso_week_for(now - timedelta(days=7))


def _utc_offset_hours(local: datetime) -> int:
    """Offset of America/Chicago from UTC at naive local time ``local``.

    zoneinfo when the platform has tz data (CI, the EC2 host, this
    repository's tests); otherwise the US rule in force since 2007:
    daylight time from the second Sunday of March to the first Sunday of
    November, both at 02:00 local.
    """
    try:
        from zoneinfo import ZoneInfo

        aware = local.replace(tzinfo=ZoneInfo(SLOT_TIMEZONE))
        off = aware.utcoffset()
        if off is not None:
            return int(off.total_seconds() // 3600)
    except Exception:  # noqa: BLE001 - any tz-data failure takes the fallback
        pass
    year = local.year
    march_1 = date(year, 3, 1)
    dst_start = march_1 + timedelta(days=(6 - march_1.weekday()) % 7 + 7)
    nov_1 = date(year, 11, 1)
    dst_end = nov_1 + timedelta(days=(6 - nov_1.weekday()) % 7)
    start = datetime(dst_start.year, dst_start.month, dst_start.day, 2)
    end = datetime(dst_end.year, dst_end.month, dst_end.day, 2)
    return -5 if start <= local < end else -6


def scheduled_slot(week_id: str) -> datetime:
    """UTC time of the scheduled run that samples ``week_id``.

    The Monday after the week, 04:00 America/Chicago: 10:00 UTC in
    winter, 09:00 UTC in summer.
    """
    year, week = parse_week(week_id)
    monday = date.fromisocalendar(year, week, 1) + timedelta(days=7)
    local = datetime(monday.year, monday.month, monday.day, SLOT_HOUR)
    return (local - timedelta(hours=_utc_offset_hours(local))).replace(
        tzinfo=timezone.utc
    )


def late_cutoff(week_id: str) -> datetime:
    """Last moment a run for ``week_id`` may start or be completed."""
    return scheduled_slot(week_id) + timedelta(hours=LATE_WINDOW_HOURS)


def publish_verdict_at(week_id: str) -> datetime:
    """When the publish workflow may first call a missing week lost."""
    return late_cutoff(week_id) + timedelta(hours=PUBLISH_GRACE_HOURS)


def hours_after_slot(week_id: str, when: datetime) -> float:
    """Hours from the slot to ``when``; negative for a run before it."""
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (when - scheduled_slot(week_id)).total_seconds() / 3600.0


def is_late(week_id: str, started_at: datetime) -> bool:
    """Whether a run that began at ``started_at`` is published as late."""
    return hours_after_slot(week_id, started_at) > LATE_THRESHOLD_HOURS


def window_phase(week_id: str, now: datetime | None = None) -> str:
    """Where ``now`` sits relative to ``week_id``'s late window.

    ``before``: the slot has not arrived. ``open``: a run may start or be
    completed. ``grace``: the window has closed, but a run dispatched
    before the cutoff may still be finishing. ``closed``: anything still
    missing is lost.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if now < scheduled_slot(week_id):
        return "before"
    if now < late_cutoff(week_id):
        return "open"
    if now < publish_verdict_at(week_id):
        return "grace"
    return "closed"


def _fmt(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _main(argv: list[str]) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="weeks.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("window", help="slot, cutoff and phase for a week")
    w.add_argument("week")
    w.add_argument("--now")
    t = sub.add_parser("target", help="the week a run started now samples")
    t.add_argument("--now")
    args = ap.parse_args(argv)

    now = (
        datetime.fromisoformat(args.now.replace("Z", "+00:00"))
        if args.now else datetime.now(timezone.utc)
    )
    if args.cmd == "target":
        print(sampling_week_for(now))
        return 0
    try:
        parse_week(args.week)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    print(f"week={args.week}")
    print(f"slot={_fmt(scheduled_slot(args.week))}")
    print(f"cutoff={_fmt(late_cutoff(args.week))}")
    print(f"verdict_at={_fmt(publish_verdict_at(args.week))}")
    print(f"phase={window_phase(args.week, now)}")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
