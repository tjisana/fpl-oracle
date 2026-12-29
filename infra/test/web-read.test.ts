import * as cdk from 'aws-cdk-lib/core';
import { Annotations, Match, Template } from 'aws-cdk-lib/assertions';
import { WebReadStack, type WebReadStackProps } from '../lib/web-read-stack';

const PROPS: WebReadStackProps = {
  env: { account: '111111111111', region: 'us-east-1' },
  dataBucketName: 'test-data-bucket',
  vercelTeam: 'my-team',
  vercelProject: 'my-site',
};
const stack = (over: Partial<WebReadStackProps> = {}) => new WebReadStack(new cdk.App(), 'Test', { ...PROPS, ...over });

test('trusts only the production site of one project', () => {
  Template.fromStack(stack()).hasResourceProperties('AWS::IAM::Role', {
    AssumeRolePolicyDocument: {
      Statement: [
        {
          Action: 'sts:AssumeRoleWithWebIdentity',
          Effect: 'Allow',
          Principal: Match.anyValue(),
          Condition: {
            StringEquals: {
              'oidc.vercel.com/my-team:aud': 'https://vercel.com/my-team',
              'oidc.vercel.com/my-team:sub': 'owner:my-team:project:my-site:environment:production',
            },
          },
        },
      ],
    },
  });
});

test('grants reading three things and nothing else', () => {
  const policies = Object.values(Template.fromStack(stack()).findResources('AWS::IAM::Policy'));
  expect(policies).toHaveLength(1);
  const statements = policies[0].Properties.PolicyDocument.Statement;
  expect(statements.map((s: { Action: string }) => s.Action)).toEqual(['s3:GetObject', 's3:ListBucket']);
  const text = JSON.stringify(statements[0].Resource);
  for (const key of ['runs/*', 'ingest_state/readiness.json', 'ingest_state/ledger.json']) {
    expect(text).toContain(`test-data-bucket/${key}"`);
  }
  expect(statements[0].Resource).toHaveLength(3);
  expect(statements[1].Condition).toEqual({
    StringLike: { 's3:prefix': ['runs/*', 'ingest_state/readiness.json', 'ingest_state/ledger.json'] },
  });
});

test.each(['dataBucketName', 'vercelTeam', 'vercelProject'] as const)('refuses to deploy without %s', (name) => {
  const s = stack({ [name]: undefined });
  expect(Annotations.fromStack(s).findError('*', Match.stringLikeRegexp('is required'))).toHaveLength(1);
  Template.fromStack(s).resourceCountIs('AWS::IAM::Role', 0);
});
