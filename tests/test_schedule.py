"""The once-per-local-day gate (DECISIONS.md D-35; answers doc Q21/Q22).

The workflows fire every hour and GitHub starts each run hours late. What must hold is
that the stream of runs produces exactly one digest per working day and one collection
per weekend day — never zero, never two — on both sides of a DST change, however late
the runs start. The state these rules read comes from `tasks.read_gate_state`, which
test_gate.py checks against a real state file.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from ba_radar.schedule import GateDecision, GateJob, GateState, evaluate_gate

KYIV = ZoneInfo("Europe/Kyiv")
RETRY_MINUTES = 180

# 2026-12-07 and 2026-08-03 are Mondays; Kyiv is UTC+2 in winter, UTC+3 in summer.
WINTER_MONDAY = date(2026, 12, 7)
SUMMER_MONDAY = date(2026, 8, 3)


def kyiv(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=KYIV)


def gate(
    now: datetime,
    job: GateJob = GateJob.DIGEST,
    state: GateState | None = None,
    *,
    target_hour: int = 8,
) -> GateDecision:
    return evaluate_gate(
        now,
        job=job,
        timezone="Europe/Kyiv",
        target_hour=target_hour,
        send_retry_minutes=RETRY_MINUTES,
        state=state or GateState(),
    )


# ---------------------------------------------------------------------------
# digest
# ---------------------------------------------------------------------------


def test_the_run_production_skipped_now_delivers() -> None:
    """The regression: 2026-12-07 12:36 UTC was logged as `gate: skip — local time
    14:36 is 396 min past the 08:00 target`. A late run must deliver, not skip."""
    decision = gate(datetime(2026, 12, 7, 12, 36, tzinfo=UTC))

    assert decision.proceed
    assert f"{decision.local_time:%H:%M}" == "14:36"


def test_a_run_before_the_target_hour_skips() -> None:
    decision = gate(kyiv(WINTER_MONDAY, 7, 59))

    assert not decision.proceed
    assert "before the 08:00 target" in decision.reason


@pytest.mark.parametrize(("hour", "minute"), [(8, 0), (8, 17), (13, 5), (23, 59)])
def test_any_run_at_or_after_the_target_hour_delivers_if_nothing_has(
    hour: int, minute: int
) -> None:
    assert gate(kyiv(WINTER_MONDAY, hour, minute)).proceed


def test_once_delivered_every_later_run_that_day_skips() -> None:
    delivered = GateState(done_at=kyiv(WINTER_MONDAY, 8, 20), done_run_id=7)

    decision = gate(kyiv(WINTER_MONDAY, 9, 17), state=delivered)

    assert not decision.proceed
    assert decision.reason == "today's digest was delivered at 08:20 (run #7)"


@pytest.mark.parametrize("day", [date(2026, 12, 12), date(2026, 12, 13)])
def test_weekends_get_no_digest(day: date) -> None:
    decision = gate(kyiv(day, 10, 17))

    assert not decision.proceed
    assert "is not a working day" in decision.reason


def test_the_same_utc_time_is_judged_by_kyiv_time_on_both_sides_of_dst() -> None:
    # 05:30 UTC is 08:30 Kyiv in summer (EEST, UTC+3) but 07:30 in winter (EET, UTC+2).
    summer = datetime(2026, 8, 3, 5, 30, tzinfo=UTC)
    winter = datetime(2026, 12, 7, 5, 30, tzinfo=UTC)

    assert gate(summer).proceed
    assert not gate(winter).proceed


def test_a_failed_send_is_not_retried_before_the_pause_is_over() -> None:
    failed = GateState(send_failed_at=kyiv(WINTER_MONDAY, 8, 20))

    decision = gate(kyiv(WINTER_MONDAY, 11, 19), state=failed)

    assert not decision.proceed
    assert decision.reason == "the last send failed at Mon 08:20; next retry from Mon 11:20"


def test_a_failed_send_is_retried_once_the_pause_is_over() -> None:
    failed = GateState(send_failed_at=kyiv(WINTER_MONDAY, 8, 20))

    decision = gate(kyiv(WINTER_MONDAY, 11, 20), state=failed)

    assert decision.proceed
    assert decision.reason == "retrying the batch whose send failed at Mon 08:20"


def test_fridays_failed_batch_is_retried_on_monday_morning() -> None:
    failed = GateState(send_failed_at=kyiv(date(2026, 12, 4), 20, 17))

    assert gate(kyiv(WINTER_MONDAY, 8, 17), state=failed).proceed


def test_a_retry_still_waits_for_the_target_hour() -> None:
    failed = GateState(send_failed_at=kyiv(date(2026, 12, 4), 20, 17))

    assert not gate(kyiv(WINTER_MONDAY, 7, 17), state=failed).proceed


# ---------------------------------------------------------------------------
# weekend collection
# ---------------------------------------------------------------------------


def test_weekend_collection_runs_from_the_target_hour() -> None:
    saturday = date(2026, 12, 12)

    assert not gate(kyiv(saturday, 7, 47), GateJob.COLLECT).proceed
    assert gate(kyiv(saturday, 8, 47), GateJob.COLLECT).proceed


def test_weekend_collection_runs_once_per_day() -> None:
    saturday = date(2026, 12, 12)
    collected = GateState(done_at=kyiv(saturday, 8, 47), done_run_id=3)

    decision = gate(kyiv(saturday, 9, 47), GateJob.COLLECT, collected)

    assert not decision.proceed
    assert decision.reason == "today's collection started at 08:47 (run #3)"


def test_weekend_collection_leaves_working_days_to_the_digest_run() -> None:
    decision = gate(kyiv(WINTER_MONDAY, 8, 47), GateJob.COLLECT)

    assert not decision.proceed
    assert "is a working day" in decision.reason


def test_a_naive_time_is_refused_rather_than_read_as_machine_time() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        gate(datetime(2026, 12, 7, 8, 17))


# ---------------------------------------------------------------------------
# the property: hourly runs, any lateness, across DST
# ---------------------------------------------------------------------------

# Two weeks around each 2026 DST change in Kyiv: 29 March (02:00 UTC, 03:00 local
# becomes 04:00) and 25 October (01:00 UTC, 04:00 local becomes 03:00).
SPRING = (date(2026, 3, 23), date(2026, 4, 5))
AUTUMN = (date(2026, 10, 19), date(2026, 11, 1))

Lateness = Callable[[int], timedelta | None]  # run index -> delay, None = dropped

LATENESS: dict[str, Lateness] = {
    "on time": lambda i: timedelta(0),
    "observed median": lambda i: timedelta(hours=5, minutes=43),
    "worst observed": lambda i: timedelta(hours=10, minutes=24),
    # The delay grew month by month in production; here it grows 2 min per run.
    "drifting": lambda i: timedelta(hours=4, minutes=2 * i),
    # 0-3 h of jitter: runs arrive out of order and in bunches.
    "jittery": lambda i: timedelta(hours=4, minutes=(i * 37) % 180),
    # GitHub may drop scheduled runs under load.
    "every third dropped": lambda i: None if i % 3 == 0 else timedelta(hours=6),
}


def scheduled_runs(
    window: tuple[date, date], minute: int, utc_weekdays: set[int] | None = None
) -> list[datetime]:
    """Hourly cron times in UTC, from a day before the window to a day after it."""
    first = datetime.combine(window[0] - timedelta(days=1), datetime.min.time(), UTC)
    last = datetime.combine(window[1] + timedelta(days=2), datetime.min.time(), UTC)
    runs = []
    moment = first.replace(minute=minute)
    while moment < last:
        if utc_weekdays is None or moment.weekday() in utc_weekdays:
            runs.append(moment)
        moment += timedelta(hours=1)
    return runs


def arrivals(scheduled: list[datetime], lateness: Lateness) -> list[datetime]:
    out = []
    for index, moment in enumerate(scheduled):
        delay = lateness(index)
        if delay is not None:
            out.append(moment + delay)
    return sorted(out)


def simulate(job: GateJob, runs: list[datetime]) -> dict[date, list[datetime]]:
    """Feed runs to the gate in arrival order; every run that proceeds succeeds."""
    done: dict[date, datetime] = {}
    acted: dict[date, list[datetime]] = defaultdict(list)
    for run in runs:
        today = run.astimezone(KYIV).date()
        if gate(run, job, GateState(done_at=done.get(today))).proceed:
            done[today] = run
            acted[today].append(run)
    return acted


def days(window: tuple[date, date]) -> list[date]:
    return [window[0] + timedelta(days=n) for n in range((window[1] - window[0]).days + 1)]


def first_run_from_eight(runs: list[datetime], day: date) -> datetime:
    local = [r for r in runs if r.astimezone(KYIV).date() == day and r.astimezone(KYIV).hour >= 8]
    return min(local)


@pytest.mark.parametrize("window", [SPRING, AUTUMN], ids=["spring", "autumn"])
@pytest.mark.parametrize("lateness", LATENESS.values(), ids=LATENESS.keys())
def test_hourly_runs_deliver_exactly_once_per_working_day(
    window: tuple[date, date], lateness: Lateness
) -> None:
    runs = arrivals(scheduled_runs(window, minute=17), lateness)
    acted = simulate(GateJob.DIGEST, runs)

    for day in days(window):
        if day.weekday() < 5:
            assert acted[day] == [first_run_from_eight(runs, day)], day
        else:
            assert acted[day] == [], day


@pytest.mark.parametrize("window", [SPRING, AUTUMN], ids=["spring", "autumn"])
@pytest.mark.parametrize("lateness", LATENESS.values(), ids=LATENESS.keys())
def test_hourly_weekend_runs_collect_exactly_once_per_weekend_day(
    window: tuple[date, date], lateness: Lateness
) -> None:
    # collect.yml's cron: "47 * * * 6,0" — Saturday and Sunday in UTC.
    runs = arrivals(scheduled_runs(window, minute=47, utc_weekdays={5, 6}), lateness)
    acted = simulate(GateJob.COLLECT, runs)

    for day in days(window):
        if day.weekday() >= 5:
            assert acted[day] == [first_run_from_eight(runs, day)], day
        else:
            assert acted[day] == [], day
