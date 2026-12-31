import * as fs from 'node:fs';
import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib/core';
import { Template } from 'aws-cdk-lib/assertions';
import { CloudSessionStack } from '../lib/cloud-session-stack';

const BUCKET = 'test-data-bucket';
const ENV = { account: '111111111111', region: 'us-east-1' };

// Real cdk.json feature flags, so tests see the policy shape that deploys.
function appWithRealContext(): cdk.App {
  const cdkJson = JSON.parse(fs.readFileSync(path.join(__dirname, '..', 'cdk.json'), 'utf8'));
  return new cdk.App({ context: cdkJson.context });
}

function synth(): Template {
  return Template.fromStack(
    new CloudSessionStack(appWithRealContext(), 'Test', { env: ENV, dataBucketName: BUCKET }),
  );
}

type Statement = {
  Effect: string;
  Action: string | string[];
  Resource: unknown;
  Condition?: unknown;
};

const asList = <T>(a: T | T[]): T[] => (Array.isArray(a) ? a : [a]);

function statements(template: Template): Statement[] {
  return Object.values(template.findResources('AWS::IAM::Policy')).flatMap(
    (p) => p.Properties.PolicyDocument.Statement as Statement[],
  );
}

// Render an ARN (string or Fn::Join) to text, keeping only what follows `:s3:::`.
function resourceText(resource: unknown): string {
  const arn =
    typeof resource === 'string'
      ? resource
      : (resource as { 'Fn::Join': [string, unknown[]] })['Fn::Join'][1]
          .map((part) => (typeof part === 'string' ? part : '<ref>'))
          .join('');
  return arn.split(':s3:::')[1];
}

/** Exactly which object paths each action is allowed on, across all statements. */
function grants(template: Template): Record<string, string[]> {
  const out: Record<string, string[]> = {};
  for (const s of statements(template)) {
    expect(s.Effect).toBe('Allow');
    for (const action of asList(s.Action)) {
      out[action] = [...(out[action] ?? []), ...asList(s.Resource).map(resourceText)].sort();
    }
  }
  return out;
}

const WRITABLE = ['extractions/*', 'ingest_state/*', 'locks/*', 'runs/*', 'transcripts/*'];
const READABLE = [...WRITABLE, 'picks_state/*', 'snapshots/*'].sort();
const inBucket = (paths: string[]) => paths.map((p) => `${BUCKET}/${p}`);

test('the user gets exactly these grants and nothing else', () => {
  // toEqual on the whole map: a new action or a wider path fails this test.
  expect(grants(synth())).toEqual({
    's3:ListBucket': [BUCKET],
    's3:GetObject': inBucket(READABLE),
    's3:PutObject': inBucket(WRITABLE),
    's3:DeleteObject': inBucket(['locks/*']),
  });
});

test('listing is fenced to the readable prefixes', () => {
  const list = statements(synth()).filter((s) => asList(s.Action).includes('s3:ListBucket'));
  expect(list).toHaveLength(1);
  const condition = list[0].Condition as { StringLike: { 's3:prefix': string[] } };
  expect(Object.keys(condition)).toEqual(['StringLike']);
  expect([...condition.StringLike['s3:prefix']].sort()).toEqual(READABLE);
});

test('the stack holds one user, its policy, and never an access key', () => {
  const template = synth();
  const types = Object.values(template.toJSON().Resources as Record<string, { Type: string }>).map(
    (r) => r.Type,
  );
  expect(types.sort()).toEqual(['AWS::IAM::Policy', 'AWS::IAM::User']);
  const [user] = Object.values(template.findResources('AWS::IAM::User'));
  // No console password, no managed policies, no groups.
  expect(user.Properties).toEqual({ UserName: 'fpl-cloud-session' });
});

test('a missing data bucket name is a synth error on this stack', () => {
  const app = appWithRealContext();
  new CloudSessionStack(app, 'Test', { env: ENV, dataBucketName: '' });
  expect(() => app.synth()).toThrow(/FPL_ORACLE_DATA_BUCKET/);
});
