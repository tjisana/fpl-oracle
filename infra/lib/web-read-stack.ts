import * as cdk from 'aws-cdk-lib/core';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as s3 from 'aws-cdk-lib/aws-s3';
import { Construct } from 'constructs';

/**
 * Lets the website on Vercel read the few files it shows, and nothing else.
 *
 * No key is stored anywhere: Vercel proves which project is asking (OIDC) and
 * AWS hands back credentials that last an hour. Only this team's production
 * site is trusted, not preview deployments or other projects.
 */

/** The only objects the site reads (web/server/load.ts, web/server/move.ts). */
export const WEB_READ_KEYS = ['runs/*', 'ingest_state/readiness.json', 'ingest_state/ledger.json'] as const;

export interface WebReadStackProps extends cdk.StackProps {
  /** Existing data bucket name, imported by name. Kept out of the repo, which is public. */
  readonly dataBucketName?: string;
  /** From the Vercel dashboard address: vercel.com/<team>/<project>. */
  readonly vercelTeam?: string;
  readonly vercelProject?: string;
}

export class WebReadStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: WebReadStackProps = {}) {
    super(scope, id, props);

    const { dataBucketName, vercelTeam, vercelProject } = props;
    for (const [name, value] of Object.entries({
      FPL_ORACLE_DATA_BUCKET: dataBucketName,
      FPL_ORACLE_VERCEL_TEAM: vercelTeam,
      FPL_ORACLE_VERCEL_PROJECT: vercelProject,
    })) {
      if (!value) cdk.Annotations.of(this).addError(`${name} is required for every deploy of this stack.`);
    }
    if (!dataBucketName || !vercelTeam || !vercelProject) return;

    const issuer = `oidc.vercel.com/${vercelTeam}`;
    const audience = `https://vercel.com/${vercelTeam}`;
    const vercel = new iam.CfnOIDCProvider(this, 'Vercel', {
      url: `https://${issuer}`,
      clientIdList: [audience],
    });
    const role = new iam.Role(this, 'SiteRole', {
      description: 'Read-only access for the fpl-oracle website on Vercel',
      maxSessionDuration: cdk.Duration.hours(1),
      assumedBy: new iam.WebIdentityPrincipal(vercel.attrArn, {
        StringEquals: {
          [`${issuer}:aud`]: audience,
          [`${issuer}:sub`]: `owner:${vercelTeam}:project:${vercelProject}:environment:production`,
        },
      }),
    });

    const bucket = s3.Bucket.fromBucketName(this, 'DataBucket', dataBucketName);
    role.addToPolicy(
      new iam.PolicyStatement({
        actions: ['s3:GetObject'],
        resources: WEB_READ_KEYS.map((key) => bucket.arnForObjects(key)),
      }),
    );
    // Listing is bucket-level, so it is fenced to the prefixes above. Without it
    // S3 answers 403, not 404, for a file that does not exist yet.
    role.addToPolicy(
      new iam.PolicyStatement({
        actions: ['s3:ListBucket'],
        resources: [bucket.bucketArn],
        conditions: { StringLike: { 's3:prefix': [...WEB_READ_KEYS] } },
      }),
    );

    new cdk.CfnOutput(this, 'SiteRoleArn', {
      value: role.roleArn,
      description: 'Set as AWS_ROLE_ARN on the Vercel project',
    });
  }
}
