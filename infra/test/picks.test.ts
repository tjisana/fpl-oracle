import * as fs from 'node:fs';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib/core';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { PicksStack, PicksStackProps } from '../lib/picks-stack';

const BUCKET = 'test-data-bucket';
const ACCOUNT = '111111111111';
const REGION = 'us-east-1';

// Fake default-VPC lookup, as in autopilot.test.ts.
const AZ_LETTERS = ['a', 'b', 'c', 'd', 'e', 'f'];
const VPC_CONTEXT = {
  vpcId: 'vpc-0123456789abcdef0',
  vpcCidrBlock: '172.31.0.0/16',
  ownerAccountId: ACCOUNT,
  availabilityZones: [],
  subnetGroups: [
    {
      name: 'Public',
      type: 'Public',
      subnets: AZ_LETTERS.map((l, i) => ({
        subnetId: `subnet-0000000000000000${i}`,
        cidr: `172.31.${i * 16}.0/20`,
        availabilityZone: `${REGION}${l}`,
        routeTableId: 'rtb-0123456789abcdef0',
      })),
    },
  ],
};

// Load the real cdk.json context (feature flags such as minimizePolicies) so
// tests see the template shape that actually deploys.
function appWithRealContext(): cdk.App {
  const cdkJson = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'cdk.json'), 'utf8'));
  return new cdk.App({
    context: {
      ...cdkJson.context,
      [`vpc-provider:account=${ACCOUNT}:filter.isDefault=true:region=${REGION}:returnAsymmetricSubnets=true`]:
        VPC_CONTEXT,
    },
  });
}

const PROPS: PicksStackProps = {
  env: { account: ACCOUNT, region: REGION },
  dataBucketName: BUCKET,
  alertEmail: 'owner@example.com',
  entryId: '12345',
};
const synth = (): Template => Template.fromStack(new PicksStack(appWithRealContext(), 'Test', PROPS));

type Statement = { Effect: string; Action: string | string[]; Resource: unknown; Condition?: unknown };
const asList = <T>(a: T | T[]): T[] => (Array.isArray(a) ? a : [a]);

function statements(template: Template, rolePrefix: string): Statement[] {
  return Object.values(template.findResources('AWS::IAM::Policy'))
    .filter((p) => JSON.stringify(p.Properties.Roles).includes(rolePrefix))
    .flatMap((p) => p.Properties.PolicyDocument.Statement as Statement[]);
}

