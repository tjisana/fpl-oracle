"""Tests for fpl_oracle.pipeline: stored extractions -> solved squad + an
immutable run record.

No network: `PlayerDB` and the creator registry are always injected as
small, hand-built fixtures via `run_pipeline`'s `player_db`/`registry`
params, never the real `PlayerDB.load()` / `REGISTRY`. Every call also
passes a fake `report_fn` (`_fake_report_fn` below) — `report.gameweek`
is a sibling module still being built concurrently, so these tests must
never trigger `run_pipeline`'s default lazy import of it.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import pytest

from fpl_oracle import pipeline
from fpl_oracle.consensus.scoring import PlayerScore
from fpl_oracle.extract.run_extract import ResolvedExtraction
from fpl_oracle.extract.schemas import (
    Chip,
    ChipPlan,
    Pick,
    PickAction,
    Provenance,
    SquadContext,
    VideoExtraction,
)
from fpl_oracle.fpl.client import EntrySummary
from fpl_oracle.fpl.creator_teams import CreatorTeam
from fpl_oracle.fpl.players import Player, PlayerDB, Position
from fpl_oracle.pipeline import (
    NoConsensusEvidenceError,
    PipelineResult,
    _build_picks,
    _latest_view,
    _load_extractions,
    _videos_per_creator,
    diff_vs_previous,
    load_previous_run,
    run_pipeline,
)
from fpl_oracle.report.models import NuanceRecord, SquadNuance
from fpl_oracle.roster.models import Creator, Tier
from fpl_oracle.solver.wildcard import WildcardGap


def _fake_report_fn(**kwargs) -> str:
    """Stand-in for `report.gameweek.render_report` — matches its assumed
    keyword-only signature well enough to be a drop-in, without importing
    the real (concurrently-developed) module."""
    return f"# fake report ({kwargs.get('nuance')!r})"


# ---------------------------------------------------------------------------
# Fixtures — deliberately mirroring tests/test_squad_solver.py's small,
# hand-built pool pattern (a legal, affordable spread across positions and
# clubs) so build_squad always has a feasible base to work with.
# ---------------------------------------------------------------------------


def _player(
    pid: int,
    position: Position,
    price_m: float,
    team_id: int,
    status: str = "a",
    chance: int | None = None,
) -> Player:
    return Player(
        player_id=pid,
        web_name=f"P{pid}",
        first_name="F",
        second_name=f"P{pid}",
        team_id=team_id,
        team_short=f"T{team_id}",
        position=position,
        now_cost=int(price_m * 10),
        status=status,
        chance_of_playing_next_round=chance,
    )


def _legal_pool() -> list[Player]:
    players, pid = [], 1
    for position, count in (
        (Position.GK, 6),
        (Position.DEF, 12),
        (Position.MID, 12),
        (Position.FWD, 8),
    ):
        for i in range(count):
            players.append(_player(pid, position, 4.0 + (i % 5), team_id=pid % 8))
            pid += 1
    return players


def _make_db(players: list[Player]):
    from fpl_oracle.fpl.players import PlayerDB

    by_id = {p.player_id: p for p in players}
    team_full_names = {p.team_id: p.team_short for p in players}
    metaphones = {p.player_id: ("", "") for p in players}
    return PlayerDB(players=by_id, team_full_names=team_full_names, player_metaphones=metaphones)


def _creator(creator_id: str) -> Creator:
    return Creator(creator_id=creator_id, name=creator_id, youtube_hint=creator_id, tier=Tier.CORE)


def _pick(
    player_id: int | None,
    action: PickAction = PickAction.SQUAD_INCLUDE,
    conviction: int = 5,
    squad_context: SquadContext | None = None,
) -> Pick:
    return Pick(
        player_name_raw="Some Player",
        team_inferred=None,
        position_inferred=None,
        player_id=player_id,
        action=action,
        conviction=conviction,
        time_horizon=1,
        reasoning="test",
        provenance=Provenance.PERSONAL,
        squad_context=squad_context,
    )


def _write_extraction(
    directory: Path,
    creator_id: str,
    video_id: str,
    picks: list[Pick],
    published_at: datetime = datetime(2026, 8, 1, tzinfo=UTC),
    gameweek: int | None = 1,
    chip_plans: list[ChipPlan] | None = None,
) -> Path:
    extraction = VideoExtraction(
        creator_id=creator_id,
        video_id=video_id,
        video_title="Test video",
        published_at=published_at,
        gameweek=gameweek,
        picks=picks,
        chip_plans=chip_plans or [],
    )
    resolved = ResolvedExtraction(extraction=extraction, resolutions=[])
    path = directory / f"{video_id}.json"
    path.write_text(resolved.model_dump_json())
    return path


def _chip_plan(
    chip: Chip = Chip.WILDCARD,
    target_gameweek: int | None = None,
    conviction: int = 4,
    reasoning: str = "test chip reasoning",
    provenance: Provenance = Provenance.PERSONAL,
) -> ChipPlan:
    return ChipPlan(
        chip=chip,
        target_gameweek=target_gameweek,
        conviction=conviction,
        reasoning=reasoning,
        provenance=provenance,
    )


# ---------------------------------------------------------------------------


class TestSupersededExtractions:
    """`data/extractions/` is append-only, so an older file with no stated
    gameweek may be weeks old: it must not vote alongside the newest one.
    Older videos about the same gameweek do (see TestOneVotePerCreator)."""

    def test_older_undated_video_does_not_vote(self, tmp_path: Path) -> None:
        extractions = tmp_path / "extractions"
        extractions.mkdir()
        _write_extraction(
            extractions,
            "andy",
            "old_video",
            [_pick(1), _pick(2), _pick(3)],
            published_at=datetime(2026, 8, 1, tzinfo=UTC),
            gameweek=None,
        )
        _write_extraction(
            extractions,
            "andy",
            "new_video",
            [_pick(1)],
            published_at=datetime(2026, 8, 9, tzinfo=UTC),
        )

        result = run_pipeline(
            extractions_dir=extractions,
            runs_dir=tmp_path / "runs",
            player_db=_make_db(_legal_pool()),
            registry=[_creator("andy")],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )

        # Only the newer video counts: the undated one may be from weeks ago.
        assert result.record.counts.picks_used == 1
        assert [i.video_id for i in result.record.inputs] == ["new_video"]

    def test_superseded_files_are_recorded_not_silently_dropped(self, tmp_path: Path) -> None:
        extractions = tmp_path / "extractions"
        extractions.mkdir()
        _write_extraction(
            extractions,
            "andy",
            "old_video",
            [_pick(1)],
            datetime(2026, 8, 1, tzinfo=UTC),
            gameweek=None,
        )
        _write_extraction(
            extractions, "andy", "new_video", [_pick(1)], datetime(2026, 8, 9, tzinfo=UTC)
        )

        result = run_pipeline(
            extractions_dir=extractions,
            runs_dir=tmp_path / "runs",
            player_db=_make_db(_legal_pool()),
            registry=[_creator("andy")],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )

        assert [i.video_id for i in result.record.superseded_inputs] == ["old_video"]
        # The file itself is untouched on disk — set aside, never deleted.
        assert (extractions / "old_video.json").exists()

    def test_different_creators_are_never_collapsed(self, tmp_path: Path) -> None:
        extractions = tmp_path / "extractions"
        extractions.mkdir()
        _write_extraction(extractions, "andy", "v1", [_pick(1)])
        _write_extraction(extractions, "focal", "v2", [_pick(2)])

        result = run_pipeline(
            extractions_dir=extractions,
            runs_dir=tmp_path / "runs",
            player_db=_make_db(_legal_pool()),
            registry=[_creator("andy"), _creator("focal")],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )

        assert result.record.counts.extractions_loaded == 2
        assert result.record.superseded_inputs == []


class TestRunIdentity:
    def test_run_id_unique_and_never_overwrites(self, tmp_path: Path) -> None:
        db = _make_db(_legal_pool())
        runs_dir = tmp_path / "runs"
        result1 = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=runs_dir,
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        result2 = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=runs_dir,
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        record1, dir1 = result1.record, result1.run_dir
        record2, dir2 = result2.record, result2.run_dir
        assert record1.run_id != record2.run_id
        assert dir1 != dir2
        assert (dir1 / "run.json").exists()
        assert (dir2 / "run.json").exists()
        # the first run's record must still be intact — never overwritten
        first_on_disk = json.loads((dir1 / "run.json").read_text())
        assert first_on_disk["run_id"] == record1.run_id

        latest = json.loads((runs_dir / "latest.json").read_text())
        assert latest["run_id"] == record2.run_id


class TestInputProvenance:
    def test_extraction_sha256_recorded(self, tmp_path: Path) -> None:
        extractions_dir = tmp_path / "extractions"
        extractions_dir.mkdir()
        path = _write_extraction(extractions_dir, "alice", "vid1", [_pick(1)])
        db = _make_db(_legal_pool())
        result = run_pipeline(
            extractions_dir=extractions_dir,
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[_creator("alice")],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        record = result.record
        assert len(record.inputs) == 1
        entry = record.inputs[0]
        assert entry.video_id == "vid1"
        assert entry.creator_id == "alice"
        assert entry.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()


class TestPickResolution:
    def test_unresolved_picks_skipped_and_counted(self, tmp_path: Path) -> None:
        extractions_dir = tmp_path / "extractions"
        extractions_dir.mkdir()
        _write_extraction(
            extractions_dir,
            "alice",
            "vid1",
            [_pick(1), _pick(None)],  # one resolved, one unresolved
        )
        db = _make_db(_legal_pool())
        result = run_pipeline(
            extractions_dir=extractions_dir,
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[_creator("alice")],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        record = result.record
        assert record.counts.picks_used == 1
        assert record.counts.picks_skipped_unresolved == 1


class TestAvailabilityVeto:
    def test_excluded_players_never_reach_the_solver(self, tmp_path: Path) -> None:
        pool = _legal_pool()
        # Cheap AND heavily backed — would be an obvious pick if not
        # structurally vetoed by its "injured" status.
        excluded = _player(9001, Position.MID, 4.0, team_id=99, status="i")
        db = _make_db([*pool, excluded])

        extractions_dir = tmp_path / "extractions"
        extractions_dir.mkdir()
        _write_extraction(
            extractions_dir, "alice", "v1", [_pick(9001, action=PickAction.CAPTAIN, conviction=5)]
        )
        _write_extraction(
            extractions_dir,
            "bob",
            "v2",
            [_pick(9001, action=PickAction.SQUAD_INCLUDE, conviction=5)],
        )

        result = run_pipeline(
            extractions_dir=extractions_dir,
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[_creator("alice"), _creator("bob")],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        record, squad = result.record, result.squad

        assert 9001 not in {p.player_id for p in squad.players}
        assert any(e.player_id == 9001 for e in record.excluded_players)
        assert any(e.player_id == 9001 and e.reason for e in record.excluded_players)


class TestCaptaincyRelaxation:
    def test_relaxed_flag_surfaces_when_both_options_cant_fit(self, tmp_path: Path) -> None:
        pool = _legal_pool()
        # Two equally-backed captain options that together (or even singly,
        # against the rest of a legal 15) blow the £100m budget — the
        # solver must relax the >=2 captaincy guarantee rather than fail.
        premium_a = _player(9101, Position.FWD, 60.0, team_id=50)
        premium_b = _player(9102, Position.FWD, 60.0, team_id=51)
        db = _make_db([*pool, premium_a, premium_b])

        extractions_dir = tmp_path / "extractions"
        extractions_dir.mkdir()
        _write_extraction(
            extractions_dir, "alice", "v1", [_pick(9101, action=PickAction.CAPTAIN, conviction=5)]
        )
        _write_extraction(
            extractions_dir, "bob", "v2", [_pick(9102, action=PickAction.CAPTAIN, conviction=5)]
        )

        result = run_pipeline(
            extractions_dir=extractions_dir,
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[_creator("alice"), _creator("bob")],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        record, squad = result.record, result.squad

        assert record.solver.relaxed_captaincy is True
        assert record.solver.captain_options_required < 2
        assert len(squad.players) == 15


class TestGracefulEmptyInputs:
    def test_missing_extractions_directory(self, tmp_path: Path) -> None:
        db = _make_db(_legal_pool())
        result = run_pipeline(
            extractions_dir=tmp_path / "does-not-exist",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        record, squad = result.record, result.squad
        assert record.counts.extractions_loaded == 0
        assert record.counts.picks_used == 0
        assert record.counts.picks_skipped_unresolved == 0
        assert len(squad.players) == 15

    def test_empty_extractions_directory(self, tmp_path: Path) -> None:
        extractions_dir = tmp_path / "extractions"
        extractions_dir.mkdir()
        db = _make_db(_legal_pool())
        result = run_pipeline(
            extractions_dir=extractions_dir,
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        record, squad = result.record, result.squad
        assert record.counts.extractions_loaded == 0
        assert len(squad.players) == 15


# ---------------------------------------------------------------------------
# Phase 4: the PipelineResult shape, nuance/report seams, force_refresh.
# ---------------------------------------------------------------------------


class TestPipelineResultShape:
    def test_result_carries_scores_election_extractions_and_report(self, tmp_path: Path) -> None:
        extractions_dir = tmp_path / "extractions"
        extractions_dir.mkdir()
        _write_extraction(extractions_dir, "alice", "vid1", [_pick(1)])
        db = _make_db(_legal_pool())

        result = run_pipeline(
            extractions_dir=extractions_dir,
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[_creator("alice")],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )

        assert isinstance(result, PipelineResult)
        assert 1 in result.scores
        assert result.election is not None
        assert len(result.extractions) == 1
        assert result.extractions[0].extraction.video_id == "vid1"
        assert result.report_path == result.run_dir / "report.md"
        assert result.report_path.read_text().startswith("# fake report")


class TestNuanceSeam:
    def test_nuance_fn_none_fires_no_nuance_call(self, tmp_path: Path) -> None:
        db = _make_db(_legal_pool())
        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            nuance_fn=None,
            my_squad_fn=None,  # keep this test network-free
        )
        assert not (result.run_dir / "nuance.json").exists()

    def test_nuance_success_is_written_and_passed_to_report(self, tmp_path: Path) -> None:
        db = _make_db(_legal_pool())
        captured_nuance: SquadNuance | None = None
        captured_creator_names: dict[str, str] = {}

        def fake_nuance_fn(run_id, squad, scores, election, extractions, db, creator_names):
            captured_creator_names.update(creator_names)
            return NuanceRecord(
                run_id=run_id,
                generated_at=datetime(2026, 8, 19, tzinfo=UTC),
                model="fake-model",
                nuance=SquadNuance(squad_notes=["ok"]),
            )

        def report_fn(*, nuance: SquadNuance | None = None, **kwargs) -> str:
            nonlocal captured_nuance
            captured_nuance = nuance
            return "# report"

        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[_creator("andy")],
            report_fn=report_fn,
            nuance_fn=fake_nuance_fn,
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )

        # Display names reach the nuance pass: the model must EMIT creator
        # ids (they are checked against who actually voted), but it reads
        # the evidence better when each id carries a human name.
        assert captured_creator_names == {"andy": "andy"}

        nuance_on_disk = json.loads((result.run_dir / "nuance.json").read_text())
        assert nuance_on_disk["failed"] is False
        assert nuance_on_disk["model"] == "fake-model"
        # report_fn's `nuance` kwarg is the bare `SquadNuance` (what the
        # real `report.gameweek.render_report` actually takes), not the
        # `NuanceRecord` audit wrapper.
        assert captured_nuance is not None
        assert captured_nuance.squad_notes == ["ok"]

    def test_nuance_failure_is_non_fatal_and_report_still_written(self, tmp_path: Path) -> None:
        db = _make_db(_legal_pool())
        captured_nuance: SquadNuance | None = SquadNuance(
            squad_notes=["sentinel — must be cleared"]
        )

        def failing_nuance_fn(run_id, squad, scores, election, extractions, db, creator_names):
            raise ValueError("the LLM exploded")

        def report_fn(*, nuance: SquadNuance | None = None, **kwargs) -> str:
            nonlocal captured_nuance
            captured_nuance = nuance
            return "# report without nuance"

        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            report_fn=report_fn,
            nuance_fn=failing_nuance_fn,
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )

        assert result.report_path is not None
        assert result.report_path.read_text() == "# report without nuance"
        nuance_on_disk = json.loads((result.run_dir / "nuance.json").read_text())
        assert nuance_on_disk["failed"] is True
        assert "the LLM exploded" in nuance_on_disk["failure_reason"]
        # the report itself must render WITHOUT the failed pass
        assert captured_nuance is None


class TestForceRefreshSeam:
    def test_force_refresh_reaches_player_db_load(self, tmp_path: Path, monkeypatch) -> None:
        db = _make_db(_legal_pool())
        captured: dict[str, object] = {}

        def fake_load(cls, force_refresh: bool = False) -> PlayerDB:
            captured["force_refresh"] = force_refresh
            return db

        monkeypatch.setattr(PlayerDB, "load", classmethod(fake_load))

        run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            force_refresh=True,
            my_squad_fn=None,  # keep this test network-free
        )

        assert captured["force_refresh"] is True

    def test_default_force_refresh_is_false(self, tmp_path: Path, monkeypatch) -> None:
        db = _make_db(_legal_pool())
        captured: dict[str, object] = {}

        def fake_load(cls, force_refresh: bool = False) -> PlayerDB:
            captured["force_refresh"] = force_refresh
            return db

        monkeypatch.setattr(PlayerDB, "load", classmethod(fake_load))

        run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )

        assert captured["force_refresh"] is False

    def test_injected_player_db_skips_load_entirely(self, tmp_path: Path, monkeypatch) -> None:
        db = _make_db(_legal_pool())

        def fake_load(cls, force_refresh: bool = False) -> PlayerDB:
            pytest.fail("PlayerDB.load must not be called when player_db is injected")

        monkeypatch.setattr(PlayerDB, "load", classmethod(fake_load))

        run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            force_refresh=True,
            my_squad_fn=None,  # keep this test network-free
        )


# ---------------------------------------------------------------------------
# Report-freshness gaps: bootstrap fetch timestamp, availability verdicts,
# and the squad diff — all now threaded through `PipelineResult` and into
# `render_report` (via `_fake_report_fn`/`report_fn`'s kwargs).
# ---------------------------------------------------------------------------


class TestBootstrapFetchedAt:
    def test_injected_player_db_yields_no_bootstrap_timestamp(self, tmp_path: Path) -> None:
        """`bootstrap_fetched_at` is only meaningful when this run actually
        loaded the real cache file — an injected `player_db` (every test in
        this module) never touched it, so the field must stay `None`
        rather than reporting a stale or fabricated timestamp."""
        db = _make_db(_legal_pool())
        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        assert result.record.bootstrap_fetched_at is None

    def test_old_run_json_without_the_new_fields_still_parses(self) -> None:
        """A real run.json written before `bootstrap_fetched_at` (on
        RunRecord) and `published_at` (on ExtractionInput) existed must
        still load — this is the exact shape `data/runs/*/run.json` had
        on disk before this change landed."""
        from fpl_oracle.pipeline import RunRecord

        old_json = json.dumps(
            {
                "run_id": "old-run",
                "started_at": "2026-08-19T00:00:00Z",
                "finished_at": "2026-08-19T00:00:05Z",
                "git": {"commit_sha": None, "short_sha": None, "branch": None, "dirty": None},
                "inputs": [
                    {
                        "path": "data/extractions/vid1.json",
                        "video_id": "vid1",
                        "creator_id": "alice",
                        "sha256": "a" * 64,
                    }
                ],
                "creator_weights": {"alice": 0.5},
                "excluded_players": [],
                "counts": {
                    "extractions_loaded": 1,
                    "picks_used": 1,
                    "picks_skipped_unresolved": 0,
                    "players_in_pool": 10,
                },
                "solver": {
                    "total_cost_m": 100.0,
                    "formation": "3-4-3",
                    "captain": None,
                    "vice_captain": None,
                    "captain_options_required": 0,
                    "relaxed_captaincy": False,
                },
            }
        )
        record = RunRecord.model_validate_json(old_json)
        assert record.bootstrap_fetched_at is None
        assert record.inputs[0].published_at is None
        assert record.my_squad is None
        assert record.my_squad_note == ""
        assert record.counts.picks_free_hit_excluded_from_transfer == 0
        assert record.free_hit_sources == []
        assert record.chip_consensus is None
        assert record.wildcard_gap is None
        assert record.wildcard_note == ""

    def test_old_my_squad_json_without_started_event_still_parses(self) -> None:
        """A real `my_squad` sub-object written before `started_event`
        existed on `MySquadSummary` must still load, defaulting to None —
        the pricing reconciliation then treats it the same as "unknown",
        never as "started at GW1"."""
        from fpl_oracle.pipeline import MySquadSummary

        old_json = json.dumps(
            {
                "entry_id": 12345,
                "team_name": "Test FC",
                "gameweek": 1,
                "players": [],
                "bank": 5,
                "team_value": 1000,
                "free_transfers": 1,
                "free_transfers_note": "test derivation",
                "overall_rank": 50000,
                "overall_points": 60,
                "private_leagues": [],
            }
        )
        summary = MySquadSummary.model_validate_json(old_json)
        assert summary.started_event is None


class TestChipConsensusWiring:
    """`record.chip_consensus` is computed via `consensus.chips.
    summarize_chip_plans` for every run, purely from the loaded
    extractions' `chip_plans` and the run's `creator_weights` — see
    `consensus/chips.py` for the tallying logic itself, tested there.
    This only checks the pipeline actually wires it in."""

    def test_chip_plans_from_a_fixture_extraction_populate_the_record(self, tmp_path: Path) -> None:
        extractions = tmp_path / "extractions"
        extractions.mkdir()
        _write_extraction(
            extractions,
            "andy",
            "v1",
            [_pick(1)],
            gameweek=3,
            chip_plans=[_chip_plan(chip=Chip.WILDCARD, target_gameweek=3, conviction=5)],
        )

        result = run_pipeline(
            extractions_dir=extractions,
            runs_dir=tmp_path / "runs",
            player_db=_make_db(_legal_pool()),
            registry=[_creator("andy")],
            report_fn=_fake_report_fn,
            gameweek=3,
            my_squad_fn=None,
        )

        consensus = result.record.chip_consensus
        assert consensus is not None
        assert consensus.gameweek == 3
        assert consensus.creators_with_plans == 1
        wildcard = next(t for t in consensus.tallies if t.chip is Chip.WILDCARD)
        assert [v.creator_id for v in wildcard.this_gameweek] == ["andy"]

    def test_chip_consensus_is_still_computed_with_no_chip_plans_at_all(
        self, tmp_path: Path
    ) -> None:
        """Pure, so it must run on every test fixture, even ones that
        never mention a chip — an empty-but-present `ChipConsensus`, not
        `None`, whenever extractions were loaded at all."""
        db = _make_db(_legal_pool())
        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            allow_no_evidence=True,
            my_squad_fn=None,
        )
        assert result.record.chip_consensus is not None
        assert result.record.chip_consensus.creators_with_plans == 0
        assert len(result.record.chip_consensus.tallies) == len(Chip)


# ---------------------------------------------------------------------------
# Job 2 (ROADMAP.md "My-squad awareness"): my-squad wiring. `my_squad_fn`
# is OPT-IN at the `run_pipeline` level (mirrors `nuance_fn`) so every
# other test in this module — none of which pass it — keeps getting
# `my_squad=None` without touching the network; only `main()` wires the
# real fetch in by default. See `fetch_my_squad_summary`'s own module
# docstring for the network-touching implementation (untested here,
# by design — these tests only exercise the seam).
# ---------------------------------------------------------------------------


def _owned_player(player_id: int, position: Position, is_starting: bool = True):
    from fpl_oracle.fpl.entry import OwnedPlayer

    return OwnedPlayer(
        player_id=player_id,
        web_name=f"P{player_id}",
        position=position,
        is_starting=is_starting,
        is_captain=False,
        is_vice_captain=False,
        multiplier=1 if is_starting else 0,
        purchase_price=None,
        selling_price=None,
    )


def _fake_my_squad_summary():
    from fpl_oracle.fpl.client import LeagueStanding
    from fpl_oracle.pipeline import MySquadSummary

    return MySquadSummary(
        entry_id=12345,
        team_name="Test FC",
        gameweek=1,
        players=[_owned_player(1, Position.GK)],
        bank=5,
        team_value=1000,
        free_transfers=1,
        free_transfers_note="test derivation",
        overall_rank=50000,
        overall_points=60,
        private_leagues=[
            LeagueStanding(
                league_id=99,
                name="Rainmakers",
                league_type="x",
                entry_rank=2,
                entry_last_rank=2,
                rank_count=2,
            )
        ],
        started_event=1,
    )


class TestMySquadWiring:
    def test_default_omits_my_squad_and_never_touches_the_network(self, tmp_path: Path) -> None:
        db = _make_db(_legal_pool())

        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )

        assert result.record.my_squad is None
        assert result.record.my_squad_note == "my-squad fetch not requested for this run"

    def test_injected_my_squad_fn_populates_the_run_record(self, tmp_path: Path) -> None:
        db = _make_db(_legal_pool())
        captured_db: list[PlayerDB] = []

        def fake_my_squad_fn(player_db: PlayerDB):
            captured_db.append(player_db)
            return _fake_my_squad_summary(), "fetched squad for GW1"

        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=fake_my_squad_fn,
        )

        assert result.record.my_squad is not None
        assert result.record.my_squad.entry_id == 12345
        assert result.record.my_squad.team_name == "Test FC"
        assert result.record.my_squad.free_transfers == 1
        assert result.record.my_squad.overall_rank == 50000
        assert result.record.my_squad.overall_points == 60
        assert [lg.name for lg in result.record.my_squad.private_leagues] == ["Rainmakers"]
        assert result.record.my_squad_note == "fetched squad for GW1"
        # the fetch was handed the SAME PlayerDB the solver used, not a
        # separately loaded one.
        assert captured_db == [db]

    def test_my_squad_absent_none_note_recorded(self, tmp_path: Path) -> None:
        # A realistic "degrade gracefully" case: the real fetch function
        # returns (None, note) itself (e.g. FPL_ENTRY_ID unset) — this
        # must round-trip onto the run record exactly, and the run must
        # still complete.
        def fake_my_squad_fn(player_db: PlayerDB):
            return None, "FPL_ENTRY_ID not configured — my-squad section skipped"

        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=_make_db(_legal_pool()),
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=fake_my_squad_fn,
        )

        assert result.record.my_squad is None
        assert (
            result.record.my_squad_note == "FPL_ENTRY_ID not configured — my-squad section skipped"
        )
        assert result.report_path is not None

    def test_my_squad_fn_raising_is_non_fatal(self, tmp_path: Path) -> None:
        def failing_my_squad_fn(player_db: PlayerDB):
            raise RuntimeError("network exploded")

        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=_make_db(_legal_pool()),
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=failing_my_squad_fn,
        )

        assert result.record.my_squad is None
        assert "network exploded" in result.record.my_squad_note
        assert result.report_path is not None
        assert (result.run_dir / "run.json").exists()

    def test_my_squad_never_changes_the_solved_squad_or_captain(self, tmp_path: Path) -> None:
        """CRITICAL requirement from the task spec: my-squad is purely
        observational. The same inputs must solve to the exact same squad
        and captain whether or not my_squad_fn is supplied."""
        extractions = tmp_path / "extractions"
        extractions.mkdir()
        _write_extraction(extractions, "andy", "v1", [_pick(1), _pick(2)])
        db = _make_db(_legal_pool())

        baseline = run_pipeline(
            extractions_dir=extractions,
            runs_dir=tmp_path / "runs_baseline",
            player_db=db,
            registry=[_creator("andy")],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        with_my_squad = run_pipeline(
            extractions_dir=extractions,
            runs_dir=tmp_path / "runs_with_my_squad",
            player_db=db,
            registry=[_creator("andy")],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=lambda player_db: (_fake_my_squad_summary(), "fetched squad for GW1"),
        )

        baseline_ids = {p.player_id for p in baseline.squad.players}
        with_my_squad_ids = {p.player_id for p in with_my_squad.squad.players}
        assert baseline_ids == with_my_squad_ids
        assert baseline.record.solver == with_my_squad.record.solver


# ---------------------------------------------------------------------------
# Free-hit guard: a free-hit draft is a one-gameweek fixture play that
# reverts afterwards, so it must not be read as a lasting endorsement by
# the in-season transfer recommender (which advises PERMANENT moves). The
# £100m solver still sees it — "who is good this week" is real signal for
# the wildcard/free-hit answer — so only the SCORES handed to
# `_recommend_transfer_for` are affected, never `result.scores` or the
# solved squad itself.
# ---------------------------------------------------------------------------


class TestFreeHitExclusionFromTransfer:
    def test_free_hit_picks_excluded_from_transfer_scores_but_not_squad(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        extractions_dir = tmp_path / "extractions"
        extractions_dir.mkdir()
        _write_extraction(
            extractions_dir,
            "andy",
            "v1",
            [
                _pick(1, squad_context=SquadContext.FREE_HIT),
                _pick(2, squad_context=SquadContext.OWN_TEAM),
            ],
        )
        db = _make_db(_legal_pool())

        captured: dict[str, object] = {}

        def fake_recommend_transfer_for(**kwargs):
            captured.update(kwargs)

        monkeypatch.setattr(pipeline, "_recommend_transfer_for", fake_recommend_transfer_for)

        result = run_pipeline(
            extractions_dir=extractions_dir,
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[_creator("andy")],
            report_fn=_fake_report_fn,
            my_squad_fn=lambda player_db: (_fake_my_squad_summary(), "fetched squad for GW1"),
        )

        # The solver's evidence keeps the free-hit pick: player 1 is backed.
        assert result.scores[1].backers >= 1
        # The transfer recommender's evidence does not: player 1 got no
        # votes once the free-hit pick was dropped, so score_picks never
        # created an entry for it.
        transfer_scores = cast("dict[int, PlayerScore]", captured["scores"])
        assert 1 not in transfer_scores
        assert 2 in transfer_scores

        assert result.record.counts.picks_free_hit_excluded_from_transfer == 1
        assert result.record.free_hit_sources == ["andy"]

    def test_transfer_recommender_gets_the_same_scores_object_when_no_free_hit_picks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No free-hit picks anywhere -> a second `score_picks` call would
        only re-normalise the same votes to the same numbers, so the
        transfer recommender is handed `result.scores` itself (identity),
        not a recomputed equal-but-different dict.

        NOTE: `result.scores` cannot be compared by `is` directly —
        `PipelineResult` is itself a Pydantic model, and constructing it
        rebuilds the outer `dict[int, PlayerScore]` container even when
        every value is passed through unchanged (verified: Pydantic
        preserves the nested `PlayerScore` instances by identity but not
        the containing dict). So the guarantee is checked two ways: the
        `PlayerScore` values `_recommend_transfer_for` received are the
        exact same instances as `result.scores`' values, and `score_picks`
        itself was only called once (proving `transfer_scores` was never
        independently recomputed)."""
        extractions_dir = tmp_path / "extractions"
        extractions_dir.mkdir()
        _write_extraction(
            extractions_dir, "andy", "v1", [_pick(1, squad_context=SquadContext.OWN_TEAM)]
        )
        db = _make_db(_legal_pool())

        captured: dict[str, object] = {}
        score_picks_calls = 0
        real_score_picks = pipeline.score_picks

        def counting_score_picks(*args, **kwargs):
            nonlocal score_picks_calls
            score_picks_calls += 1
            return real_score_picks(*args, **kwargs)

        def fake_recommend_transfer_for(**kwargs):
            captured.update(kwargs)

        monkeypatch.setattr(pipeline, "_recommend_transfer_for", fake_recommend_transfer_for)
        monkeypatch.setattr(pipeline, "score_picks", counting_score_picks)

        result = run_pipeline(
            extractions_dir=extractions_dir,
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[_creator("andy")],
            report_fn=_fake_report_fn,
            my_squad_fn=lambda player_db: (_fake_my_squad_summary(), "fetched squad for GW1"),
        )

        assert score_picks_calls == 1
        transfer_scores = cast("dict[int, PlayerScore]", captured["scores"])
        assert set(transfer_scores) == set(result.scores)
        assert all(transfer_scores[pid] is result.scores[pid] for pid in result.scores)
        assert result.record.counts.picks_free_hit_excluded_from_transfer == 0
        assert result.record.free_hit_sources == []


