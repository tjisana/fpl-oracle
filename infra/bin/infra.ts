#!/usr/bin/env node
import * as cdk from 'aws-cdk-lib/core';
import { DeployStack } from '../lib/deploy-stack';
import { FplOracleStack } from '../lib/fpl-oracle-stack';
import { AutopilotStack } from '../lib/autopilot-stack';
import { CloudSessionStack } from '../lib/cloud-session-stack';
import { PicksStack } from '../lib/picks-stack';
import { WebReadStack } from '../lib/web-read-stack';

const app = new cdk.App();
new FplOracleStack(app, 'FplOracle', {
  // Pin to the account/region the CLI is logged into. The stack uses a
  // scheduled Lambda + S3 bucket, which are region-specific.
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
  // Kept out of the repo: `FPL_ORACLE_ALERT_EMAIL=you@example.com npx cdk deploy`.
  alertEmail: process.env.FPL_ORACLE_ALERT_EMAIL,
});

// Second stack, same app: the hourly cloud autopilot (Fargate). The data
// bucket is imported by name, so the FplOracle stack above is not modified.
new AutopilotStack(app, 'FplOracleAutopilot', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
  alertEmail: process.env.FPL_ORACLE_ALERT_EMAIL,
  // Both required (bucket name kept out of the public repo); the stack reports an error at synth if unset.
  dataBucketName: process.env.FPL_ORACLE_DATA_BUCKET,
});

// Third stack, same app: the limited IAM user for Claude cloud sessions.
// Separate so that deploying it never touches the two running stacks.
new CloudSessionStack(app, 'FplOracleCloudSession', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
  dataBucketName: process.env.FPL_ORACLE_DATA_BUCKET,
});

// Fourth stack, same app: the hourly PAID job (Claude API) that turns harvested
// transcripts into picks and a squad. Separate so the autopilot stays free-only.
new PicksStack(app, 'FplOraclePicks', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
  alertEmail: process.env.FPL_ORACLE_ALERT_EMAIL,
  dataBucketName: process.env.FPL_ORACLE_DATA_BUCKET,
  entryId: process.env.FPL_ORACLE_ENTRY_ID,
});

// Fifth stack, same app: read-only access for the website on Vercel.
new WebReadStack(app, 'FplOracleWebRead', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
  dataBucketName: process.env.FPL_ORACLE_DATA_BUCKET,
  vercelTeam: process.env.FPL_ORACLE_VERCEL_TEAM,
  vercelProject: process.env.FPL_ORACLE_VERCEL_PROJECT,
});

// Sixth stack, same app: lets GitHub Actions put a new engine image live.
// Deploy it, and push the first image, before the two job stacks that run it.
new DeployStack(app, 'FplOracleDeploy', {
  env: { account: process.env.CDK_DEFAULT_ACCOUNT, region: process.env.CDK_DEFAULT_REGION },
});
