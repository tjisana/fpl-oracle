# Autopilot spec — scheduled harvest in AWS + `harvest status`

Status: DRAFT for owner approval (2026-11-06). Builds on `harvest-spec.md`
(Phase 1, shipped f35d4c2). Routing (CLAUDE.md): `ingest/` Python is
implementer (Sonnet) work from this spec, reviewed by a fresh Opus subagent;
the CDK stack is main-session work with the owner running the AWS steps.

## Goal

The night before a deadline, Claude can run one command and say truthfully:
"these creators' videos are harvested, these are not, this is how fresh each
is", then recommend from whatever exists. Not a guarantee of completeness.

## What the data says (GW1-10, 15 channels, 119 selection videos)

- Selection videos are posted 88% within 72 h of the deadline, 77% within
  48 h, 69% within 36 h, 41% within 24 h, 16% within 12 h (median 29 h
  before). At the ~20 h night-before checkpoint only about half exist.
- ~3 relevant videos per creator per week (~40 per gameweek); ~1.5 Gemini
  requests per video (30-min windows).
- Listing uploads costs 1 YouTube API unit per channel (10,000/day quota):
  scanning is effectively free. The scarce resource is Gemini requests
  (free tier: 18/day used by us, reset 08:00 UTC; failed attempts count; paid Tier 1 since 2026-12-12, limit now 100/day).
- YouTube blocks the captions library from AWS IPs (CloudShell test
  2026-11-06: `RequestBlocked`). Gemini reads the video from Google's side
  and is expected to work from AWS (UNTESTED; needs the key in AWS).

## Architecture

```
EventBridge Scheduler (hourly) -> ECS Fargate task (public subnet, public IP,
no NAT) running `python -m fpl_oracle.ingest.autopilot tick`
   pulls state from S3 -> decides if a scan is due -> scan -> classify ->
   spend Gemini budget -> pushes state + transcripts to S3 -> exits
```

- **Why Fargate, not Lambda:** long Gemini reads exceed 15 minutes.
- **Why hourly trigger, task decides:** the cadence is a function of hours to
  the deadline (below); a tick that is not due exits in seconds.
- **State in S3** (the existing FplOracle bucket, new prefixes):
  `ingest_state/` (ledger, per-GW harvest state, `gemini_usage.json`),
  `transcripts/` (transcript cache JSON). The task downloads at start and
  uploads at end. Single flight: an S3 lock object created with a
  conditional write (If-None-Match) and a TTL; a second tick that finds a
  live lock exits.
- **Secrets:** `GEMINI_API_KEY` (paid), `GEMINI_API_KEY_FREE` (optional, unbilled project; if absent the job silently runs paid-only), `YOUTUBE_API_KEY` in Secrets Manager (or SSM
  SecureString). The OWNER enters them in the console; nothing is passed
  through chat or the repo.
- **No captions in AWS:** the task runs with captions disabled
  (`--no-captions`). A video Gemini cannot cover becomes
  `needs_captions`, not a failure.
- **Laptop fill-in (optional, built after M2):** `harvest --captions-only
  --sync` pulls the ledger, fetches captions for `needs_captions` videos from
  the laptop's IP, pushes the transcripts back.
- **Local fallback:** if Gemini-from-AWS fails the M2 test, run the same
  `tick` from a macOS launchd job; the code is identical.

## Cadence (hours to the target gameweek deadline)

| hours_to | tick acts |
|---|---|
| > 72 | once a day, at 08:10 UTC (just after the Gemini reset) |
| 72 to 6 | every 3 h |
| 6 to 0 | every hour |
| < 0 | switches to the next gameweek (daily cadence) |

The next gameweek is the first event whose deadline is in the future.
Scans also run on the 08:10 UTC tick every day regardless, so a quota reset
is never wasted.

The deadlines come from FPL's bootstrap-static; each successful non-dry-run
tick saves them to `ingest_state/deadlines.json`, and a tick whose fetch fails
uses that copy if it is at most 7 days old (otherwise it fails with the fetch's
error).

## Ledger (`ingest_state/ledger.json`)