class TestBuildPicksFreeHit:
    """Unit tests for `_build_picks` directly — the free-hit-drop flag and
    the ordering rule (unresolved is checked BEFORE free-hit, so an
    unresolved free-hit pick is never double counted)."""

    def _loaded(
        self, picks: list[Pick], creator_id: str = "alice"
    ) -> list[tuple[Path, bytes, ResolvedExtraction]]:
        extraction = VideoExtraction(
            creator_id=creator_id,
            video_id="v1",
            video_title="Test video",
            published_at=datetime(2026, 8, 1, tzinfo=UTC),
            gameweek=1,
            picks=picks,
        )
        resolved = ResolvedExtraction(extraction=extraction, resolutions=[])
        return [(Path("v1.json"), b"{}", resolved)]

    def test_default_keeps_free_hit_picks(self) -> None:
        loaded = self._loaded(
            [
                _pick(1, squad_context=SquadContext.FREE_HIT),
                _pick(2, squad_context=SquadContext.OWN_TEAM),
                _pick(3, squad_context=SquadContext.WILDCARD),
                _pick(4, squad_context=None),
            ]
        )
        picks_by_creator, used, skipped, skipped_free_hit = pipeline._build_picks(loaded)
        assert used == 4
        assert skipped == 0
        assert skipped_free_hit == 0
        assert {pid for pid, _, _ in picks_by_creator["alice"]} == {1, 2, 3, 4}

    def test_include_free_hit_false_drops_only_free_hit(self) -> None:
        loaded = self._loaded(
            [
                _pick(1, squad_context=SquadContext.FREE_HIT),
                _pick(2, squad_context=SquadContext.OWN_TEAM),
                _pick(3, squad_context=SquadContext.WILDCARD),
                _pick(4, squad_context=None),
            ]
        )
        picks_by_creator, used, skipped, skipped_free_hit = pipeline._build_picks(
            loaded, include_free_hit=False
        )
        assert used == 3
        assert skipped == 0
        assert skipped_free_hit == 1
        assert {pid for pid, _, _ in picks_by_creator["alice"]} == {2, 3, 4}

    def test_unresolved_free_hit_pick_counts_as_unresolved_not_free_hit(self) -> None:
        loaded = self._loaded([_pick(None, squad_context=SquadContext.FREE_HIT)])
        picks_by_creator, used, skipped, skipped_free_hit = pipeline._build_picks(
            loaded, include_free_hit=False
        )
        assert used == 0
        assert skipped == 1
        assert skipped_free_hit == 0
        assert picks_by_creator == {}


