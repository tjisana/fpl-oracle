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

/**
 * fpl-oracle cloud autopilot: one `autopilot tick --no-captions` per hour in
 * a stateless Fargate container (docs/autopilot-spec.md, "Cloud state sync").
 *
 * The job decides for itself whether a tick is due (spec cadence), so the
 * schedule is a dumb hourly trigger. State lives in the existing data bucket
 * (ingest_state/, transcripts/, locks/); the container pulls it, ticks, pushes
 * it back, and exits.
 *
 * FREE-ONLY: only the free Gemini key is ever provisioned here. The paid key
 * has no secret, no env var and no IAM path in this stack, and the job also
 * forces FPL_GEMINI_FREE_ONLY=1 itself.
 *
 * Cost shape: default VPC, public subnet + public IP, no NAT gateway (a NAT
 * would cost more per month than everything else here combined).
 */

/**
 * AZs that cannot run Fargate tasks. us-east-1e (use1-az3) has no Fargate
 * capacity, and a task launched into a subnet there fails at RunTask time.
 * Keyed by region because AZ letters mean nothing outside it.
 */
export const FARGATE_UNSUPPORTED_AZS: Readonly<Record<string, readonly string[]>> = {
  'us-east-1': ['us-east-1e'],
};

/** The only prefixes the task may touch. Everything else in the bucket (snapshots/ etc.) is off limits. */
export const STATE_PREFIXES = ['ingest_state/', 'transcripts/', 'locks/'] as const;

export const GEMINI_FREE_SECRET_NAME = 'fpl-oracle/gemini-free-key';
export const YOUTUBE_SECRET_NAME = 'fpl-oracle/youtube-key';

export interface AutopilotStackProps extends cdk.StackProps {
  /**
   * Existing data bucket name (owned by the FplOracle stack, imported by name
   * so that stack is untouched). Required: kept out of the repo, which is public.
   */
  readonly dataBucketName?: string;
  /**
   * Where failed-run alerts go. Required for any deploy of this stack (a
   * silent autopilot is worse than none); the stack reports an error at synth
   * if it is missing. The subscription must be confirmed from the inbox link.
   */
  readonly alertEmail?: string;
  /** Directory used as the docker build context (the repo root). */
  readonly repoRoot?: string;
}

