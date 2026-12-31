"""What the two hourly cloud jobs leave behind for whoever checks on them.

`JOB_OK_LINE` in the log is the health signal, printed only by a run that did its
work (not one that skipped because another held the lock): an AWS alarm emails the owner only
when a job has not printed it for three hours (infra/lib/job-alerts.ts). One bad
run emails nobody, so its error is kept in the bucket, where a Claude cloud
session can read it without access to the AWS logs.
"""

from __future__ import annotations

import logging
import os
import traceback
from datetime import datetime

from pydantic import AwareDatetime, BaseModel, Field

from fpl_oracle.ingest.cloud_sync import ObjectStore

logger = logging.getLogger(__name__)

# Must match JOB_OK_LINE in infra/lib/job-alerts.ts (a test compares them).
JOB_OK_LINE = "fpl-oracle job ok"

MAX_ERRORS = 30
MAX_TEXT = 4000
_SECRET_VARS = ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GEMINI_API_KEY_FREE", "YOUTUBE_API_KEY")


class JobError(BaseModel):
    at: AwareDatetime
    exit_code: int
    error: str


class JobErrors(BaseModel):
    errors: list[JobError] = Field(default_factory=list)  # oldest first


def describe(error: BaseException) -> str:
    """The traceback's end: that is where the message and the failing line are."""
    return "".join(traceback.format_exception(error))


def _redact(text: str) -> str:
    for name in _SECRET_VARS:
        value = os.environ.get(name, "").strip()  # a pasted key can end in a newline
        if value:
            text = text.replace(value, f"[{name}]")
    return text


def record_error(
    store: ObjectStore, key: str, *, exit_code: int, error: str, now: datetime
) -> None:
    """Append one failure to the list at `key`. Never raises: the failure being
    recorded matters more than the record."""
    try:
        try:
            obj = store.get(key)
            log = JobErrors.model_validate_json(obj.body) if obj else JobErrors()
        except ValueError:  # damaged: start over rather than never record again
            log = JobErrors()
        entry = JobError(at=now, exit_code=exit_code, error=_redact(error)[-MAX_TEXT:])
        log.errors = [*log.errors, entry][-MAX_ERRORS:]
        store.put(key, log.model_dump_json(indent=2).encode())
    except Exception as e:  # noqa: BLE001 - see the docstring
        logger.warning("could not record the job error at %s: %r", key, e)