One row per discovered video, keyed by video_id: `creator_id, title,
published_at, duration_s, gameweek, kind, first_seen_at, status
(new|pending|ok|needs_captions|skipped), source, last_error, retry_after`.
Gameweek = the first deadline after `published_at`. Shorts and videos with
`kind` in {review, live, show} are `skipped`. The per-GW harvest state from
Phase 1 stays and is fed from the ledger, so `harvest.py` is reused, not
rewritten.

## Classification (`kind`)

v0 is the regex used in the 2026-11-06 analysis (selection / final / transfers
/ plan / review / other), kept behind a `Classifier` Protocol so the Haiku
classifier (ROADMAP) drops in unchanged. Priority multiplier: selection and
final 1.0, transfers/plan 0.6, other 0.3, review/live/show 0 (skip).

## Budget policy (extends harvest-spec §4-5)

Daily limit is per slot, free first: `gemini-3.5-flash@free` then the fallback `gemini-3.8-flash@free` (18/day each, key `GEMINI_API_KEY_FREE`, added only if set; 36/day in free-only mode), then the paid `gemini-3.5-flash` (100/day, no paid fallback); the budget pools live slots only (a dead or 429-exhausted slot leaves the pool).

**Overload cooldown (free slots only):** a 503 / UNAVAILABLE cools that
`@free` slot for 100 min (30 min within 24 h of the deadline; under 2 h so
drifting hourly ticks find it usable), stored as `cooldown_until` in
`gemini_usage.json`; a success clears it and a merge keeps the later one.
Timeouts, transport errors, 500/502/504 and anything on a paid slot set no
cooldown (backoff and hand-over only). Cooling slots are not chosen. A video
held back only by cooldown stays pending: no request, no captions, no attempt.

**Capacity trouble is not the video's fault:** if a slot failed transiently for
the video in this run, or a slot with budget is cooling, a later non-transient
failure is retried later (no `gemini_error_day`, no captions); a dead key is
handled as before. Within 24 h of the deadline the per-video transient retry
wait is at most 1 h: always after a 503 or beside a cooling slot, and for the
first 3 other transient failures (then the normal 6 h step).

**Bad videos:** after the second run in a Pacific day with a definite error
(not transient, not quota, not a dead key) on a video, `gemini_error_day` is
set. A run in which another slot returned 503 for the video, or is cooling with
budget left, is not counted (a timeout or a second definite error is). A
non-transient error from a paid slot is final at once.

**Tick watchdog:** after timeouts on 2 different videos no more Gemini requests
are sent that tick, and no new video starts on Gemini after 60 min. Those
videos stay pending (no captions, Gemini not marked unavailable).

**Reserve and split budget:** on a protected day, videos under the reserve do
not count cooling slots in the pool, and may not take the fallback free slot
past `18 - reserve` requests, hand-over included. A video is read on one slot, so if the
slots together have enough requests but none has alone, it waits as for
exhausted quota (no captions). The deadline backstop applies to all of these.

Per Pacific quota day:

1. Order pending videos by `creator_weight x kind_multiplier`, then newest.
2. **Final-window reserve:** a quota day that overlaps the 36 h before the
   deadline is "protected". On a protected day videos published more than
   36 h before the deadline may use at most `limit - 10` requests; videos
   in the final window (or kind selection/final) may use the whole limit.
3. Outside protected days there is no reserve: unused budget is lost at
   reset, so spend it on anything with a multiplier > 0.
4. A creator's older video is demoted to the lowest priority when a newer
   selection/final video from them is already in the ledger (it still gets
   harvested if budget is left).
5. 503 / 429 handling, backoff and `needs_captions` follow Phase 1, except
   that in AWS mode the fallback is `needs_captions`, never captions.
6. Deadline backstop (Phase 1, 6 h): in AWS mode it only raises a loud
   `LOW COVERAGE` flag (ntfy hook, not built here).

## `harvest status` (readiness report)

`uv run python -m fpl_oracle.ingest.status --gameweek N [--from-s3]`
(default gameweek: the next one). `--from-s3` downloads the ledger first, so
Claude can run it from the laptop at the start of any session.

Per creator (weight order): newest relevant video (title, hours old), and a
freshness state:

- `FRESH`: newest relevant video is transcribed (source shown: gemini or
  captions).
- `STALE`: an older video is transcribed, a newer one exists but is not
  (pending / needs_captions / retry time); age of the transcribed video shown.
- `MISSING`: no relevant video yet for this gameweek.

