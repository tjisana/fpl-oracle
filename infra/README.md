# infra

AWS CDK app (TypeScript) for fpl-oracle's cloud half. What it deploys, why,
and the day-to-day commands are documented in `../docs/daily-jobs.md`
("Cloud snapshot"). Requires an `aws login` session.

```sh
npm test          # stack assertions
npx cdk diff FplOracle     # preview
npx cdk deploy FplOracle   # apply (six stacks now: always name one)
```

## Putting new engine code live (`FplOracleDeploy`)

Automatic. After every merge to main that passes CI, the `deploy-engine` job in
`.github/workflows/ci.yml` builds the image, checks that both jobs load, and
pushes it to the ECR repository `fpl-oracle` as `live`. The autopilot and picks
jobs pull that tag afresh for every task, so the next hourly run uses it. Nobody
runs `cdk deploy` for a code change. A failed deploy leaves the old image live.
To undo a change, revert it on main.

`FplOracleDeploy` holds that repository and the role GitHub uses. No key is
stored: AWS trusts only this repo's main branch, for an hour at a time. The role
can only read and push images there. It cannot change stacks, secrets, schedules
or data, so **a change under `infra/` still needs `cdk deploy` with the owner's
sign-in**. Anyone who can push to main can still run code inside the two jobs,
with those jobs' keys.

One-time setup, in this order (the jobs cannot start without a `live` image, so
they are switched over last). Start on an up-to-date main with `aws login` done:

```sh
npm ci
npx cdk deploy FplOracleDeploy     # prints DeployRoleArn
gh secret set AWS_DEPLOY_ROLE_ARN --body <DeployRoleArn>
gh variable set DEPLOY_ENGINE --body true
gh run rerun <id of the ci run for main's newest commit>   # then wait for deploy-engine
```

If `deploy-engine` still shows as skipped after the re-run, push any commit to main.

Confirm with `aws ecr describe-images --repository-name fpl-oracle` that `live`
exists. Then deploy `FplOracleAutopilot` and `FplOraclePicks` once, as below but
without `--parameters`, so both keep their schedules. In `cdk diff`, expect the
image, the permission to pull it, and any earlier undeployed change. Stop if a
secret or schedule would change. Last, run one task of each and read its log.

If AWS says the GitHub OIDC provider already exists, stop: an account can hold
only one, so it must be imported rather than created.

## Autopilot stack (`FplOracleAutopilot`)

A second stack in the same app: the hourly cloud
autopilot (`docs/autopilot-spec.md`, "Cloud state sync"). It leaves the
`FplOracle` stack untouched and imports its data bucket by name. The name is
required in `FPL_ORACLE_DATA_BUCKET` (it is not stored in this public repo; see
the `DataBucketName` output of the `FplOracle` stack). Without it,
`FplOracleAutopilot` fails to synth with a clear error while `FplOracle` still
synthesizes.

What it creates:

- An ECS Fargate task (ARM64, 0.5 vCPU / 1 GB) running the
  `live` image (see above),
  in the default VPC's public subnets with a public IP and no NAT gateway.
- An EventBridge rule `rate(1 hour)` that starts one task per hour, created
  DISABLED. The job itself decides whether a tick is due and exits 0 when the
  S3 lock is held. Tasks launch only in public subnets outside us-east-1e,
  which has no Fargate capacity (`FARGATE_UNSUPPORTED_AZS`).
- Two Secrets Manager secrets created with the placeholder `REPLACE_ME`:
  `fpl-oracle/gemini-free-key` (FREE Gemini key only; there is deliberately no
  paid-key secret) and `fpl-oracle/youtube-key`. Injected as the ECS secrets
  `GEMINI_API_KEY_FREE` and `YOUTUBE_API_KEY`.
- A least-privilege task role (list/get/put/delete only under `ingest_state/`,
  `transcripts/`, `locks/`), a 30-day log group (stream prefix `autopilot`),
  and email alerts (see "Alerts" below). Exit codes: 0 ok or lock-held skip,
  1 error, 2 bad config, 3 lock lost, 4 watchdog abort, 5 lock unreadable at
  release, 6 every channel scan failed.

Before the first run, overwrite both secrets in the Secrets Manager console
(or `aws secretsmanager put-secret-value`).

