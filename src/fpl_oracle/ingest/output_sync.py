"""Two-way sync of pipeline outputs (`data/extractions/`, `data/runs/`) with S3,
so the laptop and Claude cloud sessions see the same picks and past runs.

Unlike `ingest_state/`, both sides create these files, so neither may simply
overwrite the other. Each file is compared with a machine-local (never uploaded)
record of its md5 at the last sync:

- on one side only: copied to the other (a deletion is never propagated);
- changed on one side since the last sync: the changed copy wins;
- changed on both sides, or different with no record: a conflict. Neither copy
  is touched until the caller says which side to prefer.

No lock is taken: the hourly autopilot never touches these prefixes, and every
upload is conditional on the remote object being what was just listed.

`runs/latest.json` is not synced. It would conflict whenever both sides ran the
pipeline, and it only names the newest complete run, so it is moved forward
locally after the files arrive.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from fpl_oracle.ingest.cloud_sync import (
    DEFAULT_EXCLUDE,
    ObjectInfo,
    ObjectStore,
    PreconditionFailedError,
    SyncError,
    _atomic_write_bytes,
    _excluded,
    _md5,
)

logger = logging.getLogger(__name__)

EXTRACTIONS_PREFIX = "extractions/"
RUNS_PREFIX = "runs/"
# Same directories as DEFAULT_OUTPUT_DIR (extract/run_extract.py) and
# DEFAULT_RUNS_DIR (pipeline.py), which are not imported: they pull in the LLM
# and solver stacks. A test keeps them equal.
OUTPUT_PAIRS: tuple[tuple[str, Path], ...] = (
    (EXTRACTIONS_PREFIX, Path("data/extractions")),
    (RUNS_PREFIX, Path("data/runs")),
)
DEFAULT_RECORD_PATH = Path("data/.outputs_sync.json")
DEFAULT_BACKUP_DIR = Path("data/.outputs_replaced")

LATEST_FILE = "latest.json"
# match_quality.md is a report of whichever extraction ran last on this machine.
OUTPUT_EXCLUDE: tuple[str, ...] = (*DEFAULT_EXCLUDE, LATEST_FILE, "match_quality.md")

type Side = Literal["local", "s3"]  # "local" = the machine running the sync

_MD5_HEX = re.compile(r"[0-9a-f]{32}")
_RUN_ID = re.compile(r"\d{8}T\d{6}Z-.+")  # pipeline._base_run_id


class OutputSyncResult(BaseModel):
    uploaded: list[str] = Field(default_factory=list)
    downloaded: list[str] = Field(default_factory=list)
    unchanged: int = 0
    conflicts: list[str] = Field(default_factory=list)
    raced: list[str] = Field(default_factory=list)  # either copy changed while we were syncing
    replaced: list[str] = Field(default_factory=list)  # local copies moved to the backup dir
    latest_run: str | None = None  # set when latest.json moved forward

    @property
    def ok(self) -> bool:
        return not self.conflicts and not self.raced


class _Record(BaseModel):
    """md5 of every file at the moment both sides were last known to be equal."""

    md5: dict[str, str] = Field(default_factory=dict)


def _load_record(path: Path) -> dict[str, str]:
    try:
        return _Record.model_validate_json(path.read_bytes()).md5
    except FileNotFoundError:
        return {}
    except (ValidationError, OSError) as e:
        # Losing the record is safe: differing files become conflicts, not overwrites.
        logger.warning("output_sync: ignoring unreadable %s (%s)", path, type(e).__name__)
        return {}


def _local_index(prefix: str, local_dir: Path) -> dict[str, Path]:
    if not local_dir.is_dir():
        return {}
    return {
        prefix + p.relative_to(local_dir).as_posix(): p
        for p in local_dir.rglob("*")
        if p.is_file() and not _excluded(p.name, OUTPUT_EXCLUDE)
    }


def _remote_index(store: ObjectStore, prefix: str, local_dir: Path) -> dict[str, ObjectInfo]:
    out: dict[str, ObjectInfo] = {}
    for info in store.list_objects(prefix):
        rel = info.key.removeprefix(prefix)
        if not rel or rel.endswith("/") or _excluded(Path(rel).name, OUTPUT_EXCLUDE):
            continue
        if not (local_dir / rel).resolve().is_relative_to(local_dir.resolve()):
            logger.warning("output_sync: skipping key outside the sync dir: %r", info.key)
            continue
        out[info.key] = info
    return out


def _fetch(store: ObjectStore, key: str) -> bytes:
    obj = store.get(key)
    if obj is None:
        raise SyncError(f"{key} was listed but could not be read")
    return obj.body


def _remote_md5(store: ObjectStore, info: ObjectInfo) -> str:
    """The etag of a plain upload is its md5; any other etag is opaque, so read the body."""
    return info.etag if _MD5_HEX.fullmatch(info.etag) else _md5(_fetch(store, info.key))


def _winner(local: str, remote: str, base: str | None, prefer: Side | None) -> Side | None:
    """Which copy to keep when the two differ; None is a conflict."""
    if base == remote:
        return "local"
    if base == local:
        return "s3"
    return prefer


def sync_outputs(
    store: ObjectStore,
    pairs: Sequence[tuple[str, Path]] = OUTPUT_PAIRS,
    *,
    record_path: Path = DEFAULT_RECORD_PATH,
    backup_dir: Path = DEFAULT_BACKUP_DIR,
    prefer: Side | None = None,
    dry_run: bool = False,
) -> OutputSyncResult:
    """Bring both sides level. `prefer` settles conflicts only; a local copy it
    replaces is kept under `backup_dir` (S3 versioning keeps replaced remote ones)."""
    result = OutputSyncResult()
    record = _load_record(record_path)
    try:
        for prefix, local_dir in pairs:
            _sync_prefix(store, prefix, local_dir, record, result, backup_dir, prefer, dry_run)
    finally:
        # Also after a failure part-way: what did sync must not look like a conflict later.
        if not dry_run:
            _atomic_write_bytes(record_path, _Record(md5=record).model_dump_json().encode())
    if not dry_run:
        result.latest_run = _advance_latest(dict(pairs))
    return result


def _sync_prefix(
    store: ObjectStore,
    prefix: str,
    local_dir: Path,
    record: dict[str, str],
    result: OutputSyncResult,
    backup_dir: Path,
    prefer: Side | None,
    dry_run: bool,
) -> None:
    local = _local_index(prefix, local_dir)
    remote = _remote_index(store, prefix, local_dir)
    for key in sorted(local.keys() | remote.keys()):
        path, info = local.get(key), remote.get(key)
        data = path.read_bytes() if path is not None else None
        local_md5 = _md5(data) if data is not None else None
        remote_md5 = _remote_md5(store, info) if info is not None else None

        if local_md5 is not None and local_md5 == remote_md5:
            record[key] = local_md5
            result.unchanged += 1
            continue
        if local_md5 is None:
            keep: Side | None = "s3"
        elif remote_md5 is None:
            keep = "local"
        else:
            keep = _winner(local_md5, remote_md5, record.get(key), prefer)

        if keep is None:
            result.conflicts.append(key)
        elif keep == "local" and data is not None and local_md5 is not None:
            if not dry_run:
                try:
                    store.put(
                        key,
                        data,
                        if_none_match=info is None,
                        if_match=info.etag if info is not None else None,
                    )
                except PreconditionFailedError:
                    result.raced.append(key)
                    continue
                record[key] = local_md5
            result.uploaded.append(key)
        else:
            if not dry_run:
                body = _fetch(store, key)
                dest = local_dir / key.removeprefix(prefix)
                # An extraction may have written this file since we listed it.
                if (dest.read_bytes() if dest.is_file() else None) != data:
                    result.raced.append(key)
                    continue
                if data is not None and local_md5 != record.get(key):
                    _atomic_write_bytes(backup_dir / f"{key}.{local_md5}", data)
                    result.replaced.append(key)
                _atomic_write_bytes(dest, body)
                record[key] = _md5(body)
            result.downloaded.append(key)


def _advance_latest(dirs: Mapping[str, Path]) -> str | None:
    """Point `latest.json` at the newest complete run, never backwards. Run ids
    start with a UTC timestamp, so they sort by time."""
    runs_dir = dirs.get(RUNS_PREFIX)
    if runs_dir is None or not runs_dir.is_dir():
        return None
    complete = [
        d.name
        for d in runs_dir.iterdir()
        if _RUN_ID.fullmatch(d.name) and (d / "run.json").is_file() and (d / "squad.json").is_file()
    ]
    if not complete:
        return None
    newest = max(complete)
    latest = runs_dir / LATEST_FILE
    try:
        current = str(json.loads(latest.read_text())["run_id"])
    except (OSError, ValueError, KeyError, TypeError):
        current = ""
    if newest <= current:
        return None
    _atomic_write_bytes(latest, json.dumps({"run_id": newest}, indent=2).encode())
    return newest
