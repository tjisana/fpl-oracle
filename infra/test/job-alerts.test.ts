import * as cdk from 'aws-cdk-lib/core';
import * as logs from 'aws-cdk-lib/aws-logs';
import { Match, Template } from 'aws-cdk-lib/assertions';
import { addJobAlerts } from '../lib/job-alerts';

function synth(): Template {
  const stack = new cdk.Stack(new cdk.App(), 'Test');
  addJobAlerts(stack, {
    job: 'picks',
    subject: 'The job that picks',
    alertEmail: 'owner@example.com',
    logGroup: new logs.LogGroup(stack, 'LogGroup'),
  });
  return Template.fromStack(stack);
}

test('the alarm needs three hours without a good run, counting silence as failure', () => {
  const t = synth();
  t.hasResourceProperties('AWS::Logs::MetricFilter', {
    FilterPattern: '"fpl-oracle job ok"',
    MetricTransformations: [{ MetricNamespace: 'FplOracle', MetricName: 'picks-good-runs', MetricValue: '1' }],
  });
  t.hasResourceProperties('AWS::CloudWatch::Alarm', {
    EvaluationPeriods: 3,
    Threshold: 1,
    ComparisonOperator: 'LessThanThreshold',
    TreatMissingData: 'breaching',
    AlarmActions: Match.absent(),
    Metrics: Match.arrayWith([
      Match.objectLike({ Expression: 'FILL(good, 0)' }),
      Match.objectLike({
        MetricStat: { Metric: { Namespace: 'FplOracle', MetricName: 'picks-good-runs' }, Period: 3600, Stat: 'Sum' },
      }),
    ]),
  });
});

test('one plain sentence when it stops working and one when it recovers', () => {
  const t = synth();
  const alarmArn = { 'Fn::GetAtt': [Object.keys(t.findResources('AWS::CloudWatch::Alarm'))[0], 'Arn'] };
  const topic = { Ref: Object.keys(t.findResources('AWS::SNS::Topic'))[0] };
  t.resourceCountIs('AWS::Events::Rule', 2);
  for (const [from, to, text] of [
    ['OK', 'ALARM', 'The job that picks has not worked for 3 hours'],
    ['ALARM', 'OK', 'The job that picks is running again'],
  ]) {
    t.hasResourceProperties('AWS::Events::Rule', {
      EventPattern: {
        source: ['aws.cloudwatch'],
        'detail-type': ['CloudWatch Alarm State Change'],
        resources: [alarmArn],
        detail: { state: { value: [to] }, previousState: { value: [from] } },
      },
      Targets: [Match.objectLike({ Arn: topic, Input: Match.stringLikeRegexp(`^"${text}`) })],
    });
  }
});

test('only EventBridge can publish, and the owner is subscribed', () => {
  const t = synth();
  t.hasResourceProperties('AWS::SNS::TopicPolicy', {
    PolicyDocument: {
      Statement: [Match.objectLike({ Action: 'sns:Publish', Principal: { Service: 'events.amazonaws.com' } })],
    },
  });
  t.hasResourceProperties('AWS::SNS::Subscription', { Protocol: 'email', Endpoint: 'owner@example.com' });
});
