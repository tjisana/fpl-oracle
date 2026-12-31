import * as cdk from 'aws-cdk-lib/core';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as events from 'aws-cdk-lib/aws-events';
import * as targets from 'aws-cdk-lib/aws-events-targets';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as subscriptions from 'aws-cdk-lib/aws-sns-subscriptions';

/** Both jobs print this when a run did its work, not when it skipped. Must match JOB_OK_LINE in src/fpl_oracle/ingest/job_log.py. */
export const JOB_OK_LINE = 'fpl-oracle job ok';

/** Hours without one good run before the owner is emailed. */
export const QUIET_HOURS = 3;

export interface JobAlertsProps {
  /** Short name, e.g. `picks`: the emails come from "fpl-oracle picks alerts". */
  readonly job: string;
  /** What has stopped, in the owner's words, e.g. `The job that picks your team`. */
  readonly subject: string;
  readonly alertEmail: string;
  readonly logGroup: logs.ILogGroup;
}

/**
 * Emails the owner, in plain English, when an hourly job has had no good run for
 * QUIET_HOURS, and again when it recovers. A single failed run emails nobody:
 * the next hour normally succeeds, and the job saves its error in the bucket.
 *
 * It watches for success rather than failure, so it also covers a task that
 * never started, a missing image, a hang and a stopped schedule.
 */
export function addJobAlerts(stack: cdk.Stack, props: JobAlertsProps): void {
  // Keep this construct id: a new topic would need its email confirmed again.
  const alerts = new sns.Topic(stack, 'AlertTopic', { displayName: `fpl-oracle ${props.job} alerts` });
  alerts.addSubscription(new subscriptions.EmailSubscription(props.alertEmail));

  const goodRuns = new logs.MetricFilter(stack, 'GoodRuns', {
    logGroup: props.logGroup,
    filterPattern: logs.FilterPattern.literal(`"${JOB_OK_LINE}"`),
    metricNamespace: 'FplOracle',
    metricName: `${props.job}-good-runs`,
  });
  const alarm = new cloudwatch.Alarm(stack, 'NoGoodRunAlarm', {
    alarmDescription: `${props.subject} has had no good run for ${QUIET_HOURS} hours`,
    // An hour without a good run has no datapoint. FILL makes it a 0; otherwise
    // the alarm looks further back for real datapoints and fires hours late.
    metric: new cloudwatch.MathExpression({
      expression: 'FILL(good, 0)',
      usingMetrics: { good: goodRuns.metric({ statistic: 'Sum', period: cdk.Duration.hours(1) }) },
      period: cdk.Duration.hours(1),
      label: 'good runs per hour',
    }),
    threshold: 1,
    comparisonOperator: cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
    evaluationPeriods: QUIET_HOURS,
    treatMissingData: cloudwatch.TreatMissingData.BREACHING,
  });

  // Through EventBridge, because the alarm's own email is a page of AWS detail.
  // A new alarm goes from INSUFFICIENT_DATA to ALARM until the first good run;
  // matching the previous state keeps that quiet.
  const email = (id: string, from: string, to: string, text: string) =>
    new events.Rule(stack, id, {
      description: `fpl-oracle ${props.job}: email the owner on ${from} -> ${to}`,
      eventPattern: {
        source: ['aws.cloudwatch'],
        detailType: ['CloudWatch Alarm State Change'],
        resources: [alarm.alarmArn],
        detail: { state: { value: [to] }, previousState: { value: [from] } },
      },
      targets: [new targets.SnsTopic(alerts, { message: events.RuleTargetInput.fromText(text) })],
    });
  email(
    'StoppedWorkingRule',
    'OK',
    'ALARM',
    `${props.subject} has not worked for ${QUIET_HOURS} hours. It keeps trying every hour. ` +
      'Open a Claude session on fpl-oracle and ask: why is the ' +
      `${props.job} job failing?`,
  );
  email('WorkingAgainRule', 'ALARM', 'OK', `${props.subject} is running again.`);
}
