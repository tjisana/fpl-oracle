"""Sync local autopilot state to and from an object store (S3), so `autopilot
tick` can run in a stateless cloud container.

Two prefix pairs are synced: `ingest_state/` <-> `data/ingest_state/` and
`transcripts/` <-> `data/transcripts/`. `push` never deletes remote objects.
A single-flight lock object (`S3Lock`) keeps overlapping ticks apart; it is
taken with a conditional put and carries a TTL so a crashed tick cannot wedge
the schedule. The store sits behind a Protocol so every test runs offline
against an in-memory fake.
"""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import logging
import os
import re
import tempfile
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, Self

from pydantic import AwareDatetime, BaseModel, ValidationError

from fpl_oracle.ingest.harvest import DEFAULT_STATE_DIR
from fpl_oracle.ingest.transcripts import DEFAULT_TRANSCRIPT_DIR

if TYPE_CHECKING:
    from types import TracebackType

DEFAULT_LOCK_KEY = "locks/autopilot.lock"
DEFAULT_LOCK_TTL = timedelta(hours=2)
DEFAULT_EXCLUDE: tuple[str, ...] = ("harvest.lock", "*.tmp")

logger = logging.getLogger(__name__)

# (remote prefix, local directory). The remote prefix always ends with "/".
# Pull order = this order. Push goes in REVERSE (transcripts first), so a
# half-finished push never leaves ledger rows marked ok without transcripts.
SYNC_PAIRS: tuple[tuple[str, Path], ...] = (
    ("ingest_state/", DEFAULT_STATE_DIR),
    ("transcripts/", DEFAULT_TRANSCRIPT_DIR),
)


class PreconditionFailedError(RuntimeError):
    """A conditional put lost the race (HTTP 412)."""


class LockHeldError(RuntimeError):
    """Another live holder owns the lock."""


@dataclass(frozen=True)
class ObjectInfo:
    key: str
    etag: str  # unquoted; the md5 hex digest for single-part uploads
    size: int


@dataclass(frozen=True)
class StoredObject:
    body: bytes
    etag: str


class ObjectStore(Protocol):
    def list_objects(self, prefix: str) -> list[ObjectInfo]: ...

    def get(self, key: str) -> StoredObject | None:
        """The object, or None when the key does not exist."""
        ...

    def put(
        self,
        key: str,
        body: bytes,
        *,
        if_none_match: bool = False,
        if_match: str | None = None,
    ) -> str:
        """Write and return the new etag. `if_none_match` requires the key to
        be absent; `if_match` requires the current etag. A failed condition
        raises PreconditionFailedError."""
        ...

    def delete(self, key: str, *, if_match: str | None = None) -> None:
        """Delete; with `if_match`, only if the current etag matches (else
        PreconditionFailedError)."""
        ...


def _clean_etag(etag: str) -> str:
    return etag.strip('"')


def _md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


class S3ObjectStore:
    """boto3-backed ObjectStore. Never constructed in tests."""

    def __init__(self, bucket: str, client: Any | None = None) -> None:
        if client is None:
            import boto3

            client = boto3.client("s3")
        self._bucket = bucket
        self._client = client

    def list_objects(self, prefix: str) -> list[ObjectInfo]:
        out: list[ObjectInfo] = []
        paginator = self._client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
            out.extend(
                ObjectInfo(key=o["Key"], etag=_clean_etag(o["ETag"]), size=o["Size"])
                for o in page.get("Contents", [])
            )
        return out

    def get(self, key: str) -> StoredObject | None:
        try:
            resp = self._client.get_object(Bucket=self._bucket, Key=key)
        except self._client.exceptions.NoSuchKey:
            return None
        return StoredObject(body=resp["Body"].read(), etag=_clean_etag(resp["ETag"]))

    def put(
        self,
        key: str,
        body: bytes,
        *,
        if_none_match: bool = False,
        if_match: str | None = None,
    ) -> str:
        kwargs: dict[str, Any] = {"Bucket": self._bucket, "Key": key, "Body": body}
        if if_none_match:
            kwargs["IfNoneMatch"] = "*"
        if if_match is not None:
            kwargs["IfMatch"] = if_match
        try:
            resp = self._client.put_object(**kwargs)
        except self._client.exceptions.ClientError as e:
            self._raise_if_precondition(key, e, conditional=if_none_match or if_match is not None)
            raise
        return _clean_etag(resp["ETag"])

    def delete(self, key: str, *, if_match: str | None = None) -> None:
        kwargs: dict[str, Any] = {"Bucket": self._bucket, "Key": key}
        if if_match is not None:
            kwargs["IfMatch"] = if_match
        try:
            self._client.delete_object(**kwargs)
        except self._client.exceptions.ClientError as e:
            self._raise_if_precondition(key, e, conditional=if_match is not None)
            raise

    @staticmethod
    def _raise_if_precondition(key: str, e: Any, *, conditional: bool) -> None:
        """Map "the condition did not hold" to PreconditionFailedError. S3 answers
        412 (or 409 on a concurrent write); for an If-Match write/delete on a
        missing key, or one whose current version is a delete marker, it answers
        404 instead, which for a conditional request means the same thing."""
        err = e.response.get("Error", {})
        status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        code = err.get("Code")
        if code in {"PreconditionFailed", "ConditionalRequestConflict"} or status in {409, 412}:
            raise PreconditionFailedError(key) from e
        if conditional and (code in {"NoSuchKey", "NotFound"} or status == 404):
            raise PreconditionFailedError(key) from e


