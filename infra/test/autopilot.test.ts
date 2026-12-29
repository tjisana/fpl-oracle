import * as fs from 'node:fs';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib/core';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { AutopilotStack, STATE_PREFIXES } from '../lib/autopilot-stack';

const BUCKET = 'test-data-bucket';
const ACCOUNT = '111111111111';
const REGION = 'us-east-1';

// Fake default-VPC lookup result (same shape as a real cdk.context.json entry),
// including a us-east-1e subnet, so tests never call AWS and can prove the
// Fargate-unsupported AZ is skipped.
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

function synth(opts: { alertEmail?: string; dataBucketName?: string } = {}): Template {
  const stack = new AutopilotStack(appWithRealContext(), 'Test', {
    env: { account: ACCOUNT, region: REGION },
    dataBucketName: BUCKET,
    alertEmail: 'owner@example.com',
    ...opts,
  });
  return Template.fromStack(stack);
}

type Statement = { Effect: string; Action: string | string[]; Resource: unknown; Condition?: unknown };

function statements(template: Template, roleLogicalPrefix: string): Statement[] {
  return Object.values(template.findResources('AWS::IAM::Policy'))
    .filter((p) => JSON.stringify(p.Properties.Roles).includes(roleLogicalPrefix))
    .flatMap((p) => p.Properties.PolicyDocument.Statement as Statement[]);
}

const asList = (a: string | string[]): string[] => (Array.isArray(a) ? a : [a]);

test('only the free Gemini key and the YouTube key exist; no paid key anywhere', () => {
  const template = synth();
  const secrets = Object.values(template.findResources('AWS::SecretsManager::Secret')).map(
    (s) => s.Properties.Name,
  );
  expect(secrets.sort()).toEqual(['fpl-oracle/gemini-free-key', 'fpl-oracle/youtube-key']);

  const [taskDef] = Object.values(template.findResources('AWS::ECS::TaskDefinition'));
  const container = taskDef.Properties.ContainerDefinitions[0];
  const names = [...container.Environment, ...container.Secrets].map((e: { Name: string }) => e.Name);
  expect(names).not.toContain('GEMINI_API_KEY');
  expect(names.sort()).toEqual(['DATA_BUCKET', 'GEMINI_API_KEY_FREE', 'YOUTUBE_API_KEY']);
  expect(JSON.stringify(template.toJSON())).not.toMatch(/paid/i);
});

test('the task role is limited to the three state prefixes and has no s3:*', () => {
  const stmts = statements(synth(), 'TaskDefTaskRole');
  expect(stmts.length).toBeGreaterThan(0);
  const actions = stmts.flatMap((s) => asList(s.Action));
  expect(actions.sort()).toEqual(
    ['s3:DeleteObject', 's3:GetObject', 's3:ListBucket', 's3:PutObject'].sort(),
  );
  expect(actions.some((a) => a === '*' || a.endsWith(':*'))).toBe(false);

  const objectStmt = stmts.find((s) => asList(s.Action).includes('s3:PutObject'))!;
  const resources = JSON.stringify(objectStmt.Resource);
  for (const prefix of STATE_PREFIXES) expect(resources).toContain(`/${prefix}*`);
  expect(asList(objectStmt.Resource as string | string[])).toHaveLength(STATE_PREFIXES.length);
  // Every object resource must end in exactly one of the three prefix globs,
  // so a whole-bucket "bucket/*" can never slip in.
  for (const r of asList(objectStmt.Resource as string | string[])) {
    expect(STATE_PREFIXES.some((p) => JSON.stringify(r).endsWith(`/${p}*"`))).toBe(true);
  }

  const listStmt = stmts.find((s) => asList(s.Action).includes('s3:ListBucket'))!;
  expect(listStmt.Condition).toEqual({
    StringLike: { 's3:prefix': STATE_PREFIXES.map((p) => `${p}*`) },
  });
});

