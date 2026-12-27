"""Laptop-side tools for the cloud autopilot's S3 state.

    uv run python -m fpl_oracle.ingest.cloud_state [--bucket NAME] <cmd>

    seed [--dry-run] [--force]   one-time upload of local state to an EMPTY bucket
    pull [--force]               download cloud state (S3 lock; refuses to clobber local-only rows)
    push [--force]               manual upload (S3 lock; refuses if the cloud moved since your pull)
    topup [--dry-run] [--force]  lock, pull, laptop tick (paid slot allowed), push, release
    report [--since-hours 24]    daily check: what the cloud discovered and harvested
    export-ledger --csv PATH [--force]   full ledger to CSV for creator-timing analysis
    outputs [--dry-run] [--prefer local|s3]   two-way sync of extractions and runs

The bucket comes from `--bucket` or the DATA_BUCKET environment variable; there
is no built-in default. Spec: docs/autopilot-spec.md, "Daily check from the laptop".
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, ValidationError
from rich.console import Console
from rich.table import Table

from fpl_oracle.ingest.autopilot_budget import is_quota_wait, is_reserve_hold
from fpl_oracle.ingest.cloud_sync import (
    DEFAULT_EXCLUDE,
    ETAGS_FILE,
    LAST_TICK_FILE,
    SYNC_PAIRS,
    LastTick,
    LockHeldError,
    LockUnavailableError,
    ObjectStore,
    S3Lock,
    S3ObjectStore,
    SyncCounts,
    _atomic_write_bytes,
    _excluded,
    pull,
    push,
    write_last_tick,
)
from fpl_oracle.ingest.cloud_tick import (
    LOST_LOCK_EXIT,
    _heartbeat,
    _prove_lock,
    tick_stats,
)
from fpl_oracle.ingest.discovery import SHORT_MARK
from fpl_oracle.ingest.harvest import (
    FREE_SLOT_LIMIT,
    FREE_SLOT_MODELS,
    FREE_SLOT_SUFFIX,
    GeminiUsageFile,
    ModelUsage,
    quota_day,
)
from fpl_oracle.ingest.ledger import GameweekDeadline, Ledger, LedgerRow
from fpl_oracle.ingest.output_sync import (
    DEFAULT_BACKUP_DIR,
    DEFAULT_RECORD_PATH,
    OUTPUT_PAIRS,
    Side,
    sync_outputs,
)
from fpl_oracle.ingest.status import WAITING_STATUSES

BUCKET_ENV_VAR = "DATA_BUCKET"
STATE_PREFIX = "ingest_state/"
LEDGER_KEY = "ingest_state/ledger.json"
LAST_TICK_KEY = STATE_PREFIX + LAST_TICK_FILE
STALE_TICK_HOURS = 3.0
USAGE_KEY = "ingest_state/gemini_usage.json"

SyncPairs = Sequence[tuple[str, Path]]

CSV_COLUMNS = (
    "video_id",
    "creator_id",
    "title",
    "published_at",
    "first_seen_at",
    "duration_s",
    "gameweek",
    "kind",
    "status",
    "source",
    "last_error",
    "hours_before_deadline",
)


class StateError(RuntimeError):
    """A user-facing refusal (printed, exit 1)."""


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _remote_ledger(store: ObjectStore) -> Ledger | None:
    obj = store.get(LEDGER_KEY)
    if obj is None:
        return None
    try:
        return Ledger.model_validate_json(obj.body)
    except (ValidationError, ValueError) as e:
        raise StateError(f"the remote ledger is unreadable ({type(e).__name__})") from e


def _local_ledger(pairs: SyncPairs) -> Ledger | None:
    path = _state_dir(pairs) / "ledger.json"
    if not path.exists():
        return None
    try:
        return Ledger.model_validate_json(path.read_text())
    except (ValidationError, ValueError, OSError) as e:
        raise StateError(f"the local ledger {path} is unreadable ({type(e).__name__})") from e


def _state_dir(pairs: SyncPairs) -> Path:
    return next(local for prefix, local in pairs if prefix == STATE_PREFIX)


def _local_files(local_dir: Path) -> list[Path]:
    if not local_dir.is_dir():
        return []
    return sorted(
        p for p in local_dir.rglob("*") if p.is_file() and not _excluded(p.name, DEFAULT_EXCLUDE)
    )


def _mb(n: int) -> float:
    return n / 1_000_000


def _ids_note(label: str, ids: set[str]) -> str:
    sample = ", ".join(sorted(ids)[:10]) + (" ..." if len(ids) > 10 else "")
    return f"{label}: {len(ids)} video id(s): {sample}"


def _acquire(lock: S3Lock, what: str) -> None:
    try:
        lock.acquire()
    except LockUnavailableError as e:
        raise StateError(f"{what}: cannot take the S3 lock and nobody holds it ({e})") from e
    except LockHeldError as e:
        raise StateError(
            f"{what}: the S3 lock is held (a cloud tick or another top-up is running): {e}. "
            "Wait a few minutes and retry."
        ) from e


def _release(lock: S3Lock) -> None:
    try:
        lock.release()
    except Exception as e:  # noqa: BLE001 - the TTL clears the lock anyway
        print(f"cloud_state: lock release failed ({e!r}); TTL will expire it", file=sys.stderr)


# ---- gemini_usage.json: merge, never copy over ---------------------------


def merge_usage(a: GeminiUsageFile, b: GeminiUsageFile) -> GeminiUsageFile:
    """Counters never go backwards: max count per (model/slot, day), union of the
    exhausted and key-failed day markers, the later cooldown."""
    out = GeminiUsageFile()
    for name in sorted(set(a.models) | set(b.models)):
        ma, mb = a.models.get(name, ModelUsage()), b.models.get(name, ModelUsage())
        days = set(ma.requests) | set(mb.requests)
        out.models[name] = ModelUsage(
            requests={d: max(ma.requests.get(d, 0), mb.requests.get(d, 0)) for d in sorted(days)},
            exhausted_days=sorted(set(ma.exhausted_days) | set(mb.exhausted_days)),
            key_failed_days=sorted(set(ma.key_failed_days) | set(mb.key_failed_days)),
            cooldown_until=max(
                (t for t in (ma.cooldown_until, mb.cooldown_until) if t is not None),
                default=None,
            ),
        )
    return out


def _parse_usage(raw: bytes | None, what: str) -> GeminiUsageFile:
    if raw is None:
        return GeminiUsageFile()
    try:
        return GeminiUsageFile.model_validate_json(raw)
    except (ValidationError, ValueError) as e:
        raise StateError(f"the {what} usage file is unreadable ({type(e).__name__})") from e


def _read_local_usage(pairs: SyncPairs) -> bytes | None:
    path = _state_dir(pairs) / "gemini_usage.json"
    return path.read_bytes() if path.exists() else None


def _write_merged_usage(pairs: SyncPairs, other: bytes | None, what: str) -> None:
    """Merge `other` (raw usage JSON) with the local file and write the result locally."""
    if other is None:
        return
    merged = merge_usage(_parse_usage(_read_local_usage(pairs), "local"), _parse_usage(other, what))
    _atomic_write_bytes(
        _state_dir(pairs) / "gemini_usage.json", merged.model_dump_json(indent=2).encode()
    )


# ---- remote etag guard -----------------------------------------------------


def _remote_etags(store: ObjectStore) -> dict[str, str]:
    return {
        o.key: o.etag
        for o in store.list_objects(STATE_PREFIX)
        if not _excluded(Path(o.key).name, DEFAULT_EXCLUDE)
    }


_LOCAL_TRACKED = ("ledger.json", "gemini_usage.json")
_STATUS_RANK = {"new": 0, "pending": 1, "needs_captions": 2, "ok": 3}


def _md5_or_none(path: Path) -> str | None:
    if not path.exists():
        return None
    return hashlib.md5(path.read_bytes(), usedforsecurity=False).hexdigest()


def _load_record(pairs: SyncPairs) -> dict[str, dict[str, str | None]] | None:
    path = _state_dir(pairs) / ETAGS_FILE
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
        return {"etags": dict(data["etags"]), "local": dict(data["local"])}
    except (ValueError, OSError, KeyError, TypeError):
        return None


def _record_etags(store: ObjectStore, pairs: SyncPairs) -> None:
    """Remember the cloud's ingest_state etags AND the md5 of our local ledger and
    usage file at the moment of a sync (pull, push, seed). Laptop-only; never synced."""
    d = _state_dir(pairs)
    d.mkdir(parents=True, exist_ok=True)
    record = {
        "etags": _remote_etags(store),
        "local": {name: _md5_or_none(d / name) for name in _LOCAL_TRACKED},
    }
    _atomic_write_bytes(d / ETAGS_FILE, json.dumps(record, sort_keys=True).encode())


def _etags_moved(store: ObjectStore, pairs: SyncPairs) -> str | None:
    """None when the cloud's ingest_state is exactly what the last pull saw,
    else a human reason."""
    record = _load_record(pairs)
    if record is None:
        return "no pull has been recorded on this laptop (nothing to compare against)"
    saved = record["etags"]
    now = _remote_etags(store)
    moved = sorted(k for k in set(saved) | set(now) if saved.get(k) != now.get(k))
    if not moved:
        return None
    return "the cloud changed since your last pull: " + ", ".join(moved[:8])


def _local_changed_since_sync(pairs: SyncPairs) -> bool:
    """True when the local ledger no longer matches what it was at the last sync
    (a harvest that was never pushed). Unknown (no record) counts as unchanged."""
    record = _load_record(pairs)
    if record is None:
        return False
    return _md5_or_none(_state_dir(pairs) / "ledger.json") != record["local"].get("ledger.json")


def _differing_rows(local: Ledger, remote: Ledger | None) -> int:
    base = remote.rows if remote else {}
    return sum(1 for vid, row in local.rows.items() if base.get(vid) != row)


def _is_final_skip(row: LedgerRow) -> bool:
    """A skip that a later scan will not undo (e.g. a kind we never harvest). A skip
    for being short is NOT final: discovery moves it back to `new` once a premiere
    or livestream reports its real length."""
    return row.status == "skipped" and row.last_error != SHORT_MARK


def _merge_rank(row: LedgerRow) -> int:
    if row.status == "skipped":  # only a short-video skip reaches here
        return -1
    return _STATUS_RANK[row.status]


def merge_ledgers(local: Ledger, remote: Ledger) -> Ledger:
    """Per video_id keep the most advanced row: ok > needs_captions > pending > new
    > short-video skip. A FINAL skip (kind not harvested) on either side stays
    skipped. Ties keep the remote row (the cloud's retry/backoff fields are the
    fresher ones). Rows on one side only are kept, so un-pushed laptop work and new
    cloud discoveries both survive."""
    merged: dict[str, LedgerRow] = {}
    for vid in set(local.rows) | set(remote.rows):
        lr, rr = local.rows.get(vid), remote.rows.get(vid)
        if lr is None or rr is None:
            only = lr if lr is not None else rr
            if only is not None:
                merged[vid] = only
        elif _is_final_skip(rr):
            merged[vid] = rr
        elif _is_final_skip(lr):
            merged[vid] = lr
        else:
            merged[vid] = lr if _merge_rank(lr) > _merge_rank(rr) else rr
    stamps = [t for t in (local.last_scan_at, remote.last_scan_at) if t is not None]
    updated = [t for t in (local.updated_at, remote.updated_at) if t is not None]
    return Ledger(
        rows=merged,
        last_scan_at=max(stamps) if stamps else None,
        updated_at=max(updated) if updated else None,
    )


def _push_locked(store: ObjectStore, pairs: SyncPairs, lock: S3Lock) -> SyncCounts:
    """Push in reverse pair order (transcripts first), renewing the lock before
    each prefix so a long upload cannot outlive the TTL. The local usage file is
    merged with the remote one first, so counters never go backwards."""
    remote_usage = store.get(USAGE_KEY)
    _write_merged_usage(pairs, remote_usage.body if remote_usage else None, "remote")
    total = SyncCounts()
    for prefix, local in reversed(pairs):
        if not lock.renew():
            raise StateError("the S3 lock was lost mid-upload; stopping (re-run when it is free)")
        total += push(store, local, prefix)
    return total


def _pull_core(
    store: ObjectStore, pairs: SyncPairs, *, force: bool, out: Console, merge: bool = False
) -> int:
    """Download both prefixes. The caller holds the S3 lock. 0 on success, 1 on a
    clobber refusal. With `merge` (topup) un-pushed local rows are merged into the
    pulled ledger (most advanced status per video) instead of refusing."""
    remote = _remote_ledger(store)
    local = _local_ledger(pairs)
    keep_local: Ledger | None = None
    if local is not None and not force:
        local_only = set(local.rows) - set(remote.rows if remote else {})
        changed = _local_changed_since_sync(pairs)
        if merge:
            # the normal daily case (local ledger is just the last sync's copy) needs
            # no merge: merging would resurrect stale rows over the cloud's fresher ones
            if local_only or changed:
                keep_local = local
        elif local_only or changed:
            n = _differing_rows(local, remote)
            out.print(
                "!!! pull REFUSED: the local ledger has un-pushed changes "
                f"({n} row(s) differ from the cloud, {len(local_only)} only local). "
                "Pulling would overwrite laptop work. !!!",
                style="bold red",
            )
            if local_only:
                out.print(_ids_note("local-only", local_only), style="red")
            out.print(
                "Run `topup` (it merges, keeping the most advanced status per video), "
                "or `push` first, or pass --force to overwrite anyway."
            )
            return 1
    local_usage = _read_local_usage(pairs)
    try:
        for prefix, local_dir in pairs:
            counts = pull(store, prefix, local_dir)
            out.print(f"{prefix}: {counts.transferred} downloaded, {counts.skipped} unchanged")
    finally:
        # ALWAYS merge un-pushed laptop work back in, even when a later prefix fails
        # mid-pull: the pre-pull copies live only in memory, and ingest_state/ (which
        # holds the ledger and the paid usage counters) is overwritten first.
        _write_merged_usage(pairs, local_usage, "local")  # keep any higher local counters
        if keep_local is not None:
            pulled = _local_ledger(pairs)
            if pulled is not None:
                merged = merge_ledgers(keep_local, pulled)
                n = _differing_rows(merged, pulled)
                if n:
                    out.print(f"merged {n} un-pushed local row(s) into the pulled ledger")
                _atomic_write_bytes(
                    _state_dir(pairs) / "ledger.json", merged.model_dump_json(indent=2).encode()
                )
            else:  # the cloud has no ledger: keep ours
                _atomic_write_bytes(
                    _state_dir(pairs) / "ledger.json", keep_local.model_dump_json(indent=2).encode()
                )
    _record_etags(store, pairs)
    return 0


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------


def cmd_seed(
    store: ObjectStore,
    pairs: SyncPairs,
    *,
    dry_run: bool,
    force: bool,
    out: Console,
    lock: S3Lock | None = None,
) -> int:
    def remote_counts() -> dict[str, int]:
        return {prefix: len(store.list_objects(prefix)) for prefix, _ in pairs}

    def refuse(counts: dict[str, int]) -> int:
        out.print(
            "seed: the bucket already has state under "
            + ", ".join(p for p, n in counts.items() if n)
            + "; refusing to overwrite. Use `pull` instead, or --force if you are sure.",
            style="bold red",
        )
        return 1

    counts = remote_counts()
    for prefix, local in pairs:
        files = _local_files(local)
        size = sum(p.stat().st_size for p in files)
        out.print(
            f"{prefix}: {len(files)} local file(s), {_mb(size):.2f} MB "
            f"(remote already has {counts[prefix]})"
        )
    if dry_run:
        out.print("dry run: nothing uploaded.")
        return 0
    if any(counts.values()) and not force:
        return refuse(counts)
    lock = lock or S3Lock(store)
    _acquire(lock, "seed")
    try:
        counts = remote_counts()  # re-check under the lock: a tick may have just pushed
        if any(counts.values()) and not force:
            return refuse(counts)
        pushed = _push_locked(store, pairs, lock)
        _record_etags(store, pairs)
    finally:
        _release(lock)
    out.print(f"seeded: {pushed.transferred} file(s) uploaded ({pushed.skipped} unchanged).")
    return 0


def cmd_pull(
    store: ObjectStore, pairs: SyncPairs, *, force: bool, out: Console, lock: S3Lock | None = None
) -> int:
    lock = lock or S3Lock(store)
    _acquire(lock, "pull")  # brief: two cloud writes cannot be mixed into one snapshot
    try:
        return _pull_core(store, pairs, force=force, out=out)
    finally:
        _release(lock)


def cmd_push(
    store: ObjectStore,
    pairs: SyncPairs,
    *,
    force: bool,
    out: Console,
    lock: S3Lock | None = None,
) -> int:
    lock = lock or S3Lock(store)
    _acquire(lock, "push")
    try:
        local = _local_ledger(pairs)
        remote = _remote_ledger(store)
        if not force and remote is not None:
            remote_only = set(remote.rows) - set(local.rows if local else {})
            if remote_only:
                out.print(
                    "!!! push REFUSED: the cloud ledger has rows this laptop lacks "
                    "(your copy is stale). Pushing would hide newer cloud state. !!!",
                    style="bold red",
                )
                out.print(_ids_note("remote-only", remote_only), style="red")
                out.print("Run `pull` first, or pass --force to push anyway.")
                return 1
            moved = _etags_moved(store, pairs)
            if moved is not None:
                out.print(
                    f"!!! push REFUSED: {moved}. Pushing would overwrite newer cloud state "
                    "(same video ids can carry different status or counters). !!!",
                    style="bold red",
                )
                out.print("Run `pull` first (or use `topup`), or pass --force.")
                return 1
        pushed = _push_locked(store, pairs, lock)
        _record_etags(store, pairs)
    finally:
        _release(lock)
    out.print(f"pushed: {pushed.transferred} file(s) uploaded ({pushed.skipped} unchanged).")
    return 0


def cmd_topup(
    store: ObjectStore,
    pairs: SyncPairs,
    *,
    dry_run: bool,
    force: bool,
    out: Console,
    tick_main: Callable[[list[str]], int] | None = None,
    result_provider: Callable[[], object | None] | None = None,
    lock: S3Lock | None = None,
    heartbeat_interval: float | None = None,
    retry_sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Hold the S3 lock for the WHOLE run (a cloud tick meanwhile sees it and
    exits 0): pull, laptop tick (paid slot allowed), push, release."""
    if tick_main is None:
        from fpl_oracle.ingest import autopilot
        from fpl_oracle.ingest.autopilot import main as tick_main

        autopilot.LAST_RESULT = None
        result_provider = result_provider or (lambda: autopilot.LAST_RESULT)
    lock = lock or S3Lock(store)
    _acquire(lock, "topup")
    interval = (
        heartbeat_interval if heartbeat_interval is not None else lock.ttl.total_seconds() / 6
    )
    stop = threading.Event()
    beat = threading.Thread(target=_heartbeat, args=(lock, stop, interval), daemon=True)
    rc = 0
    lost = False
    try:
        if _pull_core(store, pairs, force=force, out=out, merge=True) != 0:
            return 1
        beat.start()
        tick_argv = ["tick", "--no-captions"] + (["--dry-run"] if dry_run else [])
        tick_failed = False
        try:
            rc = tick_main(tick_argv)
        except BaseException:
            tick_failed = True
            raise
        finally:
            stop.set()
            beat.join(timeout=5)
            try:
                held = _prove_lock(lock, retry_sleep)
                lost = not held
                if lost:
                    out.print(
                        "topup: LOCK LOST during the tick; ingest_state NOT pushed", style="red"
                    )
                if not dry_run:
                    _, requests, harvested = tick_stats(
                        result_provider() if result_provider else None
                    )
                    write_last_tick(
                        "error" if tick_failed else "laptop_topup",
                        1 if tick_failed else rc,
                        requests_used=requests,
                        rows_harvested=harvested,
                        state_dir=_state_dir(pairs),
                    )
                    pushed = _push_partial(store, pairs, lock, include_state=held)
                    out.print(f"topup: pushed {pushed.transferred} file(s)")
            except Exception as e:
                if not tick_failed:
                    raise
                print(f"topup: sync after the failed tick also failed ({e!r})", file=sys.stderr)
    finally:
        _release(lock)
    return LOST_LOCK_EXIT if lost else rc