Footer: hours to deadline, the share of creator weight that is FRESH and the
share FRESH+STALE, Gemini budget left today, a verdict
(`READY` >= 80% of weight FRESH, `PARTIAL` >= 50% FRESH+STALE, else `THIN`),
and the list of missing creators. Also written to
`ingest_state/readiness.json` for later UI/ntfy use. Exit code 0 always
(informational).

## Pipeline follow-up (separate task, after M1)

Consensus uses each creator's latest HARVESTED video with a staleness
haircut (initial flat 0.75, a guess, recorded in `run.json`; calibrate by
comparing early-video picks with the same creator's final picks once
autopilot has weeks of data). The report gets a per-creator freshness table
so stale data is never presented as fresh.

## Cloud state sync

`python -m fpl_oracle.ingest.cloud_tick` (needs `DATA_BUCKET`) runs one
`autopilot tick --no-captions` in a stateless container. Order: take the S3
lock `locks/autopilot.lock` (conditional put, 2 h TTL; an expired or corrupt
lock is taken over with `If-Match`, retried once if it vanishes mid-takeover;
a live one means "skip this tick", exit 0), pull `ingest_state/` ->
`data/ingest_state/` and `transcripts/` -> `data/transcripts/` (keys that would
resolve outside the local dir are skipped), run the tick with a daemon
heartbeat thread renewing the lock every TTL/6 (a transient error is logged
and retried; only a real precondition loss ends it), then push.