# Wildcard gap: the owner's squad vs. the solver's £100m squad on the
# solver's own coefficient yardstick. Depends on `my_squad_fn` the same
# way the transfer recommendation does, so it mirrors TestMySquadWiring's
# fixtures and pattern.
# ---------------------------------------------------------------------------


class TestWildcardGapWiring:
    def test_no_owned_squad_leaves_wildcard_gap_none(self, tmp_path: Path) -> None:
        db = _make_db(_legal_pool())

        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )

        assert result.record.wildcard_gap is None
        assert result.record.wildcard_note == "no owned squad available — wildcard gap skipped"

    def test_injected_my_squad_fn_populates_wildcard_gap(self, tmp_path: Path) -> None:
        db = _make_db(_legal_pool())

        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            allow_no_evidence=True,
            my_squad_fn=lambda player_db: (_fake_my_squad_summary(), "fetched squad for GW1"),
        )

        gap = result.record.wildcard_gap
        assert gap is not None
        assert gap.kept_count == len(gap.kept_player_ids)
        assert gap.changes_needed == len(result.squad.players) - gap.kept_count
        assert gap.gain == pytest.approx(gap.solver_objective - gap.my_objective)
        # team_value on the fake summary is 1000 tenths of a million (£100.0m).
        assert gap.my_squad_value_m == pytest.approx(100.0)
        assert gap.solver_squad_cost_m == pytest.approx(result.squad.total_cost_m)
        assert result.record.wildcard_note == (
            f"gap {gap.gain:+.2f}; solver keeps {gap.kept_count}/15"
        )

    def test_wildcard_gap_raising_is_non_fatal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def failing_wildcard_gap(**kwargs: object) -> WildcardGap:
            raise RuntimeError("wildcard blew up")

        monkeypatch.setattr(pipeline, "wildcard_gap", failing_wildcard_gap)

        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=_make_db(_legal_pool()),
            registry=[],
            report_fn=_fake_report_fn,
            allow_no_evidence=True,
            my_squad_fn=lambda player_db: (_fake_my_squad_summary(), "fetched squad for GW1"),
        )

        assert result.record.wildcard_gap is None
        assert "wildcard blew up" in result.record.wildcard_note
        assert result.report_path is not None
        assert (result.run_dir / "run.json").exists()


