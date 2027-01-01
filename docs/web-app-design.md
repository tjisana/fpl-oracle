# Web app — design decisions

Decided 2026-09-04 in a question-by-question interview after the GW3
deadline. Each line is a decision, its alternative, and why. Change a line
here before changing the code it describes.

## Amended 2026-12-28: the first version on a phone

The owner reopened the design. Where this section and a line below disagree,
this section wins; the numbered lines it changes say so.

- **Three screens**, mobile first and installable on Android: **Readiness**,
  **Rivals**, **My move**. Creator ownership and the evidence trail come
  later; so do alerts.
- **The first screen follows the week.** Readiness before a deadline, Rivals
  from the deadline until FPL closes the gameweek. In the last 24 hours before
  the next deadline, readiness wins.
- **Readiness** is the share of creator weight with a video read for this
  gameweek. Creators who have not posted lower it. A creator with no upload of
  any kind for 30 days is inactive and left out. Tapping a creator shows their
  latest video and how long before the deadline their last video usually lands.
- **Rivals** shows live points only next to other people's, because the
  official app already shows the owner's own. For each private league (up to
  100 teams, leaving out Rainmakers, which the owner does not compete in
  seriously: `IGNORED_LEAGUES` in `web/server/load.ts`): the three teams above, the two below and the leader, with the
  full table a tap away. Each rival line says whether they can still be caught
  this week, from the players the two squads do NOT share who are still to
  play. It assumes nobody still to play is left out, since a no-show brings on
  a sub or the vice-captain.
- **My move** is the latest run: transfer, captain, chip, the solver's
  fifteen. It hides transfer advice worked out from a squad the owner no
  longer has (an old one, or a Free Hit team).
- **Claude builds this version**; the owner is walked through it afterwards
  and may write a later screen.
- **Vercel hosts the site, AWS runs the engine.** A push to `main` deploys.
  Small functions in `web/api/` read the engine's files from S3 and the public
  FPL API; there is no database or FastAPI service yet. AWS access is
  read-only and keyless (`infra/lib/web-read-stack.ts`).
- **One passcode** protects the site, asked once per device. It shows next
  week's plan, which rivals must not see, and Vercel's free plan leaves the
  production address open.

## Purpose

Two audiences, in this order: the owner's weekly FPL decision, and a
portfolio showpiece for recruiters and hiring managers. Target skills the
build must exercise: TypeScript, React, API design, AWS, programmatic AI.

## Decisions