Before pushing, ownership is proven conditionally: a `renew()` (If-Match on
the etag we last wrote; up to 3 attempts on transient errors, which also
refreshes the TTL for the push). Push runs `transcripts/` FIRST, then
`ingest_state/`, so a half-finished push never leaves ledger rows marked ok
without their transcripts; it uploads new or changed files only (a remote etag
that is not a plain md5 always counts as changed), never deletes remote
objects, and skips `harvest.lock` and `*.tmp`. Push happens even if the tick
raised. If the lock was lost, `transcripts/` (additive, keyed by video) is
still pushed but `ingest_state/` is withheld, a `LOCK LOST` line is printed
and, when the tick itself succeeded, the exit code is 3. If the tick raised,
its exception stays primary (exit 1) and the lost-lock line is still printed;
a failure in the sync step then never replaces it. A renewal whose write was
applied but whose reply was lost leaves a stale etag; the next renew reads the
lock back and, if the holder is still us, adopts the stored etag and retries
once (lost only if the holder differs, the key is gone, or the retry fails).
The lock is released with a conditional delete (never someone else's); a
release error is logged and never changes the exit code or hides the tick's
exception (the TTL clears the lock anyway). S3 answers 404, not 412, for a
conditional write/delete on a missing key (our bucket is versioned); the store
maps that to a precondition failure too.

Max runtime cap: `cloud_tick` has a watchdog thread with a wall-clock cap
(`MAX_RUNTIME`, 90 min; injectable clock, poll and exit function for tests). The
heartbeat would otherwise renew the lock for as long as the process lives, so a
hung tick would silently block every later run. When the cap is exceeded the
watchdog stops lock renewal (the TTL then frees the lock), prints
`cloud_tick: exceeded max runtime, aborting` to stderr, makes a bounded
(60 s) best-effort push of `transcripts/` ONLY (never the ledger of a hung
tick), and ends the process with `os._exit(4)` (the main thread may be hung, so
an exception cannot be relied on). Exit code 4 makes ECS report a failed
container. No single failure emails anyone; three hours without a good run do (`infra/README.md`, "Alerts"). `cloud_state topup` has NO cap: it
is interactive (Ctrl-C works), keeps its heartbeat, and must never `os._exit`.

Placeholder-secret guard: `cloud_tick.run` checks `GEMINI_API_KEY_FREE` and
`YOUTUBE_API_KEY` first. If either is empty or (whitespace-stripped) equals
`REPLACE_ME` it prints which variable(s) (never a value) and exits 2, before
taking the lock or touching S3, Gemini or YouTube. Laptop commands are
unaffected.

Lock failure modes (exit codes): 0 = lock genuinely held by a live holder (skip);
1 = the lock cannot be taken for any other reason (`PutObject` denied on
`locks/`, or the create is refused while the lock reads as missing even after one
retry: `LockUnavailableError`), so it counts as a failed run instead of looking like "held";
3 = lock lost during the tick; 4 = max-runtime abort; 6 = every channel scan
failed (a tick that ran with `channels_failed` > 0 and `channels_scanned` == 0: a
revoked or over-quota YouTube key; only when the tick itself returned 0 and the
lock was not lost); 5 = the tick succeeded but
we could not read our own lock back at release (GetObject lost), which prints a
loud stderr line and leaves the lock to expire on its TTL. AccessDenied is mapped
to a precondition failure ONLY when `If-Match` was sent (never for
`If-None-Match`; S3 answers 412 for that on an existing key). `pull` raises
`SyncError` if an object it just listed cannot be read (a lost GetObject must not
let a tick run on an empty ledger and push it over the real one).

Watchdog details: after its transcripts push the watchdog re-checks whether the
run already finished (then it does NOT exit 4), and otherwise best-effort
releases the lock (bounded 5 s) just before `os._exit(4)`.

`last_tick.json` is written by every tick that gets as far as running the tick
(including `not_due` ones and failed ones, outcome `error`), and by `topup`. It
is NOT written on: a watchdog abort (exit 4), a lock-held skip, a lock that could
not be taken, missing secrets or bucket (exit 2), or a failed pull (nothing ran).
`not_due` ticks rewrite it hourly, so a plain `push` will usually refuse (the
cloud moved since your pull): use `topup`.

AccessDenied as missing: the task role's `s3:ListBucket` is prefix-conditioned,
so S3 answers 403 AccessDenied (not 404) for a GET of a missing key. In
`S3ObjectStore`, `get` returns None for AccessDenied, and a conditional
put/delete maps it to a precondition failure, ONLY for keys under
`ingest_state/`, `transcripts/` and `locks/`; any other key still raises.

Free-only guard: the cloud tick FORCES `FPL_GEMINI_FREE_ONLY=1` and also drops
`GEMINI_API_KEY` from the process environment. The drop alone is NOT a
guarantee (`load_dotenv()` re-adds the variable if a `.env` exists), so the
real guard is the flag: while it is set the Gemini client refuses to read
`GEMINI_API_KEY` and `slot_key_env` refuses a paid slot. `default_gemini_limits()`
returns only the `@free` slots (empty when `GEMINI_API_KEY_FREE` is
unset, so Gemini is unavailable and videos stay pending / `needs_captions`); a
daily 429 on a free slot hands over only to the other free slot, never to paid.
The M2 Docker image must exclude `.env` via `.dockerignore` (secrets come from
Secrets Manager, never the image). Until M3 the cloud is the only writer of
this state; the laptop must not run `tick` against the same data without
pulling first.

## Daily check from the laptop

The cloud tick writes to S3; the laptop reads it with
`fpl_oracle.ingest.cloud_state` (bucket from `--bucket NAME` or the
`DATA_BUCKET` env var; there is no built-in default; the current bucket is
`fploracle-databuckete3889a50-hsrmyb8oasf0`).

```
export DATA_BUCKET=fploracle-databuckete3889a50-hsrmyb8oasf0
uv run python -m fpl_oracle.ingest.cloud_state seed --dry-run   # once: preview
uv run python -m fpl_oracle.ingest.cloud_state seed             # once: refuses a non-empty bucket
uv run python -m fpl_oracle.ingest.cloud_state report           # daily: discovered / ok / waiting, free quota, last tick
uv run python -m fpl_oracle.ingest.cloud_state pull             # bring cloud state local
uv run python -m fpl_oracle.ingest.status                       # readiness + "Waiting for paid" with the credit estimate
uv run python -m fpl_oracle.ingest.cloud_state topup --dry-run  # paid top-up preview (pull + plan, no spend, no push)
uv run python -m fpl_oracle.ingest.cloud_state topup            # THE paid top-up: lock, pull, laptop tick, push, release
uv run python -m fpl_oracle.ingest.cloud_state export-ledger --csv data/ledger_export.csv
```

`topup` is the documented paid top-up workflow. It takes the S3 lock FIRST and
holds it (heartbeat-renewed, like the cloud tick) for the whole run, so a cloud
tick that fires meanwhile sees the lock and exits 0. Then: pull, run
`autopilot tick --no-captions` in-process on the laptop (the paid key is NOT
blocked), write `last_tick.json` (outcome `laptop_topup`), push (transcripts
first), release. If the lock is lost mid-run only transcripts are pushed and the
exit code is 3. The tick always runs against the next gameweek (the tick CLI has
no `--gameweek` option).

Local work is never lost: every sync (pull, push, seed) also records the md5 of the
local `ledger.json` and `gemini_usage.json` in `.cloud_etags.json`. `pull` refuses
(listing how many rows differ from the cloud) when the local ledger no longer
matches the recorded md5, i.e. a harvest that was never pushed, unless `--force`.
`topup` does not refuse: it MERGES instead, but only when there are local-only rows
or the local ledger md5 changed since the last sync (otherwise it is a plain pull,
so stale rows cannot resurrect over the cloud's fresher ones). The merge-back of
the ledger and usage counters runs in a `finally`, so it also happens when a
later prefix (transcripts/) fails mid-pull. After pulling it keeps, per video id,
the most advanced row (ok > needs_captions > pending > new; a FINAL `skipped` row
(kind not harvested) on either side stays skipped, while a short-video skip ranks
below `new` (discovery un-skips it once the real length is known); ties keep the cloud's row), plus rows present on only
one side, and usage counters are already max-merged. `topup --force` skips the
merge and overwrites local rows. (Chosen: merge in `topup`, refuse in plain
`pull`; there is no separate `--merge` flag.)

`pull` takes the S3 lock briefly (a held lock fails with "retry") and refuses to
overwrite a local ledger that has rows the cloud lacks. It records the cloud's
`ingest_state/` etags in `data/ingest_state/.cloud_etags.json` (never synced).
Plain `push` (manual use) refuses unless the cloud still matches those etags (so
a cloud tick since your pull blocks it, even when the video ids are identical),
and refuses if the cloud has ids the laptop lacks. `gemini_usage.json` is never
copied over: pull and push merge it (max count per slot and day, union of the
exhausted and key-failed markers) so counters cannot go backwards.
`last_tick.json` (see "Cloud state sync" for the paths that do NOT write it)
feeds the report's "Last tick" line; `report` warns when it is more than 3 h old.

`--force` overrides the refusals on `seed`, `pull`, `push`, `topup` (pull step)
and an existing CSV. CSV cells in free-text columns that start with `=`, `+`,
`-`, `@`, tab or CR get a leading single quote (formula-injection guard); the
file is UTF-8 with BOM so Excel shows emoji and pound signs.
A row the free budget could not afford stays `pending`/`new` with
`last_error` "free quota exhausted" (paid-capable runs write "daily Gemini
budget used up"); a row blocked only by the final-window reserve (budget
remains) reads "held for the final-window reserve"; `needs_captions` is only
for videos too long for Gemini.
`status` lists the relevant-kind rows (and `other`, marked lower priority) still waiting (not ok, not skipped),
their estimated requests (`ceil(duration/1800)`, minimum 1), the total, a cost at
`EST_COST_PER_REQUEST_USD` (0.05, UNCALIBRATED: set it from a real paid run as
spend / requests), and whether the set fits in the paid 100/day.

## Milestones

- **M1 (local, no AWS):** ledger, discovery, classifier v0, budget policy,
  cadence function, `status`; all offline tests with fake clocks/clients.
- **M2 (AWS):** container + CDK (Fargate task, scheduler, S3 prefixes,
  secrets, task role), deploy by the owner, then the Gemini-from-AWS test.
  Docker must be available where the image is built (confirm).
- **M3:** laptop `--captions-only --sync`; pipeline freshness/haircut.
- **M4:** Haiku classifier. **M5:** ntfy alert on `LOW COVERAGE`.

## Tests (offline)

Cadence table at the boundaries; gameweek assignment around a deadline;
reserve rule on protected vs unprotected days; priority order and
demotion; lock contention; `needs_captions` in AWS mode; status verdicts for
FRESH/STALE/MISSING and the weight thresholds; ledger round-trip and
atomic write. Live calls only in `@pytest.mark.network` tests.

## Out of scope

Creator-transfer watcher, ntfy, Claude extraction scheduling (stays an
explicit yes, or a later spend-capped option), web UI, residential proxies.
