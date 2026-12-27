import * as path from 'node:path';
import * as cdk from 'aws-cdk-lib/core';
import * as cloudwatch from 'aws-cdk-lib/aws-cloudwatch';
import * as cwActions from 'aws-cdk-lib/aws-cloudwatch-actions';
import * as ec2 from 'aws-cdk-lib/aws-ec2';
import * as ecr_assets from 'aws-cdk-lib/aws-ecr-assets';
import * as ecs from 'aws-cdk-lib/aws-ecs';
import * as events from 'aws-cdk-lib/aws-events';
import * as targets from 'aws-cdk-lib/aws-events-targets';
import * as iam from 'aws-cdk-lib/aws-iam';
import * as logs from 'aws-cdk-lib/aws-logs';
import * as s3 from 'aws-cdk-lib/aws-s3';
import * as secretsmanager from 'aws-cdk-lib/aws-secretsmanager';
import * as sns from 'aws-cdk-lib/aws-sns';
import * as subscriptions from 'aws-cdk-lib/aws-sns-subscriptions';
import { Construct } from 'constructs';
import { FARGATE_UNSUPPORTED_AZS, YOUTUBE_SECRET_NAME } from './autopilot-stack';

/**
 * The PAID cloud job: `python -m fpl_oracle.cloud_picks`, hourly on Fargate.
 * It turns transcripts the autopilot harvested into picks and a squad, using
 * the Claude API. Spend limits live in the job itself.
 *
 * A separate stack so the autopilot stays free-only (no paid key in its stack)
 * and deploying this never touches it. Only the YouTube secret is shared, by name.
 */

export const CLAUDE_SECRET_NAME = 'fpl-oracle/claude-key';

/** Harvested by the autopilot; this job only reads it. */
export const PICKS_READ_PREFIX = 'transcripts/';
export const PICKS_WRITE_PREFIXES = ['extractions/', 'runs/', 'picks_state/'] as const;
/** Exactly one lock object, so this job can never disturb the autopilot's lock. */
export const PICKS_LOCK_KEY = 'locks/picks.lock';

export interface PicksStackProps extends cdk.StackProps {
  /** Existing data bucket name, imported by name. Kept out of the repo, which is public. */
  readonly dataBucketName?: string;
  /** Where failed-run alerts go. The subscription must be confirmed from the inbox link. */
  readonly alertEmail?: string;
  /** The owner's FPL entry id: without it the report has no transfer advice. */
  readonly entryId?: string;
  /** Directory used as the docker build context (the repo root). */
  readonly repoRoot?: string;
}

export class PicksStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: PicksStackProps = {}) {
    super(scope, id, props);

    const { dataBucketName, alertEmail, entryId } = props;
    for (const [name, value] of Object.entries({
      FPL_ORACLE_DATA_BUCKET: dataBucketName,
      FPL_ORACLE_ALERT_EMAIL: alertEmail,
      FPL_ORACLE_ENTRY_ID: entryId,
    })) {
      if (!value) cdk.Annotations.of(this).addError(`${name} is required for every deploy of this stack.`);
    }
    if (!dataBucketName || !alertEmail || !entryId) return;

    const repoRoot = props.repoRoot ?? path.join(__dirname, '..', '..');
    const bucket = s3.Bucket.fromBucketName(this, 'DataBucket', dataBucketName);
    const vpc = ec2.Vpc.fromLookup(this, 'DefaultVpc', { isDefault: true });

    // Same rule as the autopilot's secrets: never rename this construct or edit
    // its properties, or a deploy would reset the key the owner pasted.
    const claudeKey = new secretsmanager.Secret(this, 'ClaudeKey', {
      secretName: CLAUDE_SECRET_NAME,
      description: 'Claude API key for the paid picks job. Overwrite REPLACE_ME in the console.',
      secretStringValue: cdk.SecretValue.unsafePlainText('REPLACE_ME'),
    });
    const youtubeKey = secretsmanager.Secret.fromSecretNameV2(this, 'YoutubeKey', YOUTUBE_SECRET_NAME);

    const cluster = new ecs.Cluster(this, 'Cluster', { vpc });
    const logGroup = new logs.LogGroup(this, 'LogGroup', {
      retention: logs.RetentionDays.ONE_MONTH,
      removalPolicy: cdk.RemovalPolicy.DESTROY,
    });
    const taskDefinition = new ecs.FargateTaskDefinition(this, 'TaskDef', {
      cpu: 512,
      memoryLimitMiB: 1024,
      runtimePlatform: {
        cpuArchitecture: ecs.CpuArchitecture.ARM64,
        operatingSystemFamily: ecs.OperatingSystemFamily.LINUX,
      },
    });