export class AutopilotStack extends cdk.Stack {
  constructor(scope: Construct, id: string, props: AutopilotStackProps = {}) {
    super(scope, id, props);

    const repoRoot = props.repoRoot ?? path.join(__dirname, '..', '..');
    // Error annotations fail synth/deploy of THIS stack only; the FplOracle
    // stack still synthesizes without these variables.
    if (!props.dataBucketName) {
      cdk.Annotations.of(this).addError(
        'FPL_ORACLE_DATA_BUCKET is required: set it to the name of the FplOracle data bucket ' +
          '(see the DataBucketName output of the FplOracle stack).',
      );
    }
    if (!props.alertEmail) {
      cdk.Annotations.of(this).addError(
        'FPL_ORACLE_ALERT_EMAIL is required for every deploy of this stack: without it a ' +
          'failing autopilot would alert nobody.',
      );
    }
    if (!props.dataBucketName || !props.alertEmail) return;
    const bucket = s3.Bucket.fromBucketName(this, 'DataBucket', props.dataBucketName);

    // Default VPC: public subnets with an internet gateway already exist, so
    // no NAT and no new network resources. fromLookup needs an environment-
    // specific stack (CDK_DEFAULT_ACCOUNT/REGION) and caches the answer in
    // cdk.context.json after the first real synth.
    const vpc = ec2.Vpc.fromLookup(this, 'DefaultVpc', { isDefault: true });

    // Placeholder secrets. NEVER rename these construct ids or edit the
    // properties below (a replacement or changed SecretString resets the value
    // the owner pasted; a jest test pins them). CloudFormation only re-applies a property when the
    // property differs between the previous and the new TEMPLATE (it does not
    // compare against live state), so as long as this literal never changes,
    // a later `cdk deploy` leaves the value the owner pasted in the console
    // untouched. Do NOT edit the placeholder string here. (Replacing the secret
    // resource, e.g. by renaming it, WOULD reset it.) generateSecretString has
    // the same non-reset property, but a random value is a worse placeholder
    // than one that says what it is.
    const geminiFreeKey = new secretsmanager.Secret(this, 'GeminiFreeKey', {
      secretName: GEMINI_FREE_SECRET_NAME,
      description: 'FREE-tier Gemini API key for the cloud autopilot. Overwrite REPLACE_ME in the console.',
      secretStringValue: cdk.SecretValue.unsafePlainText('REPLACE_ME'),
    });
    const youtubeKey = new secretsmanager.Secret(this, 'YoutubeKey', {
      secretName: YOUTUBE_SECRET_NAME,
      description: 'YouTube Data API key for the cloud autopilot. Overwrite REPLACE_ME in the console.',
      secretStringValue: cdk.SecretValue.unsafePlainText('REPLACE_ME'),
    });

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

    // Task role: S3 on the three state prefixes only. ListBucket is bucket-
    // level, so it is fenced with an s3:prefix condition instead of a resource.
    const prefixPatterns = STATE_PREFIXES.map((p) => `${p}*`);
    taskDefinition.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ['s3:ListBucket'],
        resources: [bucket.bucketArn],
        conditions: { StringLike: { 's3:prefix': prefixPatterns } },
      }),
    );
    taskDefinition.taskRole.addToPrincipalPolicy(
      new iam.PolicyStatement({
        actions: ['s3:GetObject', 's3:PutObject', 's3:DeleteObject'],
        resources: prefixPatterns.map((p) => bucket.arnForObjects(p)),
      }),
    );

    taskDefinition.addContainer('autopilot', {
      image: ecs.ContainerImage.fromAsset(repoRoot, {
        platform: ecr_assets.Platform.LINUX_ARM64,
      }),
      // Entrypoint (python -m fpl_oracle.ingest.cloud_tick) comes from the image.
      logging: ecs.LogDrivers.awsLogs({ streamPrefix: 'autopilot', logGroup }),
      environment: {
        DATA_BUCKET: bucket.bucketName,
      },
      // Injected by ECS at launch from Secrets Manager (execution role reads
      // exactly these two secrets); values never appear in the task definition.
      secrets: {
        GEMINI_API_KEY_FREE: ecs.Secret.fromSecretsManager(geminiFreeKey),
        YOUTUBE_API_KEY: ecs.Secret.fromSecretsManager(youtubeKey),
      },
    });

    // Only public subnets in AZs that can run Fargate.
    const excludedAzs = FARGATE_UNSUPPORTED_AZS[this.region] ?? [];
    const fargateAzs = vpc.publicSubnets
      .map((subnet) => subnet.availabilityZone)
      .filter((az) => !excludedAzs.includes(az));

    // Schedule state is a CloudFormation parameter, not a synth-time flag:
    // `cdk deploy` reuses the previous value (--previous-parameters is the
    // default) so a later deploy cannot silently disable a running autopilot.
    // First deploy is DISABLED so nothing runs while the secrets are REPLACE_ME.
    const scheduleState = new cdk.CfnParameter(this, 'ScheduleState', {
      type: 'String',
      default: 'DISABLED',
      allowedValues: ['ENABLED', 'DISABLED'],
      description: 'State of the hourly autopilot rule. Set ENABLED after replacing the secrets.',
    });

    // Hourly trigger. The job exits quickly when no tick is due.
    const hourlyRule = new events.Rule(this, 'HourlyRule', {
      description: 'Start one autopilot tick task per hour',
      schedule: events.Schedule.rate(cdk.Duration.hours(1)),
      targets: [
        new targets.EcsTask({
          cluster,
          taskDefinition,
          taskCount: 1,
          launchType: ecs.LaunchType.FARGATE,
          platformVersion: ecs.FargatePlatformVersion.LATEST,
          assignPublicIp: true,
          subnetSelection: { subnetType: ec2.SubnetType.PUBLIC, availabilityZones: fargateAzs },
          retryAttempts: 1,
        }),
      ],
    });

    // Failure alerting. Exit codes of cloud_tick: 0 = ok OR lock-held skip,
    // 1 = error, 2 = bad config (missing DATA_BUCKET, placeholder secret),
    // 3 = lock lost during the tick, 4 = max-runtime watchdog abort, 5 = could
    // not read our own lock at release, 6 = every channel scan failed.
    // Anything non-zero emails the owner.
    const alerts = new sns.Topic(this, 'AlertTopic', {
      displayName: 'fpl-oracle autopilot alerts',
    });
    alerts.addSubscription(new subscriptions.EmailSubscription(props.alertEmail));
    new events.Rule(this, 'TaskFailedRule', {
      description: 'Autopilot container stopped with a non-zero exit code',
      eventPattern: {
        source: ['aws.ecs'],
        detailType: ['ECS Task State Change'],
        detail: {
          clusterArn: [cluster.clusterArn],
          lastStatus: ['STOPPED'],
          containers: { exitCode: [{ 'anything-but': 0 }] },
        },
      },
      targets: [new targets.SnsTopic(alerts)],
    });
    // A task that never started a container (image pull failure, secret
    // fetch failure) has no exit code, so the rule above cannot see it.
    new events.Rule(this, 'TaskFailedToStartRule', {
      description: 'Autopilot task failed before its container started',
      eventPattern: {
        source: ['aws.ecs'],
        detailType: ['ECS Task State Change'],
        detail: {
          clusterArn: [cluster.clusterArn],
          lastStatus: ['STOPPED'],
          stopCode: ['TaskFailedToStart'],
        },
      },
      targets: [new targets.SnsTopic(alerts)],
    });

    (hourlyRule.node.defaultChild as events.CfnRule).state = scheduleState.valueAsString;

    // RunTask failures (permissions, missing image, no capacity) emit no ECS
    // task event, so the rules above never see them. They do show up as
    // FailedInvocations on the schedule rule.
    const failedInvocations = new cloudwatch.Alarm(this, 'FailedInvocationsAlarm', {
      alarmDescription: 'EventBridge could not start the autopilot task (RunTask failed)',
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
    // targets.SnsTopic wrote a topic policy that only lets EventBridge publish;
    // CloudWatch alarms need their own statement, scoped to this account and
    // to this alarm.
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
    new cdk.CfnOutput(this, 'GeminiFreeSecretName', {
      value: GEMINI_FREE_SECRET_NAME,
      description: 'Overwrite REPLACE_ME with the FREE Gemini key',
    });
    new cdk.CfnOutput(this, 'YoutubeSecretName', {
      value: YOUTUBE_SECRET_NAME,
      description: 'Overwrite REPLACE_ME with the YouTube Data API key',
    });
  }
}
