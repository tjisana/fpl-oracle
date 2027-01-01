# fpl-oracle build plan — GW1 draft-mode sprint

> **This file is the BUILD LOG** — what was done, and why, decision by decision.
> For what's NEXT, see [ROADMAP.md](ROADMAP.md). Keep new work items there;
> record completed work and the reasoning behind it here.

Deadline: GW1, ~1 week out. Ship draft mode first; weekly pipeline evolves after.

## Phase 1 — Roster (days 1–2)
- [x] Seed roster: `roster/seed_roster.py` — owner-curated canonical 20 (supersedes an
      earlier from-scratch-researched draft). Institutional brands excluded by design (no
      person = no track record = no Tier.CORE claim).
- [x] Resolve channel_ids via YouTube Data API — 20/20 resolved (3 of them — FPL Salah, FPL
      Matthew, Big Man Bakar — turned out to be personas whose content lives on Fantasy
      Football Hub's channel, not a personal one; flagged in `roster/registry.py` for
      title-filtered ingestion later). See `roster/resolve_channels.py`.
- [x] Resolve each creator's real FPL team ID — corrected methodology (real name first, THEN
      match against `entry/{id}/history/`, not channel/brand name) and re-checked every
      previously-rejected candidate. **RESOLVED 2026-08-19: 19/20 API-verified** — found via the
      leagues-classic `admin_entry` technique (a creator's own branded league names its
      creator as admin); every ID confirmed live, and the histories independently
      reproduce the third-party claim ledger. Weights now come from `compute_weight()`
      on real multi-season history. Only FPL Dylan has no discoverable entry.
      HISTORICALLY (when this line was written) 0/20 were verified — every candidate,
      old and new, failed live verification (a few because a years-old article's ID has since been
      reassigned to an unrelated manager — a standing risk, not a one-off; see
      `roster/registry.py` module docstring). Added a `Verification.DOCUMENTED` tier for
      creators BBC/FFS have publicly attributed specific finishes to under their real name —
      5/20 qualify. A `Verification.SELF_CLAIMED` tier also exists for a creator's own
      on-record self-reported finishes (their own screenshot/intro video, no third party),
      shrunk harder (0.75 vs DOCUMENTED's 0.85) for self-report selection bias; Andy (Let's
      Talk FPL) was reclassified from DOCUMENTED to SELF_CLAIMED for his own season-review
      video's claim — the honest tier for that evidence. So 5 DOCUMENTED + 1 SELF_CLAIMED =
      6/20 sat at `Tier.CORE` (now 19/20, post-API-verification). Full
      per-creator sourcing in `roster/registry.py` notes.
- [x] `roster/weights.py`: `compute_weight()` (API tier) + `compute_documented_weight()` +
      `compute_self_claimed_weight()` (claim-based tiers, sharing a `_claimed_weight()`
      helper) + `weight_for()` dispatcher — unit-tested in `tests/test_weights.py` (formula
      math, band boundaries, caps/floors, dispatcher routing, evidence-ordering invariant
      across tiers); still unexercised on real API history since no one has a verified ID
      yet.
