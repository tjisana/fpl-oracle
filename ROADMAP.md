# fpl-oracle roadmap

**PLAN.md is the build log — what was done and why.** This file is the short
list of what's NEXT. Keep it skimmable: one line per item, detail lives in the
linked code or in PLAN.md.

**End goal:** a daily-running service that harvests FPL YouTube creators,
extracts their picks/transfers/chip plans, and tells me what to do about MY
squad this week — surfaced in a web app, deployed in the cloud.

---

## NOW — GW15 decided (Sat 2026-12-12, deadline 13:30 UTC); paid Gemini is on; clean start for GW16

**Next deadline: GW16, Sat 2026-12-19 11:00 UTC.** Chips left (first set, expire
after GW19, deadline Fri 2027-01-01 18:30 UTC = 13:30 New York; the rules page shows times in the BROWSER's timezone, so its '13:30' was EST, not UK. Free Hit can't be played in consecutive weeks. Fixtures checked 2026-12-18: no blank/double GWs 16-22): Free Hit, Bench Boost. A full
second set arrives at GW20. Used: 3xc (GW3), wildcard (GW4). No blank or double
gameweeks scheduled through GW20.

**GW16 start checklist (do in order):**
1. ~~Grade GW15~~ — done below (64 pts vs avg 50).
2. Read the free-transfer count off the FPL app BEFORE queuing any transfer and add
   it to `config/free_transfer_anchors.json` (derivation now gives 1 for GW16).
3. Run `uv run python -m fpl_oracle.ingest.autopilot tick --dry-run`, then a real
   tick, early in the week. A real tick is what syncs the ledger, so `status`
   is only trustworthy after one. A tick harvests the WHOLE backlog (see below).
4. `harvest --gameweek 16 --backstop-hours 24` near the deadline; `ingest.status`
   for coverage; extraction + pipeline only on the owner's explicit yes (spends
   Claude credits).
5. Check the Gemini prepaid balance in AI Studio (billing page) before a big run.
6. Look for chip-timing talk for GW17-19: Pras plans Free Hit GW18, Holly Shand
   GW19, FPL Focal Bench Boost GW16. Decide the Free Hit week by GW18 at the latest.

