import * as cdk from 'aws-cdk-lib/core';
import * as ecr from 'aws-cdk-lib/aws-ecr';
import * as iam from 'aws-cdk-lib/aws-iam';
import { Construct } from 'constructs';

/**
 * Lets GitHub Actions put a new engine image live, and nothing else.
 *
 * Both hourly jobs run the image tagged `live` in this repository. Fargate
 * pulls it afresh for each task, so pushing the tag IS the deploy: no
 * CloudFormation runs, and GitHub needs no rights over any other AWS resource.
 * That is deliberate. `cdk deploy` from GitHub would need the CDK bootstrap
 * roles, which amount to admin on the account.
 *
 * What the image itself can reach is still what each job's own role allows, so
 * whoever can push to main can run code with the jobs' keys and data access.
 *
 * No key is stored: GitHub proves which repo and branch is asking (OIDC) and
 * AWS hands back credentials that last an hour.
 */

export const IMAGE_REPOSITORY_NAME = 'fpl-oracle';
export const LIVE_TAG = 'live';

/**
 * This repo's main branch, in the format GitHub uses for repositories created
 * after 2026-07-15. The numbers are the owner's and repo's permanent public ids
 * (`gh api repos/tjisana/fpl-oracle`), so a renamed or re-registered name does
 * not inherit the trust.
 */
export const GITHUB_MAIN = 'repo:tjisana@16530854/fpl-oracle@1336596536:ref:refs/heads/main';

const ISSUER = 'token.actions.githubusercontent.com';

export class DeployStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: cdk.StackProps = {}) {
    super(scope, id, props);

    const repository = new ecr.Repository(this, 'Images', {
      repositoryName: IMAGE_REPOSITORY_NAME,
      // `live` is always the newest push, so it is never the one that expires.
      lifecycleRules: [{ maxImageCount: 5 }],
      // Deleting this stack must not break the two jobs that pull from here.
      removalPolicy: cdk.RemovalPolicy.RETAIN,
    });

    const github = new iam.CfnOIDCProvider(this, 'GitHub', {
      url: `https://${ISSUER}`,
      clientIdList: ['sts.amazonaws.com'],
    });
    const role = new iam.Role(this, 'DeployRole', {
      description: 'GitHub Actions on main: push the fpl-oracle engine image',
      maxSessionDuration: cdk.Duration.hours(1),
      assumedBy: new iam.WebIdentityPrincipal(github.attrArn, {
        StringEquals: { [`${ISSUER}:aud`]: 'sts.amazonaws.com', [`${ISSUER}:sub`]: GITHUB_MAIN },
      }),
    });
    repository.grantPullPush(role);

    new cdk.CfnOutput(this, 'DeployRoleArn', {
      value: role.roleArn,
      description: 'Set as the AWS_DEPLOY_ROLE_ARN secret on the GitHub repo',
    });
  }
}