test('the execution role can read only the two secrets', () => {
  const template = synth();
  const stmts = statements(template, 'TaskDefExecutionRole').filter((s) =>
    asList(s.Action).some((a) => a.startsWith('secretsmanager:')),
  );
  // With the real minimizePolicies flag both secrets share one statement.
  const resources = stmts.flatMap((s) => asList(s.Resource as string | string[])).map((r) => JSON.stringify(r));
  expect(resources).toHaveLength(2);
  expect(resources.some((r) => r.includes('GeminiFreeKey'))).toBe(true);
  expect(resources.some((r) => r.includes('YoutubeKey'))).toBe(true);
  expect(stmts.flatMap((s) => asList(s.Action)).every((a) => /^secretsmanager:(Get|Describe)/.test(a))).toBe(true);
});

test('the schedule is hourly', () => {
  synth().hasResourceProperties('AWS::Events::Rule', {
    ScheduleExpression: 'rate(1 hour)',
    Targets: [
      Match.objectLike({
        RetryPolicy: { MaximumRetryAttempts: 1 },
        EcsParameters: Match.objectLike({
          LaunchType: 'FARGATE',
          PlatformVersion: 'LATEST',
          TaskCount: 1,
          NetworkConfiguration: { AwsVpcConfiguration: Match.objectLike({ AssignPublicIp: 'ENABLED' }) },
        }),
      }),
    ],
  });
});

test('the task is ARM64 0.5 vCPU / 1 GB on a public IP with no NAT gateway', () => {
  const template = synth();
  template.hasResourceProperties('AWS::ECS::TaskDefinition', {
    Cpu: '512',
    Memory: '1024',
    RequiresCompatibilities: ['FARGATE'],
    RuntimePlatform: { CpuArchitecture: 'ARM64', OperatingSystemFamily: 'LINUX' },
  });
  template.resourceCountIs('AWS::EC2::NatGateway', 0);
  template.resourceCountIs('AWS::EC2::VPC', 0); // default VPC is looked up, never created
});

test('secrets are injected as ECS secrets, never as plain env values', () => {
  const [taskDef] = Object.values(synth().findResources('AWS::ECS::TaskDefinition'));
  const container = taskDef.Properties.ContainerDefinitions[0];
  const secretNames = container.Secrets.map((s: { Name: string }) => s.Name).sort();
  expect(secretNames).toEqual(['GEMINI_API_KEY_FREE', 'YOUTUBE_API_KEY']);
  const plainNames = container.Environment.map((e: { Name: string }) => e.Name);
  expect(plainNames).toEqual(['DATA_BUCKET']);
});

test('logs go to a 30-day log group under the autopilot stream prefix', () => {
  const template = synth();
  template.hasResourceProperties('AWS::Logs::LogGroup', { RetentionInDays: 30 });
  template.hasResourceProperties('AWS::ECS::TaskDefinition', {
    ContainerDefinitions: [
      Match.objectLike({
        LogConfiguration: Match.objectLike({
          LogDriver: 'awslogs',
          Options: Match.objectLike({ 'awslogs-stream-prefix': 'autopilot' }),
        }),
      }),
    ],
  });
});

test('a non-zero container exit emails the owner via the autopilot topic', () => {
  const template = synth({ alertEmail: 'owner@example.com' });
  template.hasResourceProperties('AWS::SNS::Topic', { DisplayName: 'fpl-oracle autopilot alerts' });
  template.hasResourceProperties('AWS::Events::Rule', {
    EventPattern: {
      source: ['aws.ecs'],
      'detail-type': ['ECS Task State Change'],
      detail: Match.objectLike({
        lastStatus: ['STOPPED'],
        containers: { exitCode: [{ 'anything-but': 0 }] },
      }),
    },
  });
  template.hasResourceProperties('AWS::SNS::Subscription', {
    Protocol: 'email',
    Endpoint: 'owner@example.com',
  });
});

test('a missing alert email is a synth error on this stack', () => {
  const app = appWithRealContext();
  new AutopilotStack(app, 'Test', {
    env: { account: ACCOUNT, region: REGION },
    dataBucketName: BUCKET,
  });
  expect(() => app.synth()).toThrow(/FPL_ORACLE_ALERT_EMAIL/);
});

