"""Laptop-side cloud state tools. Offline: the in-memory FakeStore stands in for S3."""

from __future__ import annotations

import csv
import io
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from fpl_oracle.ingest import cloud_state as cs
from fpl_oracle.ingest.cloud_sync import LastTick, ObjectInfo, S3Lock, StoredObject
from fpl_oracle.ingest.discovery import SHORT_MARK, SKIPPED_KIND_MARK
from fpl_oracle.ingest.ledger import GameweekDeadline, Ledger, LedgerRow
from tests.test_cloud_sync import FakeStore, lock_body

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
DEADLINE = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def lrow(
    vid: str,
    creator: str = "c1",
    kind: str = "selection",
    status: str = "ok",
    seen_hours_ago: float = 2,
    published: datetime | None = None,
    error: str | None = None,
) -> LedgerRow:
    return LedgerRow.model_validate(
        {
            "video_id": vid,
            "creator_id": creator,
            "title": f"title {vid}, with comma",
            "published_at": published or NOW - timedelta(hours=seen_hours_ago + 1),
            "duration_s": 900,
            "gameweek": 19,
            "kind": kind,
            "first_seen_at": NOW - timedelta(hours=seen_hours_ago),
            "status": status,
            "last_error": error,
        }
    )


def ledger_json(*rows: LedgerRow) -> str:
    return Ledger(
        rows={r.video_id: r for r in rows}, updated_at=NOW - timedelta(hours=1)
    ).model_dump_json()


class World:
    def __init__(self, tmp: Path) -> None:
        self.state = tmp / "ingest_state"
        self.trans = tmp / "transcripts"
        self.pairs = (("ingest_state/", self.state), ("transcripts/", self.trans))
        self.store = FakeStore()
        self.buf = io.StringIO()
        self.console = Console(file=self.buf, width=200)

    def local(self, *rows: LedgerRow) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        self.trans.mkdir(parents=True, exist_ok=True)
        (self.state / "ledger.json").write_text(ledger_json(*rows))
        (self.state / "harvest.lock").write_text("x")
        (self.trans / "v1.json").write_text("T1")

    def remote(self, *rows: LedgerRow) -> None:
        self.store.objects["ingest_state/ledger.json"] = ledger_json(*rows).encode()
        self.store.objects["transcripts/r1.json"] = b"R1"

    def pulled(self) -> None:
        """Record the remote etags as if `pull` had just run."""
        cs._record_etags(self.store, self.pairs)

    def run(
        self,
        *argv: str,
        now: datetime | None = None,
        deadlines_loader: Callable[[], list[GameweekDeadline]] = list,
        **kw: Any,
    ) -> int:
        return cs.run(
            ["--bucket", "b", *argv],
            store=self.store,
            pairs=self.pairs,
            console=self.console,
            now=now,
            deadlines_loader=deadlines_loader,
            **kw,
        )

    @property
    def out(self) -> str:
        return self.buf.getvalue()


