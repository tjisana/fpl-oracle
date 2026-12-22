"""FPL_GEMINI_FREE_ONLY: only the free Gemini slot is ever visible."""

from __future__ import annotations

from pathlib import Path

import pytest

from fpl_oracle.ingest import harvest as h
from fpl_oracle.ingest.autopilot import AutopilotConfig, tick
from fpl_oracle.ingest.autopilot_budget import daily_limit
from fpl_oracle.ingest.gemini_transcripts import gemini_api_key_present
from fpl_oracle.ingest.harvest import default_gemini_limits
from fpl_oracle.ingest.ledger import load_ledger
from tests.test_autopilot_tick import DEADLINES, D, hrs, simple_world
from tests.test_ingest_harvest import FakeCaptions, FakeGemini

MODEL = "gemini-3.5-flash"
FALLBACK = "gemini-3.8-flash@free"


@pytest.fixture(autouse=True)
def _no_dotenv(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("fpl_oracle.ingest.harvest.load_dotenv", lambda: None)
    monkeypatch.setattr("fpl_oracle.ingest.gemini_transcripts.load_dotenv", lambda: None)


def test_flag_unset_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    assert default_gemini_limits() == {MODEL: 100}  # conftest: paid placeholder, no free key
    monkeypatch.setenv("GEMINI_API_KEY_FREE", "free")
    assert default_gemini_limits() == {f"{MODEL}@free": 18, FALLBACK: 18, MODEL: 100}
    assert list(default_gemini_limits()) == [f"{MODEL}@free", FALLBACK, MODEL]
    assert gemini_api_key_present()


def test_flag_with_free_key_only_free_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FPL_GEMINI_FREE_ONLY", "true")
    monkeypatch.setenv("GEMINI_API_KEY_FREE", "free")
    limits = default_gemini_limits()
    assert limits == {f"{MODEL}@free": 18, FALLBACK: 18}  # paid key present but ignored
    assert daily_limit(limits) == 36
    assert gemini_api_key_present()


def test_flag_without_free_key_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FPL_GEMINI_FREE_ONLY", "1")
    assert default_gemini_limits() == {}
    assert not gemini_api_key_present()  # paid placeholder key does not count


def test_falsy_flag_values_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FPL_GEMINI_FREE_ONLY", "0")
    assert default_gemini_limits() == {MODEL: 100}


@pytest.mark.parametrize("dry_run", [False, True])
def test_tick_with_empty_limits_does_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    monkeypatch.setenv("FPL_GEMINI_FREE_ONLY", "1")
    registry, uploads = simple_world(2)
    gemini = FakeGemini()
    limits = default_gemini_limits()
    assert limits == {}
    config = AutopilotConfig(
        harvest=h.HarvestConfig(
            gemini_daily_limits=limits,
            state_dir=tmp_path / "state",
            transcript_dir=tmp_path / "transcripts",
        ),
    )
    now = D - hrs(40)
    res = tick(
        clock=lambda: now,
        deadlines=DEADLINES,
        registry=registry,
        uploads=uploads,
        config=config,
        captions_enabled=False,
        dry_run=dry_run,
        gemini_reader=gemini,
        caption_reader=FakeCaptions(),
        sleep=lambda _s: None,
    )
    assert gemini.calls == []  # nothing spent: Gemini is unavailable
    if dry_run:
        assert res.outcome == "dry_run"
    else:
        ledger = load_ledger(tmp_path / "state")
        assert {r.status for r in ledger.rows.values()} <= {"pending", "needs_captions", "new"}
        assert not any(r.status == "ok" for r in ledger.rows.values())