def _push_partial(
    store: ObjectStore, pairs: SyncPairs, lock: S3Lock, *, include_state: bool
) -> SyncCounts:
    """Like `_push_locked`, but without ingest_state/ when the lock was lost
    (transcripts are additive and keyed by video, so they are always safe)."""
    if include_state:
        counts = _push_locked(store, pairs, lock)
        _record_etags(store, pairs)
        return counts
    total = SyncCounts()
    for prefix, local in reversed(pairs):
        if prefix != STATE_PREFIX:
            total += push(store, local, prefix)
    return total


class CreatorKindRow(BaseModel):
    creator_id: str
    kind: str
    discovered: int = 0
    ok: int = 0
    waiting: int = 0
    skipped: int = 0


class WaitingCount(BaseModel):
    creator_id: str
    target_gw: int = 0
    all_gws: int = 0


class DailyReport(BaseModel):
    generated_at: datetime
    since_hours: float
    rows: list[CreatorKindRow]
    discovered: int
    ok: int
    waiting: int
    quota_waiting: int  # subset of waiting: held back by Gemini quota
    reserve_waiting: int  # subset of waiting: held for the final-window reserve
    needs_captions: int  # subset of waiting
    free_used_today: int
    free_limit: int
    free_exhausted: bool
    last_tick: LastTick | None
    target_gameweek: int | None
    waiting_target_gw: int
    waiting_all_gws: int
    waiting_by_creator: list[WaitingCount]


