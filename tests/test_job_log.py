"""The health line and the saved errors of the two cloud jobs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from fpl_oracle import cloud_picks
from fpl_oracle.ingest import cloud_tick
from fpl_oracle.ingest.cloud_sync import S3Lock
from fpl_oracle.ingest.job_log import (
    JOB_OK_LINE,
    MAX_ERRORS,
    MAX_TEXT,
    JobErrors,
    record_error,
)
from tests.test_cloud_sync import FakeStore

NOW = datetime(2026, 12, 31, 10, 15, tzinfo=UTC)
KEY = "ingest_state/errors.json"


def _saved(store: FakeStore) -> JobErrors:
    return JobErrors.model_validate_json(store.objects[KEY])


def test_the_newest_errors_are_kept_and_long_ones_keep_their_end() -> None:
    store = FakeStore()
    for i in range(MAX_ERRORS + 2):
        text = "x" * MAX_TEXT + f" error {i}"
        record_error(store, KEY, exit_code=1, error=text, now=NOW + timedelta(hours=i))
    errors = _saved(store).errors
    assert len(errors) == MAX_ERRORS
    assert errors[0].error.endswith("error 2")
    assert errors[-1].error.endswith(f"error {MAX_ERRORS + 1}")
    assert len(errors[-1].error) == MAX_TEXT


def test_keys_never_reach_the_saved_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YOUTUBE_API_KEY", "AIza-secret\n")
    store = FakeStore()
    record_error(store, KEY, exit_code=1, error="GET ?key=AIza-secret failed", now=NOW)
    assert _saved(store).errors[0].error == "GET ?key=[YOUTUBE_API_KEY] failed"


def test_a_damaged_file_is_replaced() -> None:
    store = FakeStore()
    store.objects[KEY] = b"{not json"
    record_error(store, KEY, exit_code=6, error="no channel", now=NOW)
    assert [e.exit_code for e in _saved(store).errors] == [6]


def test_a_store_that_is_down_does_not_hide_the_real_failure() -> None:
    class Down(FakeStore):
        def get(self, key: str) -> None:
            raise ConnectionError("S3 is down")

    record_error(Down(), KEY, exit_code=1, error="x", now=NOW)


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY_FREE", "fake-gemini_api_key_free")
    monkeypatch.setenv("YOUTUBE_API_KEY", "fake-youtube_api_key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-anthropic_api_key")
    monkeypatch.setenv("DATA_BUCKET", "b")


class TestAutopilot:
    def test_only_a_run_that_did_its_work_is_healthy(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        store = FakeStore()
        assert cloud_tick.run([], store=store, tick_main=lambda a: 0) == 0
        assert JOB_OK_LINE in capsys.readouterr().out
        assert KEY not in store.objects

        S3Lock(store, holder="a hung run").acquire()
        assert cloud_tick.run([], store=store, tick_main=lambda a: 0) == 0
        assert JOB_OK_LINE not in capsys.readouterr().out

    def test_a_crash_is_saved_and_still_fails_the_run(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        store = FakeStore()
        monkeypatch.setattr(cloud_tick, "S3ObjectStore", lambda bucket: store)

        def crash(**_: object) -> int:
            raise TimeoutError("bootstrap-static timed out")

        monkeypatch.setattr(cloud_tick, "run", crash)
        with pytest.raises(TimeoutError):
            cloud_tick.main()
        assert "TimeoutError: bootstrap-static timed out" in _saved(store).errors[0].error
        assert JOB_OK_LINE not in capsys.readouterr().out

    def test_a_dead_youtube_key_is_saved_with_the_reason(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        store = FakeStore()
        result = SimpleNamespace(
            outcome="ran", channels_failed=19, channels_scanned=0, errors=["UC1: 403 quota"]
        )
        rc = cloud_tick.run([], store=store, tick_main=lambda a: 0, result_provider=lambda: result)
        assert rc == cloud_tick.SCAN_FAILED_EXIT
        assert "UC1: 403 quota" in _saved(store).errors[0].error
        assert JOB_OK_LINE not in capsys.readouterr().out


class TestPicks:
    def test_only_a_run_that_did_its_work_is_healthy(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        store = FakeStore()
        monkeypatch.setattr(cloud_picks, "_work", lambda *a: (0, "nothing new"))
        assert cloud_picks.run(store=store) == 0
        assert JOB_OK_LINE in capsys.readouterr().out

        monkeypatch.setattr(cloud_picks, "_work", lambda *a: (1, "broken"))
        assert cloud_picks.run(store=store) == 1
        assert JOB_OK_LINE not in capsys.readouterr().out

        S3Lock(store, key=cloud_picks.LOCK_KEY, holder="a hung run").acquire()
        assert cloud_picks.run(store=store) == 0
        assert JOB_OK_LINE not in capsys.readouterr().out

    def test_a_lock_that_cannot_be_taken_is_saved(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = FakeStore()

        def denied(self: S3Lock) -> None:
            raise PermissionError("PutObject denied")

        monkeypatch.setattr(S3Lock, "acquire", denied)
        with pytest.raises(PermissionError):
            cloud_picks.run(store=store)
        saved = JobErrors.model_validate_json(store.objects[cloud_picks.ERRORS_KEY])
        assert "PutObject denied" in saved.errors[0].error


def test_the_alarm_looks_for_the_line_the_jobs_print() -> None:
    source = Path(__file__).parents[1] / "infra" / "lib" / "job-alerts.ts"
    assert f"JOB_OK_LINE = '{JOB_OK_LINE}'" in source.read_text()
