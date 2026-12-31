import * as cdk from 'aws-cdk-lib/core';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as s3 from 'aws-cdk-lib/aws-s3';
import { Construct } from 'constructs';
import { STATE_PREFIXES } from './autopilot-stack';

/**
 * The AWS identity Claude cloud sessions use to load and save pipeline data.
 *
 * A cloud session is a fresh clone with no `data/`, and it cannot do an
 * interactive `aws login`, so it needs a long-lived access key. That key is
 * stored as a network secret on the claude.ai environment, never here.
 *
 * Owner decision 2026-12-26: sessions may read AND save. This user has no
 * access to other buckets, services, bucket settings or old object versions,
 * and cannot delete outside locks/.
 *
 * Known risk: a session CAN disrupt the live autopilot, which shares the
 * lock and ledger. A lock left with a far-future expiry makes hourly ticks skip
 * with exit 0 (no alert); a bad ledger is built on by the next tick. Old versions survive (the bucket is
 * versioned), but someone has to notice and restore them by hand.
 */

/** Prefixes a session may read and write: the autopilot's state plus pipeline outputs. */
export const SESSION_WRITE_PREFIXES = [...STATE_PREFIXES, 'extractions/', 'runs/'] as const;

/** Read-only for sessions: the price history is written by the snapshot Lambda alone. */
export const SESSION_READ_ONLY_PREFIXES = ['snapshots/', 'picks_state/'] as const;

/** Deleting is needed only to release the sync lock (`S3Lock.release`). */
export const SESSION_DELETE_PREFIX = 'locks/';

export const SESSION_USER_NAME = 'fpl-cloud-session';

export interface CloudSessionStackProps extends cdk.StackProps {
  /**
   * Existing data bucket name (owned by the FplOracle stack, imported by name
   * so that stack is untouched). Required: kept out of the repo, which is public.
   */
  readonly dataBucketName?: string;
}

export class CloudSessionStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: CloudSessionStackProps = {}) {
    super(scope, id, props);

    if (!props.dataBucketName) {
      cdk.Annotations.of(this).addError(
        'FPL_ORACLE_DATA_BUCKET is required: set it to the name of the FplOracle data bucket ' +
          '(see the DataBucketName output of the FplOracle stack).',
      );
      return;
    }
    const bucket = s3.Bucket.fromBucketName(this, 'DataBucket', props.dataBucketName);
    const objects = (prefixes: readonly string[]) => prefixes.map((p) => bucket.arnForObjects(`${p}*`));
    const readable = [...SESSION_WRITE_PREFIXES, ...SESSION_READ_ONLY_PREFIXES];

    // No access key is created here on purpose: CloudFormation would hold its
    // secret in the stack's state. The owner creates it in the IAM console.
    const user = new iam.User(this, 'SessionUser', { userName: SESSION_USER_NAME });

    // ListBucket is bucket-level, so it is fenced with an s3:prefix condition.
    user.addToPolicy(
      new iam.PolicyStatement({
        actions: ['s3:ListBucket'],
        resources: [bucket.bucketArn],
        conditions: { StringLike: { 's3:prefix': readable.map((p) => `${p}*`) } },
      }),
    );
    user.addToPolicy(new iam.PolicyStatement({ actions: ['s3:GetObject'], resources: objects(readable) }));
    user.addToPolicy(
      new iam.PolicyStatement({ actions: ['s3:PutObject'], resources: objects(SESSION_WRITE_PREFIXES) }),
    );
    user.addToPolicy(
      new iam.PolicyStatement({ actions: ['s3:DeleteObject'], resources: objects([SESSION_DELETE_PREFIX]) }),
    );

    new cdk.CfnOutput(this, 'SessionUserName', {
      value: user.userName,
      description: 'IAM user for Claude cloud sessions (create its access key in the console)',
    });
  }
}
