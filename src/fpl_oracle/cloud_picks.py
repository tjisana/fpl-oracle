"""Hourly cloud job: turn newly harvested videos into picks and a fresh squad.

    DATA_BUCKET=<bucket> uv run python -m fpl_oracle.cloud_picks

THIS SPENDS MONEY (Claude API). It is the only cloud job that does; the harvest
autopilot (`ingest.cloud_tick`) stays free-only and shares nothing with it but
the bucket. One run: take the lock, download transcripts and past outputs,
extract videos that have no extraction yet, re-solve when something changed,
upload. It never fetches a transcript: whatever the autopilot has harvested is
what there is.

WHEN IT SOLVES: when the stored extractions changed since the last solve, once on
entering the last 24 h, and once more in the last 3 h (late injury news). Only
solves inside the last 24 h include the paid nuance pass.

SPEND LIMITS, kept in S3 (`picks_state/state.json`) and written BEFORE each paid
step, so a crash cannot forget one: MAX_CALLS_PER_DAY, MAX_ATTEMPTS per video and
MAX_NUANCE_TRIES. A "call" is one extraction or nuance pass; if the model's answer
fails validation it is asked again, up to 3 billed requests. A call rejected for a
reason unrelated to the video (bad key, no credit, overload) is given back.

Exit codes (non-zero emails the owner): 0 ok, nothing to do, or lock held;
1 error, the nuance pass failed, or every paid extraction failed; 2 bad config; 4 killed at
MAX_RUNTIME; 6 no channel could be listed.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import anthropic
from pydantic import AwareDatetime, BaseModel, Field

from fpl_oracle.extract.run_extract import (
    LISTING_FAILED,
    ExtractionRunSummary,
    resolve_target_gameweek,
    run_extraction,
)
from fpl_oracle.fpl.client import get_bootstrap_static
from fpl_oracle.ingest.cloud_sync import (
    LockHeldError,
    ObjectStore,
    S3Lock,
    S3ObjectStore,
    SyncError,
    pull,
)
from fpl_oracle.ingest.job_log import JOB_OK_LINE, describe, record_error
from fpl_oracle.ingest.output_sync import EXTRACTIONS_PREFIX, OUTPUT_PAIRS, sync_outputs
from fpl_oracle.ingest.transcripts import DEFAULT_TRANSCRIPT_DIR
from fpl_oracle.logging_setup import configure_logging
from fpl_oracle.pipeline import NoConsensusEvidenceError, run_pipeline
from fpl_oracle.report.models import NuanceRecord
from fpl_oracle.report.nuance import generate_nuance

logger = logging.getLogger(__name__)

BUCKET_ENV_VAR = "DATA_BUCKET"
REQUIRED_SECRET_VARS = ("ANTHROPIC_API_KEY", "YOUTUBE_API_KEY")
PLACEHOLDER = "REPLACE_ME"

STATE_KEY = "picks_state/state.json"
ERRORS_KEY = "picks_state/errors.json"
LOCK_KEY = "locks/picks.lock"

# A normal gameweek is about 22 videos spread over several days.
MAX_CALLS_PER_DAY = 30
MAX_ATTEMPTS = 2
MAX_NUANCE_TRIES = 3  # per gameweek, when nothing else asks for a solve

NUANCE_WINDOW = timedelta(hours=24)
FINAL_WINDOW = timedelta(hours=3)

# No paid call starts after PAID_CALL_CUTOFF, so even the slowest extraction ends
# before MAX_RUNTIME kills the process. The lock outlives that, so it needs no renewal.
PAID_CALL_CUTOFF = timedelta(minutes=25)
MAX_RUNTIME = timedelta(minutes=90)
LOCK_TTL = timedelta(minutes=105)

ERROR_EXIT = 1
CONFIG_EXIT = 2
OVERRUN_EXIT = 4
SCAN_FAILED_EXIT = 6


class PicksState(BaseModel):
    """What must survive between runs. Unreadable state stops the job: starting
    over from zero would also reset the spend limits."""

    attempts: dict[str, int] = Field(default_factory=dict)  # video_id -> paid tries
    calls_day: date | None = None  # UTC
    calls_today: int = 0
    solved_gameweek: int | None = None
    solved_inputs: str | None = None  # fingerprint of the extractions last solved on
    nuance_gameweek: int | None = None  # the gameweek the next two are about
    nuance_failures: int = 0  # in a row
    nuance_done: bool = False  # the latest solve has a nuance pass
    final_gameweek: int | None = None
    last_run_at: AwareDatetime | None = None
    last_outcome: str = ""


def load_state(store: ObjectStore) -> PicksState:
    obj = store.get(STATE_KEY)
    if obj is not None:
        return PicksState.model_validate_json(obj.body)
    # `get` reads a denied object as missing. Do not take that for a first run.
    if any(o.key == STATE_KEY for o in store.list_objects(STATE_KEY)):
        raise SyncError(f"{STATE_KEY} exists but could not be read")
    return PicksState()


def save_state(store: ObjectStore, state: PicksState) -> None:
    store.put(STATE_KEY, state.model_dump_json(indent=2).encode())


def _not_billed(error: Exception) -> bool:
    """Rejected for a reason that is not about this video: key, credit, model,
    rate limit or overload. Anything else counts as a try, or one bad video would be retried (and
    emailed about) forever; a timeout may even have been billed."""
    if not isinstance(error, anthropic.APIStatusError):
        return False
    # "No credit" is an ordinary 400 that only its message identifies.
    no_credit = error.status_code == 400 and "credit balance" in str(error).lower()
    return no_credit or error.status_code in {401, 402, 403, 404, 429} or error.status_code >= 500


class SpendGate:
    """`PaidCallGate` backed by the S3 state."""

    def __init__(
        self,
        store: ObjectStore,
        state: PicksState,
        *,
        now: Callable[[], datetime],
        out_of_time: Callable[[], bool],
    ) -> None:
        self._store = store
        self._state = state
        self._now = now
        self._out_of_time = out_of_time
        self.extracted = 0
        self.failures = 0

    def take_call(self) -> bool:
        """Count one paid call against today, or refuse."""
        today = self._now().date()
        if self._state.calls_day != today:
            self._state.calls_day = today
            self._state.calls_today = 0
        if self._out_of_time() or self._state.calls_today >= MAX_CALLS_PER_DAY:
            return False
        self._state.calls_today += 1
        save_state(self._store, self._state)
        return True

    def return_call(self) -> None:
        self._state.calls_today -= 1
        save_state(self._store, self._state)

    def allow(self, video_id: str) -> bool:
        tries = self._state.attempts.get(video_id, 0)
        if tries >= MAX_ATTEMPTS:
            logger.info("cloud_picks: %s already failed %d times; skipped", video_id, tries)
            return False
        self._state.attempts[video_id] = tries + 1
        if not self.take_call():
            self._state.attempts[video_id] = tries
            logger.warning("cloud_picks: %s held back (daily cap or out of time)", video_id)
            return False
        return True

    def succeeded(self, video_id: str) -> None:
        """Upload at once: a killed container loses its disk, and this was paid for."""
        self.extracted += 1
        try:
            _sync(self._store)
        except Exception as e:  # noqa: BLE001 - the sync after extraction tries again
            logger.warning("cloud_picks: could not upload %s yet (%r)", video_id, e)

    def failed(self, video_id: str, error: Exception) -> None:
        self.failures += 1
        if _not_billed(error):
            self._state.attempts[video_id] -= 1
            self.return_call()


def _fingerprint(extractions_dir: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(extractions_dir.glob("*.json")):
        digest.update(path.name.encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def next_deadline(events: Sequence[dict[str, Any]]) -> tuple[int, datetime] | None:
    """(gameweek, deadline) of the next event; None once the season is over."""
    for event in events:
        if event.get("is_next"):
            return int(event["id"]), datetime.fromisoformat(event["deadline_time"])
    return None


def _no_channel_listed(summary: ExtractionRunSummary) -> bool:
    listing = [r for _, r in summary.failures if r.startswith(LISTING_FAILED)]
    return summary.attempted > 0 and len(listing) == summary.attempted


def _sync(store: ObjectStore) -> None:
    result = sync_outputs(store)
    logger.info(
        "cloud_picks: outputs %d up, %d down, %d unchanged",
        len(result.uploaded),
        len(result.downloaded),
        result.unchanged,
    )
    if not result.ok:
        # Another machine saved the same video meanwhile. Its copy stays.
        logger.warning("cloud_picks: left alone: %s", result.conflicts + result.raced)


def _nuance_failure(run_dir: Path) -> str | None:
    """`run_pipeline` never raises for a failed nuance pass; it records it."""
    record = NuanceRecord.model_validate_json((run_dir / "nuance.json").read_bytes())
    return (record.failure_reason or "unknown reason") if record.failed else None


def _solve(
    store: ObjectStore, state: PicksState, gate: SpendGate, gameweek: int, time_left: timedelta
) -> tuple[int, str]:
    if state.nuance_gameweek != gameweek:
        state.nuance_gameweek, state.nuance_failures, state.nuance_done = gameweek, 0, False
    inputs = _fingerprint(dict(OUTPUT_PAIRS)[EXTRACTIONS_PREFIX])
    in_nuance_window = time_left <= NUANCE_WINDOW
    in_final_window = time_left <= FINAL_WINDOW
    changed = (state.solved_gameweek, state.solved_inputs) != (gameweek, inputs)
    nuance_due = (
        in_nuance_window and not state.nuance_done and state.nuance_failures < MAX_NUANCE_TRIES
    )
    final_due = in_final_window and state.final_gameweek != gameweek
    if not (changed or nuance_due or final_due):
        return 0, "nothing new"

    nuance = in_nuance_window and gate.take_call()
    if not (nuance or changed or final_due):
        return 0, "nuance pass held back (daily cap or out of time)"
    try:
        result = run_pipeline(
            force_refresh=True, nuance_fn=generate_nuance if nuance else None, gameweek=gameweek
        )
    except NoConsensusEvidenceError:  # raised before the nuance call
        if nuance:
            gate.return_call()
        return 0, f"no GW{gameweek} picks yet"
    state.solved_gameweek = gameweek
    state.solved_inputs = inputs
    failure = _nuance_failure(result.run_dir) if nuance else None
    state.nuance_done = nuance and failure is None
    if state.nuance_done:
        state.nuance_failures = 0
    elif failure is not None:
        state.nuance_failures += 1
    if in_final_window:
        state.final_gameweek = gameweek
    # Upload before recording the solve, so a failed upload is solved again.
    _sync(store)
    save_state(store, state)
    solved = f"solved GW{gameweek}: {result.record.run_id}"
    if failure is not None:
        return ERROR_EXIT, f"{solved}, but the nuance pass failed: {failure}"
    return 0, f"{solved}{' with nuance' if nuance else ''}"


def _work(
    store: ObjectStore, now: Callable[[], datetime], out_of_time: Callable[[], bool]
) -> tuple[int, str]:
    state = load_state(store)
    upcoming = next_deadline(get_bootstrap_static(force_refresh=True)["events"])
    if upcoming is None:
        return 0, "season over"
    gameweek, deadline = upcoming
    _, published_after = resolve_target_gameweek(gameweek)

    pulled = pull(store, "transcripts/", DEFAULT_TRANSCRIPT_DIR)
    logger.info("cloud_picks: %d transcripts downloaded", pulled.transferred)
    _sync(store)

    gate = SpendGate(store, state, now=now, out_of_time=out_of_time)
    summary: ExtractionRunSummary | None = None
    try:
        summary = run_extraction(gameweek, published_after, cached_only=True, gate=gate)
    except Exception as e:  # still solve on what we have: the deadline does not wait
        logger.exception("cloud_picks: extraction stopped early")
        record_error(store, ERRORS_KEY, exit_code=ERROR_EXIT, error=describe(e), now=now())
    _sync(store)
    code, outcome = _solve(store, state, gate, gameweek, deadline - now())
    outcome = f"{gate.extracted} new extraction(s), {outcome}"

    if summary is None:
        code = ERROR_EXIT
        outcome += "; extraction stopped early (see the log above)"
    elif _no_channel_listed(summary):
        code = SCAN_FAILED_EXIT
        outcome += "; no channel could be listed (check the YouTube key)"
    elif gate.failures and not gate.extracted:
        code = ERROR_EXIT
        outcome += "; every paid extraction failed (check the Claude key and credit)"
    state.last_run_at = now()
    state.last_outcome = outcome
    save_state(store, state)
    if code and summary is not None:
        # For the saved error only: these are other services' own words.
        reasons = [f"{who}: {why}"[:150] for who, why in summary.failures]
        outcome = "\n".join([outcome, *reasons])
    return code, outcome


def _utcnow() -> datetime:
    return datetime.now(UTC)


def run(
    *,
    store: ObjectStore | None = None,
    now: Callable[[], datetime] = _utcnow,
    clock: Callable[[], float] = time.monotonic,
    exit_fn: Callable[[int], object] = os._exit,
    max_runtime: timedelta = MAX_RUNTIME,
) -> int:
    missing = [n for n in REQUIRED_SECRET_VARS if os.environ.get(n, "") in {"", PLACEHOLDER}]
    if missing:
        logger.error("cloud_picks: unset or still a placeholder: %s", ", ".join(missing))
        return CONFIG_EXIT
    if store is None:
        bucket = os.environ.get(BUCKET_ENV_VAR)
        if not bucket:
            logger.error("cloud_picks: %s is not set", BUCKET_ENV_VAR)
            return CONFIG_EXIT
        store = S3ObjectStore(bucket)
    started = clock()
    lock = S3Lock(store, key=LOCK_KEY, ttl=LOCK_TTL, now=now)
    try:
        lock.acquire()
    except LockHeldError as e:
        logger.info("cloud_picks: another run is active, skipping (%s)", e)
        return 0
    except Exception as e:
        record_error(store, ERRORS_KEY, exit_code=ERROR_EXIT, error=describe(e), now=now())
        raise

    def overrun() -> None:
        logger.error("cloud_picks: exceeded max runtime, aborting")
        exit_fn(OVERRUN_EXIT)

    # A hung call cannot be interrupted by an exception, hence os._exit.
    watchdog = threading.Timer(max_runtime.total_seconds(), overrun)
    watchdog.daemon = True
    watchdog.start()
    try:
        code, outcome = _work(
            store, now, lambda: clock() - started > PAID_CALL_CUTOFF.total_seconds()
        )
        logger.log(logging.ERROR if code else logging.INFO, "cloud_picks: %s", outcome)
        if not code:
            # Not on a skip above: a job that hangs every time would look healthy
            # whenever the next one found its lock.
            print(JOB_OK_LINE)
        else:
            record_error(store, ERRORS_KEY, exit_code=code, error=outcome, now=now())
        return code
    except Exception as e:
        logger.exception("cloud_picks: failed")
        record_error(store, ERRORS_KEY, exit_code=ERROR_EXIT, error=describe(e), now=now())
        return ERROR_EXIT
    finally:
        watchdog.cancel()
        lock.release()


def main() -> None:
    configure_logging()
    sys.exit(run())


if __name__ == "__main__":
    main()
