"""The paid cloud job. Offline: FakeStore is S3, and extraction and solving are faked."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx
import pytest

from fpl_oracle import cloud_picks as cp
from fpl_oracle.extract import extractor
from fpl_oracle.extract.extractor import ExtractionError
from fpl_oracle.extract.run_extract import LISTING_FAILED, ExtractionRunSummary
from fpl_oracle.ingest.job_log import JobErrors
from fpl_oracle.pipeline import NoConsensusEvidenceError
from fpl_oracle.report.models import NuanceRecord, SquadNuance
from tests.test_cloud_sync import FakeStore

DEADLINE = datetime(2026, 12, 29, 18, 0, tzinfo=UTC)
EARLY = DEADLINE - timedelta(days=2)


def _status_error(status: int, message: str = "rejected") -> anthropic.APIStatusError:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    return anthropic.APIStatusError(
        message, response=httpx.Response(status, request=request), body=None
    )


class World:
    """One fresh container per `run()`, one bucket and one clock across all of them."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.store = FakeStore()
        self.now = EARLY
        self.elapsed = 0.0
        self.events: list[dict[str, Any]] = [
            {"id": 18, "is_next": True, "deadline_time": "2026-12-29T18:00:00Z"}
        ]
        self.videos: list[str] = []
        self.errors: dict[str, Exception] = {}
        self.paid: list[str] = []
        self.solves: list[bool] = []  # True = with nuance
        self.solve_error: Exception | None = None
        self.nuance_broken = False
        self.listing_broken = False
        self._tmp = tmp_path
        self._mp = monkeypatch
        self._containers = 0
        for name in cp.REQUIRED_SECRET_VARS:
            monkeypatch.setenv(name, "test-value")
        monkeypatch.setattr(cp, "get_bootstrap_static", lambda **_: {"events": self.events})
        monkeypatch.setattr(cp, "resolve_target_gameweek", lambda gw: (gw, None))
        monkeypatch.setattr(cp, "run_extraction", self._extract)
        monkeypatch.setattr(cp, "run_pipeline", self._pipeline)

    def _extract(
        self, gameweek: int, published_after: datetime | None, *, cached_only: bool, gate: Any
    ) -> ExtractionRunSummary:
        assert cached_only, "the cloud job must never fetch a transcript"
        out = Path("data/extractions")
        out.mkdir(parents=True, exist_ok=True)
        failures = [("c", f"{LISTING_FAILED}: 403")] if self.listing_broken else []
        for video in self.videos:
            path = out / f"{video}.json"
            if path.exists() or not gate.allow(video):
                continue
            self.paid.append(video)
            if video in self.errors:
                gate.failed(video, self.errors[video])
                continue
            path.write_text(video)
            gate.succeeded(video)
        return ExtractionRunSummary(
            report_path=out / "match_quality.md", attempted=1, succeeded=1, failures=failures
        )

    def _pipeline(self, *, force_refresh: bool, nuance_fn: object, gameweek: int) -> object:
        assert force_refresh
        if self.solve_error is not None:
            raise self.solve_error
        self.solves.append(nuance_fn is not None)
        run_id = f"20261227T0000{len(self.solves):02d}Z-nogit"
        run_dir = Path("data/runs") / run_id
        run_dir.mkdir(parents=True)
        for name in ("run.json", "squad.json", "report.md"):
            (run_dir / name).write_text(run_id)
        if nuance_fn is not None:
            record = NuanceRecord(
                run_id=run_id,
                generated_at=self.now,
                model="m",
                nuance=SquadNuance(),
                failed=self.nuance_broken,
                failure_reason="529" if self.nuance_broken else None,
            )
            (run_dir / "nuance.json").write_text(record.model_dump_json())
        return SimpleNamespace(record=SimpleNamespace(run_id=run_id), run_dir=run_dir)

    def run(self, **kw: Any) -> int:
        self._containers += 1
        cwd = self._tmp / f"container{self._containers}"
        cwd.mkdir()
        self._mp.chdir(cwd)
        return cp.run(store=self.store, now=lambda: self.now, clock=lambda: self.elapsed, **kw)

    @property
    def state(self) -> cp.PicksState:
        return cp.load_state(self.store)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    return World(tmp_path, monkeypatch)