| # | Decision | Alternative rejected | Why |
| --- | --- | --- | --- |
| 1 | Private, owner-only first; public showcase later | Public multi-user now | Zero cost, no ToS/rate-limit questions; my-squad code already takes an entry id, so multi-user is a later switch |
| 2 | (Amended 2026-12-28, see above.) Four tabs, in order: **My squad**, Report, Creator ownership, Evidence trail | Report as home | My squad is what the owner opens on a Thursday night |
| 3 | (Amended 2026-12-28 for the first version.) Owner writes the front end; Claude owns the API and deployment | Claude generates everything | TS/React fluency has to be earned to survive an interview; API/deploy are learned by reading diffs and KT sessions |
| 4 | Hosting under **$10/month** | — | Rules out always-on servers; steers to scheduled jobs, object storage, serverless API |
| 5 | A working URL within **one month** (early October 2026) | 6–8 weeks | Forces the API contract early |
| 6 | (Superseded 2026-12-28: Vercel + AWS.) **Local first**, AWS after the tabs work | AWS from day one | Owner's call; keep the AWS path designed in so it does not rot |
| 7 | **Vite + React + TypeScript** SPA | Next.js | Smaller surface for a one-month, local-first build; Next.js as a later project that needs its server side |
| 8 | (Deferred 2026-12-28.) **FastAPI** service; OpenAPI schema → generated TS types | Static JSON files | The "API design" line on the skills list; moves to AWS unchanged |
| 9 | (Amended 2026-12-28: only relative to league rivals.) **Live gameweek view in release one** (amended 2026-09-04): per-player points so far, match state (finished / in play / kickoff time + opponent), gameweek total with captain multiplier, live average; provisional bonus and predicted autosubs LABELLED as such. **No live rank** — FPL publishes rank only after each day's matches; livefpl's live rank is an estimate from a sample. We show rank as of FPL's last update, plus points vs live average | Live in release two; estimated live rank | Owner wants to be greeted by the live page; the plumbing is three public endpoints (`event/{gw}/live/`, `fixtures/`, picks) and needs no scraping |
| 10 | Database from the start: **SQLite now**, behind an ORM with migrations | Files only | Owner wants history and grading of decisions; schema/migrations are the credited skill |
| 11 | **Postgres via Docker Compose** is the target; swap is a connection string | Postgres from day one | Owner's call; SQLite is right for single-user local, wrong for serverless |
| 12 | **Monorepo**: `web/` next to the Python package; separate tooling roots | Two repos | One-system story; generated types land next to their consumer |
| 13 | Repo goes **public when the first URL exists**, after a clean-up pass (creator entry ids in particular) | Public now | No audience for the first front-end commits; one deliberate sensitivity pass |
| 14 | Site is **read-only** first; designed toward full pipeline control (incl. paid extraction) later | Control buttons now | Can't run up an Anthropic bill by accident; background jobs are their own design topic |
| 15 | Creator ownership tab: ownership/captaincy table **plus a per-creator grid** | Table only; run-over-run change | The grid is what livefpl cannot show; change-over-time needs history → release two, but the schema keeps run-over-run votes |
| 16 | Evidence trail: extend pick extraction to **verbatim quote + derived timestamp**, deep-linking to the video; tab renders paraphrase-only for older gameweeks | Paraphrase only | The differentiator; reuses `roster/claim_verify.py`'s mechanical quote check; first real gameweek = GW4 |
| 17 | **Tailwind + shadcn/ui** | MUI/Mantine; plain CSS | Most common in current postings; copied-in components the owner can explain line by line |
| 18 | Draft-room app stays a standalone tool, one README paragraph | Rebuild as a tab | Works, used in a real draft, smaller audience |
| 19 | **Never write to FPL.** The site produces a change checklist and opens the FPL transfers page in a new tab; the owner makes the clicks there | Automating transfers/captain/chips through the owner's FPL session | No official write API; against FPL's terms with the account as the penalty; their login has moved to a bot-protected identity service and breaks automation without warning; a site holding an FPL login is a different security problem. Treated as a permanent no, not a "later" |
| 20 | (Amended 2026-12-28, see above.) The **My squad tab switches state by the calendar**: live view while the gameweek's matches run, planning view (availability, backing, change checklist) between the last match and the next deadline | Separate Live and My squad tabs | It is what the owner wants on each day; keeps four tabs; teaches rendering different views from the same data |

## Tab 1 — My squad (home)

Two states, chosen by the calendar; one screen each.

**Live state** (first kickoff of the gameweek until the last match ends):
- Top: gameweek points so far vs the live average; overall rank as of
  FPL's last update, with the update time. No estimated live rank.
- The fifteen: for each player, points so far (provisional bonus labelled),
  or opponent + kickoff time if yet to play; match state finished / in play
  / upcoming. Captain multiplier and active chip applied to the total.
  Predicted autosubs labelled as predicted.

**Planning state** (last match ends until the next deadline):
- Top: deadline countdown; bank; free transfers; chips remaining.
- Change checklist: this week's recommended action (transfer(s), captain,
  vice, chip) as tick-boxes, plus a button that opens FPL's transfers page
  in a new tab. The site never writes to FPL (decision 19).
- The fifteen: availability flag, creator backers, price and price risk.

**Both states**: pitch view by default (eleven in formation, bench in a row
beneath; each card = name, price, one number: points or backers); a toggle
switches to a table (position, name, team, price, availability, backers,
points, opponent), sortable.

## Tab 2 — Report

Release one renders the run's markdown report as-is (API serves the text).
Sections are then rebuilt one at a time from the structured run record,
starting with the transfer card and the solver's squad on the shared pitch
component; chip consensus as a table; "why these players" as expandable
rows. Each rebuilt section replaces its chunk of rendered markdown.

## Tab 3 — Creator ownership

A table of every player with a vote: creators owning, creators captaining,
weighted share; sorted by share. Beside it a per-creator grid (players x
creators) showing who owns whom. Run-over-run change is release two
(needs history; the schema keeps per-run votes so it is possible).

## Tab 4 — Evidence trail

Per player: every creator's verbatim quote with a timestamped YouTube deep
link (from GW4), conviction, personal vs group; paraphrase + video link for
gameweeks extracted before quotes existed. Entry points: a search box on
the tab, AND every player name on the other three tabs links here with the
player carried in the URL.

## North star — the one-stop shop (owner, 2026-09-05)

Eventually the site is the only place the owner goes. Two later releases,
neither in the first month, both designed for now:

1. **Controls.** Buttons that pull new YouTube videos, run extraction, and
   re-solve, with job status visible in the page. This is decision 14's
   "eye to full control". Design consequence NOW: the API is split into
   read endpoints (release one) and, later, job endpoints that enqueue
   work and report status — never long-running requests. The pipeline's
   stages already have clean entry points (`warm_cache`, `run_extract`,
   `run_pipeline`), so the job layer wraps them rather than rewriting.
2. **An assistant text box.** Ask questions about the data in plain
   language ("why Konsa over Thomas?", "who is the room captaining?") and
   get answers grounded in the run record and the evidence trail. Built as
   an LLM with tool use over the site's OWN API: every read endpoint is a
   tool the assistant can call, so endpoint names and descriptions are
   written to be readable by a model as well as a person. Model choice is
   open (Claude or a cheaper option); the design does not depend on it.
   This is the "programmatic AI" line of the portfolio in its clearest form.

Design consequence for release one: name and document every API endpoint
as if a model will read the description, keep responses small and
self-describing, and keep the read/write split strict.

## Facts that shaped these

- Only existing web code is the draft-room app (`draft/serve.py`, stdlib
  server, one 565-line HTML file, localhost only). Nothing serves the main
  pipeline.
- FPL live endpoints (`event/{gw}/live/`, `fixtures/`, bonus/bps) are
  documented as one-liners and implemented nowhere.
- Pick extraction stores a one-sentence paraphrase per pick, no quote, no
  timestamp. The rank-claim extractor already does quote + timestamp.
- Gemini-read transcripts carry no usable timestamps (`:untimed`).
- livefpl.net's feature set: Live Rank, Live Leagues, Live Bonus, What-if
  rank, Auto-subs, Price Change predictor/actuals, Effective Ownership,
  Chip usage & templates, Top-10k captains, Transfer Planner, Season Ticker.
  The three that fit our creator angle: creator EO, price changes (we
  snapshot daily), live points for the creators' real teams (release two).

## Work split for the month

Claude (engine, API, data):
0. Live module in `fpl/`: live points, fixtures/match state, provisional bonus from bps, predicted autosubs; exposed by the API.
1. Database: schema for runs, picks, creator votes, chip plans, decisions;
   SQLite via SQLAlchemy + Alembic; pipeline writes each run; backfill the
   run folders already on disk.
2. FastAPI read-only service over the database + latest FPL availability
   and prices; OpenAPI schema; a script that regenerates `web/src/api/`
   types.
3. Pick extraction: verbatim `quote` + derived `timestamp_s` per pick
   (mechanical substring check, model timestamp only as fallback), live
   for GW4.
4. Dev loop: `docker compose` file (Postgres for later), one command to run
   API + web locally, sample fixture data for front-end work without a run.

Owner (front end, `web/`):
1. Vite + React + TS scaffold, Tailwind, shadcn/ui, tabs shell.
2. My squad tab against the generated types.
3. Report tab (transfer, wildcard gap, chip consensus, solver squad).
4. Creator ownership grid.
5. Evidence trail (quote + deep link, paraphrase fallback).

Deployment (superseded 2026-12-28, see the top): S3 + CloudFront for `web/`, Lambda or a
small container for the API, scheduled pipeline, managed Postgres free tier.
Infrastructure as code in TypeScript (CDK) to hit two target skills at once.

## Explicitly not building

A predicted-points table (every site has one; ours would be worse) and
auto-apply/autopilot (FPL has no write API).

## Visual world (decided 2026-09-14)

**Amended 2026-12-28:** the same coupon, printed on black paper with pale ink.
The owner prefers dark apps. Colours are in `DESIGN.md`.

Chosen through the Impeccable design flow: **The Pools Coupon** — the
weekly British football pools coupon as the interface. Paper ground,
black print ink, one spot colour (coupon blue) for everything the printer
set, biro blue for everything the owner marks, red only for the rubber
stamp and a player who cannot play; one condensed grotesque family
(Archivo, width axis) with tabular figures; hairline rules, square boxes,
no shadows or cards. Alternatives on the table were a dressing-room
tactics board (the category's own picture, rejected for distinctiveness)
and the category standard (dark pitch, neon accent). Product truth lives
in `PRODUCT.md`; the built system is recorded in `DESIGN.md`; the
direction contract in `.impeccable/surfaces/`. Work split amended: the
design system, app shell and the My squad planning tab were built as the
reference; the owner builds the other three tabs and the live state
against it.