Secret handling, exactly:

- A later `cdk deploy` does not reset a pasted value as long as the
  placeholder properties in `lib/autopilot-stack.ts` are unchanged. Never
  rename the `GeminiFreeKey` / `YoutubeKey` construct ids and never edit the
  Secret's properties; a jest test pins them.
- `cdk destroy` (or removing the stack) schedules both secrets for deletion
  with a 30-day recovery window. Re-deploying under the same names FAILS
  during that window. Recover with
  `aws secretsmanager restore-secret --secret-id fpl-oracle/gemini-free-key`
  (and `fpl-oracle/youtube-key`), then redeploy. Your pasted values are
  restored with them.

Deploy in two steps. The schedule is the CloudFormation parameter
`ScheduleState` (ENABLED/DISABLED, default DISABLED), so nothing runs while the
secrets are still `REPLACE_ME`, and a later deploy keeps whatever value was last
set (`cdk deploy` reuses previous parameter values by default, so omitting the
parameter does not disable a running autopilot):

```sh
# first deploy only: `cdk bootstrap` if not done yet, and a `live` image (above)
FPL_ORACLE_DATA_BUCKET=<bucket name> FPL_ORACLE_ALERT_EMAIL=you@example.com \
  npx cdk deploy FplOracleAutopilot
# ...replace both placeholder secrets, then enable the hourly schedule:
FPL_ORACLE_DATA_BUCKET=<bucket name> FPL_ORACLE_ALERT_EMAIL=you@example.com \
  npx cdk deploy FplOracleAutopilot --parameters FplOracleAutopilot:ScheduleState=ENABLED
```

`FPL_ORACLE_DATA_BUCKET` and `FPL_ORACLE_ALERT_EMAIL` are required on EVERY
deploy of this stack (synth fails with an error otherwise; a stack without an
email would alert nobody).

Alerts: AWS emails a confirmation link to the address after the first deploy.
Click it, or no alert is ever delivered.

### Alerts (`lib/job-alerts.ts`, both job stacks)

A run that did its work prints `fpl-oracle job ok`; one that skipped because
another held the lock does not. An alarm emails one plain
sentence when three hours pass without that line, and another when it returns.
One failed run sends nothing. Watching for success also catches a task that never
starts, a missing image and a stopped schedule.

Each failure's error is saved in the bucket: `ingest_state/errors.json` for the
autopilot, `picks_state/errors.json` for picks (the last 30). Not saved: a run
killed for taking 90 minutes, one with a missing key, or one that never started;
use the AWS logs.

After a first deploy the alarm sits in ALARM, silently, until the first good run,
which sends "is running again". Check that each job sends it. The line is printed by the image, so put new code live
before deploying a stack that watches for it. Then test the path; the alarm goes
back to OK by itself and sends the second email:

```sh
aws cloudwatch set-alarm-state --alarm-name <NoGoodRunAlarm name> --state-value ALARM --state-reason test
```

The first real synth does a read-only default-VPC lookup and writes
`infra/cdk.context.json` (gitignored: it holds account, VPC and subnet ids);
keep the file locally so later synths do not call AWS. Tests use a fixture VPC
and the real `cdk.json` context flags, so they never call AWS.

Rough monthly cost (us-east-1): about 730 runs; if a typical run lasts about
2 minutes, Fargate ARM64 is roughly 730 x 120 s x (0.5 x $0.0000089/s +
1 GB x $0.00000098/s) ~ $0.5; public IPv4 is billed only while a task runs
(~$0.005/h, so ~$0.05); two secrets $0.80; logs and ECR image storage a few
cents. Total about $1.5 to $2 per month, dominated by the secrets; a longer
average run scales only the Fargate line.

## Picks stack (`FplOraclePicks`)

The hourly **paid** job, `python -m fpl_oracle.cloud_picks`. It extracts picks
from transcripts the autopilot harvested, re-solves the squad, and adds the
nuance pass in the last 24 hours before a deadline. Results go to
`extractions/` and `runs/`; load them with `cloud_state outputs`.

Same shape as the autopilot stack (same image, Fargate size, schedule parameter
and alerts), but separate, so the autopilot never holds a paid key. It can
write only `extractions/`, `runs/`, `picks_state/` and its own lock, and only
reads `transcripts/`.

