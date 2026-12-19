#!/usr/bin/env node
import * as cdk from 'aws-cdk-lib/core';
import { FplOracleStack } from '../lib/fpl-oracle-stack';
import { AutopilotStack } from '../lib/autopilot-stack';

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