def build_report(
    ledger: Ledger,
    usage: GeminiUsageFile,
    *,
    now: datetime,
    since_hours: float,
    last_tick: LastTick | None = None,
    target_gameweek: int | None = None,
) -> DailyReport:
    cutoff = now - timedelta(hours=since_hours)
    cells: dict[tuple[str, str], CreatorKindRow] = {}
    quota = reserve = captions = 0
    for r in ledger.rows.values():
        if r.first_seen_at < cutoff:
            continue
        cell = cells.setdefault(
            (r.creator_id, r.kind), CreatorKindRow(creator_id=r.creator_id, kind=r.kind)
        )
        cell.discovered += 1
        if r.status == "ok":
            cell.ok += 1
        elif r.status == "skipped":
            cell.skipped += 1
        else:
            cell.waiting += 1
            if r.status == "needs_captions":
                captions += 1
            elif is_reserve_hold(r):
                reserve += 1
            elif is_quota_wait(r):
                quota += 1
    # Still waiting regardless of when it was discovered.
    by_creator: dict[str, WaitingCount] = {}
    for r in ledger.rows.values():
        if r.status not in WAITING_STATUSES:
            continue
        wc = by_creator.setdefault(r.creator_id, WaitingCount(creator_id=r.creator_id))
        wc.all_gws += 1
        if target_gameweek is not None and r.gameweek == target_gameweek:
            wc.target_gw += 1
    day = quota_day(now)
    free_slots = [m for m in usage.models if m.endswith(FREE_SLOT_SUFFIX)]
    rows = sorted(cells.values(), key=lambda c: (c.creator_id, c.kind))
    counts = sorted(by_creator.values(), key=lambda c: c.creator_id)
    return DailyReport(
        generated_at=now,
        since_hours=since_hours,
        rows=rows,
        discovered=sum(c.discovered for c in rows),
        ok=sum(c.ok for c in rows),
        waiting=sum(c.waiting for c in rows),
        quota_waiting=quota,
        reserve_waiting=reserve,
        needs_captions=captions,
        free_used_today=sum(usage.used(m, day) for m in free_slots),
        free_limit=FREE_SLOT_LIMIT * len(FREE_SLOT_MODELS),
        free_exhausted=all(
            usage.is_exhausted(f"{m}{FREE_SLOT_SUFFIX}", day) for m in FREE_SLOT_MODELS
        ),
        last_tick=last_tick,
        target_gameweek=target_gameweek,
        waiting_target_gw=sum(c.target_gw for c in counts),
        waiting_all_gws=sum(c.all_gws for c in counts),
        waiting_by_creator=counts,
    )


