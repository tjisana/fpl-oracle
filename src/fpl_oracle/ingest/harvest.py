"""Unattended, idempotent transcript harvest for one gameweek.

    uv run python -m fpl_oracle.ingest.harvest --gameweek 9 [--dry-run] [--backstop-hours 6]

Spec: docs/harvest-spec.md. One command that can run many times a day (by
hand now, by a scheduler later) and, for the target gameweek, leaves a
usable transcript in the on-disk cache (`data/transcripts/`) for as many
creators' final videos as possible, spending the scarce Gemini request
budget where it adds the most.

WHY IT EXISTS. On GW8 the Gemini free tier (5 requests/min, ~20/day per
model, plus 503s) failed all 14 transcripts, and ten of twelve final videos
land on the same day. This module treats the daily request budget as a
first-class resource: it counts every attempt that reaches the API (failed
ones too — Google does not say they are free), orders work by creator
weight, and routes anything the budget cannot cover to YouTube captions.

SELECTION, FETCHING, WEIGHTS ARE REUSED, NOT REIMPLEMENTED:
`extract.run_extract.select_videos` picks each creator's video;
`ingest.gemini_transcripts.read_video_via_gemini` reads it (through a thin
seam that lets this module count requests and choose the model);
`ingest.transcripts.fetch_transcript` scrapes captions; `Creator.weight`
(from `roster.weights`) orders the work.

Per-video state lives in `data/ingest_state/{gameweek}.json`. The Gemini
request counters live in ONE shared file, `data/ingest_state/gemini_usage.json`
(model -> Pacific quota day -> count, plus per-model exhausted-for-day flags),
because Google's limits are per project and per model, not per gameweek.
Quota day = the calendar day in America/Los_Angeles (daily limits reset at
midnight Pacific). All writes are atomic (unique temp file in the same
directory + rename), and a non-blocking `flock` on
`data/ingest_state/harvest.lock` is held for the whole run, so overlapping
invocations fail fast instead of double-spending.

KNOWN LIMITATIONS / DEFERRED:
- Gemini calls made by `run_extract` or `warm_cache` do NOT go through this
  counter, so they can spend budget the harvester believes it still has.
- An unknown video duration is costed at 1 request; a long video with an
  unknown duration may cost more (and 429) than planned.
- 429 daily-vs-minute is decided by substring heuristics on the error text
  (`classify_gemini_error`); parsing RetryInfo / quotaId from the structured
  error details is a later improvement.
- Atomic writes use `mkstemp` (0600 permissions) and do not fsync the
  directory after `os.replace`.
- `retry_delay` may sleep after the last attempt; `vs.attempts` is
  incremented even when the budget gate aborts before any request.
- `--dry-run` spends no Gemini request but still calls the YouTube API for
  video selection (the same as `run_extract --dry-run`).
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import math
import os
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

import httpx
import requests
from dotenv import load_dotenv
from pydantic import BaseModel, Field, ValidationError
from rich.console import Console
from rich.table import Table
from youtube_transcript_api import RequestBlocked, YouTubeRequestFailed

from fpl_oracle.ingest.gemini_transcripts import (
    CHUNK_SECONDS,
    GEMINI_API_KEY_ENV_VAR,
    GEMINI_FREE_API_KEY_ENV_VAR,
    CutShortError,
    VideoTooLongError,
    free_only_enabled,
    gemini_api_key_present,
    max_video_seconds,
    read_video_via_gemini,
)
from fpl_oracle.ingest.transcripts import (
    DEFAULT_TRANSCRIPT_DIR,
    Transcript,
    fetch_transcript,
    load_transcript,
    save_transcript,
)
from fpl_oracle.roster.weights import DEFAULT_TIER2_WEIGHT

logger = logging.getLogger(__name__)

DEFAULT_STATE_DIR = Path("data/ingest_state")

# A budget "slot" is `<model>` (the paid key, GEMINI_API_KEY) or
# `<model>@free` (the unbilled project's key, GEMINI_API_KEY_FREE). Google's
# limits are per project, so each key gets its own counter in the usage file;
# the plain model name keeps its existing paid-key history. Slots are tried in
# mapping order, so the free slot comes first: free allowance, then paid.
FREE_SLOT_SUFFIX = "@free"

# Paid Tier 1 (prepay) since 2026-12-12 (limit 100/day). The free tier is
# 20/day; we use 18 of it, leaving a margin.
PAID_SLOT_LIMIT = 100
FREE_SLOT_LIMIT = 18
DEFAULT_GEMINI_DAILY_LIMITS: Mapping[str, int] = {"gemini-3.5-flash": PAID_SLOT_LIMIT}
# Models that get a `@free` slot, in the order tried. The extra one is a
# fallback for when the primary is overloaded; it has no paid slot.
FALLBACK_FREE_MODEL = "gemini-3.8-flash"
FREE_SLOT_MODELS: tuple[str, ...] = (*DEFAULT_GEMINI_DAILY_LIMITS, FALLBACK_FREE_MODEL)
FALLBACK_SLOT = f"{FALLBACK_FREE_MODEL}{FREE_SLOT_SUFFIX}"

# After a 503 / UNAVAILABLE a FREE slot is left alone this long, so hourly runs
# do not burn its daily budget on an overloaded model. Under 2 h on purpose:
# hourly ticks drift, and failures land minutes after a tick starts.
SLOT_COOLDOWN = timedelta(minutes=100)
SLOT_COOLDOWN_NEAR_DEADLINE = timedelta(minutes=30)
NEAR_DEADLINE_HOURS = 24.0
COOLDOWN_WAIT_PREFIX = "gemini cooling down"

# `last_error` text of a video waiting for Gemini quota (autopilot_budget keys
# its quota-wait reporting on these).
QUOTA_WAIT_FREE = "free quota exhausted"
QUOTA_WAIT_PAID = "daily Gemini budget used up"


def slot_model(slot: str) -> str:
    """The Gemini model name behind a budget slot."""
    return slot.removesuffix(FREE_SLOT_SUFFIX)


def slot_key_env(slot: str) -> str:
    """The environment variable holding the API key a slot spends. In free-only
    mode a paid slot is refused outright."""
    if free_only_enabled() and not slot.endswith(FREE_SLOT_SUFFIX):
        raise ValueError(f"paid slot {slot!r} is not allowed when free-only is set")
    return (
        GEMINI_FREE_API_KEY_ENV_VAR if slot.endswith(FREE_SLOT_SUFFIX) else GEMINI_API_KEY_ENV_VAR
    )


def default_gemini_limits() -> dict[str, int]:
    """The configured slots, free first: the `<model>@free` slots (primary
    then fallback) are added only when GEMINI_API_KEY_FREE is set. The paid
    slot (primary model only) is kept unless a free key exists WITHOUT a paid
    one (then there is nothing to pay with).

    With FPL_GEMINI_FREE_ONLY set, only the free slots are returned (an empty
    mapping when no free key exists: Gemini is simply unavailable)."""
    load_dotenv()
    has_free = bool(os.environ.get(GEMINI_FREE_API_KEY_ENV_VAR))
    limits: dict[str, int] = (
        {f"{m}{FREE_SLOT_SUFFIX}": FREE_SLOT_LIMIT for m in FREE_SLOT_MODELS} if has_free else {}
    )
    if free_only_enabled():
        return limits
    if os.environ.get(GEMINI_API_KEY_ENV_VAR) or not has_free:
        limits.update(DEFAULT_GEMINI_DAILY_LIMITS)
    return limits


QUOTA_TZ = ZoneInfo("America/Los_Angeles")

# 503 / timeout backoff, indexed by how many attempts have failed so far
# (the last entry repeats).
RETRY_BACKOFF: tuple[timedelta, ...] = (
    timedelta(minutes=30),
    timedelta(hours=2),
    timedelta(hours=6),
)

# Within NEAR_DEADLINE_HOURS a retry never waits longer than this after a 503 /
# cooling slot. Other transient failures get the cap only the first few times.
RETRY_BACKOFF_NEAR_DEADLINE_CAP = timedelta(hours=1)
NEAR_DEADLINE_CAPPED_FAILURES = 3

# Runs in one Pacific day with a definite (non-transient, non-quota) error
# before Gemini is given up on that video for the day.
MAX_ERROR_RUNS_PER_DAY = 2

# Timeouts on this many different videos stop all Gemini requests for the rest
# of the run/tick (each one can hold a tick for many minutes).
MAX_TIMED_OUT_VIDEOS = 2
GEMINI_PAUSED_PREFIX = "gemini paused this tick"

# One per-minute-quota window plus margin (the cap is per minute).
PER_MINUTE_429_SLEEP_SECONDS = 65.0

# Gap between caption scrapes. Captions have IP-blocked this machine before.
CAPTION_PACING_SECONDS = 2.0

DEFAULT_BACKSTOP_HOURS = 6.0

# "Fewer than half the weight has a transcript within 12 h of the deadline"
# prints a loud warning (the hook for ntfy later).
WARN_WITHIN_HOURS = 12.0
WARN_BELOW_WEIGHT_FRACTION = 0.5

# Reasons recorded in `fell_back_reason` when a video goes to captions.
REASON_BUDGET = "budget"
REASON_DAILY_LIMIT = "gemini_daily_limit"
REASON_TOO_LONG = "too_long"
REASON_BACKSTOP = "deadline_backstop"
REASON_GEMINI_ERROR = "gemini_error"
REASON_GEMINI_UNAVAILABLE = "gemini_unavailable"


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------


class VideoState(BaseModel):
    video_id: str
    creator_id: str
    status: Literal["pending", "ok", "failed"] = "pending"
    source: str | None = None
    attempts: int = 0
    gemini_requests_used: int = 0
    # 503 / timeout count only; drives the 30 min -> 2 h -> 6 h backoff step.
    transient_failures: int = 0
    # How many of those came from a 503 or a cooling slot (not the video).
    overload_failures: int = 0
    # Pacific quota day on which Gemini failed this video with a non-capacity
    # error; Gemini is skipped for it for the rest of that day (captions are
    # still allowed on later runs). Deliberately not `retry_after`, which
    # would also block captions.
    gemini_error_day: str | None = None
    # Runs on `error_runs_day` in which some slot gave a definite error.
    error_runs_day: str | None = None
    error_runs: int = 0
    last_error: str | None = None
    retry_after: datetime | None = None
    fell_back_reason: str | None = None


class HarvestState(BaseModel):
    """Per-gameweek state: per-video fields only. The Gemini request
    counters are NOT here — quotas are per project/model/day, not per
    gameweek, so they live in the shared `GeminiUsageFile`."""

    gameweek: int
    updated_at: datetime | None = None
    videos: dict[str, VideoState] = Field(default_factory=dict)


class ModelUsage(BaseModel):
    requests: dict[str, int] = Field(default_factory=dict)  # Pacific quota day -> count
    # Days on which a daily 429 fired: done for that day whatever our count says.
    exhausted_days: list[str] = Field(default_factory=list)
    # Days on which a key-level error (401, API_KEY_INVALID, ...) hit this
    # model: callers that run unattended skip Gemini for the rest of that day
    # instead of burning a counted request per run. A success clears them.
    key_failed_days: list[str] = Field(default_factory=list)
    # Not chosen before this time (set by a transient failure).
    cooldown_until: datetime | None = None


class GeminiUsageFile(BaseModel):
    """data/ingest_state/gemini_usage.json: model -> quota day -> requests,
    shared by every gameweek's harvest (Google's limits are per project and
    per model, per Pacific calendar day)."""

    models: dict[str, ModelUsage] = Field(default_factory=dict)

    def _model(self, model: str) -> ModelUsage:
        return self.models.setdefault(model, ModelUsage())

    def used(self, model: str, day: str) -> int:
        return self.models[model].requests.get(day, 0) if model in self.models else 0

    def is_exhausted(self, model: str, day: str) -> bool:
        return model in self.models and day in self.models[model].exhausted_days

    def add_request(self, model: str, day: str) -> None:
        usage = self._model(model)
        usage.requests[day] = usage.requests.get(day, 0) + 1

    def key_failed(self, model: str, day: str) -> bool:
        return model in self.models and day in self.models[model].key_failed_days

    def mark_key_failed(self, model: str, day: str) -> None:
        usage = self._model(model)
        if day not in usage.key_failed_days:
            usage.key_failed_days.append(day)

    def clear_key_failed(self, model: str) -> None:
        if model in self.models:
            self.models[model].key_failed_days.clear()

    def cooling_until(self, model: str, now: datetime) -> datetime | None:
        """When the slot's cooldown ends, or None if it is not cooling."""
        usage = self.models.get(model)
        if usage is None or usage.cooldown_until is None or usage.cooldown_until <= now:
            return None
        return usage.cooldown_until

    def set_cooldown(self, model: str, until: datetime) -> None:
        self._model(model).cooldown_until = until

    def clear_cooldown(self, model: str) -> None:
        if model in self.models:
            self.models[model].cooldown_until = None

    def mark_exhausted(self, model: str, day: str) -> None:
        usage = self._model(model)
        if day not in usage.exhausted_days:
            usage.exhausted_days.append(day)