    const role = taskDefinition.taskRole;
    role.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ['s3:ListBucket'],
        resources: [bucket.bucketArn],
        conditions: {
          StringLike: { 's3:prefix': [PICKS_READ_PREFIX, ...PICKS_WRITE_PREFIXES].map((p) => `${p}*`) },
        },
      }),
    );
    role.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ['s3:GetObject'],
        resources: [bucket.arnForObjects(`${PICKS_READ_PREFIX}*`)],
      }),
    );
    role.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ['s3:GetObject', 's3:PutObject'],
        resources: PICKS_WRITE_PREFIXES.map((p) => bucket.arnForObjects(`${p}*`)),
      }),
    );
    role.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ['s3:GetObject', 's3:PutObject', 's3:DeleteObject'],
        resources: [bucket.arnForObjects(PICKS_LOCK_KEY)],
      }),
    );

    taskDefinition.addContainer('picks', {
      image: ecs.ContainerImage.fromAsset(repoRoot, { platform: ecr_assets.Platform.LINUX_ARM64 }),
      // The image's default entrypoint is the free autopilot tick.
      entryPoint: ['python', '-m', 'fpl_oracle.cloud_picks'],
      logging: ecs.LogDrivers.awsLogs({ streamPrefix: 'picks', logGroup }),
      environment: { DATA_BUCKET: bucket.bucketName, FPL_ENTRY_ID: entryId },
      secrets: {
        ANTHROPIC_API_KEY: ecs.Secret.fromSecretsManager(claudeKey),
        YOUTUBE_API_KEY: ecs.Secret.fromSecretsManager(youtubeKey),
      },
    });

    // A parameter, so later deploys keep the current value. Starts DISABLED
    // because the key is still REPLACE_ME after the first deploy.
    const scheduleState = new cdk.CfnParameter(this, 'ScheduleState', {
      type: 'String',
      default: 'DISABLED',
      allowedValues: ['ENABLED', 'DISABLED'],
      description: 'State of the hourly picks rule. Set ENABLED after replacing the Claude key.',
    });
    const excludedAzs = FARGATE_UNSUPPORTED_AZS[this.region] ?? [];
    const hourlyRule = new events.Rule(this, 'HourlyRule', {
      description: 'Start one picks task per hour',
      schedule: events.Schedule.rate(cdk.Duration.hours(1)),
      targets: [
        new targets.EcsTask({
          cluster,
          taskDefinition,
          taskCount: 1,
          launchType: ecs.LaunchType.FARGATE,
          platformVersion: ecs.FargatePlatformVersion.LATEST,
          assignPublicIp: true,
          subnetSelection: {
            subnetType: ec2.SubnetType.PUBLIC,
            availabilityZones: vpc.publicSubnets
              .map((subnet) => subnet.availabilityZone)
              .filter((az) => !excludedAzs.includes(az)),
          },
          retryAttempts: 1,
        }),
      ],
    });
    (hourlyRule.node.defaultChild as events.CfnRule).state = scheduleState.valueAsString;

    // Alerts: non-zero exit, a container that never started, or a failed RunTask.
    const alerts = new sns.Topic(this, 'AlertTopic', { displayName: 'fpl-oracle picks alerts' });
    alerts.addSubscription(new subscriptions.EmailSubscription(alertEmail));
    const stopped = { clusterArn: [cluster.clusterArn], lastStatus: ['STOPPED'] };
    const failures: Record<string, Record<string, unknown>> = {
      TaskFailedRule: { containers: { exitCode: [{ 'anything-but': 0 }] } },
      TaskFailedToStartRule: { stopCode: ['TaskFailedToStart'] },
    };
    for (const [ruleId, match] of Object.entries(failures)) {
      new events.Rule(this, ruleId, {
        description: `fpl-oracle picks: ${ruleId}`,
        eventPattern: {
          source: ['aws.ecs'],
          detailType: ['ECS Task State Change'],
          detail: { ...stopped, ...match },
        },
        targets: [new targets.SnsTopic(alerts)],
      });
    }
    const failedInvocations = new cloudwatch.Alarm(this, 'FailedInvocationsAlarm', {
      alarmDescription: 'EventBridge could not start the picks task (RunTask failed)',
      metric: new cloudwatch.Metric({
        namespace: 'AWS/Events',
        metricName: 'FailedInvocations',
        dimensionsMap: { RuleName: hourlyRule.ruleName },
        statistic: 'Sum',
        period: cdk.Duration.minutes(5),
      }),
      threshold: 1,
      evaluationPeriods: 1,
      comparisonOperator: cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
    });
    failedInvocations.addAlarmAction(new cwActions.SnsAction(alerts));
    // The rules' topic policy only lets EventBridge publish; alarms need their own.
    alerts.addToResourcePolicy(
      new iam.PolicyStatement({
        actions: ['sns:Publish'],
        principals: [new iam.ServicePrincipal('cloudwatch.amazonaws.com')],
        resources: [alerts.topicArn],
        conditions: {
          StringEquals: { 'aws:SourceAccount': this.account },
          ArnLike: { 'aws:SourceArn': failedInvocations.alarmArn },
        },
      }),
    );

    new cdk.CfnOutput(this, 'ClusterName', { value: cluster.clusterName });
    new cdk.CfnOutput(this, 'TaskDefinitionFamily', { value: taskDefinition.family });
    new cdk.CfnOutput(this, 'LogGroupName', { value: logGroup.logGroupName });
    new cdk.CfnOutput(this, 'ClaudeSecretName', { value: CLAUDE_SECRET_NAME });
  }
}