Spend limits are in the job: 30 extractions or nuance passes per UTC day (each up
to 3 billed requests) and 2 tries per video, counted in `picks_state/state.json`. Set a monthly limit on the key's workspace
in the Claude Console too. Exit codes: 1 error, nuance failed or every extraction failed, 2 bad
config, 4 killed after 90 minutes, 6 no channel could be listed.

```sh
FPL_ORACLE_DATA_BUCKET=<bucket name> FPL_ORACLE_ALERT_EMAIL=you@example.com \
FPL_ORACLE_ENTRY_ID=<FPL entry id> npx cdk deploy FplOraclePicks
# ...overwrite REPLACE_ME in the secret fpl-oracle/claude-key and confirm the
# alert email, then run the same command with:
#   --parameters FplOraclePicks:ScheduleState=ENABLED
```

All three variables are required on every deploy. The secret follows the same
rules as the autopilot's: never rename `ClaudeKey` or edit its properties.

## Cloud session stack (`FplOracleCloudSession`)

One IAM user, `fpl-cloud-session`, that lets Claude cloud sessions
(claude.ai/code) load and save pipeline data in the existing data bucket. It
touches neither of the other stacks.

| Prefix | Read | Write | Delete |
|---|---|---|---|
| `ingest_state/`, `transcripts/`, `extractions/`, `runs/` | yes | yes | no |
| `locks/` | yes | yes | yes (releasing the sync lock) |
| `snapshots/`, `picks_state/` | yes | no | no |

It has no access to anything else: no other bucket or service, no old object
versions, no bucket settings. The bucket is versioned, so the owner can restore
a file that a session overwrote.

A session can still disrupt the live autopilot, because they share the lock and
the ledger. A lock left with a far-future expiry makes the hourly ticks skip
(the owner is emailed after three hours), and the next tick builds on a bad ledger. Restoring is a manual job.

Sessions load and save with `python -m fpl_oracle.ingest.cloud_state`:
`pull`/`push` for `ingest_state/` and `transcripts/`, `outputs` for
`extractions/` and `runs/`. Run `pull` and
`outputs` before extracting anything: extraction skips only videos whose file is on disk, so a
fresh session would otherwise pay again for videos already in the bucket.
Nothing reads `snapshots/` through this user yet.

```sh
FPL_ORACLE_DATA_BUCKET=<bucket name> npx cdk deploy FplOracleCloudSession
```

The stack does not create the access key, because CloudFormation would keep the
secret. Create one in the IAM console and store it only as an AWS SigV4 network
secret on the claude.ai environment: not in `.env`, the repo or a chat. Delete
the key in the console before `cdk destroy`, or the user cannot be removed.

On the claude.ai environment (tested end to end 2026-12-26):

- Allow the secret for the bucket's own host only, so the key is never attached
  to other AWS services. boto3 calls `<bucket>.s3.amazonaws.com` in us-east-1
  and `<bucket>.s3.<region>.amazonaws.com` elsewhere.
- Set the variables `DATA_BUCKET` and `AWS_DEFAULT_REGION`, plus placeholder
  (not real) `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`: boto3 refuses to
  send a request without credentials, and the proxy signs it with the real ones.
- Test one small put first, to `locks/session-test`, then delete it (never use
  `locks/autopilot.lock`). If its signature is rejected, try
  `AWS_REQUEST_CHECKSUM_CALCULATION=when_required`.

## Website access (`FplOracleWebRead`)

Lets the site on Vercel read `runs/`, `ingest_state/readiness.json` and
`ingest_state/ledger.json`, and nothing else. No key is stored: Vercel proves
which project is asking (OIDC) and AWS returns credentials that last an hour.
Only the production site of one project is trusted.

```sh
export FPL_ORACLE_DATA_BUCKET=...      # the DataBucketName output of FplOracle
export FPL_ORACLE_VERCEL_TEAM=...      # vercel.com/<team>/<project>
export FPL_ORACLE_VERCEL_PROJECT=...
npx cdk deploy FplOracleWebRead
```

Set the `SiteRoleArn` output as `AWS_ROLE_ARN` on the Vercel project. Renaming
the Vercel team or project breaks the trust until this is deployed again.