def _target_gameweek(
    deadlines_loader: Callable[[], list[GameweekDeadline]], now: datetime
) -> int | None:
    from fpl_oracle.ingest.cadence import next_gameweek

    try:
        nxt = next_gameweek(deadlines_loader(), now)
    except Exception:  # noqa: BLE001 - the target gameweek is a nicety
        return None
    return None if nxt is None else nxt.gameweek


def cmd_report(
    store: ObjectStore,
    *,
    since_hours: float,
    out: Console,
    now: datetime,
    deadlines_loader: Callable[[], list[GameweekDeadline]] | None = None,
) -> int:
    ledger = _remote_ledger(store)
    if ledger is None:
        out.print("report: no ledger in the bucket yet (has the first tick run? seeded?)")
        return 1
    usage_obj = store.get(USAGE_KEY)
    usage = _parse_usage(usage_obj.body if usage_obj else None, "remote")
    tick_obj = store.get(LAST_TICK_KEY)
    last_tick: LastTick | None = None
    if tick_obj is not None:
        try:
            last_tick = LastTick.model_validate_json(tick_obj.body)
        except (ValidationError, ValueError):
            last_tick = None
    target = _target_gameweek(deadlines_loader, now) if deadlines_loader else None
    rep = build_report(
        ledger, usage, now=now, since_hours=since_hours, last_tick=last_tick, target_gameweek=target
    )
    table = Table(title=f"Cloud autopilot: videos discovered in the last {since_hours:g} h")
    for col in ("Creator", "Kind", "Discovered", "Harvested ok", "Waiting", "Skipped"):
        table.add_column(col)
    for c in rep.rows:
        table.add_row(
            c.creator_id, c.kind, str(c.discovered), str(c.ok), str(c.waiting), str(c.skipped)
        )
    out.print(table)
    out.print(
        f"Total: {rep.discovered} discovered, {rep.ok} harvested ok, {rep.waiting} waiting "
        f"({rep.quota_waiting} for quota, {rep.reserve_waiting} held for the final-window "
        f"reserve, {rep.needs_captions} need captions)."
    )
    gw = f"GW{rep.target_gameweek}" if rep.target_gameweek is not None else "target GW unknown"
    out.print(
        f"STILL WAITING: {rep.waiting_target_gw} for {gw}; {rep.waiting_all_gws} across all "
        "gameweeks (any discovery date)."
    )
    if rep.waiting_by_creator:
        wt = Table(title="Still waiting per creator")
        for col in ("Creator", f"{gw}", "All gameweeks"):
            wt.add_column(col)
        for c in rep.waiting_by_creator:
            wt.add_row(c.creator_id, str(c.target_gw), str(c.all_gws))
        out.print(wt)
    exhausted = " (daily 429 hit)" if rep.free_exhausted else ""
    out.print(
        f"Gemini free requests used today: {rep.free_used_today} of {rep.free_limit}{exhausted}."
    )
    lt = rep.last_tick
    if lt is None:
        out.print("Last tick: UNKNOWN (no last_tick.json in the bucket)", style="bold red")
    else:
        age = (now - lt.at).total_seconds() / 3600
        out.print(
            f"Last tick: {lt.at.isoformat(timespec='minutes')} ({age:.1f} h ago), "
            f"outcome {lt.outcome}, exit {lt.exit_code}, {lt.requests_used} request(s), "
            f"{lt.rows_harvested} harvested"
        )
        if age > STALE_TICK_HOURS:
            out.print(
                f"!!! WARNING: the last tick is older than {STALE_TICK_HOURS:g} h; "
                "is the schedule running? !!!",
                style="bold red",
            )
    return 0