@pytest.fixture
def w(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    # FakeTopupTick runs a real cloud_tick.run, which guards these secrets
    monkeypatch.setenv("GEMINI_API_KEY_FREE", "free-key")
    monkeypatch.setenv("YOUTUBE_API_KEY", "yt-key")
    return World(tmp_path)


class TestBucket:
    def test_no_bucket_is_an_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("DATA_BUCKET", raising=False)
        assert cs.run(["report"]) == 2


class TestSeed:
    def test_seeds_empty_bucket_transcripts_first_without_lock_file(self, w: World) -> None:
        w.local(lrow("v1"))
        assert w.run("seed") == 0
        assert "transcripts/v1.json" in w.store.objects
        assert "ingest_state/ledger.json" in w.store.objects
        assert "ingest_state/harvest.lock" not in w.store.objects
        puts = [k for k in w.store.puts if not k.startswith("locks/")]
        assert puts.index("transcripts/v1.json") < puts.index("ingest_state/ledger.json")
        assert "locks/autopilot.lock" not in w.store.objects  # released
        assert "locks/autopilot.lock" in w.store.puts  # ...but was taken
        assert "locks/autopilot.lock" in w.store.deletes

    def test_refuses_non_empty_remote(self, w: World) -> None:
        w.local(lrow("v1"))
        w.remote(lrow("v1"))
        before = dict(w.store.objects)
        assert w.run("seed") == 1
        assert "refusing" in w.out
        assert w.store.objects == before
        assert w.store.puts == []

    def test_force_overrides(self, w: World) -> None:
        w.local(lrow("v1"))
        w.remote(lrow("old"))
        assert w.run("seed", "--force") == 0
        assert w.store.objects["transcripts/v1.json"] == b"T1"

    def test_dry_run_uploads_nothing_and_reports_counts(self, w: World) -> None:
        w.local(lrow("v1"))
        assert w.run("seed", "--dry-run") == 0
        assert w.store.puts == []
        assert "ingest_state/: 1 local file(s)" in w.out  # harvest.lock excluded
        assert "transcripts/: 1 local file(s)" in w.out
        assert "MB" in w.out

    def test_held_lock_blocks_seed(self, w: World) -> None:
        w.local(lrow("v1"))
        other = S3Lock(w.store, holder="cloud")
        other.acquire()
        w.store.puts.clear()
        assert w.run("seed") == 1
        assert w.store.puts == []


class TestPullPush:
    def test_pull_refuses_to_clobber_local_only_rows(self, w: World) -> None:
        w.local(lrow("v1"), lrow("only_local"))
        w.remote(lrow("v1"))
        before = (w.state / "ledger.json").read_text()
        assert w.run("pull") == 1
        assert "REFUSED" in w.out and "only_local" in w.out
        assert (w.state / "ledger.json").read_text() == before
        assert not (w.trans / "r1.json").exists()

    def test_pull_force_overrides(self, w: World) -> None:
        w.local(lrow("v1"), lrow("only_local"))
        w.remote(lrow("v1"))
        assert w.run("pull", "--force") == 0
        assert "only_local" not in (w.state / "ledger.json").read_text()
        assert (w.trans / "r1.json").read_text() == "R1"

    def test_pull_into_empty_local(self, w: World) -> None:
        w.remote(lrow("v1"))
        assert w.run("pull") == 0
        assert (w.state / "ledger.json").exists()

    def test_pull_takes_the_lock_briefly_and_fails_clearly_when_held(self, w: World) -> None:
        w.remote(lrow("v1"))
        assert w.run("pull") == 0
        assert "locks/autopilot.lock" in w.store.puts
        assert "locks/autopilot.lock" not in w.store.objects
        S3Lock(w.store, holder="cloud").acquire()
        assert w.run("pull") == 1

    def test_push_refuses_stale_laptop(self, w: World) -> None:
        w.local(lrow("v1"))
        w.remote(lrow("v1"), lrow("only_remote"))
        before = dict(w.store.objects)
        assert w.run("push") == 1
        assert "REFUSED" in w.out and "only_remote" in w.out
        assert w.store.objects == before
        assert "locks/autopilot.lock" not in w.store.objects  # lock released on refusal

    def test_push_force_overrides(self, w: World) -> None:
        w.local(lrow("v1"))
        w.remote(lrow("v1"), lrow("only_remote"))
        assert w.run("push", "--force") == 0
        assert b"only_remote" not in w.store.objects["ingest_state/ledger.json"]

    def test_push_locks_and_goes_transcripts_first(self, w: World) -> None:
        w.local(lrow("v1"), lrow("new_local"))
        w.remote(lrow("v1"))
        w.pulled()
        w.store.puts.clear()
        assert w.run("push") == 0
        data_puts = [k for k in w.store.puts if not k.startswith("locks/")]
        assert data_puts[0] == "transcripts/v1.json"
        assert "ingest_state/ledger.json" in data_puts
        assert w.store.puts[0] == "locks/autopilot.lock"
        assert "locks/autopilot.lock" in w.store.deletes
        assert "locks/autopilot.lock" not in w.store.objects

    def test_push_blocked_by_live_lock(self, w: World) -> None:
        w.local(lrow("v1"))
        S3Lock(w.store, holder="cloud").acquire()
        w.store.puts.clear()
        assert w.run("push") == 1
        assert w.store.puts == []


class TestReport:
    def _setup(self, w: World) -> None:
        rows = [
            lrow("a", "c1", "selection", "ok"),
            lrow("b", "c1", "selection", "pending", error="free quota exhausted"),
            lrow("c", "c2", "plan", "needs_captions"),
            lrow("d", "c2", "review", "skipped"),
            lrow("old", "c1", "selection", "ok", seen_hours_ago=48),  # outside window
        ]
        w.store.objects["ingest_state/ledger.json"] = ledger_json(*rows).encode()
        day = cs.quota_day(NOW)
        usage = f'{{"models": {{"gemini-3.5-flash@free": {{"requests": {{"{day}": 7}}}}}}}}'
        w.store.objects["ingest_state/gemini_usage.json"] = usage.encode()
        w.store.objects["ingest_state/last_tick.json"] = (
            LastTick(at=NOW - timedelta(hours=1), outcome="ran", exit_code=0, requests_used=3)
            .model_dump_json()
            .encode()
        )

    def test_numbers(self, w: World) -> None:
        self._setup(w)
        dls = [GameweekDeadline(gameweek=19, deadline=DEADLINE)]
        assert w.run("report", now=NOW, deadlines_loader=lambda: dls) == 0
        rep = cs.build_report(
            Ledger.model_validate_json(w.store.objects["ingest_state/ledger.json"]),
            cs.GeminiUsageFile.model_validate_json(
                w.store.objects["ingest_state/gemini_usage.json"]
            ),
            now=NOW,
            since_hours=24,
        )
        assert (rep.discovered, rep.ok, rep.waiting, rep.quota_waiting, rep.needs_captions) == (
            4, 1, 2, 1, 1,
        )  # fmt: skip
        assert (rep.free_used_today, rep.free_limit) == (7, 36)
        cell = next(c for c in rep.rows if (c.creator_id, c.kind) == ("c1", "selection"))
        assert (cell.discovered, cell.ok, cell.waiting) == (2, 1, 1)
        assert "7 of 36" in w.out
        assert "1 for quota" in w.out and "1 need captions" in w.out
        assert "outcome ran" in w.out and "3 request(s)" in w.out
        assert "WARNING" not in w.out
        # still waiting: b, c (gw19), regardless of discovery date; plus old? (ok) not counted
        assert "STILL WAITING: 2 for GW19; 2 across all gameweeks" in w.out
        assert "Still waiting per creator" in w.out

    def test_stale_or_missing_last_tick_warns(self, w: World) -> None:
        self._setup(w)
        w.store.objects["ingest_state/last_tick.json"] = (
            LastTick(at=NOW - timedelta(hours=5), outcome="ran", exit_code=0)
            .model_dump_json()
            .encode()
        )
        w.run("report", now=NOW)
        assert "WARNING" in w.out
        del w.store.objects["ingest_state/last_tick.json"]
        w.run("report", now=NOW)
        assert "UNKNOWN" in w.out

    def test_waiting_counts_ignore_discovery_window_and_split_reserve(self, w: World) -> None:
        old = lrow("o", "c9", "plan", "pending", seen_hours_ago=500)
        old.gameweek = 18
        res = lrow("r", "c9", "plan", "pending", error="held for the final-window reserve")
        w.store.objects["ingest_state/ledger.json"] = ledger_json(old, res).encode()
        rep = cs.build_report(
            Ledger.model_validate_json(w.store.objects["ingest_state/ledger.json"]),
            cs.GeminiUsageFile(),
            now=NOW,
            since_hours=24,
            target_gameweek=19,
        )
        assert (rep.waiting_target_gw, rep.waiting_all_gws) == (1, 2)
        assert (rep.reserve_waiting, rep.quota_waiting) == (1, 0)
        assert rep.waiting_by_creator[0].creator_id == "c9"

    def test_since_hours_widens_window(self, w: World) -> None:
        self._setup(w)
        w.run("report", "--since-hours", "72", now=NOW)
        assert "5 discovered" in w.out

    def test_missing_ledger(self, w: World) -> None:
        assert w.run("report", now=NOW) == 1


class TestExport:
    def test_csv_has_every_kind_and_columns(self, w: World, tmp_path: Path) -> None:
        kinds = ["selection", "final", "transfers", "plan", "review", "live", "show", "other"]
        rows = [lrow(f"v{i}", kind=k) for i, k in enumerate(kinds)]
        rows[0].published_at = DEADLINE - timedelta(hours=30)
        w.store.objects["ingest_state/ledger.json"] = ledger_json(*rows).encode()
        out = tmp_path / "x" / "l.csv"
        deadlines = [GameweekDeadline(gameweek=19, deadline=DEADLINE)]
        assert w.run("export-ledger", "--csv", str(out), deadlines_loader=lambda: deadlines) == 0
        got = list(csv.DictReader(out.open(encoding="utf-8-sig")))
        assert tuple(got[0]) == cs.CSV_COLUMNS
        assert {r["kind"] for r in got} == set(kinds)
        first = next(r for r in got if r["video_id"] == "v0")
        assert first["hours_before_deadline"] == "30.00"
        assert first["title"] == "title v0, with comma"

    def test_no_overwrite_without_force(self, w: World, tmp_path: Path) -> None:
        w.store.objects["ingest_state/ledger.json"] = ledger_json(lrow("a")).encode()
        out = tmp_path / "l.csv"
        out.write_text("keep")
        assert w.run("export-ledger", "--csv", str(out), deadlines_loader=list) == 1
        assert out.read_text() == "keep"
        assert w.run("export-ledger", "--csv", str(out), "--force", deadlines_loader=list) == 0
        assert out.read_text() != "keep"

    def test_deadlines_unavailable_leaves_hours_blank(self, w: World, tmp_path: Path) -> None:
        w.store.objects["ingest_state/ledger.json"] = ledger_json(lrow("a")).encode()
        out = tmp_path / "l.csv"

        def boom() -> list[GameweekDeadline]:
            raise OSError("offline")

        assert w.run("export-ledger", "--csv", str(out), deadlines_loader=boom) == 0
        assert next(csv.DictReader(out.open()))["hours_before_deadline"] == ""


class TestCsvSafety:
    def test_formula_cells_are_quoted_and_utf8_sig(self, w: World, tmp_path: Path) -> None:
        titles = ["=SUM(1)", "-4 hit?", "+2 FTs", "@cmd", "\tTab", "GW19 \U0001f525 \u00a3 punt"]
        rows = [lrow(f"v{i}") for i in range(len(titles))]
        for r, t in zip(rows, titles, strict=True):
            r.title = t
        rows[0].last_error = "=1+1"
        w.store.objects["ingest_state/ledger.json"] = ledger_json(*rows).encode()
        out = tmp_path / "l.csv"
        assert w.run("export-ledger", "--csv", str(out)) == 0
        assert out.read_bytes().startswith(b"\xef\xbb\xbf")
        got = {r["video_id"]: r for r in csv.DictReader(out.open(encoding="utf-8-sig"))}
        assert got["v0"]["title"] == "'=SUM(1)"
        assert got["v0"]["last_error"] == "'=1+1"
        assert got["v1"]["title"] == "'-4 hit?"
        assert got["v2"]["title"] == "'+2 FTs"
        assert got["v3"]["title"] == "'@cmd"
        assert got["v4"]["title"].startswith("'")
        assert got["v5"]["title"] == "GW19 \U0001f525 \u00a3 punt"


class TestUsageMerge:
    def test_max_per_day_and_union_of_markers(self) -> None:
        a = cs.GeminiUsageFile.model_validate_json(
            '{"models": {"m@free": {"requests": {"d1": 5, "d2": 1}, "exhausted_days": ["d1"]}}}'
        )
        b = cs.GeminiUsageFile.model_validate_json(
            '{"models": {"m@free": {"requests": {"d1": 3, "d3": 9}, "key_failed_days": ["d3"]},'
            ' "m": {"requests": {"d1": 2}}}}'
        )
        for merged in (cs.merge_usage(a, b), cs.merge_usage(b, a)):
            assert merged.models["m@free"].requests == {"d1": 5, "d2": 1, "d3": 9}
            assert merged.models["m@free"].exhausted_days == ["d1"]
            assert merged.models["m@free"].key_failed_days == ["d3"]
            assert merged.models["m"].requests == {"d1": 2}

    def test_pull_never_lowers_local_counters(self, w: World) -> None:
        w.local(lrow("v1"))
        (w.state / "gemini_usage.json").write_text('{"models": {"m": {"requests": {"d1": 8}}}}')
        w.remote(lrow("v1"))
        w.store.objects["ingest_state/gemini_usage.json"] = (
            b'{"models": {"m": {"requests": {"d1": 2, "d2": 4}}}}'
        )
        assert w.run("pull") == 0
        got = cs.GeminiUsageFile.model_validate_json((w.state / "gemini_usage.json").read_text())
        assert got.models["m"].requests == {"d1": 8, "d2": 4}

    def test_push_never_lowers_remote_counters(self, w: World) -> None:
        w.local(lrow("v1"))
        (w.state / "gemini_usage.json").write_text('{"models": {"m": {"requests": {"d1": 1}}}}')
        w.remote(lrow("v1"))
        w.store.objects["ingest_state/gemini_usage.json"] = (
            b'{"models": {"m": {"requests": {"d1": 6}}}}'
        )
        w.pulled()
        assert w.run("push") == 0
        got = cs.GeminiUsageFile.model_validate_json(
            w.store.objects["ingest_state/gemini_usage.json"]
        )
        assert got.models["m"].requests == {"d1": 6}


class TestStaleOverwrite:
    """The reviewer's repro: SAME video ids, different status / counters."""

    def test_push_refused_when_cloud_changed_status_of_same_ids(self, w: World) -> None:
        w.local(lrow("v1", status="pending"))
        w.remote(lrow("v1", status="pending"))
        w.pulled()
        # the cloud tick harvests v1 and bumps usage after the laptop pulled
        w.store.objects["ingest_state/ledger.json"] = ledger_json(lrow("v1", status="ok")).encode()
        before = dict(w.store.objects)
        assert w.run("push") == 1
        assert "REFUSED" in w.out and "changed since your last pull" in w.out
        assert w.store.objects == before

    def test_push_refused_when_only_usage_changed(self, w: World) -> None:
        w.local(lrow("v1"))
        w.remote(lrow("v1"))
        w.pulled()
        w.store.objects["ingest_state/gemini_usage.json"] = b'{"models": {}}'
        assert w.run("push") == 1

    def test_push_refused_without_any_recorded_pull_and_force_overrides(self, w: World) -> None:
        w.local(lrow("v1"))
        w.remote(lrow("v1"))
        assert w.run("push") == 1
        assert w.run("push", "--force") == 0

    def test_push_allowed_after_pull_then_records_new_etags(self, w: World) -> None:
        w.remote(lrow("v1"))
        assert w.run("pull") == 0
        (w.trans / "x.json").write_text("X")
        assert w.run("push") == 0
        assert w.run("push") == 0  # etags re-recorded after our own push


class FakeTopupTick:
    def __init__(self, store: FakeStore, w: World) -> None:
        self.store, self.w = store, w
        self.argv: list[str] | None = None
        self.lock_held_during = False
        self.cloud_rc: int | None = None

    def __call__(self, argv: list[str]) -> int:
        from fpl_oracle.ingest import cloud_tick

        self.argv = argv
        self.lock_held_during = "locks/autopilot.lock" in self.store.objects
        # a cloud tick fires mid top-up: it must see the lock and exit 0 doing nothing
        self.cloud_rc = cloud_tick.run(
            [], store=self.store, tick_main=lambda a: pytest.fail("cloud tick must not run")
        )
        (self.w.state / "ledger.json").write_text(ledger_json(lrow("v1", status="ok"), lrow("v2")))
        (self.w.trans / "v2.json").write_text("T2")
        return 0


class TestTopup:
    def _world(self, w: World) -> None:
        w.local(lrow("v1", status="pending"))
        w.remote(lrow("v1", status="pending"))

    def test_holds_lock_for_whole_run_and_pushes_transcripts_first(
        self, w: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FPL_GEMINI_FREE_ONLY", "0")
        self._world(w)
        tick = FakeTopupTick(w.store, w)
        w.store.puts.clear()
        rc = w.run("topup", tick_main=tick, heartbeat_interval=0.01)
        assert rc == 0
        assert tick.argv == ["tick", "--no-captions"]
        assert tick.lock_held_during
        assert tick.cloud_rc == 0
        assert "locks/autopilot.lock" not in w.store.objects  # released at the end
        data = [k for k in w.store.puts if not k.startswith("locks/")]
        assert data.index("transcripts/v2.json") < data.index("ingest_state/ledger.json")
        assert b"laptop_topup" in w.store.objects["ingest_state/last_tick.json"]
        assert b'"status":"ok"' in w.store.objects["ingest_state/ledger.json"].replace(b" ", b"")

    def test_dry_run_passes_flag_pushes_nothing(self, w: World) -> None:
        self._world(w)
        seen: list[list[str]] = []
        w.store.puts.clear()
        assert w.run("topup", "--dry-run", tick_main=lambda a: seen.append(a) or 0) == 0
        assert seen == [["tick", "--no-captions", "--dry-run"]]
        assert [k for k in w.store.puts if not k.startswith("locks/")] == []

    def test_refuses_when_lock_held(self, w: World) -> None:
        self._world(w)
        S3Lock(w.store, holder="cloud").acquire()
        ran: list[int] = []
        assert w.run("topup", tick_main=lambda a: ran.append(1) or 0) == 1
        assert ran == []

    def test_lock_lost_pushes_transcripts_only_and_exits_3(self, w: World) -> None:
        self._world(w)
        lock = S3Lock(w.store, holder="me")

        def tick(argv: list[str]) -> int:
            (w.trans / "v2.json").write_text("T2")
            (w.state / "ledger.json").write_text(ledger_json(lrow("v1", status="ok")))
            # someone steals the lock
            w.store.objects["locks/autopilot.lock"] = lock_body(
                "thief", datetime.now(UTC) + timedelta(hours=1)
            )
            return 0

        before_ledger = w.store.objects["ingest_state/ledger.json"]
        rc = w.run("topup", tick_main=tick, lock=lock, heartbeat_interval=60)
        assert rc == 3
        assert w.store.objects["transcripts/v2.json"] == b"T2"
        assert w.store.objects["ingest_state/ledger.json"] == before_ledger
        assert "LOCK LOST" in w.out

    def test_tick_failure_still_pushes_and_propagates(self, w: World) -> None:
        self._world(w)

        def boom(argv: list[str]) -> int:
            (w.trans / "v3.json").write_text("T3")
            raise RuntimeError("tick boom")

        with pytest.raises(RuntimeError, match="tick boom"):
            w.run("topup", tick_main=boom)
        assert "transcripts/v3.json" in w.store.objects
        assert b'"error"' in w.store.objects["ingest_state/last_tick.json"]
        assert "locks/autopilot.lock" not in w.store.objects

    def test_merges_local_only_rows_instead_of_refusing(self, w: World) -> None:
        w.local(lrow("v1"), lrow("only_local", status="ok"))
        w.remote(lrow("v1"))

        def tick(argv: list[str]) -> int:
            return 0

        assert w.run("topup", tick_main=tick) == 0
        pushed = Ledger.model_validate_json(w.store.objects["ingest_state/ledger.json"])
        assert set(pushed.rows) == {"v1", "only_local"}
        assert pushed.rows["only_local"].status == "ok"
        assert "locks/autopilot.lock" not in w.store.objects

    def test_force_overwrites_local_only_rows(self, w: World) -> None:
        w.local(lrow("v1"), lrow("only_local"))
        w.remote(lrow("v1"))
        assert w.run("topup", "--force", tick_main=lambda a: 0) == 0
        pushed = Ledger.model_validate_json(w.store.objects["ingest_state/ledger.json"])
        assert set(pushed.rows) == {"v1"}


class TestSeedLocking:
    def test_recheck_under_the_lock(self, w: World) -> None:
        w.local(lrow("v1"))

        class RacyLock(S3Lock):
            def acquire(self) -> None:
                super().acquire()
                # a cloud tick pushed state between our first check and the lock
                w.store.objects["ingest_state/ledger.json"] = b"{}"

        before = {k: v for k, v in w.store.objects.items() if not k.startswith("locks/")}
        assert w.run("seed", lock=RacyLock(w.store)) == 1
        assert {k: v for k, v in w.store.objects.items() if not k.startswith("locks/")} != before
        assert w.store.objects["ingest_state/ledger.json"] == b"{}"  # untouched by seed
        assert "transcripts/v1.json" not in w.store.objects
        assert "locks/autopilot.lock" not in w.store.objects

    def test_lock_lost_mid_upload_stops_the_seed(self, w: World) -> None:
        w.local(lrow("v1"))

        class LosesLock(S3Lock):
            calls = 0

            def renew(self) -> bool:
                self.calls += 1
                return self.calls < 2  # fine before transcripts, lost before ingest_state

        assert w.run("seed", lock=LosesLock(w.store)) == 1
        assert "transcripts/v1.json" in w.store.objects
        assert "ingest_state/ledger.json" not in w.store.objects


class TestLocalWorkIsNeverLost:
    """Reviewer scenario: a top-up harvested rows ok locally, the push failed."""

    def _failed_topup(self, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
        w.local(lrow("v1", status="pending"), lrow("v2", status="pending"))
        w.remote(lrow("v1", status="pending"), lrow("v2", status="pending"))

        def tick(argv: list[str]) -> int:
            (w.state / "ledger.json").write_text(
                ledger_json(lrow("v1", status="ok"), lrow("v2", status="ok"))
            )
            (w.trans / "v1.json").write_text("T1")
            return 0

        orig_put = w.store.put

        def failing_put(key: str, body: bytes, **kw: Any) -> str:
            if key.startswith("ingest_state/ledger.json"):
                raise OSError("network down")
            return orig_put(key, body, **kw)

        with monkeypatch.context() as m:
            m.setattr(w.store, "put", failing_put)
            with pytest.raises(OSError):
                w.run("topup", tick_main=tick)
        assert "locks/autopilot.lock" not in w.store.objects

    def test_next_topup_keeps_the_unpushed_ok_rows(
        self, w: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._failed_topup(w, monkeypatch)
        # meanwhile the cloud saw v1 still pending and discovered v3
        w.store.objects["ingest_state/ledger.json"] = ledger_json(
            lrow("v1", status="pending"), lrow("v2", status="pending"), lrow("v3", status="new")
        ).encode()
        assert w.run("topup", tick_main=lambda a: 0) == 0
        pushed = Ledger.model_validate_json(w.store.objects["ingest_state/ledger.json"])
        assert {k: r.status for k, r in pushed.rows.items()} == {
            "v1": "ok",
            "v2": "ok",
            "v3": "new",
        }
        assert "merged 2 un-pushed local row(s)" in w.out

    def test_plain_pull_refuses_and_counts_changed_rows(
        self, w: World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._failed_topup(w, monkeypatch)
        before = (w.state / "ledger.json").read_text()
        assert w.run("pull") == 1
        assert "REFUSED" in w.out and "2 row(s) differ" in w.out
        assert (w.state / "ledger.json").read_text() == before
        assert w.run("pull", "--force") == 0
        assert '"status":"pending"' in (w.state / "ledger.json").read_text()

    def test_pull_is_allowed_after_a_clean_sync(self, w: World) -> None:
        w.remote(lrow("v1"))
        assert w.run("pull") == 0
        assert w.run("pull") == 0  # nothing changed locally since the recorded md5

    def test_md5s_are_recorded_at_pull_and_push(self, w: World) -> None:
        import json as _json

        w.local(lrow("v1"))
        w.remote(lrow("v1"))
        w.pulled()
        rec = _json.loads((w.state / cs.ETAGS_FILE).read_text())
        assert rec["local"]["ledger.json"] is not None
        assert "etags" in rec


class TestMergeLedgers:
    def test_most_advanced_status_wins_skipped_stays_and_union(self) -> None:
        local = Ledger(
            rows={
                "a": lrow("a", status="ok"),
                "b": lrow("b", status="pending"),
                "c": lrow("c", status="skipped"),
                "d": lrow("d", status="needs_captions"),
                "e": lrow("e", status="new"),
            }
        )
        remote = Ledger(
            rows={
                "a": lrow("a", status="pending"),
                "b": lrow("b", status="needs_captions"),
                "c": lrow("c", status="pending"),
                "d": lrow("d", status="pending"),
                "f": lrow("f", status="ok"),
            }
        )
        got = {k: r.status for k, r in cs.merge_ledgers(local, remote).rows.items()}
        assert got == {
            "a": "ok",
            "b": "needs_captions",
            "c": "skipped",
            "d": "needs_captions",
            "e": "new",
            "f": "ok",
        }

    def test_tie_keeps_the_remote_row(self) -> None:
        lr, rr = lrow("a", status="pending"), lrow("a", status="pending", error="503")
        merged = cs.merge_ledgers(Ledger(rows={"a": lr}), Ledger(rows={"a": rr}))
        assert merged.rows["a"].last_error == "503"


class TestMergeSkipRules:
    @staticmethod
    def _merge(local: LedgerRow, remote: LedgerRow) -> LedgerRow:
        return cs.merge_ledgers(Ledger(rows={"a": local}), Ledger(rows={"a": remote})).rows["a"]

    def test_short_skip_local_loses_to_ok_remote(self) -> None:
        got = self._merge(lrow("a", status="skipped", error=SHORT_MARK), lrow("a", status="ok"))
        assert got.status == "ok"

    def test_short_skip_remote_loses_to_new_local(self) -> None:
        got = self._merge(lrow("a", status="new"), lrow("a", status="skipped", error=SHORT_MARK))
        assert got.status == "new"

    @pytest.mark.parametrize("final_side", ["local", "remote"])
    def test_final_skip_stays_skipped_even_against_ok(self, final_side: str) -> None:
        final = lrow("a", status="skipped", error=SKIPPED_KIND_MARK)
        ok = lrow("a", status="ok")
        got = self._merge(final, ok) if final_side == "local" else self._merge(ok, final)
        assert got.status == "skipped" and got.last_error == SKIPPED_KIND_MARK

    def test_tie_keeps_remote(self) -> None:
        got = self._merge(lrow("a", status="pending"), lrow("a", status="pending", error="503"))
        assert got.last_error == "503"

    def test_two_short_skips_tie_keeps_remote(self) -> None:
        local = lrow("a", status="skipped", error=SHORT_MARK)
        remote = lrow("a", status="skipped", error=SHORT_MARK)
        remote.title = "remote title"
        assert self._merge(local, remote).title == "remote title"


class TestTopupMergeOnlyWhenNeeded:
    def test_unchanged_local_ledger_does_not_resurrect_stale_rows(self, w: World) -> None:
        short = lrow("v1", status="skipped", error=SHORT_MARK)
        w.local(short)
        w.remote(short)
        w.pulled()  # md5 recorded: local == last sync
        # the cloud later found v1's real length and harvested it
        w.store.objects["ingest_state/ledger.json"] = ledger_json(lrow("v1", status="ok")).encode()
        assert w.run("topup", tick_main=lambda a: 0) == 0
        local = Ledger.model_validate_json((w.state / "ledger.json").read_text())
        assert local.rows["v1"].status == "ok"
        pushed = Ledger.model_validate_json(w.store.objects["ingest_state/ledger.json"])
        assert pushed.rows["v1"].status == "ok"
        assert "merged" not in w.out


class TestPullInterruptedMidway:
    """The reviewer's data-loss scenario: ingest_state/ is overwritten first, then
    transcripts/ fails: un-pushed rows and higher usage counters must survive."""

    @pytest.mark.parametrize("fail_on", ["list", "get"])
    def test_unpushed_rows_and_usage_survive(
        self, w: World, fail_on: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        w.local(lrow("v1", status="pending"), lrow("mine", status="ok"))
        (w.state / "gemini_usage.json").write_text('{"models": {"m": {"requests": {"d1": 9}}}}')
        w.remote(lrow("v1", status="pending"))
        w.store.objects["ingest_state/gemini_usage.json"] = (
            b'{"models": {"m": {"requests": {"d1": 2}}}}'
        )
        orig_list, orig_get = w.store.list_objects, w.store.get

        def bad_list(prefix: str) -> list[ObjectInfo]:
            if prefix == "transcripts/" and fail_on == "list":
                raise OSError("list boom")
            return orig_list(prefix)

        def bad_get(key: str) -> StoredObject | None:
            if key.startswith("transcripts/") and fail_on == "get":
                raise OSError("get boom")
            return orig_get(key)

        with monkeypatch.context() as m:
            m.setattr(w.store, "list_objects", bad_list)
            m.setattr(w.store, "get", bad_get)
            with pytest.raises(OSError, match="boom"):
                w.run("topup", tick_main=lambda a: pytest.fail("tick must not run"))

        ledger = Ledger.model_validate_json((w.state / "ledger.json").read_text())
        assert set(ledger.rows) == {"v1", "mine"}
        assert ledger.rows["mine"].status == "ok"
        usage = cs.GeminiUsageFile.model_validate_json((w.state / "gemini_usage.json").read_text())
        assert usage.models["m"].requests == {"d1": 9}
        assert "locks/autopilot.lock" not in w.store.objects


class TestUsageMergeCooldown:
    def test_the_later_cooldown_is_kept(self) -> None:
        early = cs.GeminiUsageFile.model_validate_json(
            '{"models": {"m@free": {"cooldown_until": "2026-12-21T10:00:00Z"}}}'
        )
        late = cs.GeminiUsageFile.model_validate_json(
            '{"models": {"m@free": {"cooldown_until": "2026-12-21T12:00:00Z"}}}'
        )
        for a, b in ((early, late), (late, early), (late, cs.GeminiUsageFile())):
            got = cs.merge_usage(a, b).models["m@free"].cooldown_until
            assert got == late.models["m@free"].cooldown_until
        assert cs.merge_usage(cs.GeminiUsageFile(), cs.GeminiUsageFile()).models == {}
