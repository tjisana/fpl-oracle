import * as cdk from 'aws-cdk-lib/core';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { DeployStack } from '../lib/deploy-stack';

const template = () =>
  Template.fromStack(new DeployStack(new cdk.App(), 'Test', { env: { account: '111111111111', region: 'us-east-1' } }));

test('trusts only the main branch of this repository', () => {
  template().hasResourceProperties('AWS::IAM::Role', {
    AssumeRolePolicyDocument: {
      Statement: [
        {
          Action: 'sts:AssumeRoleWithWebIdentity',
          Effect: 'Allow',
          Principal: Match.anyValue(),
          Condition: {
            StringEquals: {
              'token.actions.githubusercontent.com:aud': 'sts.amazonaws.com',
              'token.actions.githubusercontent.com:sub':
                'repo:tjisana@16530854/fpl-oracle@1336596536:ref:refs/heads/main',
            },
          },
        },
      ],
    },
  });
});

test('can only move images in its own repository', () => {
  const t = template();
  const role = Object.values(t.findResources('AWS::IAM::Role'))[0];
  expect(role.Properties.ManagedPolicyArns).toBeUndefined();
  const policies = Object.values(t.findResources('AWS::IAM::Policy'));
  expect(policies).toHaveLength(1);
  const [repositoryId] = Object.keys(t.findResources('AWS::ECR::Repository'));
  for (const s of policies[0].Properties.PolicyDocument.Statement) {
    const actions: string[] = [s.Action].flat();
    expect(actions.every((a) => a.startsWith('ecr:'))).toBe(true);
    expect(actions.some((a) => /Delete|Policy|\*/.test(a))).toBe(false);
    // Logging in to ECR is the one action AWS does not scope to a repository.
    expect(s.Resource).toEqual(
      actions.includes('ecr:GetAuthorizationToken') ? '*' : { 'Fn::GetAtt': [repositoryId, 'Arn'] },
    );
  }
});

test('keeps the images if the stack is deleted', () => {
  template().hasResource('AWS::ECR::Repository', { DeletionPolicy: 'Retain' });
});