class TestPipelineResultDiffAndAvailability:
    def test_first_run_has_no_previous_and_diff_lists_everyone_in(self, tmp_path: Path) -> None:
        db = _make_db(_legal_pool())
        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        assert result.diff.previous_run_id is None
        assert set(result.diff.players_in) == {p.player_id for p in result.squad.players}
        assert result.diff.players_out == []

    def test_second_run_diffs_against_the_first(self, tmp_path: Path) -> None:
        """`run_pipeline` reads `runs_dir/latest.json` for itself now (see
        its module docstring) — a bare, un-chained `run_pipeline` call must
        pick up the previous run's id without any caller doing extra work,
        which is exactly the gap `deadline.py` used to paper over alone."""
        db = _make_db(_legal_pool())
        runs_dir = tmp_path / "runs"
        first = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=runs_dir,
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        second = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=runs_dir,
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        assert second.diff.previous_run_id == first.record.run_id
        assert second.diff.new_captain == second.record.solver.captain

    def test_availability_verdicts_exposed_on_result(self, tmp_path: Path) -> None:
        pool = _legal_pool()
        db = _make_db(pool)
        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            # These fixtures solve on an empty extractions dir on purpose —
            # they exercise diff/availability/my-squad plumbing, not consensus.
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        assert set(result.availability) == {p.player_id for p in pool}

    def test_diff_and_availability_reach_report_fn(self, tmp_path: Path) -> None:
        db = _make_db(_legal_pool())
        captured: dict = {}

        def report_fn(**kwargs) -> str:
            captured.update(kwargs)
            return "# report"

        run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            allow_no_evidence=True,
            report_fn=report_fn,
            my_squad_fn=None,  # keep this test network-free
        )

        assert "diff" in captured
        assert captured["diff"].previous_run_id is None
        assert "availability" in captured
        assert isinstance(captured["availability"], dict)


