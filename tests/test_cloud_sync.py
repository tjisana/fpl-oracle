"""Cloud state sync, S3 lock and cloud_tick ordering. Offline: an in-memory
ObjectStore fake stands in for S3."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from fpl_oracle.ingest import cloud_tick
from fpl_oracle.ingest.cloud_sync import (
    LockHeldError,
    LockPayload,
    ObjectInfo,
    PreconditionFailedError,
    S3Lock,
    S3ObjectStore,
    StoredObject,
    pull,
    push,
)

T0 = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)


class FakeStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.puts: list[str] = []
        self.deletes: list[str] = []
        self.fail_next_put = False
        self.fail_match_puts = False

    def _etag(self, key: str) -> str:
        return hashlib.md5(self.objects[key], usedforsecurity=False).hexdigest()

    def list_objects(self, prefix: str) -> list[ObjectInfo]:
        return [
            ObjectInfo(key=k, etag=self._etag(k), size=len(v))
            for k, v in sorted(self.objects.items())
            if k.startswith(prefix)
        ]

    def get(self, key: str) -> StoredObject | None:
        if key not in self.objects:
            return None
        return StoredObject(body=self.objects[key], etag=self._etag(key))

    def put(
        self,
        key: str,
        body: bytes,
        *,
        if_none_match: bool = False,
        if_match: str | None = None,
    ) -> str:
        if self.fail_next_put:
            self.fail_next_put = False
            raise PreconditionFailedError(key)
        if if_match is not None and self.fail_match_puts:
            raise PreconditionFailedError(key)
        if if_none_match and key in self.objects:
            raise PreconditionFailedError(key)
        # S3: If-Match on a missing key fails (404 on the wire, mapped by the real store)
        if if_match is not None and (key not in self.objects or self._etag(key) != if_match):
            raise PreconditionFailedError(key)
        self.objects[key] = body
        self.puts.append(key)
        return self._etag(key)

    def delete(self, key: str, *, if_match: str | None = None) -> None:
        if if_match is not None and (key not in self.objects or self._etag(key) != if_match):
            raise PreconditionFailedError(key)
        self.objects.pop(key, None)
        self.deletes.append(key)


def lock_body(holder: str, expires: datetime) -> bytes:
    return LockPayload(holder=holder, expires_at=expires).model_dump_json().encode()


class TestPullPush:
    def test_round_trip(self, tmp_path: Path) -> None:
        store = FakeStore()
        src = tmp_path / "src"
        (src / "sub").mkdir(parents=True)
        (src / "a.json").write_text("A")
        (src / "sub" / "b.json").write_text("B")
        counts = push(store, src, "ingest_state/")
        assert counts.transferred == 2
        assert set(store.objects) == {"ingest_state/a.json", "ingest_state/sub/b.json"}

        dst = tmp_path / "dst"
        got = pull(store, "ingest_state/", dst)
        assert got.transferred == 2
        assert (dst / "a.json").read_text() == "A"
        assert (dst / "sub" / "b.json").read_text() == "B"

    def test_unchanged_not_reuploaded_or_redownloaded(self, tmp_path: Path) -> None:
        store = FakeStore()
        d = tmp_path / "d"
        d.mkdir()
        (d / "a.json").write_text("A")
        push(store, d, "p/")
        store.puts.clear()
        again = push(store, d, "p/")
        assert again.transferred == 0
        assert again.skipped == 1
        assert store.puts == []
        assert pull(store, "p/", d).skipped == 1

    def test_changed_file_is_uploaded(self, tmp_path: Path) -> None:
        store = FakeStore()
        d = tmp_path / "d"
        d.mkdir()
        (d / "a.json").write_text("A")
        push(store, d, "p/")
        (d / "a.json").write_text("B")
        assert push(store, d, "p/").transferred == 1
        assert store.objects["p/a.json"] == b"B"

    def test_pull_overwrites_changed_local(self, tmp_path: Path) -> None:
        store = FakeStore()
        store.objects["p/a.json"] = b"remote"
        d = tmp_path / "d"
        d.mkdir()
        (d / "a.json").write_text("local")
        pull(store, "p/", d)
        assert (d / "a.json").read_text() == "remote"
        assert not list(d.glob("*.tmp"))

    def test_excluded_files_skipped(self, tmp_path: Path) -> None:
        store = FakeStore()
        d = tmp_path / "d"
        d.mkdir()
        (d / "harvest.lock").write_text("")
        (d / "x.json.123.tmp").write_text("partial")
        (d / "ok.json").write_text("ok")
        push(store, d, "p/")
        assert set(store.objects) == {"p/ok.json"}

    def test_remote_never_deleted(self, tmp_path: Path) -> None:
        store = FakeStore()
        store.objects["p/only_remote.json"] = b"x"
        d = tmp_path / "d"
        d.mkdir()
        (d / "new.json").write_text("n")
        push(store, d, "p/")
        assert store.deletes == []
        assert "p/only_remote.json" in store.objects

    def test_multipart_etag_always_transfers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = FakeStore()
        d = tmp_path / "d"
        d.mkdir()
        (d / "a.json").write_text("AAAA")
        push(store, d, "p/")
        # same size, different content, remote etag looks multipart
        monkeypatch.setattr(store, "_etag", lambda _k: "0123456789abcdef0123456789abcdef-3")
        (d / "a.json").write_text("BBBB")
        assert push(store, d, "p/").transferred == 1
        assert pull(store, "p/", d).transferred == 1  # never size-only skip

    def test_pull_rejects_path_traversal(self, tmp_path: Path) -> None:
        store = FakeStore()
        store.objects["ingest_state/../../evil.json"] = b"x"
        store.objects["ingest_state//abs.json"] = b"y"
        store.objects["ingest_state/ok.json"] = b"z"
        local = tmp_path / "sandbox" / "data"
        counts = pull(store, "ingest_state/", local)
        assert (local / "ok.json").read_text() == "z"
        assert not (tmp_path / "evil.json").exists()
        assert not (tmp_path / "sandbox" / "evil.json").exists()
        assert not Path("/abs.json").exists()
        assert counts.transferred == 1
        assert counts.skipped >= 1

    def test_push_missing_local_dir_is_noop(self, tmp_path: Path) -> None:
        assert push(FakeStore(), tmp_path / "nope", "p/").transferred == 0


class TestLock:
    def test_acquire_and_release(self) -> None:
        store = FakeStore()
        with S3Lock(store, holder="me", now=lambda: T0):
            assert "locks/autopilot.lock" in store.objects
        assert "locks/autopilot.lock" not in store.objects

    def test_live_lock_raises(self) -> None:
        store = FakeStore()
        store.objects["locks/autopilot.lock"] = lock_body("other", T0 + timedelta(minutes=5))
        with pytest.raises(LockHeldError):
            S3Lock(store, holder="me", now=lambda: T0).acquire()
        assert "locks/autopilot.lock" in store.objects

    def test_expired_lock_taken_over(self) -> None:
        store = FakeStore()
        store.objects["locks/autopilot.lock"] = lock_body("other", T0 - timedelta(minutes=1))
        lock = S3Lock(store, holder="me", now=lambda: T0)
        lock.acquire()
        payload = LockPayload.model_validate_json(store.objects["locks/autopilot.lock"])
        assert payload.holder == "me"
        assert payload.expires_at == T0 + timedelta(hours=2)

    def test_release_keeps_someone_elses_lock(self) -> None:
        store = FakeStore()
        lock = S3Lock(store, holder="me", now=lambda: T0)
        lock.acquire()
        store.objects["locks/autopilot.lock"] = lock_body("thief", T0 + timedelta(minutes=9))
        lock.release()
        assert "locks/autopilot.lock" in store.objects
        assert store.deletes == []

    def test_conditional_put_race_on_create(self) -> None:
        store = FakeStore()
        store.fail_next_put = True  # someone else created it first, then it vanished
        lock = S3Lock(store, holder="me", now=lambda: T0)
        # get() finds nothing, retry put succeeds
        lock.acquire()
        assert "locks/autopilot.lock" in store.objects

    def test_takeover_race_loses(self) -> None:
        store = FakeStore()
        store.objects["locks/autopilot.lock"] = lock_body("other", T0 - timedelta(minutes=1))
        store.fail_match_puts = True
        with pytest.raises(LockHeldError):
            S3Lock(store, holder="me", now=lambda: T0).acquire()

    def test_naive_datetime_payload_is_corrupt_and_taken_over(self) -> None:
        store = FakeStore()
        store.objects["locks/autopilot.lock"] = (
            b'{"holder": "x", "expires_at": "2099-01-01T00:00:00"}'
        )
        S3Lock(store, holder="me", now=lambda: T0).acquire()
        assert LockPayload.model_validate_json(store.objects["locks/autopilot.lock"]).holder == "me"

    def test_conditional_ops_on_missing_key_fail_like_s3(self) -> None:
        store = FakeStore()
        with pytest.raises(PreconditionFailedError):
            store.put("nope", b"x", if_match="abc")
        with pytest.raises(PreconditionFailedError):
            store.delete("nope", if_match="abc")

    def test_expired_lock_deleted_between_get_and_put_is_acquired(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = FakeStore()
        store.objects["locks/autopilot.lock"] = lock_body("other", T0 - timedelta(minutes=1))
        real_get = store.get

        def get_then_vanish(key: str) -> StoredObject | None:
            obj = real_get(key)
            store.objects.pop(key, None)  # the expired lock disappears under us
            return obj

        monkeypatch.setattr(store, "get", get_then_vanish)
        S3Lock(store, holder="me", now=lambda: T0).acquire()  # retried once: no crash
        assert LockPayload.model_validate_json(store.objects["locks/autopilot.lock"]).holder == "me"

    def test_takeover_lost_twice_raises_lock_held(self) -> None:
        store = FakeStore()
        store.objects["locks/autopilot.lock"] = lock_body("other", T0 - timedelta(minutes=1))
        store.fail_match_puts = True
        with pytest.raises(LockHeldError):
            S3Lock(store, holder="me", now=lambda: T0).acquire()

    def test_default_ttl_is_two_hours(self) -> None:
        assert S3Lock(FakeStore()).ttl == timedelta(hours=2)

    def test_renew_extends_expiry(self) -> None:
        store = FakeStore()
        clock = {"t": T0}
        lock = S3Lock(store, holder="me", now=lambda: clock["t"])
        lock.acquire()
        clock["t"] = T0 + timedelta(hours=1)
        assert lock.renew()
        payload = LockPayload.model_validate_json(store.objects["locks/autopilot.lock"])
        assert payload.expires_at == T0 + timedelta(hours=3)
        assert not lock.lost

    def test_renew_after_takeover_marks_lost(self) -> None:
        store = FakeStore()
        lock = S3Lock(store, holder="me", now=lambda: T0)
        lock.acquire()
        store.objects["locks/autopilot.lock"] = lock_body("thief", T0 + timedelta(hours=5))
        assert not lock.renew()
        assert lock.lost

    def test_renew_recovers_when_write_applied_but_reply_lost(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = FakeStore()
        clock = {"t": T0}
        lock = S3Lock(store, holder="me", now=lambda: clock["t"])
        lock.acquire()
        real_put = store.put
        state = {"drop_reply": True}

        def put_then_timeout(key: str, body: bytes, **kw: Any) -> str:
            etag = real_put(key, body, **kw)  # applied by "S3"
            if state["drop_reply"]:
                state["drop_reply"] = False
                raise TimeoutError("reply lost")
            return etag

        monkeypatch.setattr(store, "put", put_then_timeout)
        clock["t"] = T0 + timedelta(minutes=5)
        with pytest.raises(TimeoutError):
            lock.renew()
        clock["t"] = T0 + timedelta(minutes=10)
        assert lock.renew()  # stale etag: read back, holder is us, adopt, retry
        assert not lock.lost
        payload = LockPayload.model_validate_json(store.objects["locks/autopilot.lock"])
        assert payload.holder == "me"
        assert payload.expires_at == T0 + timedelta(minutes=10) + timedelta(hours=2)
        assert lock.renew()  # and keeps working

    def test_renew_reports_genuine_theft_lost(self) -> None:
        store = FakeStore()
        lock = S3Lock(store, holder="me", now=lambda: T0)
        lock.acquire()
        store.objects["locks/autopilot.lock"] = lock_body("thief", T0 + timedelta(hours=5))
        assert not lock.renew()
        assert lock.lost

    def test_renew_lost_when_key_gone(self) -> None:
        store = FakeStore()
        lock = S3Lock(store, holder="me", now=lambda: T0)
        lock.acquire()
        del store.objects["locks/autopilot.lock"]
        assert not lock.renew()
        assert lock.lost

    def test_renew_lost_when_retry_also_fails(self) -> None:
        store = FakeStore()
        lock = S3Lock(store, holder="me", now=lambda: T0)
        lock.acquire()
        store.fail_match_puts = True
        assert not lock.renew()
        assert lock.lost

    def test_release_uses_conditional_delete(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = FakeStore()
        lock = S3Lock(store, holder="me", now=lambda: T0)
        lock.acquire()
        real_get = store.get

        def racing_get(key: str) -> StoredObject | None:
            obj = real_get(key)
            # between our read and our delete the lock changes hands
            store.objects[key] = lock_body("thief", T0 + timedelta(hours=1))
            return obj

        monkeypatch.setattr(store, "get", racing_get)
        lock.release()
        assert "locks/autopilot.lock" in store.objects
        assert store.deletes == []

    def test_corrupt_lock_treated_as_expired(self) -> None:
        store = FakeStore()
        store.objects["locks/autopilot.lock"] = b"not json"
        S3Lock(store, holder="me", now=lambda: T0).acquire()
        assert LockPayload.model_validate_json(store.objects["locks/autopilot.lock"]).holder == "me"


class TestCloudTick:
    @pytest.fixture(autouse=True)
    def _cwd(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        # run() writes os.environ directly; registering the vars here makes
        # monkeypatch restore them at teardown so nothing leaks between tests.
        monkeypatch.setenv("FPL_GEMINI_FREE_ONLY", "0")
        monkeypatch.setenv("GEMINI_API_KEY", "placeholder")

    def test_order_and_push_after_tick(self, capsys: pytest.CaptureFixture[str]) -> None:
        store = FakeStore()
        store.objects["ingest_state/ledger.json"] = b"{}"
        events: list[str] = []

        def fake_tick(argv: list[str]) -> int:
            events.append("tick")
            assert argv == ["tick", "--no-captions"]
            assert "locks/autopilot.lock" in store.objects  # lock held during the tick
            assert Path("data/ingest_state/ledger.json").read_text() == "{}"  # pulled
            Path("data/ingest_state/ledger.json").write_text('{"a":1}')
            return 0

        assert cloud_tick.run([], store=store, tick_main=fake_tick) == 0
        assert events == ["tick"]
        assert store.objects["ingest_state/ledger.json"] == b'{"a":1}'  # pushed
        assert "locks/autopilot.lock" not in store.objects  # released
        capsys.readouterr()

    def test_push_happens_when_tick_raises(self) -> None:
        store = FakeStore()

        def boom(argv: list[str]) -> int:
            Path("data/ingest_state").mkdir(parents=True, exist_ok=True)
            Path("data/ingest_state/ledger.json").write_text("partial")
            raise RuntimeError("tick failed")

        with pytest.raises(RuntimeError):
            cloud_tick.run([], store=store, tick_main=boom)
        assert store.objects["ingest_state/ledger.json"] == b"partial"
        assert "locks/autopilot.lock" not in store.objects

    def test_lock_held_exits_zero_without_tick(self, capsys: pytest.CaptureFixture[str]) -> None:
        store = FakeStore()
        store.objects["locks/autopilot.lock"] = lock_body(
            "other", datetime.now(UTC) + timedelta(minutes=10)
        )
        ran: list[int] = []
        rc = cloud_tick.run([], store=store, tick_main=lambda a: ran.append(1) or 0)
        assert rc == 0
        assert ran == []
        assert "lock held" in capsys.readouterr().out

    def test_passes_now_and_dry_run(self) -> None:
        seen: list[list[str]] = []
        cloud_tick.run(
            ["--now", "2026-12-18T10:00:00", "--dry-run"],
            store=FakeStore(),
            tick_main=lambda a: seen.append(a) or 0,
        )
        assert seen == [["tick", "--no-captions", "--now", "2026-12-18T10:00:00", "--dry-run"]]

    def test_missing_bucket_is_an_error(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.delenv("DATA_BUCKET", raising=False)
        assert cloud_tick.run([]) == 2
        assert "DATA_BUCKET" in capsys.readouterr().err

    @pytest.mark.parametrize("preset", ["0", "", "false"])
    def test_free_only_is_forced(self, monkeypatch: pytest.MonkeyPatch, preset: str) -> None:
        monkeypatch.setenv("FPL_GEMINI_FREE_ONLY", preset)
        seen: list[str | None] = []

        def tick(argv: list[str]) -> int:
            seen.append(os.environ.get("FPL_GEMINI_FREE_ONLY"))
            return 0

        cloud_tick.run([], store=FakeStore(), tick_main=tick)
        assert seen == ["1"]

    def test_paid_key_removed_from_environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GEMINI_API_KEY", "paid-secret")
        seen: list[bool] = []

        def tick(argv: list[str]) -> int:
            seen.append("GEMINI_API_KEY" in os.environ)
            return 0

        cloud_tick.run([], store=FakeStore(), tick_main=tick)
        assert seen == [False]
        assert "GEMINI_API_KEY" not in os.environ

    def test_lock_lost_mid_run_skips_push_and_exits_3(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        store = FakeStore()

        def tick(argv: list[str]) -> int:
            Path("data/ingest_state").mkdir(parents=True, exist_ok=True)
            Path("data/ingest_state/ledger.json").write_text("mine")
            # someone else takes the lock while we run
            store.objects["locks/autopilot.lock"] = lock_body("thief", T0 + timedelta(days=1))
            return 0

        rc = cloud_tick.run([], store=store, tick_main=tick)
        assert rc == 3
        assert "ingest_state/ledger.json" not in store.objects
        assert "locks/autopilot.lock" in store.objects  # the thief's lock is left alone
        assert "LOCK LOST" in capsys.readouterr().err

    def test_heartbeat_renews_and_stops(self) -> None:
        store = FakeStore()
        clock = {"t": T0}
        lock = S3Lock(store, holder="me", now=lambda: clock["t"])
        expiries: list[datetime] = []

        def tick(argv: list[str]) -> int:
            first = LockPayload.model_validate_json(store.objects["locks/autopilot.lock"])
            clock["t"] = T0 + timedelta(minutes=10)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                cur = LockPayload.model_validate_json(store.objects["locks/autopilot.lock"])
                if cur.expires_at > first.expires_at:
                    expiries.append(cur.expires_at)
                    break
                time.sleep(0.005)
            return 0

        before = threading.active_count()
        assert (
            cloud_tick.run([], store=store, tick_main=tick, lock=lock, heartbeat_interval=0.01) == 0
        )
        assert expiries, "heartbeat never renewed the lock"
        assert threading.active_count() <= before  # heartbeat thread joined
        assert "locks/autopilot.lock" not in store.objects

    def test_heartbeat_survives_transient_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        store = FakeStore()
        lock = S3Lock(store, holder="me", now=lambda: T0)
        calls = {"n": 0}
        real_renew = lock.renew

        def flaky() -> bool:
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionError("blip")
            return real_renew()

        monkeypatch.setattr(lock, "renew", flaky)
        lock.acquire()
        stop = threading.Event()
        beat = threading.Thread(target=cloud_tick._heartbeat, args=(lock, stop, 0.005), daemon=True)
        beat.start()
        deadline = time.monotonic() + 3
        while calls["n"] < 3 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert beat.is_alive()
        assert not lock.lost
        assert calls["n"] >= 3
        stop.set()
        beat.join(timeout=2)
        assert not beat.is_alive()

    def test_final_proof_retries_transient_then_pushes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = FakeStore()
        lock = S3Lock(store, holder="me", now=lambda: T0)
        real_renew = lock.renew
        fails = {"n": 2}

        def flaky() -> bool:
            if fails["n"] > 0:
                fails["n"] -= 1
                raise ConnectionError("blip")
            return real_renew()

        monkeypatch.setattr(lock, "renew", flaky)
        sleeps: list[float] = []

        def tick(argv: list[str]) -> int:
            Path("data/ingest_state").mkdir(parents=True, exist_ok=True)
            Path("data/ingest_state/ledger.json").write_text("L")
            return 0

        rc = cloud_tick.run(
            [],
            store=store,
            tick_main=tick,
            lock=lock,
            heartbeat_interval=999,
            retry_sleep=sleeps.append,
        )
        assert rc == 0
        assert store.objects["ingest_state/ledger.json"] == b"L"
        assert len(sleeps) == 2

    def test_lost_lock_still_pushes_transcripts_but_not_ledger(self) -> None:
        store = FakeStore()

        def tick(argv: list[str]) -> int:
            for d in ("data/ingest_state", "data/transcripts"):
                Path(d).mkdir(parents=True, exist_ok=True)
            Path("data/ingest_state/ledger.json").write_text("L")
            Path("data/transcripts/v1.json").write_text("T")
            store.objects["locks/autopilot.lock"] = lock_body("thief", T0 + timedelta(days=1))
            return 0

        assert cloud_tick.run([], store=store, tick_main=tick) == 3
        assert store.objects["transcripts/v1.json"] == b"T"
        assert "ingest_state/ledger.json" not in store.objects

    def test_tick_raises_and_lock_lost_reports_both(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        store = FakeStore()

        def tick(argv: list[str]) -> int:
            store.objects["locks/autopilot.lock"] = lock_body("thief", T0 + timedelta(days=1))
            raise RuntimeError("tick boom")

        with pytest.raises(RuntimeError, match="tick boom"):
            cloud_tick.run([], store=store, tick_main=tick)
        assert "LOCK LOST" in capsys.readouterr().err

    def test_sync_error_after_failed_tick_does_not_hide_tick_exception(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken_push(*a: object, **k: object) -> None:
            raise OSError("s3 down")

        monkeypatch.setattr(cloud_tick, "push_all", broken_push)

        def tick(argv: list[str]) -> int:
            raise RuntimeError("tick boom")

        with pytest.raises(RuntimeError, match="tick boom"):
            cloud_tick.run([], store=FakeStore(), tick_main=tick)

    def test_sync_error_after_good_tick_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def broken_push(*a: object, **k: object) -> None:
            raise OSError("s3 down")

        monkeypatch.setattr(cloud_tick, "push_all", broken_push)
        with pytest.raises(OSError, match="s3 down"):
            cloud_tick.run([], store=FakeStore(), tick_main=lambda a: 0)

    def test_dotenv_cannot_reintroduce_paid_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from fpl_oracle.ingest import gemini_transcripts as g
        from fpl_oracle.ingest import harvest as h

        monkeypatch.setenv("GEMINI_API_KEY", "paid-secret")

        def fake_dotenv() -> None:  # a .env that puts the paid key back
            os.environ["GEMINI_API_KEY"] = "paid-secret"

        monkeypatch.setattr(g, "load_dotenv", fake_dotenv)
        outcomes: list[str] = []

        def tick(argv: list[str]) -> int:
            fake_dotenv()  # re-added after run() popped it
            for slot_env in ("GEMINI_API_KEY",):
                try:
                    g._client(slot_env)
                except RuntimeError as e:
                    outcomes.append(str(e))
            with pytest.raises(ValueError, match="free-only"):
                h.slot_key_env("gemini-3.5-flash")
            assert h.slot_key_env("gemini-3.5-flash@free") == "GEMINI_API_KEY_FREE"
            return 0

        cloud_tick.run([], store=FakeStore(), tick_main=tick)
        assert outcomes
        assert "refusing" in outcomes[0]

    def test_release_error_does_not_change_exit_code(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        store = FakeStore()
        lock = S3Lock(store, holder="me")

        def boom() -> None:
            raise ConnectionError("s3 gone")

        monkeypatch.setattr(lock, "release", boom)
        assert cloud_tick.run([], store=store, tick_main=lambda a: 0, lock=lock) == 0
        assert "lock release failed" in capsys.readouterr().err

    def test_release_error_after_failed_tick_keeps_tick_exception(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = FakeStore()
        lock = S3Lock(store, holder="me")

        def boom() -> None:
            raise ConnectionError("s3 gone")

        monkeypatch.setattr(lock, "release", boom)

        def tick(argv: list[str]) -> int:
            raise RuntimeError("tick boom")

        with pytest.raises(RuntimeError, match="tick boom"):
            cloud_tick.run([], store=store, tick_main=tick, lock=lock)

    def test_push_order_transcripts_first(self) -> None:
        store = FakeStore()

        def tick(argv: list[str]) -> int:
            for d in ("data/ingest_state", "data/transcripts"):
                Path(d).mkdir(parents=True, exist_ok=True)
            Path("data/ingest_state/ledger.json").write_text("L")
            Path("data/transcripts/v1.json").write_text("T")
            return 0

        cloud_tick.run([], store=store, tick_main=tick)
        pushed = [k for k in store.puts if not k.startswith("locks/")]
        assert pushed == ["transcripts/v1.json", "ingest_state/ledger.json"]

    def test_free_only_end_to_end_never_uses_paid_slot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from fpl_oracle.ingest import harvest as h
        from fpl_oracle.ingest.autopilot import AutopilotConfig, tick
        from tests.test_autopilot_tick import DEADLINES, D, hrs, simple_world
        from tests.test_ingest_harvest import FakeCaptions, FakeGemini, err429_daily

        monkeypatch.setattr("fpl_oracle.ingest.harvest.load_dotenv", lambda: None)
        monkeypatch.setattr("fpl_oracle.ingest.gemini_transcripts.load_dotenv", lambda: None)
        monkeypatch.setenv("GEMINI_API_KEY", "paid-secret")
        monkeypatch.setenv("GEMINI_API_KEY_FREE", "free-secret")
        registry, uploads = simple_world(3)
        gemini = FakeGemini(scripts={"v0": [err429_daily()]})
        results: list[object] = []

        def run_real_tick(argv: list[str]) -> int:
            config = AutopilotConfig(
                harvest=h.HarvestConfig(
                    gemini_daily_limits=h.default_gemini_limits(),
                    state_dir=tmp_path / "state",
                    transcript_dir=tmp_path / "tr",
                )
            )
            results.append(h.default_gemini_limits())
            tick(
                clock=lambda: D - hrs(40),
                deadlines=DEADLINES,
                registry=registry,
                uploads=uploads,
                config=config,
                captions_enabled=False,
                gemini_reader=gemini,
                caption_reader=FakeCaptions(),
                sleep=lambda _s: None,
            )
            return 0

        cloud_tick.run([], store=FakeStore(), tick_main=run_real_tick)
        assert results == [{"gemini-3.5-flash@free": 18}]
        assert gemini.calls
        assert all(model.endswith("@free") for _v, model in gemini.calls)
        # the daily 429 on the free slot ended Gemini for the day: no hand-over to paid
        assert len(gemini.calls) == 1


class TestS3ObjectStore:
    def _store(self):
        import boto3
        from botocore.stub import Stubber

        client = boto3.client(
            "s3",
            region_name="us-east-1",
            aws_access_key_id="x",
            aws_secret_access_key="y",
        )
        return S3ObjectStore("bkt", client=client), Stubber(client)

    @pytest.mark.parametrize(
        ("code", "status"), [("PreconditionFailed", 412), ("ConditionalRequestConflict", 409)]
    )
    def test_put_conditional_failures_map(self, code: str, status: int) -> None:
        store, stub = self._store()
        stub.add_client_error("put_object", service_error_code=code, http_status_code=status)
        with stub, pytest.raises(PreconditionFailedError):
            store.put("k", b"x", if_none_match=True)

    def test_delete_precondition_maps(self) -> None:
        store, stub = self._store()
        stub.add_client_error(
            "delete_object", service_error_code="PreconditionFailed", http_status_code=412
        )
        with stub, pytest.raises(PreconditionFailedError):
            store.delete("k", if_match="abc")

    def test_other_errors_propagate(self) -> None:
        from botocore.exceptions import ClientError

        store, stub = self._store()
        stub.add_client_error("put_object", service_error_code="AccessDenied", http_status_code=403)
        with stub, pytest.raises(ClientError):
            store.put("k", b"x")

    @pytest.mark.parametrize("code", ["NoSuchKey", "NotFound"])
    def test_conditional_put_404_maps_to_precondition(self, code: str) -> None:
        store, stub = self._store()
        stub.add_client_error("put_object", service_error_code=code, http_status_code=404)
        with stub, pytest.raises(PreconditionFailedError):
            store.put("k", b"x", if_match="abc")

    def test_conditional_delete_404_maps_to_precondition(self) -> None:
        store, stub = self._store()
        stub.add_client_error("delete_object", service_error_code="NoSuchKey", http_status_code=404)
        with stub, pytest.raises(PreconditionFailedError):
            store.delete("k", if_match="abc")

    def test_unconditional_delete_404_is_not_a_precondition(self) -> None:
        from botocore.exceptions import ClientError

        store, stub = self._store()
        stub.add_client_error("delete_object", service_error_code="NoSuchKey", http_status_code=404)
        with stub, pytest.raises(ClientError):
            store.delete("k")

    def test_get_missing_returns_none(self) -> None:
        store, stub = self._store()
        stub.add_client_error("get_object", service_error_code="NoSuchKey", http_status_code=404)
        with stub:
            assert store.get("k") is None
