"""The gate against a real state file: `tasks.read_gate_state` and the `gate` command.

test_schedule.py covers the rules with synthetic state. These check that what the
digest commands actually write is read back the way those rules expect, by walking
hourly runs through prepare and send with Telegram mocked (DECISIONS.md D-35).
"""

from __future__ import annotations

from datetime import date, datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from typer.testing import CliRunner

from ba_radar import tasks
from ba_radar.cli import app
from ba_radar.delivery import TelegramError
from ba_radar.models import RunKind, RunStatus
from ba_radar.schedule import GateDecision, GateJob, evaluate_gate
from ba_radar.settings import Secrets, Settings
from ba_radar.store import RunRepo, connect

KYIV = ZoneInfo("Europe/Kyiv")
SECRETS = Secrets(telegram_bot_token="test-token", telegram_chat_id="123")

FRIDAY = date(2026, 12, 4)
SATURDAY = date(2026, 12, 5)
SUNDAY = date(2026, 12, 6)
MONDAY = date(2026, 12, 7)
TUESDAY = date(2026, 12, 8)


def kyiv(day: date, hour: int, minute: int = 17) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=KYIV)


@pytest.fixture
def cfg(tmp_path: Path) -> Settings:
    settings = Settings.load()
    settings.db_path = tmp_path / "state.sqlite"
    settings.sources_path = tmp_path / "sources.yaml"
    settings.sources_path.write_text("[]", encoding="utf-8")
    return settings


def run_gate(cfg: Settings, now: datetime, job: GateJob = GateJob.DIGEST) -> GateDecision:
    """What the workflow's gate step decides: state read from disk, then the rules."""
    return evaluate_gate(
        now,
        job=job,
        timezone=cfg.schedule.timezone,
        target_hour=8,
        send_retry_minutes=cfg.schedule.send_retry_minutes,
        state=tasks.read_gate_state(cfg, job, now=now),
    )


def telegram(*, ok: bool) -> None:
    # A rejection fails at once; an HTTP error would sit through the client's retries.
    body = (
        {"ok": True, "result": {"message_id": 1}}
        if ok
        else {"ok": False, "description": "Bad Request: chat not found"}
    )
    respx.post(url__regex=r"https://api\.telegram\.org/bot.*/sendMessage").mock(
        return_value=httpx.Response(200, json=body)
    )


async def deliver(cfg: Settings, now: datetime) -> None:
    """The digest workflow's steps after the gate, minus collect and the commits."""
    tasks.prepare_digest(cfg, now=now)
    await tasks.send_digest(cfg, SECRETS, now=now)


def record_collection(cfg: Settings, started_at: datetime) -> None:
    conn = connect(cfg.db_path)
    runs = RunRepo(conn)
    run = runs.start(RunKind.COLLECT, started_at)
    run.status = RunStatus.SUCCESS
    run.finished_at = started_at
    runs.save(run)
    conn.close()


# ---------------------------------------------------------------------------
# digest
# ---------------------------------------------------------------------------


@respx.mock
async def test_a_working_day_of_hourly_runs_delivers_once(cfg: Settings) -> None:
    telegram(ok=True)

    assert not run_gate(cfg, kyiv(MONDAY, 7)).proceed
    assert run_gate(cfg, kyiv(MONDAY, 8)).proceed
    await deliver(cfg, kyiv(MONDAY, 8))

    for hour in range(9, 24):
        decision = run_gate(cfg, kyiv(MONDAY, hour))
        assert not decision.proceed, hour
        assert decision.reason.startswith("today's digest was delivered at 08:17")

    assert run_gate(cfg, kyiv(TUESDAY, 8)).proceed


@respx.mock
async def test_a_failed_send_is_retried_after_the_pause_not_on_every_run(cfg: Settings) -> None:
    telegram(ok=False)
    assert run_gate(cfg, kyiv(MONDAY, 8)).proceed
    with pytest.raises(TelegramError):
        await deliver(cfg, kyiv(MONDAY, 8))

    # send_retry_minutes = 180: the 09:17 and 10:17 runs wait, 11:17 retries.
    assert not run_gate(cfg, kyiv(MONDAY, 9)).proceed
    assert not run_gate(cfg, kyiv(MONDAY, 10)).proceed
    retry = run_gate(cfg, kyiv(MONDAY, 11))
    assert retry.proceed
    assert retry.reason == "retrying the batch whose send failed at Mon 08:17"

    telegram(ok=True)
    await deliver(cfg, kyiv(MONDAY, 11))

    assert run_gate(cfg, kyiv(MONDAY, 12)).reason.startswith(
        "today's digest was delivered at 11:17"
    )