# ---------------------------------------------------------------------------
# Squad diff vs. the previous run — pure arithmetic over two on-disk
# squad.json / run.json files, no LLM, no network. Moved here from
# `deadline.py` (see `pipeline.py`'s module docstring for why); the tests
# below are relocated, not new, aside from `diff_vs_previous`'s signature
# now taking explicit `(player_ids, captain)` rather than a duck-typed
# `PipelineResult`-like object — `run_pipeline` already has the concrete
# `Squad`/captain at the point it calls this, so the decoupling Protocol
# `deadline.py` needed is no longer necessary here.
# ---------------------------------------------------------------------------


class TestLoadPreviousRun:
    def test_no_latest_pointer_returns_none(self, tmp_path: Path) -> None:
        assert load_previous_run(tmp_path / "runs") is None

    def test_latest_pointer_missing_files_returns_none(self, tmp_path: Path) -> None:
        runs_dir = tmp_path / "runs"
        runs_dir.mkdir()
        (runs_dir / "latest.json").write_text(json.dumps({"run_id": "ghost-run"}))
        assert load_previous_run(runs_dir) is None

    def test_reads_squad_and_captain_from_the_previous_run(self, tmp_path: Path) -> None:
        runs_dir = tmp_path / "runs"
        run_dir = runs_dir / "run123"
        run_dir.mkdir(parents=True)
        (run_dir / "squad.json").write_text(
            json.dumps({"players": [{"player_id": 1}, {"player_id": 2}]})
        )
        (run_dir / "run.json").write_text(json.dumps({"solver": {"captain": 1}}))
        (runs_dir / "latest.json").write_text(json.dumps({"run_id": "run123"}))

        result = load_previous_run(runs_dir)

        assert result == ("run123", {1, 2}, 1)