- [x] Transcript ingestion working end-to-end on 3 videos — `ingest/transcripts.py`
      (fetch/save/load, on-disk cache doubling as the read-through store) +
      `ingest/youtube_client.list_recent_videos` (uploads-playlist resolution, 6h-fresh
      cache) + `ingest/run_ingest.py`, now with shared-channel attribution instead of a
      blanket exclusion: The FPL Wire's episodes (joint discussions, no reliable per-co-host
      title split) are ingested once via `channel_primary=True` on Pras (a CORE creator) —
      Zophar and Lateriser stay uningested individually, their content flows in through Pras's
      weight. Fantasy Football Hub's three personas (FPL Salah, FPL Matthew, Big Man Bakar)
      each get a `title_filter` and are attributed a video only when exactly one persona's
      filter matches its title (`ingest/run_ingest.videos_for_creator`, pure + unit-tested).
      Ran for real: 3/3 saved (Let's Talk FPL, Pras / The FPL Wire, FPL Focal), all
      auto-generated English — Pras/FPL Wire content is now flowing in as intended. Diagnostic
      against the FFH channel's 10 most recent uploads found none of the three persona title
      filters currently matching anything — worth a human re-check once FFH next posts
      persona-titled content; not tuned further without title evidence. Unit tests in
      `tests/test_attribution.py` (pure attribution function + registry invariants) and the
      existing `tests/test_transcripts.py`.

## Phase 2 — Extraction (days 3–4)
- [x] `extract/schemas.py`: Pick / VideoExtraction Pydantic models — composite key
      (name_raw + inferred team + inferred position), `time_horizon` (1–38),
      conviction 1–5, required personal-vs-group `provenance` flag (Phase 1
      carry-over). Reviewed + merged. Notes for the extraction call: LLM emits
      picks + gameweek ONLY (pipeline fills video metadata — never let the model
      parrot identifiers), and the call needs a retry-on-ValidationError loop so
      one over-long `reasoning` sentence can't drop a whole video's picks.
      Player-less chip-timing plans ("wildcard GW8") are knowingly out of
      v1 extraction scope.
- [x] `fpl/client.py` + `fpl/players.py`: bootstrap-static client (6h-fresh cache),
      player DB, two-tier composite-key resolver. Tier 1: fuzzy >= 85 with a
      POSITION contradiction veto (always fatal), a TEAM contradiction veto that an
      EXACT name overrides (the extractor's team knowledge goes stale across the
      transfer window — 20 correct picks lost that way in the first live run), and
      subset-100 hardening (token_set_ratio
      scores 100 on token-subset names — "Hall and" vs the real "Hall"). Tier 2
      (fuzzy 40-85): phonetic (jellyfish metaphone) + team + position must ALL
      agree. Team aliases for full club names (Tottenham→Spurs etc, built from the
      live payload). Empirically verified on the real 592-player roster: 1,780-case
      mangling probe = 0 wrong matches, garbage 20/20 UNMATCHED. Reviewed + merged.
- [x] Extraction prompt + Claude structured-output call — `extract/extractor.py` +
      `extract/prompts/extract_picks.txt`. claude-opus-5 via `messages.parse` with an
      UNCONSTRAINED wire schema (no player_id, no bounds — parse then only fails on
      truncation); strict validation into Pick/VideoExtraction happens in a
      retry-on-ValidationError loop (max 2) with error feedback. Reviewed, fixes
      verified, merged. On the first real batch run: verify cache_read_input_tokens > 0
      (system prompt sits just above the 512-token cache minimum).
- [x] Run across all available "My GW1 Team" videos; review match quality — DONE:
      14 creators extracted, 390/478 picks resolved (82%) after two resolver fixes
      found by the human review (exact-name-vs-matched_target; stale team hints
      across the transfer window). Owner reviewed 2026-08-19. Remaining unresolved
      are genuine ambiguity ("Bruno"), extraction noise, and descriptive phrases.
      4 creators had no GW1 video yet — deadline-morning rerun should catch them.
      RUNNER MERGED (reviewed + verified): `extract/run_extract.py` — per creator:
      GW1-title-matched video (gw1X false-stem guard, Shorts filter, shared-channel
      attribution), extract, resolve every pick (MATCHED → player_id stamped;
      UNMATCHED/AMBIGUOUS kept-but-flagged with candidates, never fabricated).
      Per-creator failures non-fatal incl. anthropic.APIError; report flushed in
      finally. Outputs data/extractions/{video_id}.json + match_quality.md.
      REMAINING: the live run + HUMAN review of match_quality.md.
- [x] SELF_CLAIMED harvest sweep — DONE: 31 quote-verified claims across 5 creators,
      owner-approved 2026-08-19 (Andy = no-op, already in registry; Raptor and Harry
      promoted to SELF_CLAIMED; Pras rejected as vague/mis-attributed). SUPERSEDED
      IN PRACTICE by the API-verification breakthrough — 19/20 creators now have
      real history, so claim tiers are inert for weighting (kept as provenance).
      Original spec: INFRASTRUCTURE MERGED (reviewed + verified):
      `roster/harvest.py` (season-review title matcher, 200-deep/May-1-cutoff uploads
      paging, transcript fetch via existing ingest machinery, manifest),
      `roster/claim_verify.py` (mechanical casefolded exact-substring quote check),
      `roster/claims.py` (RankClaimCandidate + owner-review markdown with approve
      checkboxes + timestamped links). Also landed: min-duration Shorts filter in
      ingest (180s, non-fatal on API failure) — the Phase 1 carry-over. ALSO MERGED
      (reviewed + verified): `roster/claim_extract.py` + prompt — the Claude
      rank-claim extraction (timestamps DERIVED by locating the verified quote in
      segments, model hint only as fallback; per-video failures non-fatal, listed in
      a FAILED section; creator identity + shared-channel context passed to the
      model). REMAINING (operational): the full 20-creator live sweep
      (`uv run python -m fpl_oracle.roster.harvest` then
      `uv run python -m fpl_oracle.roster.claim_extract`), then OWNER APPROVAL of
      each claim in data/harvest/claims_review.md. Original task spec follows. (MUST land before the GW1 weight freeze, else
      it waits a year): for every creator, locate season-review / season-opener
      videos by title, fetch transcripts (existing `ingest/` machinery), have
      Claude extract rank claims (quote + timestamp), then OWNER APPROVES each
      claim before it enters `roster/registry.py`. Evens the playing field —
      Andy's entry got this treatment manually; the other 19 haven't (selective
      evidence-gathering is itself a bias). No auto-writes to the trust model.
      QUOTE-ANCHORING RULE: every extracted claim must carry a verbatim quote
      that a script verifies is an exact substring of the stored transcript
      (kills fabricated/misread claims mechanically, no LLM in the check);
      the owner then judges only interpretation (overall classic rank? the
      creator speaking, not a guest? admissibly specific?) from quote +
      timestamp + link — never by rereading whole transcripts.

## Phase 3 — Consensus + solver (day 5)
- [x] `consensus/scoring.py` — band-relative scores (position + £1m bucket),
      strongest-vote-per-creator, saturating conviction, avoid as negative not veto,
      no herding discount in v1 (reasoning recorded). Reviewed + merged.
- [x] `consensus/captaincy.py` — separate election, 30% support floor, options drawn
      from the post-availability pool, relative thin-evidence flag. Reviewed + merged.
- [x] `fpl/availability.py` — facts veto: EXCLUDED is structural (not a threshold),
      verdicts returned for ALL players so DOUBTFUL multipliers can be applied.
      Reviewed + verified + merged.
- [x] `solver/squad.py` — PuLP ILP, x (squad) + y (XI) variable sets so budget goes
      to starters; price-anchored objective (price + 1.0*band_score); captaincy
      constraint relaxes rather than failing. Review verified all rules by SOLVING
      and confirmed consensus is NOT decorative: with it off, 7/15 squad members have
      no creator support; with it on, 15/15 — 10 of 15 members change.
- [x] First full squad output — produced 2026-08-19: £100.0m exactly, 3-4-3,
      B.Fernandes (C) / Haaland (VC), XI £83.5m / bench £16.5m (minimum legal).
- [x] Single pipeline entry point + run log (see Auditing note below)

### Auditing (gap found 2026-08-19)
Provenance is strong — every squad player traces back through
`data/extractions/{video_id}.json` (pick + resolution + candidates) to the stored
transcript, and `PlayerScore.votes` retains which creator voted, with what weight,
action and conviction. What's MISSING is a run record: nothing ties a shipped squad
to the inputs and code version that produced it, and a re-run silently overwrites.
Build before the deadline-morning rerun so that rerun is trustworthy.

**RESOLVED 2026-08-19/20**: `src/fpl_oracle/pipeline.py` —
`uv run python -m fpl_oracle.pipeline` runs stored extractions -> availability
filter -> consensus -> captaincy election -> solver in one command, writing
`data/runs/{run_id}/{run.json,squad.json}` (`run_id` = UTC timestamp + short
git SHA, with a numeric-suffix fallback so a same-second rerun still can't
collide) plus a `data/runs/latest.json` pointer. `run.json` (`RunRecord`)
records git commit/branch/dirty, every consumed extraction file's path +
sha256, the creator weights actually used, every EXCLUDED player + reason,
load/pick/pool counts, and the solver outcome (cost, formation, captain,
vice-captain, whether the >=2 captaincy guarantee was relaxed). Captain/vice
are picked in the pipeline layer (not the solver) from the captaincy
election's ranking filtered to who actually made the squad — a reporting
decision, no solver/consensus logic changed. Verified end-to-end against the
live 14-creator extraction set: reproduces the prior manually-verified
output exactly (£100.0m, 3-4-3, B.Fernandes (C) / Haaland (VC)). Tests in
`tests/test_pipeline.py` (run_id uniqueness/no-overwrite, input sha256,
unresolved-pick skip counting, EXCLUDED veto reaching the solver, relaxed-
captaincy surfacing, graceful empty/missing `data/extractions/`) — all
network-free via injected fake `PlayerDB`/registry.

## Draft mode (added 2026-08-19, parallel track)

Official FPL Draft is a DIFFERENT GAME, not a variant: selection without
replacement, so every player is owned by exactly one manager in the league.
`solver/` does not apply (no £100m budget — the ILP's whole reason to exist),
`consensus/` does not apply as built (it normalises votes inside £1m price
bands, exactly wrong when there are no prices), and there is no captain
(`settings.squad.captains_disabled`) and no 3-per-club limit. What replaces the
budget as the binding constraint is positional scarcity.

- [x] `draft/client.py` — the draft API is a separate host with a separate
      payload (`draft.premierleague.com/api/bootstrap-static`). Two fields make
      the board possible: `draft_rank` (FPL's own forward-looking board) and,
      preseason, a `total_points` that is still LAST season's final total.
      `fetch_game()` exists to check `current_event is None`, because once the
      season starts `total_points` silently becomes this season's running
      tally and the projection would break without erroring.
- [x] `draft/board.py` — value-based drafting. Two decisions verified against
      live data before being committed: (1) the baseline is the last STARTER,
      not the last rostered player — a 10-team league rosters 20 keepers, so a
      replacement baseline lands on the 21st, a backup on ~20 points, which
      inflates the best keeper to +142 and would have you drafting one in round
      one; only 1 keeper starts, so the baseline is the 10th. (2) ORDER comes
      from `draft_rank`, MAGNITUDE from last season's positional points curve —
      ranking on raw last-season points buries anyone who missed time (Isak:
      rank 5, 41 points, 694 minutes).
- [x] `draft/expert_rankings.py` — published boards from the two creators who
      actually cover draft format. Partial lists are correct by design: absence
      from a top-20 is not a vote against a player. Names resolve against the
      live pool and anything ambiguous is REPORTED, never guessed — this caught
      "Palmer" matching both Cole (MID, rank 4) and Alex (GK, rank 570).
- [x] `draft/live.py` — the draft-room assistant
      (`uv run python -m fpl_oracle.draft.live --teams 10`). State saved after
      every pick so a dead terminal costs nothing.
- [x] `draft/waivers.py` — in-season waiver-wire recommender
      (`uv run python -m fpl_oracle.draft.waivers --league <id> --entry <id>`).
      Draft-day "value" (vs. the league's last starter) is the wrong question
      once you already own a specific 15-man squad — the only question that
      matters is whether adding a free agent AND dropping one of your players
      improves your best legal starting XI's total projected points, so
      `best_xi()` brute-forces every legal formation (1 GK, 3-5 DEF, 2-5 MID,
      1-3 FWD) and `evaluate_claim` diffs it before/after the swap. FPL Draft's
      squad composition is fixed (2/5/5/3), so a legal claim can only ever be
      a SAME-POSITION swap — `evaluate_claim` itself stays a generic
      add/drop-any-pair function with no legality check, and `recommend_claims`
      is the layer that restricts pairing to same-position free-agent/squad
      pairs. `MIN_GAIN_WORTH_PRIORITY` (2.0 pts) is a named, surfaced threshold
      rather than a silent cutoff, since a successful claim burns waiver
      priority. `client.fetch_element_status`/`fetch_league_entries` (live
      ownership + league roster) are deliberately NOT disk-cached, matching
      `draft/serve.py`'s `_upstream` precedent — a waiver decision needs
      today's ownership truth.
- [ ] Form-awareness gap: `waivers.py` inherits `board.py`'s preseason
      `draft_rank` → last-season-points-curve projection, which does not
      update with in-season starts/minutes/scoring. A hot waiver target who
      has been starting and scoring recently is therefore undervalued right
      now — a known limitation, not something fixed in this pass.
- [ ] ADP / average draft position. The single biggest remaining gap: without
      it the board cannot say "he will still be there next round", so it will
      have you reaching. Draft FC publish a global median pick derived from
      real drafts worldwide; not currently accessible to us.
- [ ] Blend the creator-consensus machinery in properly once `consensus/` can
      score without price bands.
- [ ] In-season standings/H2H: draft leagues are H2H (3/1/0); waivers
      themselves are now covered above.

## Phase 4 — Nuance + ship (days 6–7)
- [x] LLM nuance pass over solver output — `report/nuance.py` +
      `report/prompts/nuance_pass.txt` + `report/models.py` (the shared
      Concern/PlayerNuance/SquadNuance/NuanceRecord contract). The model is given ONLY
      the creators' own `reasoning` strings — no stats, no fixtures — so it reports
      what was said rather than opining; letting it analyse would smuggle an LLM's own
      football take into the last step wearing the creators' clothes. ATTRIBUTION IS
      MECHANICAL: a concern naming a creator who never voted on that player is stripped
      by `validate_nuance()`, and a concern left with no valid attribution is dropped
      entirely (an unattributed caveat is indistinguishable from the model's own
      opinion); drops are counted in `nuance.json`. The PROSE is not checked — that is a
      prompt-level constraint only, stated plainly in the docstrings and disclosed at
      the head of the report's Nuance section. Never raises: the squad is already solved
      when this runs, so a failure returns `failed=True` and the report renders without
      it. OPT-IN everywhere except `deadline.py`.
- [x] `report/gameweek.py`: markdown report — pure and deterministic (no clock, no
      network, no IO), so two runs are diffable. Sections: squad diff vs the previous
      run, availability callout, XI/bench tables, captaincy (with the mandatory
      thin-evidence and relaxed-constraint disclosures), per-player creator reasoning,
      MECHANICAL dissent, nuance, availability vetoes, evidence quality, provenance.
      Two subtleties worth remembering: (1) excluded players structurally never appear
      in `scores` (scoring runs on the post-veto pool), so backer counts for vetoed
      players are re-derived from the extractions with the same one-vote-per-creator
      arithmetic — otherwise that section is silently empty forever; (2) participation
      is measured against `ingest.eligible_creators`, not the roster, because the FPL
      Wire co-hosts are deliberately never ingested alone and counting them as
      non-contributors reports the intended architecture as a failure.
- [x] Deadline-morning rerun — `deadline.py` (`--dry-run` first, always) chaining
      ingest -> extract -> `run_pipeline(force_refresh=True)` -> nuance -> report, plus
      `docs/deadline-runbook.md`. `force_refresh` bypasses BOTH stale caches: the FPL
      bootstrap (availability flags move in the last hours) and the YouTube uploads
      listing (an 08:00 run must see a 07:30 team reveal). REMAINING (operational, owner's
      call — costs ~18 Claude extraction calls + 1 nuance call): the live run itself.

### Phase 4 defects found by review and fixed (2026-08-20)
Two fresh-context reviews (correctness + an adversarial "what breaks at 8am") found ten
issues, all fixed and tested. The ones worth remembering:
- **A creator's old AND new video both counted.** `data/extractions/` is keyed by
  video_id and append-only, and picks fan in by CREATOR — so a creator who posts a final
  reveal on deadline morning was loaded twice, and since scoring keeps the STRONGEST vote
  per (creator, player), a player he had just dropped kept his full-strength earlier vote.
  The rerun's whole purpose, inverted. Fixed by `pipeline._latest_per_creator` (newest
  video per creator wins; superseded files recorded in the run record, never deleted).
  *Superseded 2026-12-25 (owner decision): one vote per creator across ALL their videos, latest
  view wins. `pipeline._videos_per_creator` picks the videos (newest, plus older ones naming the
  same gameweek) and `pipeline._latest_view` settles players, armband and chip plans; extraction
  now reads every qualifying video whose transcript is on disk.*
- **Extraction could fail for every creator and still report success**, after which the
  solve ran on yesterday's extractions and produced a normal-looking squad. `run_extraction`
  now returns an `ExtractionRunSummary`; zero successes is fatal, below half warns.
- **Captaincy double-count** (`consensus/captaincy.py`): a creator naming two captains
  funded both at full weight and counted as a voter for each, contradicting the module's
  own docstring. Now one armband per creator. Verified squad-neutral on the live data
  (same 15, same XI, same C/VC) — it only removed two phantom 4%-share candidates.
- **Captain could land on a benched player** — the armband simply thrown away. Captain/vice
  are now ranked within the starting XI, falling back to the squad only if the election put
  nobody in the XI.
- `deadline.py` configured no logging, so every per-creator progress line was dropped;
  Anthropic calls had a 90-minute worst case per creator against a hard deadline wall; a
  single FPL API blip killed the solve with no retry; a corrupt previous run aborted
  everything before stage 1 over a cosmetic diff; and a crash after success hid the
  already-written report. All fixed.
- The report now stamps DATA FRESHNESS (bootstrap fetch time + source-video date range +
  per-input publish dates) — without it, a report built on week-old videos is byte-shaped
  identically to one built on this morning's, which is what made the staleness bugs above
  invisible to the person reading the output. DOUBTFUL players (discounted, not vetoed —
  they legally reach the XI) are now surfaced in the tables and called out up top.

### Wildcard week (GW3, added 2026-09-03)
Most GW3 creator titles were wildcard or free-hit drafts, which the pipeline
had no notion of. Three changes, each implemented from a written-out spec by
the Sonnet implementer and reviewed fresh-context on Opus:
- **Free-hit guard** — `Pick.squad_context` (own_team / wildcard / free_hit /
  None; LLM-labelled via a new prompt section, default None so old files
  parse). `pipeline._build_picks(include_free_hit=False)` builds a second
  vote map; the transfer recommender is scored on `transfer_scores` (free-hit
  picks out), while the solver and captaincy election keep ALL picks — a
  free-hit draft is still "who is good this week", it is just not a lasting
  endorsement. Recorded in `RunCounts.picks_free_hit_excluded_from_transfer`
  + `RunRecord.free_hit_sources`; the report leads the transfer section with
  the exclusion notice (on a wildcard week the withheld picks can be most
  of the evidence, so it precedes the reasoning). Review found the prompt did
  not cover a single squad presented as "free hit or wildcard, undecided" —
  now labelled free_hit, since it may only last a week.
- **Chip consensus** — `consensus/chips.py` tallies creators' own stated
  `chip_plans` (already extracted since 2026-08-20, never read) per chip into
  this-gameweek / later / unspecified / stale, one vote per (creator, chip)
  by highest conviction. `RunRecord.chip_consensus`; report section before
  the diff. Review fixes: stale-only runs still say what was ignored; an
  unknown `Chip` member cannot KeyError the whole report.
- **Wildcard gap** — `solver/wildcard.py` scores the owned 15 and the solver's
  15 on the TRANSFER yardstick (coefficient × 1.0 starters / BENCH_WEIGHT
  bench — deliberately NOT `Squad.objective`, which weighs starters 1.1), so
  `gain / best single-transfer delta` is unit-consistent. Review caught that
  the owner's `is_starting` is last week's submitted lineup while the
  solver's XI is an argmax — a benched Haaland would swing the number by ~15
  transfers' worth — so `best_xi()` re-optimises BOTH sides over legal
  formations. Injured owned players (EXCLUDED, multiplier 0) count as dead
  weight but are not reported as "unbacked". Both squads' £m values are shown
  because price carries most of the yardstick.
- Also fixed on the way: the 2026-08-28 runbook/roadmap were GW2-specific; a
  GW3 section now leads the runbook.
- **Pricing reconciliation was checking the wrong invariant** (found 2026-09-04,
  first week a price moved). FPL's `entry_history.value` is MARKET value at
  the deadline (now_cost + bank), not a selling total; the GW1 "match" was a
  coincidence. `fpl/selling.py` now reconciles market value, rolling each
  price back to the deadline via `cost_change_event` when the squad's
  gameweek is bootstrap's current event, and refuses to verify a mid-season
  entrant (`started_event != 1`). Selling arithmetic unchanged. Review made
  the regression fixture non-cancelling so a sign flip cannot pass.

### Off the laptop (added 2026-09-10/11, between GW3 and GW4)
Three decisions in one evening, each with a reason worth keeping.
- **The price snapshot moved to AWS** (`infra/`, CDK in TypeScript). FPL
  exposes no day-level price history, so a missed night is unrecoverable;
  the laptop-scheduled job (launchd, installed that same day) only fires
  with the lid open, and the owner closes it nightly. Shape: EventBridge
  cron 07:00 UTC → dependency-free Python Lambda → private, versioned,
  RETAIN-ed S3 bucket, writing byte-for-byte the local `PriceSnapshot`
  shape (a test parses the handler's output with the real model so the two
  writers cannot drift). Least privilege (read + PutObject on the prefix,
  no delete), fetch retries, and a CloudWatch alarm → SNS email on any
  function error, because a silent failure here is the exact thing the
  job exists to prevent. `scripts/sync_snapshots.sh` copies only dates
  missing locally, so a night both jobs ran keeps the local file. Files
  first, database later: the snapshot is an immutable raw record, and the
  DB (web-app decision, SQLite → Postgres) will be loaded from these.
  Review fresh-context on Fable; the account's 2022 relics (a Beanstalk
  app, three buckets, an old admin user, QuickSetup roles) were removed.
- **Both launchd jobs were removed the day they were installed.** The
  snapshot one became a second writer; the warm one was the scraper, and
  an unattended 1 AM burst on deadline eve is precisely how the IP got
  blocked. The plists stay in `docs/daily-jobs.md` for a Gemini-backed
  reinstall if one ever earns it.
- **Gemini became the default transcript source** (`ingest/sourcing.py`;
  `--source captions` opts back into the scraper). Trigger: the third IP
  block in three gameweeks, at 6 s pacing on a residential IP, on the
  19th fetch — which falsified the 2026-08-27 reading that rate mattered
  more than IP class. Implemented by the Sonnet implementer from a
  written spec, reviewed fresh-context; the review caught four new tests
  that made live YouTube calls, transport errors escaping the duration
  lookup, and extraction discarding what Gemini had just read. Measured
  on the first live read: 5-minute video in 28 s, 203 wpm, timings
  discarded as `:untimed` (they overran the real length by 50%). What is
  still open: timestamps (a laptop-side alignment pass from captions is
  the plan) and the free tier's 8 h-of-video/day cap — which the GW4
  selection does not reach (14 videos, 5.6 h), because extraction reads
  one video per creator, not the five-per-creator warm.

### Claude cloud sessions (added 2026-12-26)
Goal: run the whole project from claude.ai/code, where each session is a fresh
clone with no `data/`, `.env` or AWS login.
- [x] Cloud environment with the FPL hosts allowed; free Gemini key and YouTube
      key as network secrets, FPL entry id as a variable. Each checked from a
      cloud session.
- [x] `infra/` stack `FplOracleCloudSession` written: one IAM user that reads
      and saves pipeline data (owner's choice over read-only) and deletes only
      the sync lock. Permissions and known risks: `infra/README.md`.
- [x] Deployed; its key is an AWS SigV4 secret. List, read, save and delete all
      worked from a cloud session.
- [x] `cloud_state outputs` (`ingest/output_sync.py`): two-way sync of
      `data/extractions` and `data/runs`. A file changed on both sides is
      reported, never overwritten; `latest.json` is derived, not synced.
- [x] Checked end to end: a cloud session loaded everything and re-solved GW17.
- [x] Claude API stages (extraction, nuance) run on AWS, not in sessions, whose
      network blocks Claude Console keys (owner's choice, 2026-12-27). Hourly job
      `cloud_picks.py`, stack `FplOraclePicks`: extracts each harvested video once,
      re-solves when picks change, adds nuance in the last 24 h, rechecks injuries
      in the last 3 h. Capped at 30 extractions or nuance passes a day and 2 tries per video.
- [x] `FplOraclePicks` deployed and enabled 2026-12-27; its first real run read the
      first GW18 video and solved. Its Claude key expires 2027-06-15.

### Roster status (added 2026-09-12, GW4 deadline eve)
Four gameweeks of extractions gave the first real contribution scorecard:
11 of 18 eligible creators delivered every week, Pras and Hints 3/4,
BlackBox 2/4 (an 87-minute show the Gemini free tier cannot read),
FPL Family 1/4, and Heisenberg, Matthew and Planet FPL never — roughly
28% of the roster's weight had never voted. Owner's call: Heisenberg is
RETIRED (channel dead since a Dec-2025 freestyle Short); the other three
are RESERVE, "when there's nothing else". `Creator.status` carries this;
`eligible_creators` harvests only ACTIVE, `reserve_creators` names the
rest for a fallback pass that is still to be built (ROADMAP). Chosen over
deleting entries so past extractions keep attributing and the FPL
histories stay on record. 14 active creators from GW5.

## Later (post-GW1)
- Weekly transfer recommender aware of my actual squad/budget/free transfers
  (in-season, score transfer advice within price bands — the "vacuum" problem
  bites here, not in draft videos)
- Shadow benchmark: "copy the best creator" team tracked via
  entry/{id}/event/{gw}/picks/, printed in every gameweek report
- Pick/outcome logging for every creator (v2 weight-grading dataset);
  weights stay FROZEN in v1 — no in-season updates
- `time_horizon`-aware consensus: this week's solve softly steered by
  aggregated multi-week plans (wildcard windows, banked transfers)

## v2 candidates (explicitly out of v1 scope)
- Creator weight updates graded on expected stats (xG/xA), not realized points
- Bookmaker odds as SCORE NUDGES (never solver constraints)
- Gemini multimodal fallback for visual-only team reveals
- One-click-approve "autopilot" staging
- League-specific risk adjustment (variance up when chasing, down when leading)

## Web app, first version (2026-12-28/29)

- [x] Readiness, Rivals and My move built mobile first in `web/`, with Vercel
      functions in `web/api/` instead of the planned FastAPI service. Decisions:
      `docs/web-app-design.md`, 2026-12-28 amendment.
- Checked against real data: GW17 totals matched FPL's for all 93 league rows,
  and with FPL's automatic subs undone, the predicted subs gave the official
  score for all 33 teams that had any. The live state has only been seen on
  GW17 replayed with its last three matches removed.
- `web/src/data/planning.ts` had never been committed: `.gitignore` ignored every
  `data/` folder, so `web/` did not build from a clean clone. The rule now covers
  only the root `data/`, and the type lives in `web/src/planning.ts`.
- [x] Dark theme, at the owner's request.

## Engine fixes (2026-12-28/29)

- [x] After a Free Hit, the squad is the one before it, which FPL gives back.
- [x] The squad is read from the latest deadline, not the last *finished*
      gameweek, which could be two deadlines old.
- [x] A Gemini transcript with under 100 words a minute is a failed read and is
      retried. FPL Dylan's GW18 transfer tips video had been stored as 556 words
      for 30 minutes. That stored copy was not re-read: his later team selection
      video, read in full, is the one that counts.
- [x] A creator can have extra channels (`Creator.extra_sources`), filtered by
      title. Big Man Bakar's weekly Q&A on RotoWire Soccer is the first: it ran
      every gameweek from GW7 at the latest and was never read. A live show on
      an extra channel is read; on a creator's main channel it is still skipped.
      Only discovery and extraction use extra channels, not `warm_cache`,
      `run_ingest` or the season-review harvest.
- [x] Engine code deploys itself after each merge (`deploy-engine` in `ci.yml`,
      `FplOracleDeploy` stack; owner's choice 2026-12-29).
- [x] One-time setup of that on the owner's laptop, done 2026-12-30.
- [x] A long captaincy note no longer costs the report its commentary; both cloud
      jobs save their errors in the bucket (2026-12-31).
- [ ] Deploy the quieter, plain-English alerts from the laptop: `FplOracleAutopilot`,
      `FplOraclePicks`, `FplOracleCloudSession` (`infra/README.md`, "Alerts").
- [x] Find out why the autopilot crashed about 35 s in, on 30 Dec 03:15 and 14:15 and
      31 Dec 10:15 UTC. The 1 Jan 06:15 UTC crash was a 403 from bootstrap-static
      (saved in `errors.json`), probably the same as the three earlier ones. Fixed:
      the tick falls back to saved deadlines (at most 7 days old).

## Half-season review (GW1-17, 2026-12-29)

Owner 1,024 points; FPL average 918; the 19 roster creators with a known team
averaged 1,104. Findings, from public FPL data and our stored runs:

- The 80-point gap to the creators: 31 in GW1 (12 of it their Bench Boosts), a
  gain of 12 in GW2-3, 60 lost from GW4 on. Luck alone could move the total by
  about 50 either way. By position, defenders account for 73. Captains were level.
- `coefficient` is price in £m plus a 0-1 consensus score, so £1m of price
  outweighs the whole consensus. Over 15 weeks, the five moves that ranking put
  top gained +0.3 points a week over the next four, against +0.2 for a random
  legal move with 3+ backers. Ranking by creators' ownership a week earlier gained
  +2.3; by our extracted votes, without price, +1.6.
- Replaying one transfer a week from GW5, GW8 and GW11 did NOT show a reliable
  season gain for any rule, so treat this as strong evidence about the ranking,
  weak evidence about the points it is worth.
- We heard 62% of each creator's real 15 from videos (keepers 49%, defenders 61%).
  Their actual teams are public after each deadline and are not used.
- Creator weights barely tracked this season's points (correlation 0.2, n=19).
- [x] Template first (owner approved 2026-12-29). `consensus/template.py`: a
      player's score is the average of the share of creators who own him (real
      squads after the last deadline, Free Hits undone) and the share backing him
      in this week's videos, less those selling. FPL form only splits near-ties;
      price is only the budget limit. The transfer advice closes the biggest gap
      first, can plan each banked free transfer, and never advises a -4.
      Replayed through the real module over GW1-17 (25 lightly nudged runs, mean):
      1,090 against 1,024 from GW1, 773 against 736 from GW5, 570 against 553 from
      GW8, 409 against 379 from GW11. One season, and the rule was chosen on the
      same weeks, so expect less. Weighting creators by overall rank did not help.
- [ ] Still open: using the last places in the squad to beat league rivals.