@respx.mock
async def test_a_batch_prepared_but_never_sent_goes_out_on_the_next_run(cfg: Settings) -> None:
    """The job died between the pre-send commit and the send: no pause, just retry."""
    tasks.prepare_digest(cfg, now=kyiv(MONDAY, 8))

    assert run_gate(cfg, kyiv(MONDAY, 9)).proceed


@respx.mock
async def test_fridays_failed_batch_is_retried_on_monday_morning(cfg: Settings) -> None:
    telegram(ok=False)
    with pytest.raises(TelegramError):
        await deliver(cfg, kyiv(FRIDAY, 22))

    assert not run_gate(cfg, kyiv(SATURDAY, 10)).proceed  # no digest at weekends
    decision = run_gate(cfg, kyiv(MONDAY, 8))
    assert decision.proceed
    assert decision.reason == "retrying the batch whose send failed at Fri 22:17"


# ---------------------------------------------------------------------------
# weekend collection
# ---------------------------------------------------------------------------


def test_weekend_collection_runs_once_per_weekend_day(cfg: Settings) -> None:
    # Friday's collection, done by the digest run, does not count for Saturday.
    record_collection(cfg, kyiv(FRIDAY, 8))

    assert not run_gate(cfg, kyiv(SATURDAY, 7, 47), GateJob.COLLECT).proceed
    assert run_gate(cfg, kyiv(SATURDAY, 8, 47), GateJob.COLLECT).proceed
    record_collection(cfg, kyiv(SATURDAY, 8, 47))

    later = run_gate(cfg, kyiv(SATURDAY, 9, 47), GateJob.COLLECT)
    assert not later.proceed
    assert later.reason.startswith("today's collection started at 08:47")

    assert run_gate(cfg, kyiv(SUNDAY, 8, 47), GateJob.COLLECT).proceed


# ---------------------------------------------------------------------------
# the command the workflows call
# ---------------------------------------------------------------------------

runner = CliRunner()


def invoke_gate(
    cfg: Settings,
    monkeypatch: pytest.MonkeyPatch,
    output: Path,
    now: datetime,
    *args: str,
) -> tuple[int, str, str]:
    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
            return now.astimezone(tz)

    monkeypatch.setattr("ba_radar.cli._load", lambda _path: cfg)
    monkeypatch.setattr("ba_radar.cli.datetime", FrozenClock)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    output.unlink(missing_ok=True)

    result = runner.invoke(app, ["gate", *args])
    written = output.read_text(encoding="utf-8") if output.exists() else ""
    return result.exit_code, result.output, written


@respx.mock
async def test_the_gate_command_tells_the_workflow_what_the_state_file_says(
    cfg: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    out = tmp_path / "github_output"

    code, text, written = invoke_gate(
        cfg, monkeypatch, out, kyiv(MONDAY, 8), "digest", "--hour", "8"
    )
    assert code == 0
    assert "gate: proceed" in text
    assert written == "proceed=true\n"

    telegram(ok=True)
    await deliver(cfg, kyiv(MONDAY, 8))

    code, text, written = invoke_gate(
        cfg, monkeypatch, out, kyiv(MONDAY, 9), "digest", "--hour", "8"
    )
    assert code == 0  # a skipped run is not a failed run
    assert "gate: skip — today's digest was delivered at 08:17" in text
    assert written == "proceed=false\n"


def test_force_bypasses_the_gate(
    cfg: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    code, text, written = invoke_gate(
        cfg, monkeypatch, tmp_path / "out", kyiv(SATURDAY, 3), "digest", "--hour", "8", "--force"
    )

    assert code == 0
    assert "gate: proceed — forced" in text
    assert written == "proceed=true\n"


@pytest.mark.parametrize(
    "args",
    [
        ("catchup", "--hour", "8"),  # the job must be digest or collect
        ("digest", "--hour", "24"),  # an hour of the day
        ("digest",),  # the target hour is required
    ],
)
def test_the_gate_command_rejects_bad_arguments(
    cfg: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, args: tuple[str, ...]
) -> None:
    code, _, written = invoke_gate(cfg, monkeypatch, tmp_path / "out", kyiv(MONDAY, 8), *args)

    assert code == 2
    assert written == ""