class TestPreviousRunRobustness:
    def test_corrupt_previous_squad_json_is_skipped_not_fatal(self, tmp_path: Path) -> None:
        """The previous run feeds a COSMETIC diff. A squad.json truncated by
        a Ctrl-C must never abort a run before it even starts."""
        runs = tmp_path / "runs"
        (runs / "run-old").mkdir(parents=True)
        (runs / "latest.json").write_text(json.dumps({"run_id": "run-old"}))
        (runs / "run-old" / "squad.json").write_text('{"players": [{"player_i')  # truncated
        (runs / "run-old" / "run.json").write_text(json.dumps({"solver": {"captain": 1}}))

        assert load_previous_run(runs) is None

    def test_previous_squad_missing_expected_keys_is_skipped(self, tmp_path: Path) -> None:
        runs = tmp_path / "runs"
        (runs / "run-old").mkdir(parents=True)
        (runs / "latest.json").write_text(json.dumps({"run_id": "run-old"}))
        (runs / "run-old" / "squad.json").write_text(json.dumps({"players": [{"nope": 1}]}))
        (runs / "run-old" / "run.json").write_text(json.dumps({"solver": {"captain": 1}}))

        assert load_previous_run(runs) is None


class TestDiffVsPrevious:
    def test_no_previous_run_reports_everyone_as_new_and_no_captain_change(self) -> None:
        diff = diff_vs_previous(None, {1, 2, 3}, 1)

        assert diff.previous_run_id is None
        assert diff.players_in == [1, 2, 3]
        assert diff.players_out == []
        assert diff.captain_changed is False
        assert diff.new_captain == 1

    def test_players_in_and_out_computed_correctly(self) -> None:
        previous = ("run0", {1, 2, 3}, 1)
        diff = diff_vs_previous(previous, {2, 3, 4}, 1)

        assert diff.players_in == [4]
        assert diff.players_out == [1]

    def test_captain_change_detected(self) -> None:
        previous = ("run0", {1, 2, 3}, 1)
        diff = diff_vs_previous(previous, {1, 2, 3}, 4)

        assert diff.captain_changed is True
        assert diff.previous_captain == 1
        assert diff.new_captain == 4

    def test_captain_unchanged_detected(self) -> None:
        previous = ("run0", {1, 2, 3}, 1)
        diff = diff_vs_previous(previous, {1, 2, 3}, 1)

        assert diff.captain_changed is False


class TestNoConsensusEvidenceGuard:
    """A solve with zero picks degenerates to 'spend £100m': the objective
    is price + band_score, and with no votes every band_score is 0. It
    returns a legal, confident-looking 15 with no captain — indistinguishable
    from a real recommendation in squad.json. Observed for real: a GW2 run
    against 16 GW1-only extractions produced a full 3-5-2 on zero evidence."""

    def test_zero_picks_refuses_to_solve(self, tmp_path: Path) -> None:
        db = _make_db(_legal_pool())
        with pytest.raises(NoConsensusEvidenceError) as excinfo:
            run_pipeline(
                extractions_dir=tmp_path / "missing",
                runs_dir=tmp_path / "runs",
                player_db=db,
                registry=[],
                report_fn=_fake_report_fn,
                my_squad_fn=None,  # keep this test network-free
            )
        assert "Refusing to solve" in str(excinfo.value)

    def test_no_run_directory_is_written_when_refusing(self, tmp_path: Path) -> None:
        """A refused run must leave no artefact that could later be mistaken
        for a real recommendation."""
        db = _make_db(_legal_pool())
        runs = tmp_path / "runs"
        with pytest.raises(NoConsensusEvidenceError):
            run_pipeline(
                extractions_dir=tmp_path / "missing",
                runs_dir=runs,
                player_db=db,
                registry=[],
                report_fn=_fake_report_fn,
                my_squad_fn=None,  # keep this test network-free
            )
        assert not runs.exists() or list(runs.glob("*/squad.json")) == []

    def test_explicit_opt_out_still_solves(self, tmp_path: Path) -> None:
        db = _make_db(_legal_pool())
        result = run_pipeline(
            extractions_dir=tmp_path / "missing",
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[],
            report_fn=_fake_report_fn,
            allow_no_evidence=True,
            my_squad_fn=None,  # keep this test network-free
        )
        assert len(result.squad.players) == 15