def state_path(gameweek: int, state_dir: Path = DEFAULT_STATE_DIR) -> Path:
    return state_dir / f"{gameweek}.json"


def usage_path(state_dir: Path = DEFAULT_STATE_DIR) -> Path:
    return state_dir / "gemini_usage.json"


def lock_path(state_dir: Path = DEFAULT_STATE_DIR) -> Path:
    return state_dir / "harvest.lock"


def _atomic_write(path: Path, text: str) -> None:
    """Unique temp file in the same directory, fsync, rename over `path`. A
    crash at any point leaves either the old file or the new one, never a
    torso; concurrent writers cannot collide on a temp name."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# Public alias for sibling modules (autopilot ledger) that need the same
# crash-safe write.
atomic_write = _atomic_write


def load_state(gameweek: int, state_dir: Path = DEFAULT_STATE_DIR) -> HarvestState:
    """The stored per-gameweek state, or a fresh one if there is no file."""
    path = state_path(gameweek, state_dir)
    if not path.exists():
        return HarvestState(gameweek=gameweek)
    try:
        return HarvestState.model_validate_json(path.read_text())
    except (ValidationError, ValueError, OSError) as e:
        raise RuntimeError(
            f"harvest: state file {path} is unreadable ({type(e).__name__}); "
            "fix or delete it by hand"
        ) from e


def save_state(state: HarvestState, state_dir: Path = DEFAULT_STATE_DIR) -> Path:
    path = state_path(state.gameweek, state_dir)
    _atomic_write(path, state.model_dump_json(indent=2))
    return path


def load_usage(state_dir: Path = DEFAULT_STATE_DIR) -> GeminiUsageFile:
    """The shared Gemini counters. An UNREADABLE file raises rather than
    resetting: silently starting from zero could overspend the quota.
    Writes are atomic, so this means a hand edit or damage."""
    path = usage_path(state_dir)
    if not path.exists():
        return GeminiUsageFile()
    try:
        return GeminiUsageFile.model_validate_json(path.read_text())
    except (ValidationError, ValueError, OSError) as e:
        raise RuntimeError(
            f"harvest: usage file {path} is unreadable ({type(e).__name__}); "
            "refusing to start from zero (it holds the Gemini request counters) — "
            "fix or delete it by hand"
        ) from e


def save_usage(usage: GeminiUsageFile, state_dir: Path = DEFAULT_STATE_DIR) -> Path:
    path = usage_path(state_dir)
    _atomic_write(path, usage.model_dump_json(indent=2))
    return path


class HarvestLockedError(RuntimeError):
    """Another harvest run holds the lock."""


@contextlib.contextmanager
def run_lock(state_dir: Path = DEFAULT_STATE_DIR) -> Iterator[None]:
    """Exclusive, non-blocking flock for the whole run, so overlapping
    invocations (cron + a manual run) cannot both spend the budget or
    clobber state. Fails fast if held."""
    state_dir.mkdir(parents=True, exist_ok=True)
    path = lock_path(state_dir)
    with path.open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise HarvestLockedError(
                f"harvest: another run holds {path}; refusing to overlap (try again later)"
            ) from e
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# --------------------------------------------------------------------------
# Inputs / config
# --------------------------------------------------------------------------


class VideoRef(BaseModel):
    video_id: str
    title: str
    duration_seconds: int | None = None


class CreatorTarget(BaseModel):
    """One creator's harvest target: the final video selected for them
    (None if none was found yet), and their weight."""

    creator_id: str
    name: str
    weight: float
    video: VideoRef | None = None
    selection_error: str | None = None


class HarvestConfig(BaseModel):
    gemini_daily_limits: dict[str, int] = Field(default_factory=default_gemini_limits)
    backstop_hours: float = DEFAULT_BACKSTOP_HOURS
    state_dir: Path = DEFAULT_STATE_DIR
    transcript_dir: Path = DEFAULT_TRANSCRIPT_DIR


class GeminiFailure(StrEnum):
    TRANSIENT = "transient"  # 5xx / timeout / connection trouble
    RATE_MINUTE = "rate_minute"  # 429, per-minute quota
    RATE_DAILY = "rate_daily"  # 429, per-day quota
    OTHER = "other"


def classify_gemini_error(error: BaseException) -> GeminiFailure:
    """Bucket a Gemini failure by duck-typing (`code` / `status` attributes
    of google.genai's APIError) so this module needs no SDK import and tests
    can raise plain stand-ins.

    A 429 is DAILY if its text names a per-day quota ("GenerateRequestsPerDay...",
    "per day", "daily"); every other 429 is treated as per-minute."""
    code = getattr(error, "code", None)
    status = str(getattr(error, "status", "") or "").upper()
    text = str(error).lower()
    if code == 429 or status == "RESOURCE_EXHAUSTED":
        if "perday" in text or "per day" in text or "daily" in text:
            return GeminiFailure.RATE_DAILY
        return GeminiFailure.RATE_MINUTE
    if (
        code in (500, 502, 503, 504)
        or status in ("UNAVAILABLE", "INTERNAL", "DEADLINE_EXCEEDED")
        or isinstance(error, TimeoutError | httpx.TimeoutException | httpx.TransportError)
    ):
        return GeminiFailure.TRANSIENT
    return GeminiFailure.OTHER


def is_overloaded(error: BaseException) -> bool:
    """503 / UNAVAILABLE: the model itself is overloaded (the only failure that
    cools a slot down)."""
    return (
        getattr(error, "code", None) == 503
        or str(getattr(error, "status", "") or "").upper() == "UNAVAILABLE"
    )


def is_key_level_error(error: BaseException) -> bool:
    """True if a Gemini failure says the API KEY / project itself is unusable
    (HTTP 401, API_KEY_INVALID, SERVICE_DISABLED, "API has not been used"):
    every other video would fail the same way, so Gemini is switched off for
    the run. A bare 403 / PERMISSION_DENIED is NOT key-level: a private,
    members-only or not-yet-premiered video produces it, so it is a
    per-video error."""
    code = getattr(error, "code", None)
    text = f"{getattr(error, 'status', '')} {error}".upper()
    return (
        code == 401
        or "API_KEY_INVALID" in text
        or "SERVICE_DISABLED" in text
        or "API HAS NOT BEEN USED" in text
    )


@dataclass
class RunFlags:
    """State a caller can carry ACROSS several `run_harvest` calls (autopilot
    runs one call per video): in = how to start, out = how the run ended.

    gemini_available: None = check the key at the start; after the run, False
        if Gemini was found unusable (no key, or a key-level API error).
    captions_blocked: the "never loop on a block" circuit breaker.
    max_requests: hard cap on Gemini requests THIS call may send (a 429
        retry cannot overshoot it); None = no cap. Hitting it leaves the
        video pending instead of falling back to captions.
    """

    gemini_available: bool | None = None
    captions_blocked: bool = False
    max_requests: int | None = None
    # Caption scrapes made so far: carried so the pacing gap applies between
    # videos as well as within one call.
    caption_calls: int = 0
    # Why Gemini is switched off, if the caller did it on purpose (e.g.
    # "budget"); recorded as `fell_back_reason`. None = "gemini_unavailable".
    gemini_off_reason: str | None = None
    # Videos whose Gemini request timed out, carried across the calls of a tick.
    timed_out: set[str] = field(default_factory=set)
    # No new video starts on Gemini after this time; None = no cutoff.
    start_cutoff: datetime | None = None
    # Extra per-slot request ceilings for this call (the final-window reserve).
    slot_caps: dict[str, int] = field(default_factory=dict)


class BudgetExhaustedError(Exception):
    """Raised from the per-request gate when the model's daily budget is
    spent; aborts the read before the request is made."""


class GeminiReader(Protocol):
    def __call__(
        self,
        video_id: str,
        duration_seconds: float | None,
        /,
        *,
        model: str,
        before_request: Callable[[], None],
        retry_delay: Callable[[Exception, int], float | None],
        sleep: Callable[[float], None],
    ) -> Transcript: ...


def default_gemini_reader(
    video_id: str,
    duration_seconds: float | None,
    *,
    model: str,
    before_request: Callable[[], None],
    retry_delay: Callable[[Exception, int], float | None],
    sleep: Callable[[float], None],
) -> Transcript:
    """The real reader: at most 2 attempts per window (the second only after
    a per-minute 429 and its sleep — see `_retry_delay`)."""
    return read_video_via_gemini(
        video_id,
        duration_seconds,
        model=slot_model(model),
        api_key_env=slot_key_env(model),
        max_attempts=2,
        before_request=before_request,
        retry_delay=retry_delay,
        sleep=sleep,
    )


type CaptionReader = Callable[[str], Transcript | None]


def default_caption_reader(video_id: str) -> Transcript | None:
    return fetch_transcript(video_id)


def _retry_delay(error: Exception, attempt: int) -> float | None:
    """Gemini retry policy: ONLY a per-minute 429 or a transcript cut short earns
    a retry, once (the first attempt of a window), after one quota window's
    sleep. 503s and everything else are not retried in-run."""
    if attempt == 1 and (
        isinstance(error, CutShortError)
        or classify_gemini_error(error) is GeminiFailure.RATE_MINUTE
    ):
        return PER_MINUTE_429_SLEEP_SECONDS
    return None


# --------------------------------------------------------------------------
# Decision helpers (shared by the real run and --dry-run)
# --------------------------------------------------------------------------


def quota_day(now: datetime) -> str:
    return now.astimezone(QUOTA_TZ).date().isoformat()


def request_cost(duration_seconds: float | None) -> int | None:
    """Gemini requests a video costs: one per 30-minute window
    (`ceil(duration/1800)`); unknown duration is a single request. None
    when the video exceeds the reader's length ceiling (never sent)."""
    if duration_seconds is None:
        return 1
    if duration_seconds > max_video_seconds():
        return None
    return max(1, math.ceil(duration_seconds / CHUNK_SECONDS)) if duration_seconds > 0 else 1


def _remaining(usage: GeminiUsageFile, model: str, limits: Mapping[str, int], day: str) -> int:
    if usage.is_exhausted(model, day):
        return 0
    return max(0, limits[model] - usage.used(model, day))


def choose_model(
    usage: GeminiUsageFile,
    limits: Mapping[str, int],
    day: str,
    cost: int,
    skip: Sequence[str] = (),
    *,
    now: datetime,
) -> str | None:
    """The first configured model (in config order) that is not cooling down
    and whose remaining budget covers `cost` whole requests, or None."""
    for model in limits:
        if model in skip or usage.cooling_until(model, now) is not None:
            continue
        if _remaining(usage, model, limits, day) >= cost:
            return model
    return None


def cooldown_wait(
    usage: GeminiUsageFile,
    limits: Mapping[str, int],
    day: str,
    cost: int,
    skip: Sequence[str] = (),
    *,
    now: datetime,
) -> datetime | None:
    """The earliest end of cooldown among slots that could otherwise take a
    `cost`-request video, or None when cooldown is not what is in the way."""
    return min(
        (
            until
            for model in limits
            if model not in skip
            and _remaining(usage, model, limits, day) >= cost
            and (until := usage.cooling_until(model, now)) is not None
        ),
        default=None,
    )


def is_split_budget(
    usage: GeminiUsageFile,
    limits: Mapping[str, int],
    day: str,
    cost: int,
    skip: Sequence[str] = (),
) -> bool:
    """True when the slots together have `cost` requests left but no single one
    does (a video is read on one slot only)."""
    left = [_remaining(usage, m, limits, day) for m in limits if m not in skip]
    return bool(left) and max(left) < cost <= sum(left)


def quota_wait_label() -> str:
    return QUOTA_WAIT_FREE if free_only_enabled() else QUOTA_WAIT_PAID


def is_near_deadline(deadline: datetime | None, now: datetime) -> bool:
    hours = hours_to(deadline, now)
    return hours is not None and hours <= NEAR_DEADLINE_HOURS


def cooldown_for(deadline: datetime | None, now: datetime) -> timedelta:
    return SLOT_COOLDOWN_NEAR_DEADLINE if is_near_deadline(deadline, now) else SLOT_COOLDOWN


def no_gemini_reason(
    usage: GeminiUsageFile, limits: Mapping[str, int], day: str, cost: int | None
) -> str:
    if cost is None:
        return REASON_TOO_LONG
    if not limits:
        return REASON_GEMINI_UNAVAILABLE
    if all(usage.is_exhausted(m, day) for m in limits):
        return REASON_DAILY_LIMIT
    return REASON_BUDGET


def hours_to(deadline: datetime | None, now: datetime) -> float | None:
    if deadline is None:
        return None
    return (deadline - now).total_seconds() / 3600


def in_backstop(deadline: datetime | None, now: datetime, backstop_hours: float) -> bool:
    hours = hours_to(deadline, now)
    return hours is not None and hours <= backstop_hours


def deadline_for_gameweek(events: Sequence[Mapping[str, object]], gameweek: int) -> datetime | None:
    """`deadline_time` of `gameweek` from a bootstrap-static `events`
    payload (ISO-8601 UTC, trailing Z), or None if absent."""
    for event in events:
        if event.get("id") == gameweek:
            raw = event.get("deadline_time")
            if isinstance(raw, str):
                return datetime.fromisoformat(raw)
    return None


def _order_by_weight(targets: Sequence[CreatorTarget]) -> list[CreatorTarget]:
    return sorted(
        (t for t in targets if t.video is not None), key=lambda t: (-t.weight, t.creator_id)
    )


# --------------------------------------------------------------------------
# Result
# --------------------------------------------------------------------------


class ReportRow(BaseModel):
    creator_id: str
    weight: float
    video_id: str | None
    title: str | None
    source: str | None
    status: str
    note: str = ""


class HarvestResult(BaseModel):
    gameweek: int
    dry_run: bool
    hours_to_deadline: float | None
    rows: list[ReportRow]
    no_transcript: list[str]
    weight_covered_fraction: float
    warn_low_coverage: bool
    gemini_requests_this_run: int
    gemini_budget_left: dict[str, int]


# --------------------------------------------------------------------------
# The harvest
# --------------------------------------------------------------------------


class _Harvester:
    def __init__(
        self,
        gameweek: int,
        targets: Sequence[CreatorTarget],
        deadline: datetime | None,
        config: HarvestConfig,
        *,
        now: Callable[[], datetime],
        sleep: Callable[[float], None],
        gemini_reader: GeminiReader,
        caption_reader: CaptionReader,
        gemini_available: bool,
        captions_enabled: bool = True,
        max_requests: int | None = None,
        captions_blocked: bool = False,
        caption_calls: int = 0,
        gemini_off_reason: str | None = None,
        timed_out: set[str] | None = None,
        start_cutoff: datetime | None = None,
        slot_caps: Mapping[str, int] | None = None,
    ) -> None:
        self.gemini_off_reason = gemini_off_reason
        self.gameweek = gameweek
        self.max_requests = max_requests
        self.allowance_hit = False
        # False = Gemini only (autopilot --no-captions): a video Gemini
        # cannot cover is left pending with `fell_back_reason` set, and the
        # caption scraper is never called.
        self.captions_enabled = captions_enabled
        self.targets = list(targets)
        self.deadline = deadline
        self.config = config
        self.now = now
        self.sleep = sleep
        self.gemini_reader = gemini_reader
        self.caption_reader = caption_reader
        self.state = load_state(gameweek, config.state_dir)
        self.captions_blocked = captions_blocked
        self.caption_calls = caption_calls
        self.requests_this_run = 0
        caps = slot_caps or {}
        self.limits = {m: min(n, caps.get(m, n)) for m, n in config.gemini_daily_limits.items()}
        self.timed_out = timed_out if timed_out is not None else set()
        self.start_cutoff = start_cutoff
        # Videos with a definite error this run -> Pacific day it was sent.
        self.definite_errors: dict[str, str] = {}
        # Videos a PAID slot gave a non-transient error for: final at once.
        self.paid_final: set[str] = set()
        self.usage = load_usage(config.state_dir)
        self.gemini_available = gemini_available
        # Videos for which some slot failed transiently during this run.
        self.transient_videos: set[str] = set()
        # Videos for which some slot returned 503 during this run.
        self.overloaded_videos: set[str] = set()
        # Slots whose key a key-level error already took out. With several
        # slots, a dead one is skipped for the rest of the Pacific day (also
        # across runs: autopilot builds a harvester per video) while the
        # others carry on; Gemini is off only when every slot is dead. A
        # single-slot setup keeps the old behaviour (no pre-skip).
        today = quota_day(now())
        self.dead_slots: set[str] = (
            {m for m in self.limits if self.usage.key_failed(m, today)}
            if len(self.limits) > 1
            else set()
        )

    # -- persistence ------------------------------------------------------

    def _save(self) -> None:
        self.state.updated_at = self.now()
        save_state(self.state, self.config.state_dir)

    def _save_usage(self) -> None:
        save_usage(self.usage, self.config.state_dir)

    # -- the run ----------------------------------------------------------

    def run(self) -> None:
        pending = self._sync_state_with_cache()
        for target in _order_by_weight(pending):
            self._harvest_with_gemini_first(target)
        self._backstop_pass()

    def _sync_state_with_cache(self) -> list[CreatorTarget]:
        """Register each target's video in the state, mark videos whose
        transcript is already cached as done, and return the targets still
        needing work. A rerun with everything cached writes nothing."""
        dirty = False
        pending: list[CreatorTarget] = []
        for target in self.targets:
            if target.video is None:
                continue
            vid = target.video.video_id
            vs = self.state.videos.get(vid)
            if vs is None:
                vs = VideoState(video_id=vid, creator_id=target.creator_id)
                self.state.videos[vid] = vs
                dirty = True
            cached = load_transcript(vid, dir=self.config.transcript_dir)
            if cached is not None:
                if vs.status != "ok" or vs.source != cached.source:
                    vs.status = "ok"
                    vs.source = cached.source
                    vs.last_error = None
                    vs.retry_after = None
                    dirty = True
                if cached.source != "youtube-captions" and vs.fell_back_reason is not None:
                    vs.fell_back_reason = None  # a Gemini-read video was not a fallback
                    dirty = True
                continue
            if vs.status in ("ok", "failed"):
                # "ok" with the cache file gone needs work again. "failed"
                # (captions found nothing) is retried on every run: YouTube's
                # auto-captions can appear hours after upload, and Gemini
                # budget may have freed up.
                vs.status = "pending"
                vs.source = None
                vs.fell_back_reason = None
                vs.retry_after = None
                vs.last_error = None
                vs.transient_failures = 0
                vs.overload_failures = 0
                dirty = True
            pending.append(target)
        if dirty:
            self._save()
        return pending

    def _harvest_with_gemini_first(self, target: CreatorTarget) -> None:
        assert target.video is not None
        vs = self.state.videos[target.video.video_id]
        if vs.status != "pending":
            return  # a prior iteration or run closed it (e.g. "failed")
        if vs.retry_after is not None and vs.retry_after > self.now():
            return  # waiting out a backoff; only the deadline backstop overrides this

        if not self.gemini_available:
            self._use_captions(target, self.gemini_off_reason or REASON_GEMINI_UNAVAILABLE)
            return

        day = quota_day(self.now())
        if vs.gemini_error_day == day:
            # Gemini already failed this video (non-capacity) today; don't
            # burn another request on it every run. Captions only.
            self._use_captions(target, REASON_GEMINI_ERROR)
            return
        cost = request_cost(target.video.duration_seconds)
        if cost is not None:
            cut = self.start_cutoff is not None and self.now() >= self.start_cutoff
            if cut or self._paused():
                why = "tick running too long" if cut else "repeated timeouts"
                vs.last_error = f"{GEMINI_PAUSED_PREFIX} ({why}); left pending"
                self._save()
                return
        self._try_slots(target, vs, day, cost)
        self._count_error_run(target, vs)

    def _paused(self) -> bool:
        return len(self.timed_out) >= MAX_TIMED_OUT_VIDEOS

    def _overloaded(self, video_id: str, video: VideoRef | None) -> bool:
        """True if a 503 hit this video in this run, or a slot that could take
        it is cooling down."""
        if video_id in self.overloaded_videos:
            return True
        cost = request_cost(video.duration_seconds) if video else None
        now = self.now()
        return (
            cost is not None
            and cooldown_wait(
                self.usage, self.limits, quota_day(now), cost, [*self.dead_slots], now=now
            )
            is not None
        )

    def _count_error_run(self, target: CreatorTarget, vs: VideoState) -> None:
        """After the second run in a day with a definite error, stop sending
        this video to Gemini for the day, however the other slots fared."""
        assert target.video is not None
        day = self.definite_errors.pop(vs.video_id, None)
        if day is None or vs.status == "ok" or vs.gemini_error_day == day:
            return
        if self._overloaded(vs.video_id, target.video):
            return  # the other slot could not give its verdict yet
        if vs.error_runs_day != day:
            vs.error_runs_day, vs.error_runs = day, 0
        vs.error_runs += 1
        if vs.error_runs < MAX_ERROR_RUNS_PER_DAY:
            self._save()
            return
        vs.gemini_error_day = day
        vs.retry_after = None
        self._use_captions(target, REASON_GEMINI_ERROR)

    def _try_slots(self, target: CreatorTarget, vs: VideoState, day: str, cost: int | None) -> None:
        tried: list[str] = []
        while True:
            model = (
                choose_model(
                    self.usage,
                    self.limits,
                    day,
                    cost,
                    [*tried, *self.dead_slots],
                    now=self.now(),
                )
                if cost is not None
                else None
            )
            if model is None:
                if self.allowance_hit:
                    return  # the caller's request cap, not a Gemini problem: stay pending
                if cost is not None:
                    until = cooldown_wait(
                        self.usage, self.limits, day, cost, [*self.dead_slots], now=self.now()
                    )
                    retryable = vs.video_id not in self.paid_final
                    if retryable and (
                        vs.video_id in self.transient_videos or (tried and until is not None)
                    ):
                        # Capacity trouble, not this video: retry, no captions.
                        self._retry_after_transient(vs, target.video)
                        return
                    if retryable and until is not None:
                        # Only cooldown is in the way: no captions, stay pending.
                        vs.last_error = (
                            f"{COOLDOWN_WAIT_PREFIX} until "
                            f"{until.isoformat(timespec='minutes')}; left pending"
                        )
                        self._save()
                        return
                    if is_split_budget(self.usage, self.limits, day, cost, [*self.dead_slots]):
                        vs.last_error = quota_wait_label()
                        self._save()
                        return
                reason = no_gemini_reason(self.usage, self.limits, day, cost)
                self._use_captions(target, reason)
                return
            tried.append(model)
            outcome = self._try_gemini(target, model)
            if outcome == "next_model":
                day = quota_day(self.now())
                continue
            if outcome == "too_long":
                self._use_captions(target, REASON_TOO_LONG)
            elif outcome == "error":
                self._use_captions(target, REASON_GEMINI_ERROR)
            return

    def _retry_after_transient(self, vs: VideoState, video: VideoRef | None) -> None:
        """Escalating per-video backoff, capped near the deadline."""
        vs.transient_failures += 1
        delay = RETRY_BACKOFF[min(vs.transient_failures, len(RETRY_BACKOFF)) - 1]
        now = self.now()
        overload = self._overloaded(vs.video_id, video)
        if overload:
            vs.overload_failures += 1
        others = vs.transient_failures - vs.overload_failures
        if (overload or others <= NEAR_DEADLINE_CAPPED_FAILURES) and is_near_deadline(
            self.deadline, now
        ):
            delay = min(delay, RETRY_BACKOFF_NEAR_DEADLINE_CAP)
        vs.retry_after = now + delay
        self._save()

    def _awaiting_capacity(self, video_id: str, video: VideoRef | None) -> bool:
        """True if a failure now should be retried rather than blamed on the
        video: a slot failed transiently for it in this run, or a slot that
        could take it is cooling down."""
        return video_id in self.transient_videos or self._overloaded(video_id, video)

    def _can_hand_over(self, slot: str, duration_seconds: float | None) -> bool:
        """True if a LATER slot is alive, not cooling and has budget for this
        whole video."""
        cost = request_cost(duration_seconds)
        if cost is None:
            return False
        slots = list(self.limits)
        later = {
            s: self.limits[s] for s in slots[slots.index(slot) + 1 :] if s not in self.dead_slots
        }
        now = self.now()
        return choose_model(self.usage, later, quota_day(now), cost, now=now) is not None

    def _try_gemini(
        self, target: CreatorTarget, model: str
    ) -> Literal["done", "next_model", "too_long", "retry_later", "error"]:
        assert target.video is not None
        vs = self.state.videos[target.video.video_id]

        sent_days: list[str] = []  # Pacific day each request was SENT on

        def before_request() -> None:
            day = quota_day(self.now())
            if self.max_requests is not None and self.requests_this_run >= self.max_requests:
                self.allowance_hit = True
                raise BudgetExhaustedError(f"{model}: caller request cap")
            if (
                self.usage.is_exhausted(model, day)
                or self.usage.used(model, day) >= self.limits[model]
            ):
                raise BudgetExhaustedError(model)
            self.usage.add_request(model, day)
            sent_days.append(day)
            vs.gemini_requests_used += 1
            self.requests_this_run += 1
            # Persist before the call: a crash must not lose the count.
            self._save_usage()
            self._save()

        vs.attempts += 1
        try:
            transcript = self.gemini_reader(
                target.video.video_id,
                target.video.duration_seconds,
                model=model,
                before_request=before_request,
                retry_delay=_retry_delay,
                sleep=self.sleep,
            )
        except BudgetExhaustedError:
            vs.last_error = f"{model}: budget exhausted mid-video"
            self._save()
            return "next_model"
        except VideoTooLongError:
            return "too_long"
        except Exception as e:  # noqa: BLE001 - classified below; one video never kills the run
            kind = classify_gemini_error(e)
            vs.last_error = f"{model}: {kind.value}: {type(e).__name__}"
            sent = sent_days[-1] if sent_days else quota_day(self.now())
            if isinstance(e, TimeoutError | httpx.TimeoutException):
                self.timed_out.add(vs.video_id)
            if kind is GeminiFailure.TRANSIENT and is_overloaded(e):
                self.overloaded_videos.add(vs.video_id)
            if kind is GeminiFailure.OTHER and not is_key_level_error(e):
                self.definite_errors[vs.video_id] = sent
            paid = not model.endswith(FREE_SLOT_SUFFIX)
            if paid and kind in (GeminiFailure.OTHER, GeminiFailure.RATE_DAILY):
                self.paid_final.add(vs.video_id)
            if kind is GeminiFailure.RATE_DAILY:
                # The day the request was SENT, not the day the 429 was handled.
                self.usage.mark_exhausted(
                    model, sent_days[-1] if sent_days else quota_day(self.now())
                )
                self._save_usage()
                self._save()
                # Another configured model may still have budget.
                return "next_model"
            if kind is GeminiFailure.TRANSIENT:
                self.transient_videos.add(vs.video_id)
                if model.endswith(FREE_SLOT_SUFFIX) and is_overloaded(e):
                    now = self.now()
                    self.usage.set_cooldown(model, now + cooldown_for(self.deadline, now))
                    self._save_usage()
            if (
                model.endswith(FREE_SLOT_SUFFIX)
                and not is_key_level_error(e)  # handled (slot marked dead) below
                and not self._paused()
                and self._can_hand_over(model, target.video.duration_seconds)
            ):
                # The free project itself may be the problem (busy 503s,
                # per-minute limits, a no-billing region error): hand the
                # video to the next slot now instead of waiting out a backoff
                # or sending it to captions while paid budget sits unused.
                self._save()
                return "next_model"
            if kind is GeminiFailure.OTHER:
                # Not a capacity problem: waiting will not fix it. Captions now.
                if is_key_level_error(e):
                    sent_day = sent_days[-1] if sent_days else quota_day(self.now())
                    self.usage.mark_key_failed(model, sent_day)
                    self.dead_slots.add(model)
                    vs.last_error = f"{model}: api key unusable: {type(e).__name__}"
                    self._save_usage()
                    if any(slot not in self.dead_slots for slot in self.limits):
                        # Another key may still work (free key dead, paid next).
                        self._save()
                        return "next_model"
                    # Every key is dead: every other video would fail the same way.
                    self.gemini_available = False
                elif not paid and self._awaiting_capacity(vs.video_id, target.video):
                    self._retry_after_transient(vs, target.video)
                    return "retry_later"
                # Either way this video is not retried on Gemini today (so it
                # cannot re-trigger a switch-off every run). Day = when SENT.
                vs.gemini_error_day = sent_days[-1] if sent_days else quota_day(self.now())
                self._save()
                return "error"
            if kind is GeminiFailure.TRANSIENT:
                self._retry_after_transient(vs, target.video)
            else:  # a per-minute 429 that repeated after its sleep
                vs.retry_after = self.now() + RETRY_BACKOFF[0]
                self._save()
            return "retry_later"

        save_transcript(transcript, dir=self.config.transcript_dir)
        slot_usage = self.usage.models.get(model)
        if slot_usage and (slot_usage.key_failed_days or slot_usage.cooldown_until):
            self.usage.clear_key_failed(model)  # the key works again
            self.usage.clear_cooldown(model)
            self._save_usage()
        vs.status = "ok"
        vs.source = transcript.source
        vs.last_error = None
        vs.retry_after = None
        vs.fell_back_reason = None
        vs.gemini_error_day = None
        self._save()
        return "done"

    def _use_captions(self, target: CreatorTarget, reason: str) -> None:
        assert target.video is not None
        vs = self.state.videos[target.video.video_id]
        # Keep the FIRST reason: the backstop must not overwrite why this
        # video left Gemini in the first place.
        if vs.fell_back_reason is None or reason != REASON_BACKSTOP:
            vs.fell_back_reason = reason
        if not self.captions_enabled:
            vs.last_error = f"captions disabled; Gemini did not cover it ({reason})"
            self._save()
            return
        if self.captions_blocked:
            vs.last_error = "captions blocked this run (IpBlocked); left pending"
            self._save()
            return
        if self.caption_calls > 0:
            self.sleep(CAPTION_PACING_SECONDS)
        self.caption_calls += 1
        vs.attempts += 1
        try:
            transcript = self.caption_reader(target.video.video_id)
        except (
            RequestBlocked,
            YouTubeRequestFailed,
            requests.RequestException,
            httpx.HTTPError,
            OSError,
        ) as e:
            # Environmental (block or transport failure), not about this
            # video: stop ALL caption attempts this invocation and leave the
            # video pending. Never loop on a block.
            self.captions_blocked = True
            vs.last_error = f"captions unavailable: {type(e).__name__}; left pending"
            self._save()
            return
        except Exception as e:
            # Unexpected, and not evidently environmental: skip THIS video
            # (left pending, retried next run) and carry on with the next.
            # Traceback goes to the log only (no secrets on these paths), so a
            # bug in our own code is not hidden behind the type name.
            logger.warning(
                "harvest: captions for %s failed unexpectedly (%s)",
                target.video.video_id,
                type(e).__name__,
                exc_info=True,
            )
            vs.last_error = f"captions error: {type(e).__name__}; left pending"
            self._save()
            return
        if transcript is None:
            vs.status = "failed"
            vs.last_error = "no English captions available"
            self._save()
            return
        save_transcript(transcript, dir=self.config.transcript_dir)
        vs.status = "ok"
        vs.source = transcript.source
        vs.last_error = None
        vs.retry_after = None
        self._save()

    def _backstop_pass(self) -> None:
        """Deadline backstop: a selected video still without a transcript
        when the deadline is within `backstop_hours` goes to captions
        regardless of budget or retry timers."""
        if not self.captions_enabled:
            return  # the backstop IS a captions fallback
        if not in_backstop(self.deadline, self.now(), self.config.backstop_hours):
            return
        for target in _order_by_weight(self.targets):
            assert target.video is not None
            vs = self.state.videos.get(target.video.video_id)
            if vs is None or vs.status != "pending":
                continue
            if load_transcript(target.video.video_id, dir=self.config.transcript_dir):
                continue
            self._use_captions(target, REASON_BACKSTOP)

    # -- reporting --------------------------------------------------------

    def result(self) -> HarvestResult:
        return build_result(
            self.gameweek,
            self.targets,
            self.state,
            self.usage,
            self.deadline,
            self.now(),
            self.limits,
            dry_run=False,
            requests_this_run=self.requests_this_run,
        )


def build_result(
    gameweek: int,
    targets: Sequence[CreatorTarget],
    state: HarvestState,
    usage: GeminiUsageFile,
    deadline: datetime | None,
    now: datetime,
    limits: Mapping[str, int],
    *,
    dry_run: bool,
    requests_this_run: int,
    planned: Mapping[str, str] | None = None,
) -> HarvestResult:
    rows: list[ReportRow] = []
    no_transcript: list[str] = []
    total_weight = sum(t.weight for t in targets)
    covered_weight = 0.0
    for target in sorted(targets, key=lambda t: (-t.weight, t.creator_id)):
        if target.video is None:
            note = target.selection_error or "no video found yet"
            rows.append(
                ReportRow(
                    creator_id=target.creator_id,
                    weight=target.weight,
                    video_id=None,
                    title=None,
                    source=None,
                    status="no video",
                    note=note,
                )
            )
            no_transcript.append(target.creator_id)
            continue
        vs = state.videos.get(target.video.video_id) or VideoState(
            video_id=target.video.video_id, creator_id=target.creator_id
        )
        note_parts: list[str] = []
        if vs.fell_back_reason:
            note_parts.append(f"captions fallback: {vs.fell_back_reason}")
        if vs.retry_after is not None and vs.status == "pending":
            note_parts.append(f"retry after {vs.retry_after.isoformat(timespec='minutes')}")
        if vs.last_error and vs.status != "ok":
            note_parts.append(vs.last_error)
        source = vs.source
        if planned is not None and vs.status != "ok":
            source = planned.get(target.video.video_id, "-")
        rows.append(
            ReportRow(
                creator_id=target.creator_id,
                weight=target.weight,
                video_id=target.video.video_id,
                title=target.video.title,
                source=source,
                status=vs.status if planned is None or vs.status == "ok" else "planned",
                note="; ".join(note_parts),
            )
        )
        if vs.status == "ok":
            covered_weight += target.weight
        else:
            no_transcript.append(target.creator_id)
    fraction = covered_weight / total_weight if total_weight > 0 else 1.0
    hours = hours_to(deadline, now)
    day = quota_day(now)
    return HarvestResult(
        gameweek=gameweek,
        dry_run=dry_run,
        hours_to_deadline=hours,
        rows=rows,
        no_transcript=no_transcript,
        weight_covered_fraction=fraction,
        warn_low_coverage=(
            hours is not None
            and hours <= WARN_WITHIN_HOURS
            and fraction < WARN_BELOW_WEIGHT_FRACTION
        ),
        gemini_requests_this_run=requests_this_run,
        gemini_budget_left={m: _remaining(usage, m, limits, day) for m in limits},
    )


def run_harvest(
    gameweek: int,
    targets: Sequence[CreatorTarget],
    deadline: datetime | None,
    config: HarvestConfig | None = None,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
    gemini_reader: GeminiReader = default_gemini_reader,
    caption_reader: CaptionReader = default_caption_reader,
    gemini_available: Callable[[], bool] | None = None,
    captions_enabled: bool = True,
    take_lock: bool = True,
    flags: RunFlags | None = None,
) -> HarvestResult:
    """Harvest transcripts for `targets`. Idempotent: videos with a cached
    transcript are never touched. Every collaborator (clock, sleep, both
    readers) is injectable so the whole thing runs offline in tests.

    Holds an exclusive lock for the whole run; raises `HarvestLockedError`
    at once if another run holds it. `take_lock=False` is for a caller that
    already holds `run_lock(config.state_dir)` (autopilot). `captions_enabled=
    False` makes the run Gemini-only (see `_Harvester`)."""
    config = config or HarvestConfig()
    check = gemini_available or gemini_api_key_present
    flags = flags if flags is not None else RunFlags()
    with run_lock(config.state_dir) if take_lock else contextlib.nullcontext():
        harvester = _Harvester(
            gameweek,
            targets,
            deadline,
            config,
            now=now,
            sleep=sleep,
            gemini_reader=gemini_reader,
            caption_reader=caption_reader,
            gemini_available=flags.gemini_available
            if flags.gemini_available is not None
            else check(),
            captions_enabled=captions_enabled,
            max_requests=flags.max_requests,
            captions_blocked=flags.captions_blocked,
            caption_calls=flags.caption_calls,
            gemini_off_reason=flags.gemini_off_reason,
            timed_out=flags.timed_out,
            start_cutoff=flags.start_cutoff,
            slot_caps=flags.slot_caps,
        )
        try:
            harvester.run()
        finally:
            flags.gemini_available = harvester.gemini_available
            flags.captions_blocked = harvester.captions_blocked
            flags.caption_calls = harvester.caption_calls
        return harvester.result()


def plan_harvest(
    gameweek: int,
    targets: Sequence[CreatorTarget],
    deadline: datetime | None,
    config: HarvestConfig | None = None,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    gemini_available: Callable[[], bool] | None = None,
) -> HarvestResult:
    """`--dry-run`: what a run would do right now, assuming every Gemini
    read succeeds. Makes no request, writes no state, creates no files."""
    config = config or HarvestConfig()
    state = load_state(gameweek, config.state_dir)
    usage = load_usage(config.state_dir)
    available = (gemini_available or gemini_api_key_present)()
    current = now()
    day = quota_day(current)
    planned: dict[str, str] = {}
    for target in _order_by_weight(targets):
        assert target.video is not None
        vid = target.video.video_id
        if load_transcript(vid, dir=config.transcript_dir) is not None:
            continue
        vs = state.videos.get(vid)
        if vs is not None and vs.retry_after is not None and vs.retry_after > current:
            planned[vid] = (
                f"waiting (retry after {vs.retry_after.isoformat(timespec='minutes')})"
                + (
                    "; captions at backstop"
                    if in_backstop(deadline, current, config.backstop_hours)
                    else ""
                )
            )
            continue
        if not available:
            planned[vid] = f"captions ({REASON_GEMINI_UNAVAILABLE})"
            continue
        cost = request_cost(target.video.duration_seconds)
        model = (
            choose_model(usage, config.gemini_daily_limits, day, cost, now=current)
            if cost is not None
            else None
        )
        if model is None:
            if cost is not None:
                until = cooldown_wait(usage, config.gemini_daily_limits, day, cost, now=current)
                if until is not None:
                    planned[vid] = (
                        f"waiting ({COOLDOWN_WAIT_PREFIX} until "
                        f"{until.isoformat(timespec='minutes')})"
                        + (
                            "; captions at backstop"
                            if in_backstop(deadline, current, config.backstop_hours)
                            else ""
                        )
                    )
                    continue
                if is_split_budget(usage, config.gemini_daily_limits, day, cost):
                    planned[vid] = f"waiting ({quota_wait_label()})"
                    continue
            reason = no_gemini_reason(usage, config.gemini_daily_limits, day, cost)
            planned[vid] = f"captions ({reason})"
            continue
        assert cost is not None  # a model was chosen, so the video is sendable
        for _ in range(cost):  # virtual: never saved
            usage.add_request(model, day)
        planned[vid] = f"gemini:{model} ({cost} request{'s' if cost != 1 else ''})"
    return build_result(
        gameweek,
        targets,
        state,
        usage,
        deadline,
        current,
        config.gemini_daily_limits,
        dry_run=True,
        requests_this_run=0,
        planned=planned,
    )


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------


def print_report(result: HarvestResult, console: Console | None = None) -> None:
    console = console or Console()
    hours = result.hours_to_deadline
    deadline_txt = f"{hours:.1f} h to deadline" if hours is not None else "deadline unknown"
    title = f"GW{result.gameweek} transcript harvest{' (DRY RUN — nothing spent)' if result.dry_run else ''}"
    table = Table(title=f"{title} — {deadline_txt}")
    table.add_column("Creator")
    table.add_column("Weight", justify="right")
    table.add_column("Video")
    table.add_column("Source")
    table.add_column("Status")
    table.add_column("Note")
    for row in result.rows:
        video = f"{row.video_id} {row.title}" if row.video_id else "-"
        table.add_row(
            row.creator_id,
            f"{row.weight:.2f}",
            video,
            row.source or "-",
            row.status,
            row.note,
        )
    console.print(table)
    budget = ", ".join(f"{m}: {left} left" for m, left in result.gemini_budget_left.items())
    console.print(
        f"Gemini requests this run: {result.gemini_requests_this_run}. "
        f"Budget today (Pacific day): {budget or 'none configured'}."
    )
    if result.no_transcript:
        console.print(
            f"No transcript yet for {len(result.no_transcript)} creator(s): "
            f"{', '.join(result.no_transcript)} "
            f"({deadline_txt})."
        )
    else:
        console.print("Every creator has a transcript.")
    if result.warn_low_coverage:
        pct = result.weight_covered_fraction * 100
        console.print(
            f"!!! WARNING: only {pct:.0f}% of creator weight has a transcript with "
            f"{hours:.1f} h to the deadline (< {WARN_BELOW_WEIGHT_FRACTION * 100:.0f}% "
            f"threshold within {WARN_WITHIN_HOURS:.0f} h) !!!",
            style="bold red",
        )
        logger.warning("harvest: LOW TRANSCRIPT COVERAGE gw%d (%.0f%%)", result.gameweek, pct)


# --------------------------------------------------------------------------
# Selection (reuses run_extract) and CLI
# --------------------------------------------------------------------------


def build_targets(
    gameweek: int, published_after: datetime | None, *, force_refresh: bool = True
) -> list[CreatorTarget]:
    """One target per eligible creator via `run_extract.select_videos` (the
    same selection extraction will use, so the harvest warms exactly the
    videos extraction will read). The newest qualifying video is the
    target."""
    from fpl_oracle.extract.run_extract import select_videos
    from fpl_oracle.ingest.youtube_client import YouTubeApiError, get_video_durations

    selections = select_videos(gameweek, published_after, force_refresh=force_refresh)
    video_ids = [s.video.video_id for s in selections if s.video is not None]
    try:
        durations = get_video_durations(video_ids) if video_ids else {}
    except (YouTubeApiError, httpx.HTTPError) as e:
        logger.warning("harvest: duration lookup failed (%s); costing videos at 1 request", e)
        durations = {}
    targets: list[CreatorTarget] = []
    for sel in selections:
        weight = sel.creator.weight if sel.creator.weight is not None else DEFAULT_TIER2_WEIGHT
        video = (
            VideoRef(
                video_id=sel.video.video_id,
                title=sel.video.title,
                duration_seconds=durations.get(sel.video.video_id),
            )
            if sel.video is not None
            else None
        )
        targets.append(
            CreatorTarget(
                creator_id=sel.creator.creator_id,
                name=sel.creator.name,
                weight=weight,
                video=video,
                selection_error=sel.error,
            )
        )
    return targets


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Unattended, idempotent transcript harvest for one gameweek"
    )
    parser.add_argument(
        "--gameweek", type=int, default=None, help="default: the next gameweek from bootstrap"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would be fetched, from which source, and the budget left; spends nothing",
    )
    parser.add_argument(
        "--backstop-hours",
        type=float,
        default=DEFAULT_BACKSTOP_HOURS,
        help="within this many hours of the deadline, videos still without a transcript "
        "use captions regardless of budget or retry timers (default: %(default)s)",
    )
    parser.add_argument(
        "--cached-listings",
        action="store_true",
        help="allow the 6h YouTube uploads-listing cache (default: refresh, so a video "
        "posted an hour ago is seen)",
    )
    args = parser.parse_args(argv)

    from fpl_oracle.extract.run_extract import resolve_target_gameweek
    from fpl_oracle.fpl.client import get_bootstrap_static
    from fpl_oracle.logging_setup import configure_logging

    configure_logging()
    gameweek, published_after = resolve_target_gameweek(args.gameweek)
    deadline = deadline_for_gameweek(get_bootstrap_static()["events"], gameweek)
    targets = build_targets(gameweek, published_after, force_refresh=not args.cached_listings)
    config = HarvestConfig(backstop_hours=args.backstop_hours)

    if args.dry_run:
        print_report(plan_harvest(gameweek, targets, deadline, config))
        return 0
    try:
        result = run_harvest(gameweek, targets, deadline, config)
    except HarvestLockedError as e:
        print(str(e), file=sys.stderr)
        return 2
    print_report(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