# --------------------------------------------------------------------------
# pull / push
# --------------------------------------------------------------------------


class SyncCounts(BaseModel):
    transferred: int = 0
    skipped: int = 0

    def __add__(self, other: SyncCounts) -> SyncCounts:
        return SyncCounts(
            transferred=self.transferred + other.transferred,
            skipped=self.skipped + other.skipped,
        )


_MD5_HEX = re.compile(r"[0-9a-f]{32}")


def _same_content(local: bytes, remote_etag: str, remote_size: int) -> bool:
    """True only when the remote etag is a plain md5 (32 hex chars) that equals
    the local md5 and the sizes match. Any other etag (multipart "-N", KMS or
    otherwise opaque) cannot be compared, so the file is always transferred;
    there is no size-only fallback."""
    if len(local) != remote_size or not _MD5_HEX.fullmatch(remote_etag):
        return False
    return _md5(local) == remote_etag


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _excluded(name: str, exclude: Sequence[str]) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in exclude)


def _prefix(remote_prefix: str) -> str:
    return remote_prefix if remote_prefix.endswith("/") else remote_prefix + "/"


def pull(
    store: ObjectStore,
    remote_prefix: str,
    local_dir: Path,
    *,
    exclude: Sequence[str] = DEFAULT_EXCLUDE,
) -> SyncCounts:
    """Download every object under `remote_prefix` into `local_dir`."""
    remote_prefix = _prefix(remote_prefix)
    counts = SyncCounts()
    for info in store.list_objects(remote_prefix):
        rel = info.key.removeprefix(remote_prefix)
        if not rel or rel.endswith("/") or _excluded(Path(rel).name, exclude):
            continue
        dest = local_dir / rel
        if not dest.resolve().is_relative_to(local_dir.resolve()):
            logger.warning("cloud_sync: skipping key outside the sync dir: %r", info.key)
            counts.skipped += 1
            continue
        if dest.is_file() and _same_content(dest.read_bytes(), info.etag, info.size):
            counts.skipped += 1
            continue
        obj = store.get(info.key)
        if obj is None:  # deleted between list and get
            continue
        _atomic_write_bytes(dest, obj.body)
        counts.transferred += 1
    return counts


def push(
    store: ObjectStore,
    local_dir: Path,
    remote_prefix: str,
    *,
    exclude: Sequence[str] = DEFAULT_EXCLUDE,
) -> SyncCounts:
    """Upload new or changed files under `local_dir`. Never deletes remote objects."""
    remote_prefix = _prefix(remote_prefix)
    counts = SyncCounts()
    if not local_dir.is_dir():
        return counts
    remote = {o.key: o for o in store.list_objects(remote_prefix)}
    for path in sorted(p for p in local_dir.rglob("*") if p.is_file()):
        if _excluded(path.name, exclude):
            continue
        key = remote_prefix + path.relative_to(local_dir).as_posix()
        data = path.read_bytes()
        existing = remote.get(key)
        if existing is not None and _same_content(data, existing.etag, existing.size):
            counts.skipped += 1
            continue
        store.put(key, data)
        counts.transferred += 1
    return counts


def pull_all(store: ObjectStore, pairs: Sequence[tuple[str, Path]] = SYNC_PAIRS) -> SyncCounts:
    total = SyncCounts()
    for prefix, local in pairs:
        total += pull(store, prefix, local)
    return total