def hours_before_deadline(row: LedgerRow, deadlines: Sequence[GameweekDeadline]) -> float | None:
    if row.gameweek is None:
        return None
    deadline = next((d.deadline for d in deadlines if d.gameweek == row.gameweek), None)
    if deadline is None:
        return None
    return (deadline - row.published_at).total_seconds() / 3600


_FORMULA_LEADS = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(text: str) -> str:
    """Neutralise spreadsheet formula injection: a leading = + - @ tab or CR
    gets a single quote prefix."""
    return "'" + text if text.startswith(_FORMULA_LEADS) else text


def write_ledger_csv(
    ledger: Ledger, path: Path, deadlines: Sequence[GameweekDeadline], *, force: bool
) -> int:
    if path.exists() and not force:
        raise StateError(f"{path} already exists; pass --force to overwrite")
    rows = sorted(ledger.rows.values(), key=lambda r: (r.published_at, r.video_id))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_COLUMNS)
        for r in rows:
            hours = hours_before_deadline(r, deadlines)
            writer.writerow(
                [
                    r.video_id,  # an id, not free text: kept verbatim for joins
                    csv_safe(r.creator_id),
                    csv_safe(r.title),
                    r.published_at.isoformat(),
                    r.first_seen_at.isoformat(),
                    "" if r.duration_s is None else r.duration_s,
                    "" if r.gameweek is None else r.gameweek,
                    r.kind,
                    r.status,
                    csv_safe(r.source or ""),
                    csv_safe(r.last_error or ""),
                    "" if hours is None else f"{hours:.2f}",
                ]
            )
    return len(rows)