class TestStaleGameweekExtractionsAreExcluded:
    """`data/extractions/` is append-only and `_latest_per_creator` dedupes
    only by publish date — it has no idea which gameweek a pick was about.
    So a creator who posted a GW1 team but no GW2 video keeps voting, with
    last week's squad, forever. Found for real on the GW2 run: fpl-family
    and fpl-hints had GW1 extractions on disk and no GW2 video, and would
    have cast stale votes into the GW2 consensus — invisibly, since they
    were never selected for extraction and so appear in no match-quality
    report."""

    def test_other_gameweeks_do_not_vote(self, tmp_path: Path) -> None:
        pool = _legal_pool()
        db = _make_db(pool)
        extractions = tmp_path / "extractions"
        extractions.mkdir()
        _write_extraction(
            extractions, "stale-creator", "v_gw1", [_pick(pool[0].player_id)], gameweek=1
        )
        _write_extraction(
            extractions, "current-creator", "v_gw2", [_pick(pool[1].player_id)], gameweek=2
        )

        result = run_pipeline(
            extractions_dir=extractions,
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[_creator("current-creator"), _creator("stale-creator")],
            report_fn=_fake_report_fn,
            gameweek=2,
            my_squad_fn=None,  # keep this test network-free
        )

        assert result.record.counts.extractions_loaded == 1
        assert result.record.gameweek == 2
        assert any("GW1" in e for e in result.record.excluded_wrong_gameweek)

    def test_no_gameweek_filter_loads_everything(self, tmp_path: Path) -> None:
        """`gameweek=None` is the historical behaviour, kept for re-solving
        a past run."""
        pool = _legal_pool()
        db = _make_db(pool)
        extractions = tmp_path / "extractions"
        extractions.mkdir()
        _write_extraction(extractions, "a", "v1", [_pick(pool[0].player_id)], gameweek=1)
        _write_extraction(extractions, "b", "v2", [_pick(pool[1].player_id)], gameweek=2)

        result = run_pipeline(
            extractions_dir=extractions,
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[_creator("a"), _creator("b")],
            report_fn=_fake_report_fn,
            my_squad_fn=None,  # keep this test network-free
        )

        assert result.record.counts.extractions_loaded == 2
        assert result.record.excluded_wrong_gameweek == []

    def test_unknown_gameweek_is_kept_not_dropped(self, tmp_path: Path) -> None:
        """The model couldn't tell which gameweek a video was about.
        Absence of evidence isn't evidence of the wrong gameweek — and
        render_match_quality already flags these for a human."""
        pool = _legal_pool()
        db = _make_db(pool)
        extractions = tmp_path / "extractions"
        extractions.mkdir()
        _write_extraction(extractions, "a", "v1", [_pick(pool[0].player_id)], gameweek=None)

        result = run_pipeline(
            extractions_dir=extractions,
            runs_dir=tmp_path / "runs",
            player_db=db,
            registry=[_creator("a")],
            report_fn=_fake_report_fn,
            gameweek=2,
            my_squad_fn=None,  # keep this test network-free
        )

        assert result.record.counts.extractions_loaded == 1
        assert result.record.excluded_wrong_gameweek == []


# ---------------------------------------------------------------------------
# Gap 4 — fetch_my_squad_summary's real degradation paths. Every other test
# in this module injects a fake `my_squad_fn` (typically returning
# `(None, note)` directly), so the REAL function's own branches were never
# exercised — a test suite that would pass even if fetch_my_squad_summary
# were completely broken. It must NEVER raise; each branch below is
# monkeypatched at the `fpl_client`/`get_entry_id`/`fetch_my_squad` seam
# fetch_my_squad_summary itself calls, no network.
# ---------------------------------------------------------------------------


def _entry_summary(entry_id: int, team_name: str = "Test FC") -> EntrySummary:
    return EntrySummary(
        entry_id=entry_id,
        team_name=team_name,
        player_first_name="Test",
        player_last_name="Manager",
        summary_overall_rank=12345,
        summary_overall_points=100,
        started_event=1,
        last_deadline_bank=0,
        last_deadline_value=1000,
    )


class TestFetchMySquadSummary:
    @pytest.fixture(autouse=True)
    def _no_dotenv(self, monkeypatch) -> None:
        """`get_entry_id` calls `load_dotenv()` on every invocation. There is
        no `.env` in this repo/worktree, but neutering it keeps this class's
        env-var tests independent of whatever happens to be on disk wherever
        the suite runs. Scoped to this class only — no other test here goes
        near `get_entry_id`."""
        monkeypatch.setattr("fpl_oracle.fpl.entry.load_dotenv", lambda: None)

    def test_entry_id_unset_returns_none_with_a_note(self, monkeypatch) -> None:
        monkeypatch.delenv("FPL_ENTRY_ID", raising=False)
        db = _make_db(_legal_pool())

        result, note = pipeline.fetch_my_squad_summary(db)

        assert result is None
        assert "FPL_ENTRY_ID" in note

    def test_entry_id_non_integer_returns_none_not_raise(self, monkeypatch) -> None:
        # A real contract bug: get_entry_id's non-integer branch raises a
        # bare ValueError, which sits OUTSIDE the broad except Exception in
        # an earlier version of this function unless explicitly caught.
        monkeypatch.setenv("FPL_ENTRY_ID", "not-a-number")
        db = _make_db(_legal_pool())

        result, note = pipeline.fetch_my_squad_summary(db)

        assert result is None
        assert "FPL_ENTRY_ID" in note

    def test_no_completed_gameweek_returns_none_with_a_note(self, monkeypatch) -> None:
        monkeypatch.setenv("FPL_ENTRY_ID", "123")
        monkeypatch.setattr(pipeline.fpl_client, "get_current_gameweek", lambda: None)
        db = _make_db(_legal_pool())

        result, note = pipeline.fetch_my_squad_summary(db)

        assert result is None
        assert "gameweek" in note.lower()

    def test_entry_id_matches_no_manager_returns_none_with_a_note(self, monkeypatch) -> None:
        monkeypatch.setenv("FPL_ENTRY_ID", "999999")
        monkeypatch.setattr(pipeline.fpl_client, "get_current_gameweek", lambda: 1)
        monkeypatch.setattr(pipeline.fpl_client, "get_entry", lambda entry_id: None)
        db = _make_db(_legal_pool())

        result, note = pipeline.fetch_my_squad_summary(db)

        assert result is None
        assert "999999" in note

    def test_picks_not_public_yet_returns_none_with_a_note(self, monkeypatch) -> None:
        monkeypatch.setenv("FPL_ENTRY_ID", "123")
        monkeypatch.setattr(pipeline.fpl_client, "get_current_gameweek", lambda: 1)
        monkeypatch.setattr(
            pipeline.fpl_client, "get_entry", lambda entry_id: _entry_summary(entry_id)
        )
        monkeypatch.setattr(pipeline, "fetch_my_squad", lambda entry_id, gameweek, player_db: None)
        db = _make_db(_legal_pool())

        result, note = pipeline.fetch_my_squad_summary(db)

        assert result is None
        assert "GW1" in note
        assert "public" in note

    def test_network_failure_returns_none_never_raises(self, monkeypatch) -> None:
        monkeypatch.setenv("FPL_ENTRY_ID", "123")

        def boom():
            raise RuntimeError("connection reset by peer")

        monkeypatch.setattr(pipeline.fpl_client, "get_current_gameweek", boom)
        db = _make_db(_legal_pool())

        result, note = pipeline.fetch_my_squad_summary(db)

        assert result is None
        assert "connection reset by peer" in note

    def test_success_carries_started_event_from_the_entry_summary(self, monkeypatch) -> None:
        """`MySquadSummary.started_event` is filled from
        `entry_summary.started_event` — a mid-season entrant (e.g.
        started_event=5) must round-trip onto the summary, since the
        transfer recommender relies on it to flag season-start prices as
        invalid purchase prices for such a manager."""
        from fpl_oracle.fpl.entry import MySquad

        monkeypatch.setenv("FPL_ENTRY_ID", "123")
        monkeypatch.setattr(pipeline.fpl_client, "get_current_gameweek", lambda: 1)
        monkeypatch.setattr(
            pipeline.fpl_client,
            "get_entry",
            lambda entry_id: _entry_summary(entry_id, team_name="Test FC").model_copy(
                update={"started_event": 5}
            ),
        )
        fake_squad = MySquad(
            entry_id=123,
            gameweek=1,
            team_name="Test FC",
            players=[_owned_player(1, Position.GK)],
            bank=5,
            team_value=1000,
            free_transfers=1,
            free_transfers_note="test derivation",
        )
        monkeypatch.setattr(
            pipeline, "fetch_my_squad", lambda entry_id, gameweek, player_db: fake_squad
        )
        db = _make_db(_legal_pool())

        result, note = pipeline.fetch_my_squad_summary(db)

        assert result is not None
        assert result.started_event == 5
        assert "GW1" in note