/** Object-key patterns the task role may use `action` on. */
function keysFor(action: string): string[] {
  return statements(synth(), 'TaskDefTaskRole')
    .filter((s) => asList(s.Action).includes(action))
    .flatMap((s) => asList(s.Resource).map((r) => /:s3:::test-data-bucket\/(.*?)"/.exec(JSON.stringify(r))?.[1] ?? 'ALL'))
    .sort();
}

test('the task can write only its own outputs, and delete only its own lock', () => {
  expect(keysFor('s3:PutObject')).toEqual(['extractions/*', 'locks/picks.lock', 'picks_state/*', 'runs/*']);
  expect(keysFor('s3:DeleteObject')).toEqual(['locks/picks.lock']);
  expect([...new Set(keysFor('s3:GetObject'))]).toEqual([
    'extractions/*',
    'locks/picks.lock',
    'picks_state/*',
    'runs/*',
    'transcripts/*',
  ]);
  const all = statements(synth(), 'TaskDefTaskRole');
  expect(new Set(all.flatMap((s) => asList(s.Action)))).toEqual(
    new Set(['s3:ListBucket', 's3:GetObject', 's3:PutObject', 's3:DeleteObject']),
  );
  expect(all.find((s) => asList(s.Action).includes('s3:ListBucket'))!.Condition).toEqual({
    StringLike: { 's3:prefix': ['transcripts/*', 'extractions/*', 'runs/*', 'picks_state/*'] },
  });
});

test('it runs the picks job with keys injected as secrets and no Gemini key', () => {
  const [taskDef] = Object.values(synth().findResources('AWS::ECS::TaskDefinition'));
  const [container] = taskDef.Properties.ContainerDefinitions;
  expect(container.EntryPoint).toEqual(['python', '-m', 'fpl_oracle.cloud_picks']);
  const names = (list: { Name: string }[]) => list.map((e) => e.Name).sort();
  expect(names(container.Secrets)).toEqual(['ANTHROPIC_API_KEY', 'YOUTUBE_API_KEY']);
  expect(names(container.Environment)).toEqual(['DATA_BUCKET', 'FPL_ENTRY_ID']);
});

test('the Claude key is pinned to a placeholder and is the only secret created', () => {
  const secrets = Object.entries(synth().findResources('AWS::SecretsManager::Secret'));
  expect(secrets).toHaveLength(1);
  expect(secrets[0][0]).toMatch(/^ClaudeKey[0-9A-F]{8}$/);
  expect(secrets[0][1].Properties).toEqual({
    Name: 'fpl-oracle/claude-key',
    Description: 'Claude API key for the paid picks job. Overwrite REPLACE_ME in the console.',
    SecretString: 'REPLACE_ME',
  });
});

test('the execution role reads only the two keys', () => {
  const stmts = statements(synth(), 'TaskDefExecutionRole').filter((s) =>
    asList(s.Action).some((a) => a.startsWith('secretsmanager:')),
  );
  const resources = stmts.flatMap((s) => asList(s.Resource)).map((r) => JSON.stringify(r));
  expect(resources).toHaveLength(2);
  expect(resources.some((r) => r.includes('ClaudeKey'))).toBe(true);
  expect(resources.some((r) => r.includes('fpl-oracle/youtube-key-??????'))).toBe(true);
});

test('it is hourly, starts disabled, and never launches in us-east-1e', () => {
  const template = synth();
  template.hasParameter('ScheduleState', { Default: 'DISABLED', AllowedValues: ['ENABLED', 'DISABLED'] });
  template.hasResourceProperties('AWS::Events::Rule', {
    ScheduleExpression: 'rate(1 hour)',
    State: { Ref: 'ScheduleState' },
  });
  const hourly = Object.values(template.findResources('AWS::Events::Rule')).find((r) => r.Properties.ScheduleExpression)!;
  const { Subnets, AssignPublicIp } =
    hourly.Properties.Targets[0].EcsParameters.NetworkConfiguration.AwsVpcConfiguration;
  expect(AssignPublicIp).toBe('ENABLED');
  expect(Subnets).toHaveLength(5);
  expect(Subnets).not.toContain('subnet-00000000000000004');
  template.resourceCountIs('AWS::EC2::NatGateway', 0);
});

test('every kind of failure emails the owner', () => {
  const template = synth();
  const toTopic = [Match.objectLike({ Arn: { Ref: Match.stringLikeRegexp('AlertTopic') } })];
  for (const match of [
    { containers: { exitCode: [{ 'anything-but': 0 }] } },
    { stopCode: ['TaskFailedToStart'] },
  ]) {
    template.hasResourceProperties('AWS::Events::Rule', {
      EventPattern: { source: ['aws.ecs'], detail: Match.objectLike({ lastStatus: ['STOPPED'], ...match }) },
      Targets: toTopic,
    });
  }
  template.hasResourceProperties('AWS::CloudWatch::Alarm', {
    MetricName: 'FailedInvocations',
    AlarmActions: [{ Ref: Match.stringLikeRegexp('AlertTopic') }],
  });
  template.hasResourceProperties('AWS::SNS::TopicPolicy', {
    PolicyDocument: {
      Statement: Match.arrayWith([
        Match.objectLike({ Principal: { Service: 'events.amazonaws.com' } }),
        Match.objectLike({ Principal: { Service: 'cloudwatch.amazonaws.com' } }),
      ]),
    },
  });
  template.hasResourceProperties('AWS::SNS::Subscription', { Protocol: 'email', Endpoint: 'owner@example.com' });
});

test.each([
  ['dataBucketName', /FPL_ORACLE_DATA_BUCKET/],
  ['alertEmail', /FPL_ORACLE_ALERT_EMAIL/],
  ['entryId', /FPL_ORACLE_ENTRY_ID/],
] as const)('a missing %s is a synth error', (prop, message) => {
  const app = appWithRealContext();
  new PicksStack(app, 'Test', { ...PROPS, [prop]: '' });
  expect(() => app.synth()).toThrow(message);
});

test('runs the image GitHub Actions puts live', () => {
  const [task] = Object.values(synth().findResources('AWS::ECS::TaskDefinition'));
  const image = JSON.stringify(task.Properties.ContainerDefinitions[0].Image);
  expect(image).toContain('/fpl-oracle:live"');
});