**GW15 (run `20261212T051618Z-e18bbc8`, deadline Sat 13:30 UTC):** 12/14
creators (Bakar, Hints no GW15 video). GRADED: 64 pts vs avg 50, week rank
2.48M, OR 1,216,458 -> 1,097,663, 3 pts on the bench. Transfer Virgil (knee, 50%) -> Gabriel
(7 backers, +£1.7m, bank £2.8m -> £1.1m, 1 FT). 4-3-3: Kinsky; Gabriel, Van
Hecke, De Cuyper, Tarkowski; Wirtz (VC), Gross, Rogers; Haaland (C), Evanilson,
N.Jackson. Bench: Tavernier (4 yellows, BOU away at ARS), Slater, Thomas,
Dubravka. No chip: only 2 of 12 creators Free Hit this week and one transfer
closes +5.77 of the +6.27 wildcard gap. Nuance pass run afterwards (changed nothing; it covers the solver's squad, not mine).

**GW14 GRADED** (run `20261204T195521Z-e18bbc8`): Palmer -> Tavernier (1 FT).
37 pts, overall points 823, rank 1,216,458. Bench Slater, Tarkowski (suspended).
**GW13 GRADED:** 2 FT used (Silva -> Van Hecke, Calafiori -> Virgil). 47 pts,
rank ~902k. Harvest was 88% fresh, mostly captions.
**GW12 GRADED:** 45 pts vs avg 46. Captain miss: Jackson (C) over Haaland cost
about 7 pts (my advice, acknowledged). Slater scored 13 on the bench.
**GW11 GRADED:** 49 pts vs avg 35.

**Paid Gemini (set up 2026-12-12).** The key behind `GEMINI_API_KEY` is now Tier 1 · Prepay. `DEFAULT_GEMINI_DAILY_LIMITS`
raised 18 -> 100 (`ingest/harvest.py`). First paid run: 14 requests for 12
creators with no 503s, then a real tick burned 63 more (77 on the 2026-12-11
Pacific day) on 39 videos including old chip/Free-Hit drafts. Not proven that
paid always avoids 503s, only that none appeared in these runs. Check the
prepaid balance after big runs.
- **Open decision:** `DEFAULT_RESERVE_REQUESTS = 10` (`autopilot_budget.py`) was sized for
  an 18/day limit; against 100 the deadline-window reserve is only 10%. Consider 20-25.
- **A real `tick` harvests the entire backlog**, not just the newest video per
  creator (the standalone `harvest` takes the newest per creator). With a
  100-request cap that can spend most of a day's budget; watch it.
- **Harvest-state vs ledger sync gap:** `harvest` writes `data/ingest_state/{gw}.json`
  but the ledger (`ledger.json`) only syncs on a real tick, so `ingest.status`
  says THIN (even 17%) right after a successful harvest. Fix: have `harvest`
  update the ledger, or have `status` read both.
- **Captions were IpBlocked from this laptop on 2026-12-11**; Gemini paid
  is now the primary route, captions the backstop.
- **The 3-hourly CronCreate scan loop failed** to run reliably after GW13 and
  was deleted. Scheduling belongs in the AWS autopilot (M2, `docs/autopilot-spec.md`,
  now deployed and running hourly).
- **`autopilot` CLI only has `tick`;** `status` lives in `ingest.status`, harvest in
  `ingest.harvest`.

**Free transfers FIXED (2026-12-14):** the derivation aborted on the GW4 wildcard
(history reports 0 transfers in a chip week, the log lists 9). It now skips that
check in chip weeks and restarts from owner-confirmed counts in
`config/free_transfer_anchors.json` (anchors for GW10, GW11 from earlier owner
reads). Rule now read from the official rules page (fantasy.premierleague.com/en/help/rules,
2026-12-14): a Wildcard or Free Hit retains saved transfers, and the chip week does
NOT add the +1 ("2 saved before = 2 saved after"). Code fixed to match; the
unanchored replay now agrees with the owner's GW10 read of 2. Cap 5, hit -4 confirmed.
Anchors remain as a safety net; re-read the count weekly only if a rule seems off.

**Free-then-paid Gemini keys BUILT (2026-12-14):** set `GEMINI_API_KEY_FREE` (key from a
second Google project with NO billing) in `.env`; the harvester then spends the free key
first (18/day), handing a video to the paid key on a daily 429, 503, per-minute 429, other
error or dead key. No free key set = paid only, as before. Known gap: a multi-window video
that hits a daily 429 mid-way is re-read from scratch on paid; `sourcing.py`'s manual
`gemini` path still uses the paid key only.

**Pipeline issues still open:** (2) forced-move ranking dominated by price; (3) captain
elected from the solver's squad, not mine, and no vice-captain output;
(4) the transfer score is a coefficient delta that penalises swaps that save
money (Palmer -> Tavernier -1.74 despite consensus +0.86); (5) `ingest.status`
ignores a creator's non-newest transcript; (6) the nuance pass is separate and
paid, run only on request.

---

## EARLIER — GW9-GW11 (building the harvest autopilot)

GW9 (deadline Sat 2026-10-31, no pipeline run — judgement call): João Pedro
-> Jackson. GRADED: 78 pts, week rank 112,753, OR 1.23M -> 548k.

GW10 (run `20261106T125047Z-f35d4c2`, deadline Fri 18:30 UTC): 2 FT, used
one: Konsa (knee, 75%) -> Silva (9 backers, +0.3m); other FT banked. 4-3-3,
Haaland (C) Palmer (VC), bench Dubravka, Szoboszlai, Slater, Thomas.
13/14 creators (Hints posted nothing); the first extraction pass hit
"credit balance too low" for 5 creators and was re-run after a top-up.
GRADED: 46 pts vs avg 55, week rank 8.5M, OR 548k -> 1.00M, 9 pts on the
bench (Szoboszlai 7). Haaland (C) 2, Palmer 2, Rogers 2, Thiago -2 (red
card; suspended until 5 Dec). The consensus squad blanked as a group.

GW11 (run `20261121T010710Z-9242908`, deadline Sat 11:00 UTC; 3-week gap
after GW10 = international break): 12/14 creators (Bakar, Hints no video;
5 of the 12 from captions: Focal, Holly Shand, Salah, Raptor, Pras). 2 FT
(pipeline still assumed 1). Forced move Thiago -> Evanilson (BOU, 5
backers, -£1.3m) — OVERRIDES the pipeline's Havertz (0 backers). Second FT
rolled (Silva -> Vuskovic +0.57 only just over the bar, would triple up
Brighton). 4-3-3, Haaland (C), Jackson (VC, my judgement; the pipeline gave
no vice), bench Dubravka, Szoboszlai, Slater, Thomas (75%). Owner reported
making the transfers; the public transfers endpoint had not yet shown the
GW11 move when checked. To grade after the gameweek.
- **Szoboszlai on the bench (owner questioned it):** creator support is
  nil (1 avoid, 2 watchlists, 0 backers), form 2.7 / ppg 3.6 vs Palmer 3.0 /
  4.7 and Rogers 4.0 / 5.2, but xGI/90 0.49 is above Palmer's 0.38. A
  genuine coin flip; I carried the GW10 shape forward rather than weighing
  him explicitly. A 3-4-3 with Szoboszlai for Tarkowski (EVE away at BRE,
  FDR 4, xGI/90 0.03) is the better alternative to examine.
- **Pipeline issues found:** (1) free transfers not derived (assumes 1; real
  count was 2 in both GW10 and GW11), which also mislabels a free move as a
  -4 hit; (2) forced-move ranking is dominated by price, so a 0-backer
  player (Havertz) tops the list; (3) no vice-captain is produced.
- **Harvest GW11:** 7 creators via Gemini, 5 via captions; 16 of 18 Gemini
  requests burned on 503s; budget gone until 08:00 UTC; final pass with
  `--backstop-hours 24` pushed the pending five to captions at T-12 h.
  Extraction 12/14, no credit failures.
- **Caption fetch from AWS is blocked** (CloudShell, 2026-11-06:
  `RequestBlocked`); Gemini from AWS untested. Hybrid design written up in
  `docs/autopilot-spec.md` (DRAFT, awaiting owner approval and 3 answers:
  36 h reserve of 10, Docker Desktop installed?, approve to start M1).

**Harvest (Phase 1, built f35d4c2) first live result:** Gemini 503s burn the
18-request/day budget (13 requests bought 4 transcripts) and every retry pass
re-hit 503s; captions covered the rest. Pass 1 + 2 left 37% of creator
weight transcribed at 9.6 h out.

**Autopilot plan (decided 2026-11-06): straight to AWS, local launchd job as
the fallback if AWS fails.** Data from GW1-10 (119 extracted selection
videos, 15 channels):
- Selection videos land: 88% within 72 h of the deadline, 77% within 48 h,
  69% within 36 h, 41% within 24 h, 16% within 12 h; median 29 h before
  (p10 9 h, p90 75 h). The night-before checkpoint (~20 h out) therefore
  sees only about half of the final videos: the goal is "what exists + who
  is missing", not completeness. T-72 h waves are near-empty (12%).
- First "GW N" video appears 1-2 days after the previous deadline (reviews,
  early plans); ~57% of relevant videos land in the last 3 days.
- Listing is nearly free (1 YouTube unit per channel vs 10,000/day): scan
  every 2-3 h from T-72 h. The scarce resource is the Gemini budget: ~1.5
  requests per video (30-min windows); ~40 relevant videos/week.
- Budget policy: spend leftover daily budget (18/day, resets 08:00 UTC)
  in creator-weight order on classifier-flagged videos; keep ~10 requests
  for the last 36 h; captions as fallback.
- Stale-video rule: if a creator's newest video can't be transcribed, use
  their latest harvested one, flagged with its age and a modest weight
  haircut (initial value a guess; calibrate by comparing early-video picks
  with the same creator's final picks once autopilot has a few weeks of
  data). The report must show per-creator freshness.
- Order: (1) AWS test that captions can be fetched from an AWS IP (YouTube
  often blocks cloud IPs) — one step at a time; (2) deadline-relative
  scheduler + readiness report (`harvest status`); (3) title classifier;
  (4) ntfy alert on low coverage.
- Open: automatic night-before extraction under a spend cap vs explicit yes;
  Gemini paid tier (prepaid credits exist, $5 min; paid key = no free
  quota on that project; `gemini-3.5-flash` has no listed price, 3.8 Flash
  $0.75/$3.75 per M through Dec 2026) — skipped for GW10, captions covered.

GW6 (run `20261010T040620Z-c125278`): Isak -> Thiago and O'Reilly ->
Tarkowski played, Palmer (C) Haaland (VC). 73 pts vs avg 58, no hit,
OR 1.59M -> 1.22M. 11/14 creators; Gemini 503/429s cost Dylan, FPLtips, Hints.

GW7 (run `20261017T031559Z-c125278`): Egan -> De Cuyper, 4-3-3, Haaland (C)
Palmer (VC). GRADED: 64 pts vs avg 59, no hit, OR 1.22M -> 1.39M (above
average yet rank fell). Haaland (C) scored 13 (26 doubled), De Cuyper 6.
10/14 creators.

GW8 (run `20261023T035119Z-3c6b167`, deadline Fri 17:30 UTC): ROLL, no
transfer, bank the free transfer (2 FT for GW9). Best move Szoboszlai ->
Gakpo had 0 backers; Szoboszlai (hamstring, 0%, no return date) is benched so
he costs cover, not points. Haaland (C, 8/8 votes) João Pedro (VC); 4-3-3
unchanged, bench Dubravka, Slater, Thomas, Szoboszlai. 13/14 creators (Salah
posted nothing). Transcripts came from YouTube CAPTIONS, not Gemini: name
match fell to ~60-75% (Gemini ~95%). Nuance pass did not run.
Run `20261023T022253Z-3c6b167` is INVALID (built on one creator after the
Anthropic credit balance hit zero) — ignore it.

What went wrong this week, and what we learned:
- **Gemini free tier is not enough for a weekly run.** Limits seen in the
  error: 5 requests/min and 20 requests/day for the model, plus 503 "high
  demand" on every video. All 14 transcripts failed, so we fell back to
  captions by hand (`--source captions`); the pipeline does not fall back
  by itself. Captions cannot see on-screen team graphics.
- **Anthropic credits ran out mid-run** (400 "credit balance is too low"
  after the first creator). Add credits and turn on auto-reload.
- **YouTube captions worked again** (IP block lifted), though Pras was
  blocked and fell back to his cached video.
- **`aws login` kept expiring.** Created least-privilege IAM user `fpl-sync`
  (read-only on the snapshot bucket + DescribeStacks); `sync_snapshots.sh`
  now defaults to `AWS_PROFILE=fpl-sync`. Access key lives in
  `~/.aws/credentials` on the laptop, never in the repo.

- [ ] **GW8**: grade it. Did rolling cost anything? Did Haaland (away at
      Villa) deliver? Plan the Szoboszlai replacement for GW9 with 2 FT.
- [ ] **Per-video transcript fallback + retry** (build before the next
      run): Gemini -> retry later in the run -> captions, recording which
      source each video used; surface name-match rate per source.
- [ ] **Gemini paid tier**: decide before GW9 (owner's billing). Fixes the
      20/day cap and the 503s; cost per run unmeasured, likely a dollar or two.
- [ ] **Log Claude token usage** per extraction call so cost per run is
      measured, not guessed (extraction uses `claude-opus-5`).
- [ ] **Nuance pass did not run in GW6, GW7 or GW8** — find out why.
- [ ] **Creator transfer watcher (new, high value, free)**: creators' real
      transfers are public with timestamps at
      `entry/{team_id}/transfers/` BEFORE the deadline (verified 2026-10-17:
      Andy's last moves landed 11 min before the deadline, after his
      "Final Thoughts" video 19 h earlier, which had previewed them).
      Poll the 19 creators with team IDs; shows transfers only, not
      captain/lineup; untested whether reversed moves disappear. Ranks above
      the video waves: no Gemini, no Claude. Their full picks (captain,
      lineup) go public after each deadline, feeding the shadow benchmark.
- [ ] **Title classifier (step 1 of the proactive pipeline)**: Haiku 5.5
      behind a swappable interface, scored against an owner-reviewed answer
      key. Sample drafted in `data/labels/gold_review.md` (100 titles,
      pre-labelled); AWAITING the owner's corrections. Label set so far:
      review / transfers / news / final / selection / draft / show / live /
      other; may change (final vs selection overlap). Optional later
      bake-off against TypeSafe's Jev (closed, early-access "System One"
      classifier) — cost advantage is irrelevant at ~100 titles/day.
- [ ] **Proactive pipeline (design agreed in principle, not built)**: daily
      cloud scan of new uploads (RSS), classified by title; three waves
      relative to the DEADLINE, not the weekday (early plans ~4-5 days out,
      midweek, final Fri evening + deadline-morning refresh); extract only new
      videos; alerts via ntfy (long random topic, nothing sensitive); alerts
      only, FPL has no public write API and we will not store FPL
      credentials in AWS. Long Gemini reads need Fargate, not Lambda (avoid a
      NAT gateway: ~$32/mo). AWS cost is small (~$2-5/mo); Claude extraction
      dominates, so use the Batch API (50% off) for non-urgent waves.
      Early-buy alerts must be bank-aware: resale keeps only half of a rise.
- [ ] **Stop needing the laptop for AWS**: the end state is the pipeline
      running in AWS so no local credentials are needed.

### GW4 deadline (Sat 2026-09-12, 12:30 UTC / 08:30 EDT) — kept for the record

GW3 decision (2026-09-04): Thomas → Konsa, Triple Captain on Haaland,
wildcard deferred to GW4 with the solver's squad as the template. Grade it
against GW3 points before trusting the GW4 report.

- [x] **Price snapshot moved to AWS** (2026-09-10): Lambda + S3, 07:00 UTC
      daily, alarm emails on failure. `scripts/sync_snapshots.sh` pulls it
      down. Laptop launchd jobs removed. See `docs/daily-jobs.md`.
- [x] **Gemini made the default transcript source** (2026-09-10) after the
      third IP block in three gameweeks. See the ADOPTED section below.
- [x] **Read the GW4 videos via Gemini** (2026-09-11): 13/14 active
      creators; 3 of 8 Gemini reads came back with timings that passed
      validation (the rest `:untimed`). FPL BlackBox's 87-minute show was
      the miss: the free tier's per-MINUTE input cap is 250k tokens and a
      video costs ~100 tokens/second, so one request cannot cover more
      than ~40 min. FIXED 2026-09-12 by reading long videos in 30-minute
      windows spaced a quota period apart (`chunk_windows`), all-or-
      nothing, provenance `:untimed:chunked`. No paid tier needed.
      (A full warm at 5 videos/creator would be 22 h; don't.)
- [x] **Run extraction, then solve, `--gameweek 4` on both.** Done
      2026-09-12: 14/14 active creators, 94% name match. WILDCARD played
      with the solver's squad, Palmer captain; decision recorded in
      `data/runs/20260912T041124Z-b3fe09d/decision.md`. Grade after GW4.
- [ ] **Reserve fallback** (decided 2026-09-12). Roster now carries a
      `CreatorStatus`: Heisenberg RETIRED (dead channel); FPL Matthew,
      Planet FPL and FPL Family RESERVE — "when there's nothing else".
      Today RESERVE simply means not harvested. The follow-up: when fewer
      than N active creators contribute to a gameweek (N to decide; the
      scorecard says 13/14 is normal), run extraction over the reserves
      too. Planet FPL also needs a per-creator title hint ("The Weekender";
      its 60-min length is now readable via windows); Matthew needs a relaxed
      attribution rule for the FFH channel, which risks crediting strangers.
- [ ] **Timing enrichment** — Gemini transcripts are `:untimed`; add a
      laptop-side pass that aligns a scraped caption track (when one can be
      fetched without a block) onto the Gemini text so deep links come back.

### GW3 deadline (done 2026-09-04) — kept for the record

GW2 result: 114 pts (GW1: 34), OR 8.09M → 2.27M. Transfer made: Wirtz →
Szoboszlai (the report's #2 move). Into GW3 with 1 FT, £0.5m bank, all
chips unused.

- [x] **Cache warmed for GW3** (2026-09-03): 52 transcripts, 0 blocked at
      6s pacing. Price snapshot taken. 14/18 creators have a GW3 video.
- [x] **Daily jobs installed 2026-09-10** (launchd, per `docs/daily-jobs.md`;
      `launchctl list | grep fpl-oracle` shows both). They were NOT installed
      after GW3 despite the earlier tick: snapshots missed 09-04 to 09-10.
      Snapshot is non-negotiable (prices change nightly); warm is free,
      spends no LLM credits, and collects creator posting-schedule data.
- [x] **Wildcard week** — most GW3 titles were wildcard / free-hit drafts.
      Three changes shipped (2026-09-03): free-hit picks excluded from the
      transfer recommender (kept for the £100m squad); a chip-consensus
      section reading the already-extracted `chip_plans`; a wildcard-gap
      line comparing the owned squad with the solver's on the solver's own
      objective.
- [x] **Run extraction, then solve.** Done 2026-09-04; decision recorded in
      `data/runs/20260904T163052Z-917ec6b/decision.md`.
- [ ] **Creator posting schedule** — every cached listing and extraction
      carries a publish timestamp; after a few gameweeks, derive when each
      creator actually posts and gate the warm job on it instead of guessing.

### GW2 deadline (done 2026-08-28) — kept for the record

- [x] Gameweek-agnostic harvest (`--gameweek N`, publish-date gating,
      skip-if-recent).
- [x] Transcript warmer (`ingest/warm_cache.py`).
- [x] My-squad wiring (`fpl/entry.py` → run record, league standings).
- [x] Price snapshot (`data/snapshots/`).
- [x] Transfer recommender (`solver/transfers.py`), wired to the report.
- [x] Blocked-transcript retry, Gemini fallback run by hand for 4 creators.

## ADOPTED 2026-09-10 — Gemini is the default transcript source

**Decision:** `ingest/sourcing.py` routes every transcript fetch through
Gemini by default; the caption scraper is opt-in (`--source captions`) for
the real timestamps it still uniquely provides. Trigger: a third IP block
in three gameweeks (2026-09-10, 6s pacing, residential IP, blocked on the
19th fetch), which falsified "rate matters more than IP class".
Still open from the list below: timestamps (Gemini's are discarded, so
the evidence trail's deep links degrade to untimed for Gemini-read
videos — a laptop-side "timing enrichment" pass from captions is the
planned fix), and the free tier's 8-hours-of-video-per-day cap (paid tier
lifts it; the YouTube-URL feature itself is still no-charge in preview).
The GW4 run doubles as the widened comparison the last bullet asked for.
Found on the first full run (2026-09-11): the free tier's per-minute
input cap (250k tokens) means one request cannot cover more than ~40
minutes of video. Solved 2026-09-12 with windowed reads (30-min offsets,
60 s apart), so BlackBox's 87-minute show and Planet FPL's hour-long one
read on the free tier; the paid tier is no longer a prerequisite for any
creator.

**Status 2026-08-28 (kept for the record): evaluated on real data, not yet
adopted. This is the most consequential open decision in the project.**

The whole pipeline currently rests on a reverse-engineered endpoint.
There is NO official way to read a third-party YouTube video's captions —
`captions.download` requires OAuth as the video's owner and 403s for
everyone else — so `ingest/transcripts.py` scrapes the internal endpoint
YouTube's player uses. No contract, no quota, no SLA, and it got this
machine IP-blocked for 5+ hours on GW2 deadline eve, costing creators
from the harvest.

Gemini takes a YouTube URL as a first-class input (Google owns both
sides). Measured on real GW2 videos, including the exact ones we were
blocked from scraping:

| | Scraped captions | Gemini |
| --- | --- | --- |
| Picks resolved to real players | 207/257 = **80.5%** | 49/51 = **96.1%** |
| Creators | 10 | 2 |
| Blocked by YouTube | yes | no |

The resolution gap is the headline. It is consistent with the mechanism —
Gemini WATCHES the video and reads names off on-screen team sheets, where
ASR guesses phonetically ('Burmo' for Mbeumo, 'Virgil van Djk',
'Calvat Leuin'). That mangling is our oldest unresolved quality issue
(see KNOWN ISSUES), and this may simply dissolve it. Two creators is
suggestive, not conclusive — widen the sample before committing.

**What must be resolved before adopting:**

- [ ] **Timestamps are unusable.** Gemini's segment timings are invented:
      a 317s video came back spanning 461s, a 1832s video spanning 2638s
      as six segments. `ingest/gemini_transcripts.py` validates against
      the real duration and DISCARDS all timings when they don't fit,
      marking the source `:untimed`. That protects the evidence trail
      from wrong deep links but does not restore it — and timestamped
      creator quotes are the differentiator no other tool has. Options:
      align Gemini text against a scraped caption track when one exists,
      or accept untimed transcripts for creators we cannot scrape.
- [ ] **Preview status.** The YouTube-URL feature is in preview and free
      of charge, with pricing and limits explicitly subject to change.
      Model cost if it leaves preview, and decide the fallback.
- [ ] **Free tier caps at 8 hours of video/day.** The roster is ~18
      creators x ~20 min = ~6 hours. Fits, without much room.
- [ ] **503s under load** — 2 of the first 4 calls. `MAX_ATTEMPTS` is 3;
      confirm that is enough at full roster scale.
- [ ] **Widen the comparison** — run both sources across all creators for
      one gameweek and compare resolution rates properly.

Already built (`ingest/gemini_transcripts.py`, `feat/gemini-transcripts`):
fetch + timing validation + provenance. `Transcript.source` now records
where text came from, defaulting to `youtube-captions` so existing files
load unchanged. Gemini was a deliberate FALLBACK until 2026-09-10; it is
now the default (see the heading).

## NEXT — in-season (the actual product)

The GW1 system answers a cold-start question: "pick 15 from nothing, £100m."
In-season inverts it: "given the squad I own, is any change worth making, and
is it worth -4?" Different objective, much smaller search space.

- [ ] **My-squad awareness** — pull my actual squad via `entry/{id}/event/{gw}/picks/`,
      plus bank, team value, free transfers. Everything below depends on this.
- [ ] **Transfer recommender** — replace the 15-man ILP with a delta optimizer:
      rank candidate transfers by consensus gain vs. the -4 hit cost.
- [ ] **Extraction scope widening** — creators' videos cover transfers in/out,
      chip strategy, and "how I set up for next week". v1 extraction only handled
      squad reveals; `time_horizon` and chip plans are the gaps.
- [ ] **Price-change awareness** — the FPL API now carries `price_change_projections`
      (with `likelihood`, 3-day offsets), `price_change_hourly_rate`,
      `price_change_locked_until`. Dormant until the season starts. This creates a
      DAILY cadence need: acting before a rise/fall is a real decision.
- [ ] **Creator scoreboard** — 19/20 creators have verified FPL entry ids. Track
      their live ranks + whether their picks paid off. Makes the weights honest.

## LEARNING TRACK — the owner's, runs alongside everything (added 2026-09-14)

The project is two cohesive halves — the engine (harvest → extract →
consensus → solve → report) and the site — and both are a teaching tool
and a portfolio piece for the owner's job search (TypeScript/React, AWS,
API design, applied AI). Morsel style throughout: one concept, one small
task, check-in; the owner types the code. Order agreed 2026-09-14:

- [ ] **Engine walkthrough** (owed since GW3): the design decisions, one
      topic per session, captured in a doc (precedent:
      `docs/phase1-design-review.md`). Topics: two-variable-set solver
      objective and price anchoring; band-relative consensus and "avoid
      is a score not a veto"; wire-schema vs strict-schema extraction and
      the retry loop; name resolver tiers; mechanical nuance attribution;
      transfer recommender's yardstick and refusal to price hits; free-hit
      guard / chip consensus / wildcard gap; transcript sourcing (scraper
      vs Gemini, the windowed read); the cloud snapshot and why files
      before a database. Recommended to go FIRST.
- [ ] **Front-end track**, in this order, each a morsel session against
      DESIGN.md and the coupon components: (1) restart `npm run dev` in
      `web/` and read DESIGN.md beside the page; (2) read the reference
      tab's files: Box → Countdown → SquadRows → Checklist → MySquad;
      (3) Report tab (render the run's markdown; fixture first);
      (4) Creator ownership grid (table of players × creators, reuses rows
      and tally); (5) Evidence trail (per-player picks, search box, URL
      state so names on other tabs link here); (6) My squad LIVE state,
      after Claude's live module lands.
- [ ] **Learning log**: `docs/learning/` — one short page per concept, in
      the owner's words after each morsel; doubles as interview prep.
- [ ] **Architecture page**: one diagram of the seam — pipeline, storage
      (S3 + DB), API, site, cloud — kept current; the page to open in an
      interview.

Tailwind (v4) is in and does layout and phone/desktop switching via
utility classes; the coupon's look lives in named CSS classes in
`web/src/index.css`; shadcn/ui is installed (decision 8) but the coupon
rebuilds its own controls.

## THEN — web app, release one (target: a working URL by early Oct 2026)

Design is settled in `docs/web-app-design.md`. **Read its 2026-12-28 amendment
first**: the first version is three phone screens on Vercel, built by Claude.
The lists below it are the September plan, kept for the later screens.

### First version (2026-12-28 amendment)

- [x] Readiness, Rivals and My move, with the functions behind them
      (`web/api/`, `web/server/`, `web/src/screens/`).
- [ ] One local session: connect the repo to Vercel, deploy
      `FplOracleWebRead`, set the site's variables (steps in `web/README.md`).
- [ ] Watch Rivals through a live gameweek; the live state has only been
      tested on a replayed one.
- [ ] Walk the owner through the code.
- [ ] Alerts.

### Claude: engine, database, API

- [ ] **Database** — SQLite via SQLAlchemy + Alembic (Postgres later is a
      connection string). One table per thing the pipeline already emits:
      runs, creators, players, videos, transcripts, picks + votes, chip
      plans, per-run consensus scores, solver squad, transfer
      recommendation, decisions, daily prices. Carry `quote` and
      `timestamp_s` columns on picks from day one even though extraction
      does not fill them yet. Pipeline writes each run; a one-off backfill
      loads the run folders already under `data/runs/`.
- [ ] **Read-only API** — FastAPI over the DB plus a thin live layer. One
      endpoint per screen element (latest run, run by id, my squad, report
      text, creator ownership table + grid, evidence per player, price
      history, live gameweek feed). Every endpoint named and documented as
      a tool a model could call (north star). OpenAPI → a script that
      regenerates TypeScript types under `web/src/api/`.
- [ ] **Live module in `fpl/`** — `event/{gw}/live/`, `fixtures/`, bonus
      from BPS, predicted autosubs; pure functions over API responses.
- [ ] **Dev loop** — one command runs API + web; Docker Compose with
      Postgres for later; a fixture DB with sample data so the front end
      can be built without running a pipeline.
- [ ] **Quote + timestamp extraction** — verbatim `quote` per pick with a
      mechanical substring check; `timestamp_s` only where the transcript
      has trusted timings (Gemini reads are `:untimed` until timing
      enrichment lands). Was targeted for GW4; slipped. The evidence
      trail ships with paraphrase + video link until this lands.

### Owner: front end (`web/`, learning project, morsel-taught)

- [x] Vite + React + TS scaffold (committed 2026-09-12).
- [x] Tailwind + shadcn/ui, tabs shell — built 2026-09-14 by Impeccable as
      the reference, with the design system: the Pools Coupon world
      (PRODUCT.md, DESIGN.md, `web/src/index.css` tokens, `components/coupon/`).
- [x] My squad tab, PLANNING state — the reference tab, built 2026-09-14
      against a fixture cut from the real GW4 run (`web/src/fixtures/`).
      Owner: the LIVE state, once the live module exists.
- [ ] Report tab (markdown as-is, then sections rebuilt one at a time).
- [ ] Creator ownership grid.
- [ ] Evidence trail (paraphrase + link now; quote + deep link later).

### Deployment (after the tabs work)

- [ ] (Superseded for the first version: Vercel.) S3 + CloudFront for
      `web/`; Lambda or a small container for the API; the pipeline's cloud half scheduled; managed Postgres. All in
      the existing CDK app under `infra/` (TypeScript).
- [ ] **Durable storage for the pipeline** is already started: prices live
      in S3. Transcripts and run records must follow before any pipeline
      stage moves to the cloud — an ephemeral cache means re-reading the
      season every run.
- [ ] Explicitly NOT building: a predicted-points table, and any write to
      FPL (decision 19: the site never writes to FPL; hand-off checklist
      instead).

### Later releases (designed for now, not built)

- Controls: buttons that enqueue warm / extract / solve as jobs with
  visible status (job endpoints, never long-running requests).
- Assistant text box: an LLM with tool use over the site's own API.
- Live rank estimate; run-over-run ownership change (needs history —
  the schema keeps per-run votes so it is possible).
- Consensus momentum across days — the payoff of daily harvesting.

## KNOWN ISSUES

- [ ] **Pricing reconciliation degrades between a deadline and that gameweek's
      last fixture.** `my_squad.gameweek` is the last FINISHED gameweek while
      the price rollback keys on bootstrap's `is_current` event, so for ~2 days
      a week they differ and the market-value check cannot roll prices back
      (note says so; affordability reads UNVERIFIED). Fix: fetch the
      in-progress gameweek's picks (public after the deadline) so squad and
      current event agree. Pre-deadline runs, the normal path, are unaffected.
- [ ] **Default data paths are RELATIVE** (`data/...` in `ingest/`, `extract/`,
      `fpl/`, `pipeline`). Any command run from a cwd other than the repo root
      silently builds a parallel `data/` tree there — on 2026-09-03 a dry-run
      from `data/extractions/` created `data/extractions/data/cache/` (201
      files). Anchor defaults on the package/repo root (or an env var) and
      delete the stray tree.
- [ ] **YouTube IP-blocks under burst load** — harvesting ~34 transcripts in
      one go tripped an `IpBlocked` on 2026-08-27. Block was confirmed still
      active 3h30m+ later. `warm_cache` stops the run on the first block
      rather than hammering it, and now paces network fetches (`--delay`,
      default 2.0s ±40% jitter) plus a consecutive-failure circuit breaker.
      `scripts/retry_blocked_transcripts.sh` now backs off exponentially
      (20m/40m/80m/120m-cap) instead of a flat 20-minute probe interval.
      Optional proxy support is wired into `ingest/transcripts.py` (off by
      default). Full writeup, and why we're not buying a proxy yet, in
      `docs/transcript-blocking.md`.
- [ ] **A creator whose only content is titled for the PREVIOUS gameweek is
      dropped.** `is_gameweek_video` rejects an explicit wrong-gameweek number
      outright, which cost us fpl-family for GW2 ("FPL GW1 Review + BIG
      Transfers Incoming"). Deliberate — the alternative is picking up stale
      videos — but revisit if it keeps costing real creators.

- [ ] **Phonetic name mangles still unresolved** — ~71 of 478 picks.
      `'Virgil van Djk'`, `'Dominic Calvalu'`, `'In Burmo'`, `'Victor Yres'`.
      First-name references were fixed (`b12e4a1`); this is the remaining class.
      Re-run `scripts/name_probe.py` after any resolver change — it is the safety net.
      **MAY BE DISSOLVED ENTIRELY** by the Gemini shift above, which reads names off
      on-screen graphics instead of guessing phonetically: 96.1% vs 80.5% resolution
      on real GW2 videos. Settle that question before investing further in the
      resolver — this class of bug may not be worth fixing twice.
- [ ] **Uneven resolution across creators** distorts weighting: FPL Salah loses 41%
      of picks to name resolution, Gianni Buttice 0%.
- [x] ~~**Re-extraction re-pays for creators already done**~~ — FIXED. `run_extract`
      now reuses an existing `data/extractions/{video_id}.json` for the selected
      video and counts the reuse separately; `--force` overrides.
- [x] ~~First-name references resolved to the wrong player~~ — FIXED. `b12e4a1`
      added an explicit first-name path; `1abf491` then fixed a wrong-match
      regression it introduced (accent-stripping made "Jérémy" and "Jeremy"
      different keys, hiding Doku behind an academy player). Live roster now:
      523/537 first-name references correct, **0 wrong** (was 8 correct / 33 wrong).
- [ ] **`selling_price` is not available from public FPL endpoints** — it lives on
      the authenticated `my-team/{id}/` endpoint. `fpl/entry.py` leaves it `None`
      rather than recomputing from `now_cost` (which would misstate budget on every
      transfer decision). PATH FORWARD, no credentials needed: `entry/{id}/transfers/`
      is public and carries the cost each player was bought/sold at, so purchase price
      is derivable for transferred-in players; the initial squad needs a price snapshot
      we can take ourselves once running daily.
- [ ] **Free-transfer derivation is unvalidated** — structurally sound, but no squad
      has transfer history this season yet. Spot-check after a few gameweeks.
- [ ] **Tier-2 phonetic matching is loose** — a first name that sounds like a
      teammate's surname can still slip through the fuzzy tiers.
- [x] ~~**FPL Matthew unattributed**~~ — DECIDED 2026-08-28, deliberately left out.
      His channel-mates name themselves in titles so they attribute cleanly; his
      videos don't, and the shared FFH channel hosts non-registry people, so
      attributing unclaimed videos to him would risk a stranger's picks carrying
      his weight. One lost creator is the cheaper error. See `roster/registry.py`.
- [x] ~~4 eligible creators contributed nothing to the GW1 run (FPL Heisenberg,
      FPL Matthew, Planet FPL, Pras).~~ Pras has contributed GW2-GW4. The
      other three never did in four gameweeks: Heisenberg retired, Matthew
      and Planet FPL moved to RESERVE on 2026-09-12 (see NOW). Scorecard
      after GW4: 11 creators 4/4, Pras and Hints 3/4, BlackBox 2/4 (length
      limit), Family 1/4 (now RESERVE). ~72% of roster weight shows up
      reliably; the weights were computed as if all 18 would.


## Cloud autopilot DEPLOYED, running hourly (built 2026-12-19)
S3 state sync + conditional lock + forced free-only Gemini (`ingest/cloud_sync.py`, `cloud_tick.py`),
laptop tools (`ingest/cloud_state.py`: seed/pull/push/topup/report/export-ledger), Fargate image +
CDK stack `FplOracleAutopilot` (schedule defaults DISABLED via the `ScheduleState` parameter).
Deployed in AWS with an hourly EventBridge rule and the free Gemini key only; commit `6ab905e` (free
fallback model, 503 cooldown) was deployed 2026-12-24 UTC.
Each piece was reviewed 3+ times by independent Opus agents. Known minor gaps: `last_tick.json`
records the tick's own exit code, not the final one (3/5/6 show as healthy in `report`); a
`topup --dry-run` that merges records the merged ledger as synced; a skipped row with no
`last_error` is treated as final.