def test_a_new_video_is_paid_for_once_and_its_squad_is_uploaded(world: World) -> None:
    world.videos = ["v1"]
    assert world.run() == 0
    assert "extractions/v1.json" in world.store.objects
    assert "runs/20261227T000001Z-nogit/report.md" in world.store.objects
    assert world.solves == [False]

    assert world.run() == 0  # next hour, nothing new
    assert world.paid == ["v1"]
    assert world.solves == [False]
    assert cp.LOCK_KEY not in world.store.objects


def test_nuance_runs_only_in_the_last_day_and_injuries_are_rechecked_at_the_end(
    world: World,
) -> None:
    world.videos = ["v1"]
    world.run()
    for hours, solves in ((25, 1), (24, 2), (23, 2), (3, 3), (2, 3)):
        world.now = DEADLINE - timedelta(hours=hours)
        assert world.run() == 0
        assert len(world.solves) == solves, hours
    assert world.solves == [False, True, True]


def test_the_next_gameweek_gets_its_own_nuance(world: World) -> None:
    world.videos = ["v1"]
    world.now = DEADLINE - timedelta(hours=1)
    world.run()
    world.events = [{"id": 19, "is_next": True, "deadline_time": "2027-01-02T11:00:00Z"}]
    world.now = datetime(2027, 1, 2, 10, 0, tzinfo=UTC)
    world.run()
    assert world.solves == [True, True]


def test_a_video_that_keeps_failing_is_given_up_after_two_tries(world: World) -> None:
    world.videos = ["bad"]
    world.errors = {"bad": ExtractionError("truncated")}
    assert [world.run() for _ in range(4)] == [1, 1, 0, 0]
    assert world.paid == ["bad", "bad"]


def test_a_failed_nuance_pass_alerts_and_is_retried_until_it_works(world: World) -> None:
    world.videos = ["v1"]
    world.now = DEADLINE - timedelta(hours=20)
    world.nuance_broken = True
    assert world.run() == 1
    world.nuance_broken = False
    assert world.run() == 0
    assert world.run() == 0
    assert world.solves == [True, True]


