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
from collections.abc import Callable, Sequence

from fpl_oracle.ingest.cloud_sync import (
    LockHeldError,
    ObjectStore,
    S3Lock,
    S3ObjectStore,
    pull_all,
    push_all,
)

BUCKET_ENV_VAR = "DATA_BUCKET"


LOST_LOCK_EXIT = 3


RENEW_ATTEMPTS = 3
RENEW_RETRY_SLEEP = 1.0


def _heartbeat(lock: S3Lock, stop: threading.Event, interval: float) -> None:
    """Renew until stopped. A transient error (network blip) is logged and the
    loop continues; only a real precondition loss (`renew()` is False) ends it."""
    while not stop.wait(interval):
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


def run(
    argv: Sequence[str] | None = None,
    *,
    store: ObjectStore | None = None,
    tick_main: Callable[[list[str]], int] | None = None,
    lock: S3Lock | None = None,
    heartbeat_interval: float | None = None,
    retry_sleep: Callable[[float], None] = time.sleep,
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

    if store is None:
        bucket = os.environ.get(BUCKET_ENV_VAR)
        if not bucket:
            print(f"cloud_tick: {BUCKET_ENV_VAR} is not set", file=sys.stderr)
            return 2
        store = S3ObjectStore(bucket)
    if tick_main is None:
        from fpl_oracle.ingest.autopilot import main as tick_main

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
    interval = (
        heartbeat_interval if heartbeat_interval is not None else lock.ttl.total_seconds() / 6
    )
    stop = threading.Event()
    beat = threading.Thread(target=_heartbeat, args=(lock, stop, interval), daemon=True)
    lost = False
    rc = 0
    try:
        pulled = pull_all(store)
        print(f"cloud_tick: pulled {pulled.transferred} files ({pulled.skipped} unchanged)")
        beat.start()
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
    return LOST_LOCK_EXIT if lost else rc


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
