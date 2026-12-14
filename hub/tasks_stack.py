"""HubTasksStack: a scheduled Lambda function that turns chat commitments into Todoist tasks.

The function reads the chats through the gateway of HubGatewayStack, with a machine token
of the Cognito app client hub-tasks (HubInfraStack). It runs outside the VPC.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import jsii
from aws_cdk import (
    AssetHashType,
    BundlingOptions,
    Acknowledgment,
    Duration,
    ILocalBundling,
    RemovalPolicy,
    Stack,
    Validations,
    TimeZone,
)
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_scheduler as scheduler
from aws_cdk import aws_scheduler_targets as scheduler_targets
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from constructs import Construct

from . import config

SOURCE_DIR = Path(__file__).resolve().parent.parent / "tasks"
RUNTIME = lambda_.Runtime.PYTHON_3_15
PYTHON_VERSION = "3.15"
# The platform of the Lambda runtime: Amazon Linux 2023 on ARM64 (glibc 2.34).
WHEEL_PLATFORM = "aarch64-manylinux_2_28"
# Prefixes of the system-defined cross-Region inference profiles of Amazon Bedrock.
GEOGRAPHIC_PREFIXES = ("us", "eu", "apac", "jp", "au", "ca", "us-gov")

# The "no successful run" alarm looks only at these hours, in UTC: 08:00 to 22:00 in
# Berlin in winter, 09:00 to 23:00 in summer. CloudWatch metric math has no time zones.
# The night hours count as successful, so the alarm does not fire at night.
ACTIVE_HOURS_UTC = (7, 21)
NO_SUCCESS_HOURS = 6


@jsii.implements(ILocalBundling)
class _LocalBundling:
    """Builds the deployment package without Docker, with uv.

    It installs the Linux ARM64 wheels of tasks/requirements.txt and copies the source.
    If uv is not installed, CDK falls back to the Docker image of the Lambda runtime.
    """

    def try_bundle(self, output_dir: str, *_options, **_more) -> bool:
        uv = shutil.which("uv")
        if not uv:
            return False
        subprocess.run(
            [
                uv, "pip", "install", "--quiet", "--no-compile-bytecode",
                "--target", output_dir,
                "--python-platform", WHEEL_PLATFORM,
                "--python-version", PYTHON_VERSION,
                "--only-binary", ":all:",
                "-r", str(SOURCE_DIR / "requirements.txt"),
            ],
            check=True,
        )  # fmt: skip
        shutil.copy2(SOURCE_DIR / "handler.py", Path(output_dir) / "handler.py")
        shutil.copytree(
            SOURCE_DIR / "hub_tasks",
            Path(output_dir) / "hub_tasks",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            dirs_exist_ok=True,
        )
        return True


def bedrock_statements(model_id: str, *, partition: str, region: str, account: str) -> list[iam.PolicyStatement]:
    """The permissions to invoke exactly the configured model, and nothing else.

    A global inference profile needs three resources (Amazon Bedrock User Guide, "Global
    cross-Region inference"): the profile in this Region, the foundation model in this
    Region, and the foundation model without a Region.
    """
    prefix, _, rest = model_id.partition(".")
    bedrock = f"arn:{partition}:bedrock"
    if prefix == "global":
        profile = f"{bedrock}:{region}:{account}:inference-profile/{model_id}"
        return [
            iam.PolicyStatement(
                sid="InvokeGlobalProfile",
                actions=["bedrock:InvokeModel"],
                resources=[profile],
                conditions={"StringEquals": {"aws:RequestedRegion": region}},
            ),
            iam.PolicyStatement(
                sid="InvokeModelInThisRegion",
                actions=["bedrock:InvokeModel"],
                resources=[f"{bedrock}:{region}::foundation-model/{rest}"],
                conditions={
                    "StringEquals": {
                        "aws:RequestedRegion": region,
                        "bedrock:InferenceProfileArn": profile,
                    }
                },
            ),
            iam.PolicyStatement(
                sid="InvokeModelGlobally",
                actions=["bedrock:InvokeModel"],
                resources=[f"{bedrock}:::foundation-model/{rest}"],
                conditions={
                    "StringEquals": {
                        "aws:RequestedRegion": "unspecified",
                        "bedrock:InferenceProfileArn": profile,
                    }
                },
            ),
        ]
    if prefix in GEOGRAPHIC_PREFIXES:
        # A geographic profile routes to several Regions of one geography. The list of
        # Regions depends on the model, so the Region is a wildcard, and the condition
        # limits the permission to requests that come through this profile.
        profile = f"{bedrock}:{region}:{account}:inference-profile/{model_id}"
        return [
            iam.PolicyStatement(
                sid="InvokeGeographicProfile",
                actions=["bedrock:InvokeModel"],
                resources=[profile],
            ),
            iam.PolicyStatement(
                sid="InvokeModelThroughTheProfile",
                actions=["bedrock:InvokeModel"],
                resources=[f"{bedrock}:*::foundation-model/{rest}"],
                conditions={"StringEquals": {"bedrock:InferenceProfileArn": profile}},
            ),
        ]
    return [
        iam.PolicyStatement(
            sid="InvokeModel",
            actions=["bedrock:InvokeModel"],
            resources=[f"{bedrock}:{region}::foundation-model/{model_id}"],
        )
    ]


TIMEOUT_SECONDS = 30 * 60


class HubTasksStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        gateway_url: str,
        token_url: str,
        client_secret: secretsmanager.ISecret,
        alerts_topic: sns.ITopic,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        def setting(key: str) -> str:
            value = self.node.try_get_context(key)
            return str(value) if value not in (None, "") else config.TASKS_CONTEXT_DEFAULTS[key]

        model_id = setting("tasks_model_id")
        # In dry run the function writes nothing and moves no cursor, so every run would
        # read the whole lookback period again. While tasks_dry_run is true the schedule
        # is off and the owner invokes the function by hand (RUNBOOK.md). The alarm for
        # "no successful run" sends nothing in that time.
        dry_run = setting("tasks_dry_run").lower() == "true"

        # ---------------------------------------------------- token of the task app
        # Only the secret of the configured app exists. It is created empty: no
        # SecretString and no generated value. The owner sets the value (RUNBOOK.md), so
        # the token is never in the template. A change of app deletes the secret of the
        # other app, with the token in it.
        destination = setting("tasks_destination").strip().lower()
        if destination not in config.TASKS_DESTINATIONS:
            raise ValueError(f"tasks_destination must be one of {config.TASKS_DESTINATIONS}")
        if destination == "asana":
            destination_secret = secretsmanager.CfnSecret(
                self,
                "AsanaToken",
                name=config.TASKS_ASANA_SECRET_NAME,
                description="Personal access token of Asana for the hub-tasks function. Set by the owner.",
            )
        else:
            destination_secret = secretsmanager.CfnSecret(
                self,
                "TodoistToken",
                name=config.TASKS_TODOIST_SECRET_NAME,
                description="Personal API token of Todoist for the hub-tasks function. Set by the owner.",
            )
        destination_variable = "ASANA_TOKEN_SECRET_ARN" if destination == "asana" else "TODOIST_TOKEN_SECRET_ARN"

        # ---------------------------------------------------- mailbox (read-only)
        # With "gmail" the function can also read the inbox of the owner, to add to a
        # task or complete it from a confirmation email. The secret is created empty. The
        # owner fills it with tools/gmail_authorize.py: the OAuth client and a refresh
        # token with the scope gmail.readonly alone. Until tasks_mail_live is true, only
        # a dry run reads the mailbox.
        mail = setting("tasks_mail").strip().lower()
        if mail not in config.TASKS_MAIL_SOURCES:
            raise ValueError(f"tasks_mail must be one of {config.TASKS_MAIL_SOURCES}")
        mail_statements: list[iam.PolicyStatement] = []
        mail_environment: dict[str, str] = {}
        if mail == "gmail":
            mail_secret = secretsmanager.CfnSecret(
                self,
                "GmailAuthorization",
                name=config.TASKS_GMAIL_SECRET_NAME,
                description=(
                    "OAuth client and refresh token of the owner's Gmail mailbox (scope gmail.readonly)"
                    " for the hub-tasks function. Set by the owner with tools/gmail_authorize.py."
                ),
            )
            mail_statements.append(
                iam.PolicyStatement(
                    sid="ReadTheMailSecret",
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[mail_secret.ref],
                )
            )
            mail_environment = {
                "MAIL_SOURCE": mail,
                "MAIL_SECRET_ARN": mail_secret.ref,
                "MAIL_LIVE": "true" if setting("tasks_mail_live").lower() == "true" else "false",
                "MAIL_LOOKBACK_DAYS": setting("tasks_mail_lookback_days"),
            }
            if setting("tasks_mail_query").strip():
                mail_environment["MAIL_QUERY"] = setting("tasks_mail_query").strip()

        # ---------------------------------------------------- state
        table = dynamodb.Table(
            self,
            "State",
            table_name=config.TASKS_STATE_TABLE,
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            deletion_protection=True,
            removal_policy=RemovalPolicy.RETAIN,
        )

        # ---------------------------------------------------- function
        log_group = logs.LogGroup(
            self,
            "LogGroup",
            log_group_name=f"/aws/lambda/{config.TASKS_FUNCTION_NAME}",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        role = iam.Role(
            self,
            "FunctionRole",
            role_name=config.TASKS_FUNCTION_NAME,
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
        )
        policy = iam.Policy(
            self,
            "FunctionPolicy",
            roles=[role],
            statements=[
                iam.PolicyStatement(
                    sid="WriteOwnLogs",
                    actions=["logs:CreateLogStream", "logs:PutLogEvents"],
                    resources=[f"{log_group.log_group_arn}:*"],
                ),
                iam.PolicyStatement(
                    sid="ReadTheTwoSecrets",
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[client_secret.secret_arn, destination_secret.ref],
                ),
                *mail_statements,
                iam.PolicyStatement(
                    sid="StateTable",
                    actions=["dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem"],
                    resources=[table.table_arn],
                ),
                iam.PolicyStatement(
                    sid="PutHubMetrics",
                    actions=["cloudwatch:PutMetricData"],
                    resources=["*"],
                    conditions={"StringEquals": {"cloudwatch:namespace": config.METRIC_NAMESPACE}},
                ),
                *bedrock_statements(
                    model_id, partition=self.partition, region=self.region, account=self.account
                ),
            ],
        )

        function = lambda_.Function(
            self,
            "Function",
            function_name=config.TASKS_FUNCTION_NAME,
            description="Reads the chats through the Hub gateway and writes tasks in the task app of the owner",
            runtime=RUNTIME,
            architecture=lambda_.Architecture.ARM_64,
            handler="handler.lambda_handler",
            code=lambda_.Code.from_asset(
                str(SOURCE_DIR),
                # The hash follows the source and requirements.txt, so the template changes
                # only when they change.
                asset_hash_type=AssetHashType.SOURCE,
                exclude=["**/__pycache__", "**/*.pyc"],
                bundling=BundlingOptions(
                    image=RUNTIME.bundling_image,
                    platform="linux/arm64",
                    local=_LocalBundling(),
                    command=[
                        "bash",
                        "-c",
                        "pip install --no-compile -r requirements.txt -t /asset-output"
                        " && cp -r handler.py hub_tasks /asset-output/",
                    ],
                ),
            ),
            memory_size=1024,
            timeout=Duration.minutes(15),
            # Two runs never overlap.
            reserved_concurrent_executions=1,
            # The schedule invokes the function asynchronously. A failed run is not tried
            # again, and an invocation that finds the function busy is dropped: the next
            # run picks up the work.
            retry_attempts=0,
            max_event_age=Duration.minutes(1),
            role=role,
            log_group=log_group,
            environment={
                "MODEL_ID": model_id,
                "GATEWAY_URL": gateway_url,
                "COGNITO_TOKEN_URL": token_url,
                "COGNITO_CLIENT_SECRET_ARN": client_secret.secret_arn,
                destination_variable: destination_secret.ref,
                "TASK_DESTINATION": destination,
                "STATE_TABLE": table.table_name,
                "LOOKBACK_DAYS": setting("tasks_lookback_days"),
                "TODOIST_PROJECT": setting("tasks_todoist_project"),
                "TASK_LANGUAGE": setting("tasks_language"),
                "TASK_AREAS": setting("tasks_areas"),
                "DRY_RUN": "true" if dry_run else "false",
                **mail_environment,
            },
        )
        # Lambda allows 30 minutes for a standard function (Lambda quotas, "Function
        # timeout": 1,800 seconds). aws-cdk-lib 2.279.0 still validates a maximum of 900
        # seconds, so the value is set on the CloudFormation resource and the stale rule
        # is acknowledged. When the library accepts it, move the value to `timeout` above
        # and delete these lines.
        function.node.default_child.add_property_override("Timeout", TIMEOUT_SECONDS)
        Validations.of(function).acknowledge(
            Acknowledgment(
                id="CloudFormation-Validate::E3717",
                reason="Lambda allows a timeout of 1,800 seconds for a standard function",
            )
        )
        function.node.add_dependency(policy)

        # ---------------------------------------------------- schedule
        scheduler.Schedule(
            self,
            "Schedule",
            schedule_name=config.TASKS_FUNCTION_NAME,
            description="Runs the hub-tasks function",
            enabled=not dry_run,
            schedule=scheduler.ScheduleExpression.expression(
                setting("tasks_schedule"), TimeZone.of(setting("tasks_schedule_timezone"))
            ),
            time_window=scheduler.TimeWindow.off(),
            target=scheduler_targets.LambdaInvoke(function, retry_attempts=0),
        )

        # ---------------------------------------------------- monitoring
        notify = cw_actions.SnsAction(alerts_topic)

        errors = cloudwatch.Alarm(
            self,
            "ErrorsAlarm",
            alarm_name="hub-TasksErrors",
            alarm_description="The hub-tasks function had an error in the last hour",
            metric=function.metric_errors(period=Duration.hours(1), statistic="Sum"),
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            threshold=0,
            evaluation_periods=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )

        first_hour, end_hour = ACTIVE_HOURS_UTC
        succeeded = cloudwatch.MathExpression(
            expression="FILL(runs, 0)",
            using_metrics={
                "runs": cloudwatch.Metric(
                    namespace=config.METRIC_NAMESPACE,
                    metric_name=config.TASKS_SUCCESS_METRIC,
                    statistic="Sum",
                    period=Duration.hours(1),
                )
            },
            period=Duration.hours(1),
        )
        no_success = cloudwatch.Alarm(
            self,
            "NoSuccessAlarm",
            alarm_name="hub-TasksNoSuccess",
            alarm_description=(
                f"The hub-tasks function had no successful run in {NO_SUCCESS_HOURS} hours, "
                f"counting only the hours from {first_hour}:00 to {end_hour}:00 UTC"
            ),
            metric=cloudwatch.MathExpression(
                expression=(
                    f"IF(HOUR(succeeded) >= {first_hour} AND HOUR(succeeded) < {end_hour}, succeeded, 1)"
                ),
                using_metrics={"succeeded": succeeded},
                period=Duration.hours(1),
                label="Successful runs in the hour (night hours count as 1)",
            ),
            comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
            threshold=1,
            evaluation_periods=NO_SUCCESS_HOURS,
            datapoints_to_alarm=NO_SUCCESS_HOURS,
            treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
            actions_enabled=not dry_run,
        )
        for alarm in (errors, no_success):
            alarm.add_alarm_action(notify)
            alarm.add_ok_action(notify)