def test_failures_are_saved_where_a_cloud_session_can_read_them(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.videos = ["v1"]
    world.now = DEADLINE - timedelta(hours=20)
    world.nuance_broken = True
    world.run()
    world.nuance_broken = False
    world.run()

    def crash(*_: object, **__: object) -> None:
        raise RuntimeError("FPL is down")

    monkeypatch.setattr(cp, "_work", crash)
    assert world.run() == 1
    saved = JobErrors.model_validate_json(world.store.objects[cp.ERRORS_KEY]).errors
    assert [e.exit_code for e in saved] == [1, 1]
    assert "nuance pass failed: 529" in saved[0].error
    assert "RuntimeError: FPL is down" in saved[1].error


def test_an_extraction_crash_is_saved_with_its_own_error(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def crash(*_: object, **__: object) -> ExtractionRunSummary:
        raise RuntimeError("roster file missing")

    monkeypatch.setattr(cp, "run_extraction", crash)
    assert world.run() == 1
    saved = JobErrors.model_validate_json(world.store.objects[cp.ERRORS_KEY]).errors
    assert "RuntimeError: roster file missing" in saved[0].error
    assert "roster file missing" not in world.state.last_outcome


def test_a_held_back_nuance_is_still_added_after_several_good_ones(world: World) -> None:
    world.now = DEADLINE - timedelta(hours=20)
    for i in range(cp.MAX_NUANCE_TRIES):
        world.videos.append(f"v{i}")
        world.run()
    world.store.objects["extractions/laptop.json"] = b"x"
    state = world.state
    state.calls_day, state.calls_today = world.now.date(), cp.MAX_CALLS_PER_DAY
    cp.save_state(world.store, state)
    world.run()  # solves on the new picks, but the cap holds the nuance back
    world.now += timedelta(hours=6)  # next UTC day
    assert world.run() == 0
    assert world.solves == [True] * cp.MAX_NUANCE_TRIES + [False, True]


def test_a_nuance_pass_that_never_works_is_given_up(world: World) -> None:
    world.videos = ["v1"]
    world.now = DEADLINE - timedelta(hours=20)
    world.nuance_broken = True
    codes = [world.run() for _ in range(cp.MAX_NUANCE_TRIES + 2)]
    assert codes == [1] * cp.MAX_NUANCE_TRIES + [0, 0]


def test_a_video_the_api_refuses_is_given_up_too(world: World) -> None:
    world.videos = ["huge"]
    world.errors = {"huge": _status_error(400, "prompt is too long")}
    assert [world.run() for _ in range(4)] == [1, 1, 0, 0]


def test_each_extraction_is_uploaded_before_the_next_one_starts(world: World) -> None:
    def killed_midway(*_: object, gate: Any, **__: object) -> ExtractionRunSummary:
        out = Path("data/extractions")
        out.mkdir(parents=True, exist_ok=True)
        assert gate.allow("v1")
        (out / "v1.json").write_text("v1")
        gate.succeeded("v1")
        assert "extractions/v1.json" in world.store.objects
        raise RuntimeError("stop")

    world._mp.setattr(cp, "run_extraction", killed_midway)
    assert world.run() == 1
    assert world.solves == [False]  # solved on what was there


def test_state_that_exists_but_cannot_be_read_is_not_a_first_run(world: World) -> None:
    world.videos = ["v1"]
    world.run()
    world.videos.append("v2")
    real_get = world.store.get
    world._mp.setattr(world.store, "get", lambda k: None if k == cp.STATE_KEY else real_get(k))
    assert world.run() == 1
    assert world.paid == ["v1"]


@pytest.mark.parametrize(
    "error",
    [
        _status_error(401),
        _status_error(404),
        _status_error(529),
        _status_error(400, "Your credit balance is too low"),
    ],
)
def test_a_rejected_call_is_not_counted_and_is_retried_when_the_key_works(
    world: World, error: Exception
) -> None:
    world.videos = ["v1"]
    world.errors = {"v1": error}
    assert [world.run() for _ in range(3)] == [1, 1, 1]
    assert world.state.calls_today == 0
    world.errors = {}
    assert world.run() == 0
    assert world.solves[-1] is False
    assert "extractions/v1.json" in world.store.objects


def test_a_timeout_counts_because_it_may_have_been_billed(world: World) -> None:
    world.videos = ["v1"]
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    world.errors = {"v1": anthropic.APITimeoutError(request=request)}
    for _ in range(4):
        world.run()
    assert world.paid == ["v1", "v1"]


def test_one_failure_among_successes_does_not_alert(world: World) -> None:
    world.videos = ["v1", "bad"]
    world.errors = {"bad": ExtractionError("truncated")}
    assert world.run() == 0


def test_the_daily_cap_holds_across_runs_and_resets_the_next_day(world: World) -> None:
    world.videos = [f"v{i}" for i in range(cp.MAX_CALLS_PER_DAY + 5)]
    world.run()
    world.run()
    assert len(world.paid) == cp.MAX_CALLS_PER_DAY
    assert world.state.attempts.get(world.videos[-1], 0) == 0  # being held back is not a try
    world.now += timedelta(days=1)
    world.run()
    assert sorted(world.paid) == sorted(world.videos)


def test_nuance_counts_against_the_daily_cap(world: World) -> None:
    world.videos = [f"v{i}" for i in range(cp.MAX_CALLS_PER_DAY)]
    world.now = DEADLINE - timedelta(hours=20)
    world.run()
    assert world.solves == [False]
    assert world.run() == 0
    assert world.solves == [False]  # does not re-solve hourly while capped
    world.now += timedelta(hours=6)  # next UTC day
    world.run()
    assert world.solves == [False, True]


def test_the_attempt_is_recorded_before_the_money_is_spent(world: World) -> None:
    seen: list[int] = []

    def crash(*_: object, gate: Any, **__: object) -> ExtractionRunSummary:
        assert gate.allow("v1")
        seen.append(world.state.attempts["v1"])
        raise RuntimeError("container died")

    world._mp.setattr(cp, "run_extraction", crash)
    assert world.run() == 1
    assert seen == [1]
    assert world.state.calls_today == 1


def test_no_paid_call_starts_late_in_the_run(world: World) -> None:
    world.videos = ["v1"]
    real = world._extract

    def slow(*a: Any, **kw: Any) -> ExtractionRunSummary:
        world.elapsed = cp.PAID_CALL_CUTOFF.total_seconds() + 1
        return real(*a, **kw)

    world._mp.setattr(cp, "run_extraction", slow)
    world.run()
    assert world.paid == []


def test_extractions_are_saved_even_if_the_solve_fails_and_the_solve_is_retried(
    world: World,
) -> None:
    world.videos = ["v1"]
    world.solve_error = RuntimeError("solver")
    assert world.run() == 1
    assert "extractions/v1.json" in world.store.objects
    world.solve_error = None
    assert world.run() == 0
    assert world.paid == ["v1"]
    assert world.solves == [False]


def test_no_picks_yet_is_not_an_error(world: World) -> None:
    world.solve_error = NoConsensusEvidenceError("none")
    assert world.run() == 0
    assert world.state.last_outcome.endswith("no GW18 picks yet")


def test_waiting_for_picks_on_deadline_day_does_not_use_up_the_daily_cap(world: World) -> None:
    world.solve_error = NoConsensusEvidenceError("none")
    world.now = DEADLINE - timedelta(hours=10)
    world.run()
    assert world.state.calls_today == 0


def test_extractions_made_elsewhere_trigger_a_solve(world: World) -> None:
    world.videos = ["v1"]
    world.run()
    world.store.objects["extractions/laptop.json"] = b"x"
    world.run()
    assert len(world.solves) == 2


def test_season_over_is_quiet(world: World) -> None:
    world.events = [{"id": 38, "is_next": False, "deadline_time": "2027-05-23T14:00:00Z"}]
    assert world.run() == 0
    assert world.paid == []


def test_no_channel_listed_alerts(world: World) -> None:
    world.listing_broken = True
    assert world.run() == cp.SCAN_FAILED_EXIT


def test_unreadable_state_stops_before_spending(world: World) -> None:
    world.videos = ["v1"]
    world.store.objects[cp.STATE_KEY] = b"{broken"
    assert world.run() == 1
    assert world.paid == []


def test_an_active_run_makes_this_one_skip(world: World) -> None:
    world.videos = ["v1"]
    expires = (world.now + timedelta(minutes=5)).isoformat()
    lock = json.dumps({"holder": "other", "expires_at": expires}).encode()
    world.store.objects[cp.LOCK_KEY] = lock
    assert world.run() == 0
    assert world.paid == []
    assert world.store.objects[cp.LOCK_KEY] == lock


@pytest.mark.parametrize("value", ["", cp.PLACEHOLDER])
@pytest.mark.parametrize("name", cp.REQUIRED_SECRET_VARS)
def test_a_placeholder_key_is_refused_before_anything_runs(
    world: World, name: str, value: str
) -> None:
    world._mp.setenv(name, value)
    assert world.run() == cp.CONFIG_EXIT
    assert world.store.puts == []


def test_a_hung_run_is_killed(world: World) -> None:
    killed = threading.Event()
    codes: list[int] = []

    def exit_fn(code: int) -> None:
        codes.append(code)
        killed.set()

    def hang(*_: object, **__: object) -> ExtractionRunSummary:
        assert killed.wait(timeout=5)
        raise RuntimeError("released")

    world._mp.setattr(cp, "run_extraction", hang)
    world.run(exit_fn=exit_fn, max_runtime=timedelta(seconds=0.01))
    assert codes == [cp.OVERRUN_EXIT]


def test_the_slowest_extraction_ends_before_the_kill_and_the_lock_outlives_both() -> None:
    http_tries = 1 + extractor.MAX_HTTP_RETRIES
    schema_tries = 1 + extractor.MAX_VALIDATION_RETRIES
    slowest = timedelta(seconds=extractor.REQUEST_TIMEOUT_SECONDS) * http_tries * schema_tries
    assert cp.PAID_CALL_CUTOFF + slowest < cp.MAX_RUNTIME < cp.LOCK_TTL