test('the secrets are pinned to REPLACE_ME so a deploy can never overwrite a real key', () => {
  const secrets = Object.entries(synth().findResources('AWS::SecretsManager::Secret'));
  expect(secrets.map(([id]) => id.replace(/[0-9A-F]{8}$/, '')).sort()).toEqual([
    'GeminiFreeKey',
    'YoutubeKey',
  ]);
  const byName = Object.fromEntries(secrets.map(([, s]) => [s.Properties.Name, s.Properties]));
  expect(byName['fpl-oracle/gemini-free-key']).toEqual({
    Name: 'fpl-oracle/gemini-free-key',
    Description:
      'FREE-tier Gemini API key for the cloud autopilot. Overwrite REPLACE_ME in the console.',
    SecretString: 'REPLACE_ME',
  });
  expect(byName['fpl-oracle/youtube-key']).toEqual({
    Name: 'fpl-oracle/youtube-key',
    Description:
      'YouTube Data API key for the cloud autopilot. Overwrite REPLACE_ME in the console.',
    SecretString: 'REPLACE_ME',
  });
});

test('a task that fails to start alerts through the same topic', () => {
  const template = synth();
  template.hasResourceProperties('AWS::Events::Rule', {
    EventPattern: {
      source: ['aws.ecs'],
      'detail-type': ['ECS Task State Change'],
      detail: Match.objectLike({ lastStatus: ['STOPPED'], stopCode: ['TaskFailedToStart'] }),
    },
    Targets: [Match.objectLike({ Arn: { Ref: Match.stringLikeRegexp('AlertTopic') } })],
  });
});

test('EventBridge and CloudWatch alarms are both allowed to publish to the alert topic', () => {
  synth().hasResourceProperties('AWS::SNS::TopicPolicy', {
    PolicyDocument: {
      Statement: Match.arrayWith([
        Match.objectLike({
          Action: 'sns:Publish',
          Effect: 'Allow',
          Principal: { Service: 'events.amazonaws.com' },
        }),
        Match.objectLike({
          Action: 'sns:Publish',
          Effect: 'Allow',
          Principal: { Service: 'cloudwatch.amazonaws.com' },
          Condition: {
            StringEquals: { 'aws:SourceAccount': ACCOUNT },
            ArnLike: { 'aws:SourceArn': Match.anyValue() },
          },
        }),
      ]),
    },
  });
});

test('tasks only launch in public subnets, never in us-east-1e', () => {
  const rules = Object.values(synth().findResources('AWS::Events::Rule'));
  const hourly = rules.find((r) => r.Properties.ScheduleExpression);
  const subnets: string[] =
    hourly!.Properties.Targets[0].EcsParameters.NetworkConfiguration.AwsVpcConfiguration.Subnets;
  // Fixture subnet i lives in AZ letter AZ_LETTERS[i]; index 4 is us-east-1e.
  expect(subnets).toHaveLength(5);
  expect(subnets).not.toContain('subnet-00000000000000004');
});

test('a failed RunTask invocation raises an alarm to the alert topic', () => {
  synth().hasResourceProperties('AWS::CloudWatch::Alarm', {
    Namespace: 'AWS/Events',
    MetricName: 'FailedInvocations',
    Dimensions: [{ Name: 'RuleName', Value: Match.anyValue() }],
    Threshold: 1,
    ComparisonOperator: 'GreaterThanOrEqualToThreshold',
    AlarmActions: [{ Ref: Match.stringLikeRegexp('AlertTopic') }],
  });
});

test('the schedule state is a parameter that defaults to DISABLED', () => {
  const template = synth();
  template.hasParameter('ScheduleState', {
    Type: 'String',
    Default: 'DISABLED',
    AllowedValues: ['ENABLED', 'DISABLED'],
  });
  template.hasResourceProperties('AWS::Events::Rule', {
    ScheduleExpression: 'rate(1 hour)',
    State: { Ref: 'ScheduleState' },
  });
});

test('a missing data bucket name is a synth error on this stack', () => {
  const app = appWithRealContext();
  new AutopilotStack(app, 'Test', {
    env: { account: ACCOUNT, region: REGION },
    dataBucketName: '',
  });
  expect(() => app.synth()).toThrow(/FPL_ORACLE_DATA_BUCKET/);
});

test('runs the image GitHub Actions puts live', () => {
  const [task] = Object.values(synth().findResources('AWS::ECS::TaskDefinition'));
  const image = JSON.stringify(task.Properties.ContainerDefinitions[0].Image);
  expect(image).toContain('/fpl-oracle:live"');
});