class TestOneVotePerCreator:
    """All of a creator's videos count as one ballot; the latest view wins."""

    TUE = datetime(2026, 8, 5, tzinfo=UTC)
    FRI = datetime(2026, 8, 8, tzinfo=UTC)

    def _ballot(
        self,
        tmp_path: Path,
        older: list[Pick],
        newer: list[Pick],
        older_gw: int | None = 1,
        *,
        include_free_hit: bool = True,
    ) -> list[tuple[int, str]]:
        directory = tmp_path / "extractions"
        directory.mkdir()
        _write_extraction(directory, "andy", "tue", older, self.TUE, gameweek=older_gw)
        _write_extraction(directory, "andy", "fri", newer, self.FRI, gameweek=1)
        loaded, _ = _load_extractions(directory, 1)
        counted, _ = _videos_per_creator(loaded, 1)
        view = _latest_view(counted, include_free_hit=include_free_hit)
        picks, *_rest = _build_picks(view, include_free_hit=include_free_hit)
        return sorted((pid, action.value) for pid, action, _c in picks.get("andy", []))

    def test_unmentioned_player_keeps_the_older_view(self, tmp_path: Path) -> None:
        assert self._ballot(tmp_path, [_pick(1)], [_pick(2)]) == [
            (1, "squad_include"),
            (2, "squad_include"),
        ]

    def test_later_video_replaces_the_view_on_a_player(self, tmp_path: Path) -> None:
        ballot = self._ballot(
            tmp_path,
            [_pick(1, PickAction.TRANSFER_IN)],
            [_pick(1, PickAction.AVOID)],
        )
        assert ballot == [(1, "avoid")]

    def test_new_captain_demotes_the_older_one(self, tmp_path: Path) -> None:
        ballot = self._ballot(
            tmp_path,
            [_pick(1, PickAction.CAPTAIN), _pick(3, PickAction.VICE)],
            [_pick(2, PickAction.CAPTAIN)],
        )
        assert ballot == [(1, "squad_include"), (2, "captain"), (3, "squad_include")]

    def test_older_captain_stands_when_later_video_names_none(self, tmp_path: Path) -> None:
        ballot = self._ballot(tmp_path, [_pick(1, PickAction.CAPTAIN)], [_pick(2)])
        assert ballot == [(1, "captain"), (2, "squad_include")]

    def test_older_video_with_no_gameweek_is_set_aside(self, tmp_path: Path) -> None:
        ballot = self._ballot(tmp_path, [_pick(1)], [_pick(2)], older_gw=None)
        assert ballot == [(2, "squad_include")]

    def test_free_hit_draft_does_not_erase_a_lasting_view(self, tmp_path: Path) -> None:
        lasting = _pick(1, PickAction.TRANSFER_IN)
        draft = _pick(1, PickAction.AVOID).model_copy(
            update={"squad_context": SquadContext.FREE_HIT}
        )
        ballot = self._ballot(tmp_path, [lasting], [draft], include_free_hit=False)
        assert ballot == [(1, "transfer_in")]

    def test_older_captain_survives_a_later_plain_mention(self, tmp_path: Path) -> None:
        ballot = self._ballot(tmp_path, [_pick(1, PickAction.CAPTAIN)], [_pick(1)])
        assert (1, "captain") in ballot

    def test_later_negative_view_removes_the_older_captaincy(self, tmp_path: Path) -> None:
        ballot = self._ballot(
            tmp_path, [_pick(1, PickAction.CAPTAIN)], [_pick(1, PickAction.AVOID)]
        )
        assert ballot == [(1, "avoid")]

    def test_unresolved_new_captain_still_takes_the_armband(self, tmp_path: Path) -> None:
        ballot = self._ballot(
            tmp_path, [_pick(1, PickAction.CAPTAIN)], [_pick(None, PickAction.CAPTAIN)]
        )
        assert ballot == [(1, "squad_include")]

    def test_a_much_older_video_is_set_aside_despite_matching_gameweek(
        self, tmp_path: Path
    ) -> None:
        directory = tmp_path / "extractions"
        directory.mkdir()
        _write_extraction(
            directory, "andy", "last_season", [_pick(1)], datetime(2025, 8, 8, tzinfo=UTC)
        )
        _write_extraction(directory, "andy", "now", [_pick(2)], self.FRI)
        loaded, _ = _load_extractions(directory, 1)
        _, set_aside = _videos_per_creator(loaded, 1)
        assert [item[2].extraction.video_id for item in set_aside] == ["last_season"]

    def test_newest_video_decides_each_chip(self, tmp_path: Path) -> None:
        directory = tmp_path / "extractions"
        directory.mkdir()
        for video_id, when, target in (("tue", self.TUE, 2), ("fri", self.FRI, 3)):
            _write_extraction(
                directory,
                "andy",
                video_id,
                [_pick(1)],
                when,
                chip_plans=[_chip_plan(Chip.WILDCARD, target_gameweek=target)],
            )
        loaded, _ = _load_extractions(directory, 1)
        plans = [p for item in _latest_view(loaded) for p in item[2].extraction.chip_plans]
        assert [p.target_gameweek for p in plans] == [3]


class TestCreatorTeamsInTheTemplate:
    def _run(self, tmp_path: Path, creator_teams_fn) -> pipeline.PipelineResult:
        extractions_dir = tmp_path / "extractions"
        extractions_dir.mkdir()
        _write_extraction(extractions_dir, "andy", "v1", [_pick(1)])
        return run_pipeline(
            extractions_dir=extractions_dir,
            runs_dir=tmp_path / "runs",
            player_db=_make_db(_legal_pool()),
            registry=[_creator("andy")],
            report_fn=_fake_report_fn,
            my_squad_fn=None,
            creator_teams_fn=creator_teams_fn,
        )

    def test_real_squads_reach_the_scores_and_the_run_record(self, tmp_path: Path) -> None:
        teams = [CreatorTeam(creator_id=f"c{i}", gameweek=17, player_ids=[1, 2]) for i in range(5)]
        result = self._run(tmp_path, lambda _creators, _gameweek: teams)
        assert result.scores[2].owners == 5
        assert result.scores[2].template == pytest.approx(0.5)
        assert result.record.template_teams == teams

    def test_a_failed_fetch_falls_back_to_the_videos(self, tmp_path: Path) -> None:
        def boom(_creators, _gameweek):
            raise RuntimeError("FPL is down")

        result = self._run(tmp_path, boom)
        assert result.scores[1].template == pytest.approx(1.0)
        assert result.record.template_teams == []