def _live_deadlines() -> list[GameweekDeadline]:
    from fpl_oracle.fpl.client import get_bootstrap_static
    from fpl_oracle.ingest.ledger import deadlines_from_events

    return deadlines_from_events(get_bootstrap_static()["events"])


def cmd_export(
    store: ObjectStore,
    *,
    path: Path,
    force: bool,
    out: Console,
    deadlines_loader: Callable[[], list[GameweekDeadline]] = _live_deadlines,
) -> int:
    ledger = _remote_ledger(store)
    if ledger is None:
        out.print("export-ledger: no ledger in the bucket yet.")
        return 1
    if path.exists() and not force:
        raise StateError(f"{path} already exists; pass --force to overwrite")
    try:
        deadlines = deadlines_loader()
    except Exception as e:  # noqa: BLE001 - deadlines are optional; the CSV is still useful
        out.print(f"export-ledger: deadlines unavailable ({type(e).__name__}); leaving hours blank")
        deadlines = []
    n = write_ledger_csv(ledger, path, deadlines, force=force)
    out.print(f"wrote {n} row(s) to {path}")
    return 0


def cmd_outputs(
    store: ObjectStore,
    pairs: SyncPairs,
    *,
    dry_run: bool,
    prefer: Side | None,
    out: Console,
    data_dir: Path | None = None,
) -> int:
    """0 when both sides are level, 1 when some files need a decision or a re-run."""
    backup_dir = data_dir / DEFAULT_BACKUP_DIR.name if data_dir else DEFAULT_BACKUP_DIR
    result = sync_outputs(
        store,
        pairs,
        record_path=data_dir / DEFAULT_RECORD_PATH.name if data_dir else DEFAULT_RECORD_PATH,
        backup_dir=backup_dir,
        prefer=prefer,
        dry_run=dry_run,
    )
    out.print(
        f"outputs{' (dry run)' if dry_run else ''}: {len(result.uploaded)} up, "
        f"{len(result.downloaded)} down, {result.unchanged} unchanged"
    )
    if result.latest_run:
        out.print(f"latest run is now {result.latest_run}")
    if result.replaced:
        out.print(f"{len(result.replaced)} replaced local file(s) kept in {backup_dir}/")
    if result.conflicts:
        out.print(
            f"!!! {len(result.conflicts)} file(s) changed on BOTH sides; left alone: "
            f"{', '.join(result.conflicts)}. To settle all of them, re-run with --prefer local "
            "(keep this machine's copies) or --prefer s3 (keep the bucket's). !!!",
            style="bold red",
        )
    if result.raced:
        out.print(
            f"{len(result.raced)} file(s) changed during the sync; run it again.",
            style="red",
        )
    return 0 if result.ok else 1


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Laptop tools for the cloud autopilot state")
    parser.add_argument(
        "--bucket", default=None, help=f"S3 bucket (default: ${BUCKET_ENV_VAR}; no built-in value)"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    seed = sub.add_parser("seed", help="one-time upload of local state to an empty bucket")
    seed.add_argument("--dry-run", action="store_true")
    seed.add_argument("--force", action="store_true")
    pl = sub.add_parser("pull", help="download cloud state to data/")
    pl.add_argument("--force", action="store_true")
    ps = sub.add_parser("push", help="manual upload of local state")
    ps.add_argument("--force", action="store_true")
    top = sub.add_parser("topup", help="lock, pull, laptop tick (paid allowed), push, release")
    top.add_argument("--dry-run", action="store_true", help="pull and plan only; no spend, no push")
    top.add_argument("--force", action="store_true", help="pull over local-only rows")
    rep = sub.add_parser("report", help="daily check of what the cloud did")
    rep.add_argument("--since-hours", type=float, default=24.0)
    exp = sub.add_parser("export-ledger", help="dump the full ledger to CSV")
    exp.add_argument("--csv", required=True, type=Path)
    exp.add_argument("--force", action="store_true")
    outs = sub.add_parser("outputs", help="two-way sync of data/extractions and data/runs")
    outs.add_argument("--dry-run", action="store_true")
    outs.add_argument(
        "--prefer",
        choices=("local", "s3"),
        default=None,
        help="for EVERY file changed on both sides, keep this machine's copy (local) or the "
        "bucket's (s3); default: report and leave both",
    )
    return parser


def run(
    argv: Sequence[str] | None = None,
    *,
    store: ObjectStore | None = None,
    pairs: SyncPairs = SYNC_PAIRS,
    console: Console | None = None,
    now: datetime | None = None,
    deadlines_loader: Callable[[], list[GameweekDeadline]] = _live_deadlines,
    tick_main: Callable[[list[str]], int] | None = None,
    result_provider: Callable[[], object | None] | None = None,
    lock: S3Lock | None = None,
    heartbeat_interval: float | None = None,
    output_pairs: SyncPairs = OUTPUT_PAIRS,
    output_data_dir: Path | None = None,
) -> int:
    args = _parser().parse_args(argv)
    out = console or Console()
    if store is None:
        bucket = args.bucket or os.environ.get(BUCKET_ENV_VAR)
        if not bucket:
            print(
                f"cloud_state: no bucket: pass --bucket NAME or set {BUCKET_ENV_VAR}",
                file=sys.stderr,
            )
            return 2
        store = S3ObjectStore(bucket)
    try:
        match args.cmd:
            case "seed":
                return cmd_seed(
                    store, pairs, dry_run=args.dry_run, force=args.force, out=out, lock=lock
                )
            case "pull":
                return cmd_pull(store, pairs, force=args.force, out=out, lock=lock)
            case "push":
                return cmd_push(store, pairs, force=args.force, out=out, lock=lock)
            case "topup":
                return cmd_topup(
                    store,
                    pairs,
                    dry_run=args.dry_run,
                    force=args.force,
                    out=out,
                    tick_main=tick_main,
                    result_provider=result_provider,
                    lock=lock,
                    heartbeat_interval=heartbeat_interval,
                )
            case "report":
                return cmd_report(
                    store,
                    since_hours=args.since_hours,
                    out=out,
                    now=now or datetime.now(UTC),
                    deadlines_loader=deadlines_loader,
                )
            case "outputs":
                return cmd_outputs(
                    store,
                    output_pairs,
                    dry_run=args.dry_run,
                    prefer=args.prefer,
                    out=out,
                    data_dir=output_data_dir,
                )
            case _:
                return cmd_export(
                    store,
                    path=args.csv,
                    force=args.force,
                    out=out,
                    deadlines_loader=deadlines_loader,
                )
    except StateError as e:
        print(f"cloud_state: {e}", file=sys.stderr)
        return 1


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
