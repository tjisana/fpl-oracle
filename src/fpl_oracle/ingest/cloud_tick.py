"""Cloud entry point: one autopilot tick against S3-synced state, free Gemini
key only.

    DATA_BUCKET=<bucket> uv run python -m fpl_oracle.ingest.cloud_tick [--now ISO] [--dry-run]

Order: take the S3 lock, pull state, run `autopilot tick --no-captions`, push
state (always, even if the tick raised, to keep partial ledger progress),
release the lock. A held lock is a skipped tick, not a failure (exit 0).
"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta

from fpl_oracle.ingest.cloud_sync import (
    SYNC_PAIRS,
    LockHeldError,
    ObjectStore,
    S3Lock,
    S3ObjectStore,
    pull_all,
    push,
    push_all,
    write_last_tick,
)
from fpl_oracle.ingest.job_log import JOB_OK_LINE, describe, record_error

BUCKET_ENV_VAR = "DATA_BUCKET"
ERRORS_KEY = "ingest_state/errors.json"


LOST_LOCK_EXIT = 3
OVERRUN_EXIT = 4  # the tick exceeded MAX_RUNTIME and was killed
LOCK_UNREADABLE_EXIT = 5  # we held the lock but could not read it back to release it
SCAN_FAILED_EXIT = 6  # every channel scan failed (revoked/over-quota YouTube key, outage)
LOCK_FAILED_EXIT = 1  # the lock could not be taken for a reason other than 'held'

# Wall-clock cap for one tick. The heartbeat keeps the lock alive for as long as
# the process lives, so a hung tick would block every later run silently.
MAX_RUNTIME = timedelta(minutes=90)
WATCHDOG_POLL = 30.0
ABORT_PUSH_TIMEOUT = 60.0

# Secrets the cloud tick cannot work without; CDK seeds them as REPLACE_ME.
REQUIRED_SECRET_VARS = ("GEMINI_API_KEY_FREE", "YOUTUBE_API_KEY")
PLACEHOLDER = "REPLACE_ME"


RENEW_ATTEMPTS = 3
RENEW_RETRY_SLEEP = 1.0


def _heartbeat(
    lock: S3Lock, stop: threading.Event, interval: float, halt: threading.Event | None = None
) -> None:
    """Renew until stopped (or `halt`: the max runtime was exceeded, so the lock
    must be left to expire). A transient error (network blip) is logged and the
    loop continues; only a real precondition loss (`renew()` is False) ends it."""
    while not stop.wait(interval):
        if halt is not None and halt.is_set():
            return
        try:
            if not lock.renew():
                return
        except Exception as e:  # noqa: BLE001 - a heartbeat must outlive any transient error
            print(f"cloud_tick: lock renewal failed ({e!r}); will retry", file=sys.stderr)


def _prove_lock(lock: S3Lock, sleep: Callable[[float], None]) -> bool:
    """Conditional proof that we still own the lock: a successful renew (which
    also refreshes the TTL for the push). Transient errors are retried; a
    precondition loss, or no answer after all attempts, counts as lost."""
    for attempt in range(RENEW_ATTEMPTS):
        try:
            return lock.renew()
        except Exception as e:  # noqa: BLE001 - any non-precondition error is retried
            print(f"cloud_tick: lock proof failed ({e!r})", file=sys.stderr)
            if attempt < RENEW_ATTEMPTS - 1:
                sleep(RENEW_RETRY_SLEEP)
    return False


def missing_secrets(environ: Mapping[str, str] | None = None) -> list[str]:
    """Names (never values) of required secrets that are empty or a placeholder."""
    env = os.environ if environ is None else environ
    return [name for name in REQUIRED_SECRET_VARS if env.get(name, "").strip() in {"", PLACEHOLDER}]


def _best_effort_release(lock: S3Lock) -> None:
    try:
        lock.release()
    except Exception as e:  # noqa: BLE001 - best effort
        print(f"cloud_tick: abort lock release failed ({e!r})", file=sys.stderr)


def _push_transcripts(store: ObjectStore) -> None:
    """Best-effort, transcripts only: they are additive and keyed by video."""
    try:
        for prefix, local in SYNC_PAIRS:
            if prefix == "transcripts/":
                push(store, local, prefix)
    except Exception as e:  # noqa: BLE001 - best effort
        print(f"cloud_tick: abort push failed ({e!r})", file=sys.stderr)


def _watchdog(
    store: ObjectStore,
    lock: S3Lock,
    stop: threading.Event,
    halt: threading.Event,
    *,
    max_runtime: float,
    clock: Callable[[], float],
    poll: float,
    exit_fn: Callable[[int], object],
    push_timeout: float,
) -> None:
    """Fire once the run has lasted `max_runtime` seconds: stop lock renewal,
    best-effort push transcripts/ ONLY (never the ledger of a hung tick) within
    `push_timeout`, then terminate with OVERRUN_EXIT via `exit_fn` (os._exit: the
    main thread may be hung, so an exception cannot be relied on)."""
    start = clock()
    while not stop.wait(poll):
        if clock() - start < max_runtime:
            continue
        halt.set()
        print("cloud_tick: exceeded max runtime, aborting", file=sys.stderr)
        sys.stderr.flush()
        pusher = threading.Thread(target=_push_transcripts, args=(store,), daemon=True)
        pusher.start()
        pusher.join(timeout=push_timeout)
        if stop.is_set():
            return  # the run finished while we were pushing: do not kill a good run
        # Best effort and bounded (the main thread may hold the lock mutex while
        # hung): free the lock now instead of leaving it for the TTL.
        releaser = threading.Thread(target=_best_effort_release, args=(lock,), daemon=True)
        releaser.start()
        releaser.join(timeout=5)
        exit_fn(OVERRUN_EXIT)
        return


def tick_stats(result: object | None) -> tuple[str, int, int]:
    """(outcome, requests_used, rows_harvested) from an autopilot TickResult, or
    ("unknown", 0, 0) when there is none."""
    outcome = getattr(result, "outcome", None)
    if outcome is None:
        return "unknown", 0, 0
    outcomes = getattr(result, "outcomes", [])
    return (
        str(outcome),
        int(getattr(result, "requests_this_run", 0)),
        sum(1 for o in outcomes if getattr(o, "status", "") == "ok"),
    )


def _every_scan_failed(result: object | None) -> bool:
    """True when a tick that scanned found NO channel it could read: a revoked or
    over-quota YouTube key would otherwise exit 0 every hour with nothing harvested
    and no alert. A tick that did not scan (not due) never counts."""
    if result is None or getattr(result, "outcome", None) != "ran":
        return False
    failed = getattr(result, "channels_failed", 0)
    scanned = getattr(result, "channels_scanned", 0)
    return bool(failed and failed > 0 and scanned == 0)


def record_last_tick(result: object | None, exit_code: int, *, outcome: str | None = None) -> None:
    """Write ingest_state/last_tick.json; a failure here never breaks the tick."""
    name, requests, harvested = tick_stats(result)
    try:
        write_last_tick(
            outcome or name, exit_code, requests_used=requests, rows_harvested=harvested
        )
    except OSError as e:
        print(f"cloud_tick: could not write last_tick.json ({e!r})", file=sys.stderr)


def _save_error(store: ObjectStore, exit_code: int, error: str) -> None:
    record_error(store, ERRORS_KEY, exit_code=exit_code, error=error, now=datetime.now(UTC))


def run(
    argv: Sequence[str] | None = None,
    *,
    store: ObjectStore | None = None,
    tick_main: Callable[[list[str]], int] | None = None,
    lock: S3Lock | None = None,
    heartbeat_interval: float | None = None,
    retry_sleep: Callable[[float], None] = time.sleep,
    result_provider: Callable[[], object | None] | None = None,
    max_runtime: timedelta = MAX_RUNTIME,
    clock: Callable[[], float] = time.monotonic,
    exit_fn: Callable[[int], object] = os._exit,
    watchdog_poll: float = WATCHDOG_POLL,
    abort_push_timeout: float = ABORT_PUSH_TIMEOUT,
) -> int:
    parser = argparse.ArgumentParser(description="Cloud autopilot tick (S3 state, free key only)")
    parser.add_argument("--now", default=None, help="ISO timestamp (only with --dry-run)")
    parser.add_argument("--dry-run", action="store_true", help="plan only: no spend")
    args = parser.parse_args(argv)

    # Forced, not defaulted: the cloud must never spend the paid key, whatever
    # the container environment says. The flag is the real guard (the Gemini
    # client refuses the paid variable while it is set, even if load_dotenv()
    # puts it back); dropping the variable here is belt and braces.
    os.environ["FPL_GEMINI_FREE_ONLY"] = "1"
    os.environ.pop("GEMINI_API_KEY", None)

    # Before the lock, S3, Gemini or YouTube: a placeholder secret cannot work.
    missing = missing_secrets()
    if missing:
        print(
            f"cloud_tick: required secret(s) unset or still a placeholder: {', '.join(missing)}",
            file=sys.stderr,
        )
        return 2

    if store is None:
        bucket = os.environ.get(BUCKET_ENV_VAR)
        if not bucket:
            print(f"cloud_tick: {BUCKET_ENV_VAR} is not set", file=sys.stderr)
            return 2
        store = S3ObjectStore(bucket)
    if tick_main is None:
        from fpl_oracle.ingest import autopilot
        from fpl_oracle.ingest.autopilot import main as tick_main

        autopilot.LAST_RESULT = None
        result_provider = result_provider or (lambda: autopilot.LAST_RESULT)

    tick_argv = ["tick", "--no-captions"]
    if args.now is not None:
        tick_argv += ["--now", args.now]
    if args.dry_run:
        tick_argv.append("--dry-run")

    lock = lock or S3Lock(store)
    try:
        lock.acquire()
    except LockHeldError as e:
        print(f"cloud_tick: lock held, skipping this tick ({e})")
        return 0
    except Exception as e:  # noqa: BLE001 - not "held": a permission/store problem; alert
        print(f"cloud_tick: cannot take the lock ({e!r}); this is NOT a held lock", file=sys.stderr)
        _save_error(store, LOCK_FAILED_EXIT, f"cannot take the S3 lock\n{describe(e)}")
        return LOCK_FAILED_EXIT
    interval = (
        heartbeat_interval if heartbeat_interval is not None else lock.ttl.total_seconds() / 6
    )
    stop = threading.Event()
    halt = threading.Event()
    beat = threading.Thread(target=_heartbeat, args=(lock, stop, interval, halt), daemon=True)
    dog = threading.Thread(
        target=_watchdog,
        args=(store, lock, stop, halt),
        kwargs={
            "max_runtime": max_runtime.total_seconds(),
            "clock": clock,
            "poll": watchdog_poll,
            "exit_fn": exit_fn,
            "push_timeout": abort_push_timeout,
        },
        daemon=True,
    )
    lost = False
    rc = 0
    last_result: object | None = None
    try:
        pulled = pull_all(store)
        print(f"cloud_tick: pulled {pulled.transferred} files ({pulled.skipped} unchanged)")
        beat.start()
        dog.start()
        tick_failed = False
        try:
            rc = tick_main(tick_argv)
        except BaseException:
            tick_failed = True
            raise
        finally:
            stop.set()
            beat.join(timeout=5)
            dog.join(timeout=5)
            last_result = result_provider() if result_provider else None
            record_last_tick(
                last_result,
                1 if tick_failed else rc,
                outcome="error" if tick_failed else None,
            )
            try:
                held = _prove_lock(lock, retry_sleep)
                lost = not held
                if lost:
                    print(
                        "cloud_tick: LOCK LOST during the tick; ingest_state NOT pushed",
                        file=sys.stderr,
                    )
                # transcripts are additive and keyed by video: always safe to push
                pushed = push_all(store, skip_prefixes=() if held else ("ingest_state/",))
                print(f"cloud_tick: pushed {pushed.transferred} files ({pushed.skipped} unchanged)")
            except Exception as e:
                if not tick_failed:
                    raise
                # the tick's own exception stays primary; do not replace it
                print(
                    f"cloud_tick: sync after the failed tick also failed ({e!r})", file=sys.stderr
                )
    finally:
        try:
            lock.release()
        except Exception as e:  # noqa: BLE001 - the TTL clears the lock anyway
            print(f"cloud_tick: lock release failed ({e!r}); TTL will expire it", file=sys.stderr)
    if lost:
        _save_error(store, LOST_LOCK_EXIT, "S3 lock lost during the tick; ingest_state not saved")
        return LOST_LOCK_EXIT
    if rc == 0 and lock.release_unreadable:
        print("cloud_tick: exiting 5: could not read our own lock at release", file=sys.stderr)
        _save_error(store, LOCK_UNREADABLE_EXIT, "our own S3 lock was unreadable at release")
        return LOCK_UNREADABLE_EXIT
    if rc == 0 and _every_scan_failed(last_result):
        print(
            "cloud_tick: exiting 6: every channel scan failed (check the YouTube key/quota)",
            file=sys.stderr,
        )
        reasons = "\n".join(list(getattr(last_result, "errors", []))[:3])
        _save_error(store, SCAN_FAILED_EXIT, f"every channel scan failed\n{reasons}")
        return SCAN_FAILED_EXIT
    if rc == 0:
        # Not on a skip above: a job that hangs every time would look healthy
        # whenever the next one found its lock.
        print(JOB_OK_LINE)
    return rc


def main() -> None:
    bucket = os.environ.get(BUCKET_ENV_VAR)
    store = S3ObjectStore(bucket) if bucket else None
    try:
        code = run(store=store)
    except Exception as e:
        if store is not None:
            _save_error(store, 1, describe(e))
        raise
    sys.exit(code)


if __name__ == "__main__":
    main()
