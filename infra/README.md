# infra

AWS CDK app (TypeScript) for fpl-oracle's cloud half. What it deploys, why,
and the day-to-day commands are documented in `../docs/daily-jobs.md`
("Cloud snapshot"). Requires an `aws login` session.

```sh
npm test          # stack assertions
npx cdk diff FplOracle     # preview
npx cdk deploy FplOracle   # apply (two stacks now: always name one)
```

## Autopilot stack (`FplOracleAutopilot`)

**Not deployed yet.** A second stack in the same app: the hourly cloud
autopilot (`docs/autopilot-spec.md`, "Cloud state sync"). It leaves the
`FplOracle` stack untouched and imports its data bucket by name. The name is
required in `FPL_ORACLE_DATA_BUCKET` (it is not stored in this public repo; see
the `DataBucketName` output of the `FplOracle` stack). Without it,
`FplOracleAutopilot` fails to synth with a clear error while `FplOracle` still
synthesizes.

What it creates:

- An ECS Fargate task (ARM64, 0.5 vCPU / 1 GB) built from the repo-root
  `Dockerfile` (the image is pushed to the CDK bootstrap ECR repo on deploy),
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
  and an SNS topic `fpl-oracle autopilot alerts` fed by EventBridge rules for
  any container exit code other than 0 and for tasks that fail to start
  (exit codes: 0 ok or lock-held skip, 1 error, 2 bad config, 3 lock lost, 4 watchdog abort, 5 lock unreadable at release, 6 every channel scan failed), plus an alarm
  on the rule's `FailedInvocations` metric for RunTask failures (permissions,
  missing image, no capacity), which emit no ECS task event.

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
# first deploy only: `cdk bootstrap` (ECR repo for the image) if not done yet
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
Click it, or no alert is ever delivered. Then verify the alarm path end to end
(alarm name is in the CloudWatch console, `FailedInvocationsAlarm...`) and
confirm an email arrives:

```sh
aws cloudwatch set-alarm-state --alarm-name <name> --state-value ALARM --state-reason test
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
