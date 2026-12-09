"""Schedule gating.

GitHub Actions starts scheduled runs late, and far later than the 5-30 minutes this
design first assumed: every scheduled run of this repository in September–November
2026 started 3.7 to 10.4 hours after its cron time, and the delay grew month by month.
A gate that accepted only runs inside the 08:xx Kyiv hour therefore skipped every run,
and no scheduled digest was ever delivered (DECISIONS.md D-35).

So the workflows no longer aim at a moment. They fire every hour, and this gate turns
that stream of runs into one action per local day:

* `digest` — on a working day, the first run at or after the target hour delivers,
  unless today's digest is already confirmed. Every later run that day is a no-op,
  except that a batch whose send failed is retried once `send_retry_minutes` have
  passed. That makes every run after the target hour a catch-up until the digest
  lands, which is what the separate catch-up workflow used to be for.
* `collect` — on Saturday and Sunday, the first run at or after the target hour
  collects, unless a collection already started that day.

How late any single run starts no longer matters, only that runs keep arriving. Days
are Kyiv calendar days, so a DST change cannot produce two digests or none.

This module is pure so the rules can be tested without a database; reading "already
done today" out of the state file is `tasks.read_gate_state`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo


class GateJob(StrEnum):
    DIGEST = "digest"  # working days: collect, prepare, send
    COLLECT = "collect"  # Saturday and Sunday: collect and prune


@dataclass(frozen=True)
class GateState:
    """What the state file says about today, as far as the gate is concerned."""

    # When today's job already happened — the digest's Telegram confirmation, or the
    # start of today's weekend collection — and by which run. None if not yet.
    done_at: datetime | None = None
    done_run_id: int | None = None
    # When the send of the batch still waiting for delivery last failed. None if
    # there is no such batch, or if it was prepared but never attempted (the job
    # died), which the next run retries straight away.
    send_failed_at: datetime | None = None


@dataclass(frozen=True)
class GateDecision:
    proceed: bool
    reason: str
    local_time: datetime


def evaluate_gate(
    now: datetime,
    *,
    job: GateJob,
    timezone: str,
    target_hour: int,
    send_retry_minutes: int,
    state: GateState,
) -> GateDecision:
    if now.tzinfo is None:
        # astimezone() would read a naive value as the machine's local time.
        raise ValueError("evaluate_gate needs a timezone-aware `now`")

    tz = ZoneInfo(timezone)
    local = now.astimezone(tz)

    def decide(proceed: bool, reason: str) -> GateDecision:
        return GateDecision(proceed, reason, local)

    working_day = local.weekday() < 5  # 5 = Saturday, 6 = Sunday
    if job is GateJob.DIGEST and not working_day:
        return decide(False, f"{local:%A} is not a working day")
    if job is GateJob.COLLECT and working_day:
        return decide(False, f"{local:%A} is a working day; the digest run collects")

    if local.hour < target_hour:
        return decide(False, f"local time {local:%H:%M} is before the {target_hour:02d}:00 target")

    if state.done_at is not None:
        what = "digest was delivered" if job is GateJob.DIGEST else "collection started"
        run = f" (run #{state.done_run_id})" if state.done_run_id is not None else ""
        return decide(False, f"today's {what} at {state.done_at.astimezone(tz):%H:%M}{run}")

    if job is GateJob.DIGEST and state.send_failed_at is not None:
        # The pause is added in UTC: added to a local time it would be wall-clock time
        # and come out an hour off across a DST change.
        retry_at = state.send_failed_at.astimezone(UTC) + timedelta(minutes=send_retry_minutes)
        failed = f"{state.send_failed_at.astimezone(tz):%a %H:%M}"
        if now < retry_at:
            return decide(
                False,
                f"the last send failed at {failed}; "
                f"next retry from {retry_at.astimezone(tz):%a %H:%M}",
            )
        return decide(True, f"retrying the batch whose send failed at {failed}")

    return decide(
        True,
        f"local time {local:%H:%M} is past the {target_hour:02d}:00 target "
        f"and today's {job.value} has not run yet",
    )