def push_all(
    store: ObjectStore,
    pairs: Sequence[tuple[str, Path]] = SYNC_PAIRS,
    *,
    skip_prefixes: Sequence[str] = (),
) -> SyncCounts:
    """Push in reverse pull order: transcripts before ingest_state."""
    total = SyncCounts()
    for prefix, local in reversed(pairs):
        if prefix in skip_prefixes:
            continue
        total += push(store, local, prefix)
    return total


# --------------------------------------------------------------------------
# Lock
# --------------------------------------------------------------------------


class LockPayload(BaseModel):
    holder: str
    expires_at: AwareDatetime  # a naive datetime fails validation => corrupt => expired


def _utcnow() -> datetime:
    return datetime.now(UTC)


class S3Lock:
    """Single-flight lock: a conditional put of `{holder, expires_at}`. An
    expired lock is taken over with `if_match` on the etag just read, so two
    contenders cannot both win. `renew()` extends the expiry (heartbeat);
    when a renewal finds the lock changed under us, `lost` becomes True."""

    def __init__(
        self,
        store: ObjectStore,
        key: str = DEFAULT_LOCK_KEY,
        ttl: timedelta = DEFAULT_LOCK_TTL,
        holder: str | None = None,
        now: Callable[[], datetime] = _utcnow,
    ) -> None:
        self._store = store
        self._key = key
        self.ttl = ttl
        self.holder = holder or uuid.uuid4().hex
        self._now = now
        self._etag: str | None = None
        self._mutex = threading.Lock()
        self.lost = False

    def _payload(self) -> bytes:
        return (
            LockPayload(holder=self.holder, expires_at=self._now() + self.ttl)
            .model_dump_json()
            .encode()
        )

    def acquire(self) -> None:
        with self._mutex:
            self._acquire(retry=True)

    def _acquire(self, *, retry: bool) -> None:
        try:
            self._etag = self._store.put(self._key, self._payload(), if_none_match=True)
        except PreconditionFailedError:
            pass
        else:
            return
        existing = self._store.get(self._key)
        if existing is None:  # released between our put and get: one retry
            try:
                self._etag = self._store.put(self._key, self._payload(), if_none_match=True)
            except PreconditionFailedError as e:
                raise LockHeldError(self._key) from e
            return
        try:
            current = LockPayload.model_validate_json(existing.body)
        except ValidationError:
            current = None  # corrupt (or naive-datetime) lock: treat as expired
        if current is not None and current.expires_at > self._now():
            raise LockHeldError(f"{self._key} held by {current.holder} until {current.expires_at}")
        try:
            self._etag = self._store.put(self._key, self._payload(), if_match=existing.etag)
        except PreconditionFailedError as e:
            # Raced a competitor, or the expired lock vanished between our get
            # and put (S3: 404 on If-Match). Look again once, then give up.
            if retry:
                self._acquire(retry=False)
                return
            raise LockHeldError(f"{self._key} taken over by another run") from e

    def renew(self) -> bool:
        """Push the expiry out by one TTL. False (and `lost` set) only when the
        lock genuinely changed hands. A transient error from the store
        propagates and leaves our etag possibly stale (the write may have been
        applied); the next renew then fails its condition, reads the lock back,
        and if the holder is still us adopts the stored etag and retries once."""
        with self._mutex:
            if self.lost or self._etag is None:
                return False
            try:
                self._etag = self._store.put(self._key, self._payload(), if_match=self._etag)
                return True
            except PreconditionFailedError:
                pass
            current = self._store.get(self._key)
            if current is None or not self._is_ours(current.body):
                self.lost = True
                return False
            try:
                self._etag = self._store.put(self._key, self._payload(), if_match=current.etag)
            except PreconditionFailedError:
                self.lost = True
                return False
            return True

    def _is_ours(self, body: bytes) -> bool:
        try:
            return LockPayload.model_validate_json(body).holder == self.holder
        except ValidationError:
            return False

    def release(self) -> None:
        with self._mutex:
            existing = self._store.get(self._key)
            if existing is None:
                return
            try:
                current = LockPayload.model_validate_json(existing.body)
            except ValidationError:
                return
            if current.holder == self.holder:
                with contextlib.suppress(PreconditionFailedError):
                    self._store.delete(self._key, if_match=existing.etag)

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()
