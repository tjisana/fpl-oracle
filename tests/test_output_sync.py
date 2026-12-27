"""Two-way sync of extractions and runs. Offline: FakeStore stands in for S3."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from fpl_oracle.extract.run_extract import DEFAULT_OUTPUT_DIR
from fpl_oracle.ingest import cloud_state as cs
from fpl_oracle.ingest.cloud_sync import ObjectInfo, SyncError
from fpl_oracle.ingest.output_sync import OUTPUT_PAIRS, OutputSyncResult, Side, sync_outputs
from fpl_oracle.pipeline import DEFAULT_RUNS_DIR
from tests.test_cloud_sync import FakeStore

OLD_RUN = "20261218T190623Z-aaaaaaa"
NEW_RUN = "20261226T045550Z-bbbbbbb"


class Machine:
    """One checkout (laptop or cloud session) with its own data/ directory."""

    def __init__(self, data: Path, store: FakeStore) -> None:
        self.data = data
        self.store = store
        self.ext = data / "extractions"
        self.runs = data / "runs"
        self.pairs = (("extractions/", self.ext), ("runs/", self.runs))

    def sync(self, *, prefer: Side | None = None, dry_run: bool = False) -> OutputSyncResult:
        return sync_outputs(
            self.store,
            self.pairs,
            record_path=self.data / ".outputs_sync.json",
            backup_dir=self.data / ".outputs_replaced",
            prefer=prefer,
            dry_run=dry_run,
        )

    def extraction(self, name: str, text: str) -> None:
        self.ext.mkdir(parents=True, exist_ok=True)
        (self.ext / name).write_text(text)

    def run(self, run_id: str, *, complete: bool = True) -> None:
        d = self.runs / run_id
        d.mkdir(parents=True)
        (d / "run.json").write_text(f"run {run_id}")
        if complete:
            (d / "squad.json").write_text(f"squad {run_id}")

    def latest(self) -> str | None:
        p = self.runs / "latest.json"
        return json.loads(p.read_text())["run_id"] if p.exists() else None


@pytest.fixture
def store() -> FakeStore:
    return FakeStore()


@pytest.fixture
def laptop(tmp_path: Path, store: FakeStore) -> Machine:
    return Machine(tmp_path / "laptop", store)


@pytest.fixture
def cloud(tmp_path: Path, store: FakeStore) -> Machine:
    return Machine(tmp_path / "cloud", store)


def test_directories_match_the_modules_that_write_them() -> None:
    assert dict(OUTPUT_PAIRS) == {"extractions/": DEFAULT_OUTPUT_DIR, "runs/": DEFAULT_RUNS_DIR}


def test_a_fresh_cloud_session_gets_everything_the_laptop_has(
    laptop: Machine, cloud: Machine
) -> None:
    laptop.extraction("v1.json", "A")
    laptop.run(OLD_RUN)
    assert sorted(laptop.sync().uploaded) == [
        "extractions/v1.json",
        f"runs/{OLD_RUN}/run.json",
        f"runs/{OLD_RUN}/squad.json",
    ]
    result = cloud.sync()
    assert len(result.downloaded) == 3 and result.ok
    assert (cloud.ext / "v1.json").read_text() == "A"
    assert cloud.latest() == OLD_RUN
    again = cloud.sync()
    assert (again.uploaded, again.downloaded, again.unchanged) == ([], [], 3)


def test_work_from_both_sides_is_combined(laptop: Machine, cloud: Machine) -> None:
    laptop.extraction("v1.json", "A")
    cloud.extraction("v2.json", "B")
    laptop.sync()
    cloud.sync()
    assert laptop.sync().downloaded == ["extractions/v2.json"]
    names = [sorted(p.name for p in m.ext.iterdir()) for m in (laptop, cloud)]
    assert names == [["v1.json", "v2.json"]] * 2


@pytest.mark.parametrize("editor", ["laptop", "cloud"])
def test_a_file_changed_on_one_side_wins(laptop: Machine, cloud: Machine, editor: str) -> None:
    laptop.extraction("v1.json", "A")
    laptop.sync()
    cloud.sync()
    src, dst = (laptop, cloud) if editor == "laptop" else (cloud, laptop)
    src.extraction("v1.json", "A2")
    assert src.sync().uploaded == ["extractions/v1.json"]
    assert dst.sync().downloaded == ["extractions/v1.json"]
    assert (dst.ext / "v1.json").read_text() == "A2"
    assert not (dst.data / ".outputs_replaced").exists()  # nothing was lost


def _conflict(laptop: Machine, cloud: Machine) -> None:
    laptop.extraction("v1.json", "A")
    laptop.sync()
    cloud.sync()
    cloud.extraction("v1.json", "from cloud")
    cloud.sync()
    laptop.extraction("v1.json", "from laptop")


def test_a_file_changed_on_both_sides_is_left_alone(laptop: Machine, cloud: Machine) -> None:
    _conflict(laptop, cloud)
    for _ in range(2):  # repeating the sync must not quietly settle it
        result = laptop.sync()
        assert result.conflicts == ["extractions/v1.json"] and not result.ok
        assert (laptop.ext / "v1.json").read_text() == "from laptop"
        assert laptop.store.objects["extractions/v1.json"] == b"from cloud"


def test_prefer_s3_keeps_a_backup_of_the_local_copy(laptop: Machine, cloud: Machine) -> None:
    _conflict(laptop, cloud)
    assert laptop.sync(prefer="s3").ok
    assert (laptop.ext / "v1.json").read_text() == "from cloud"
    backups = list((laptop.data / ".outputs_replaced").rglob("v1.json.*"))
    assert [b.read_text() for b in backups] == ["from laptop"]


def test_prefer_local_uploads_the_local_copy(laptop: Machine, cloud: Machine) -> None:
    _conflict(laptop, cloud)
    assert laptop.sync(prefer="local").ok
    assert laptop.store.objects["extractions/v1.json"] == b"from laptop"


def test_prefer_does_not_override_a_one_sided_change(laptop: Machine, cloud: Machine) -> None:
    laptop.extraction("v1.json", "A")
    laptop.sync()
    cloud.sync()
    cloud.extraction("v1.json", "A2")
    cloud.sync()
    assert laptop.sync(prefer="local").downloaded == ["extractions/v1.json"]


@pytest.mark.parametrize("record", [None, "not json"])
def test_without_a_usable_record_a_difference_is_a_conflict(
    laptop: Machine, record: str | None
) -> None:
    laptop.extraction("v1.json", "mine")
    laptop.store.objects["extractions/v1.json"] = b"theirs"
    if record is not None:
        (laptop.data / ".outputs_sync.json").write_text(record)
    assert laptop.sync().conflicts == ["extractions/v1.json"]


def test_deleting_a_file_does_not_delete_it_elsewhere(laptop: Machine) -> None:
    laptop.extraction("v1.json", "A")
    laptop.sync()
    (laptop.ext / "v1.json").unlink()
    assert laptop.sync().downloaded == ["extractions/v1.json"]
    assert laptop.store.deletes == []


def test_a_remote_change_during_the_sync_is_never_overwritten(
    laptop: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    laptop.extraction("v1.json", "A")
    laptop.store.objects["extractions/v1.json"] = b"arrived after the listing"
    monkeypatch.setattr(laptop.store, "list_objects", lambda _prefix: [])
    result = laptop.sync()
    assert result.raced == ["extractions/v1.json"] and not result.ok
    assert laptop.store.objects["extractions/v1.json"] == b"arrived after the listing"
    monkeypatch.undo()
    assert laptop.sync().conflicts == ["extractions/v1.json"]


def test_a_listed_object_that_then_changes_is_never_overwritten(
    laptop: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    laptop.extraction("v1.json", "A")
    laptop.sync()
    listed = laptop.store.list_objects("extractions/")
    laptop.store.objects["extractions/v1.json"] = b"other session"
    laptop.extraction("v1.json", "A2")
    monkeypatch.setattr(
        laptop.store, "list_objects", lambda prefix: listed if prefix == "extractions/" else []
    )
    assert laptop.sync().raced == ["extractions/v1.json"]
    assert laptop.store.objects["extractions/v1.json"] == b"other session"


@pytest.mark.parametrize("existed", [True, False])
def test_a_local_file_written_during_the_download_is_never_overwritten(
    laptop: Machine, monkeypatch: pytest.MonkeyPatch, existed: bool
) -> None:
    if existed:
        laptop.extraction("v1.json", "A")
        laptop.sync()
    laptop.store.objects["extractions/v1.json"] = b"from s3"
    real_get = laptop.store.get

    def extraction_finishes_meanwhile(key: str) -> Any:
        laptop.extraction("v1.json", "just paid for")
        return real_get(key)

    monkeypatch.setattr(laptop.store, "get", extraction_finishes_meanwhile)
    result = laptop.sync()
    assert result.raced == ["extractions/v1.json"] and not result.ok
    assert (laptop.ext / "v1.json").read_text() == "just paid for"
    monkeypatch.undo()
    assert laptop.sync().conflicts == ["extractions/v1.json"]


def test_files_already_equal_are_recorded(laptop: Machine) -> None:
    laptop.extraction("v1.json", "A")
    laptop.store.objects["extractions/v1.json"] = b"A"
    laptop.sync()
    laptop.extraction("v1.json", "A2")
    assert laptop.sync().uploaded == ["extractions/v1.json"]


def test_an_opaque_etag_is_compared_by_content(
    laptop: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    laptop.extraction("v1.json", "A")
    laptop.store.objects["extractions/v1.json"] = b"A"
    listed = [ObjectInfo(key="extractions/v1.json", etag="abc-2", size=1)]
    monkeypatch.setattr(
        laptop.store, "list_objects", lambda prefix: listed if prefix == "extractions/" else []
    )
    assert laptop.sync().unchanged == 1


def test_progress_survives_a_failure_part_way(
    laptop: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    laptop.extraction("v1.json", "A")
    laptop.extraction("v2.json", "B")
    real_put = laptop.store.put

    def flaky(key: str, body: bytes, **kw: Any) -> str:
        if key.endswith("v2.json"):
            raise ConnectionError
        return real_put(key, body, **kw)

    monkeypatch.setattr(laptop.store, "put", flaky)
    with pytest.raises(ConnectionError):
        laptop.sync()
    monkeypatch.undo()
    laptop.extraction("v1.json", "A2")  # v1 did sync, so this is a plain local change
    assert laptop.sync().uploaded == ["extractions/v1.json", "extractions/v2.json"]


def test_a_listed_but_unreadable_object_is_an_error(
    laptop: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    laptop.store.objects["extractions/v1.json"] = b"A"
    monkeypatch.setattr(laptop.store, "get", lambda _key: None)
    with pytest.raises(SyncError):
        laptop.sync()


def test_machine_local_files_are_not_synced(laptop: Machine) -> None:
    laptop.extraction("match_quality.md", "report")
    laptop.extraction("v1.json.tmp", "half written")
    laptop.run(OLD_RUN)
    laptop.sync()
    laptop.sync()  # latest.json exists by now
    assert {k.rsplit("/", 1)[1] for k in laptop.store.objects} == {"run.json", "squad.json"}


def test_a_key_that_escapes_the_directory_is_ignored(laptop: Machine) -> None:
    laptop.store.objects["extractions/../../evil.json"] = b"x"
    assert laptop.sync().downloaded == []
    assert not (laptop.data.parent / "evil.json").exists()


def test_dry_run_changes_nothing(laptop: Machine) -> None:
    laptop.extraction("v1.json", "A")
    laptop.store.objects["extractions/v2.json"] = b"B"
    result = laptop.sync(dry_run=True)
    assert (result.uploaded, result.downloaded) == (
        ["extractions/v1.json"],
        ["extractions/v2.json"],
    )
    assert laptop.store.puts == []
    laptop.run(OLD_RUN)
    laptop.sync(dry_run=True)
    assert laptop.latest() is None and not (laptop.data / ".outputs_sync.json").exists()
    assert not (laptop.ext / "v2.json").exists()


class TestLatestRun:
    def test_moves_forward_to_a_newer_run_from_the_other_side(
        self, laptop: Machine, cloud: Machine
    ) -> None:
        laptop.run(OLD_RUN)
        laptop.sync()
        cloud.run(NEW_RUN)
        assert cloud.sync().latest_run == NEW_RUN  # its own run stays the newest
        assert laptop.sync().latest_run == NEW_RUN
        assert laptop.latest() == NEW_RUN

    def test_never_moves_backwards(self, laptop: Machine, cloud: Machine) -> None:
        cloud.run(OLD_RUN)
        cloud.sync()
        laptop.run(NEW_RUN)
        laptop.sync()
        pointer = laptop.runs / "latest.json"
        pointer.write_text(json.dumps({"run_id": "20270101T000000Z-ccccccc"}))
        assert laptop.sync().latest_run is None
        assert laptop.latest() == "20270101T000000Z-ccccccc"

    def test_ignores_an_incomplete_run(self, laptop: Machine) -> None:
        laptop.run(OLD_RUN)
        laptop.run(NEW_RUN, complete=False)
        assert laptop.sync().latest_run == OLD_RUN

    def test_ignores_a_folder_that_is_not_a_run(self, laptop: Machine) -> None:
        laptop.run(OLD_RUN)
        laptop.run("old-backup")
        assert laptop.sync().latest_run == OLD_RUN

    def test_replaces_a_corrupt_pointer(self, laptop: Machine) -> None:
        laptop.run(OLD_RUN)
        (laptop.runs / "latest.json").write_text("{")
        laptop.sync()
        assert laptop.latest() == OLD_RUN


class TestCommand:
    def _run(self, m: Machine, *argv: str) -> tuple[int, str]:
        buf = io.StringIO()
        rc = cs.run(
            ["--bucket", "b", "outputs", *argv],
            store=m.store,
            console=Console(file=buf, width=200),
            output_pairs=m.pairs,
            output_data_dir=m.data,
        )
        return rc, buf.getvalue()

    def test_reports_and_exits_zero(self, laptop: Machine) -> None:
        laptop.extraction("v1.json", "A")
        rc, out = self._run(laptop, "--dry-run")
        assert rc == 0 and "(dry run): 1 up, 0 down" in out and laptop.store.puts == []
        rc, out = self._run(laptop)
        assert rc == 0 and "1 up, 0 down, 0 unchanged" in out

    def test_a_conflict_exits_one_and_says_how_to_settle_it(
        self, laptop: Machine, cloud: Machine
    ) -> None:
        _conflict(laptop, cloud)
        rc, out = self._run(laptop)
        assert rc == 1 and "extractions/v1.json" in out and "--prefer" in out
        rc, out = self._run(laptop, "--prefer", "s3")
        assert rc == 0 and ".outputs_replaced" in out
