import json

from aws_cdk.assertions import Template

from hub import config

from .conftest import ACCOUNT, synth


def resources(template: Template, resource_type: str) -> dict:
    return template.find_resources(resource_type)


def only(template: Template, resource_type: str) -> dict:
    found = resources(template, resource_type)
    assert len(found) == 1, f"expected one {resource_type}, found {len(found)}"
    return next(iter(found.values()))["Properties"]


def function_statements(template: Template) -> dict[str, dict]:
    policies = resources(template, "AWS::IAM::Policy")
    statements = next(
        p["Properties"]["PolicyDocument"]["Statement"] for name, p in policies.items() if name.startswith("FunctionPolicy")
    )
    return {statement["Sid"]: statement for statement in statements}


def test_function_matches_the_design(tasks):
    function = only(tasks, "AWS::Lambda::Function")
    assert function["FunctionName"] == "hub-tasks"
    assert function["Runtime"] == "python3.15"
    assert function["Architectures"] == ["arm64"]
    assert function["MemorySize"] == 1024
    assert function["Timeout"] == 1800
    assert function["ReservedConcurrentExecutions"] == 1
    assert "VpcConfig" not in function
    variables = function["Environment"]["Variables"]
    assert set(variables) == {
        "MODEL_ID",
        "GATEWAY_URL",
        "COGNITO_TOKEN_URL",
        "COGNITO_CLIENT_SECRET_ARN",
        "ASANA_TOKEN_SECRET_ARN",
        "TASK_DESTINATION",
        "STATE_TABLE",
        "LOOKBACK_DAYS",
        "TODOIST_PROJECT",
        "TASK_LANGUAGE",
        "TASK_AREAS",
        "DRY_RUN",
        "MAIL_SOURCE",
        "MAIL_SECRET_ARN",
        "MAIL_LIVE",
        "MAIL_LOOKBACK_DAYS",
    }
    assert variables["MODEL_ID"] == "global.amazon.ergo-1.0"
    assert variables["LOOKBACK_DAYS"] == "42"
    assert variables["TODOIST_PROJECT"] == "Chat"
    assert variables["TASK_LANGUAGE"] == "en"
    assert variables["TASK_AREAS"].split(", ")[0] == "Home" and variables["TASK_AREAS"].endswith(", Other")
    # The test templates are in dry run (tests/conftest.py).
    assert variables["DRY_RUN"] == "true"
    assert variables["STATE_TABLE"] == {"Ref": next(iter(resources(tasks, "AWS::DynamoDB::Table")))}
    # The function reaches Beeper through the gateway URL only.
    assert "GatewayUrl" in json.dumps(variables["GATEWAY_URL"])
    assert config.EDGE_DOMAIN_NAME not in json.dumps(variables)
    assert config.INSTANCE_PRIVATE_IP not in json.dumps(variables)


def test_environment_holds_secret_arns_and_no_secret_value(tasks):
    variables = only(tasks, "AWS::Lambda::Function")["Environment"]["Variables"]
    assert variables["ASANA_TOKEN_SECRET_ARN"] == {"Ref": "AsanaToken"}
    assert "TODOIST_TOKEN_SECRET_ARN" not in variables
    assert "HubTasksClientSecret" in json.dumps(variables["COGNITO_CLIENT_SECRET_ARN"])
    text = json.dumps(tasks.to_json())
    assert "resolve:secretsmanager" not in text
    assert "SecretString" not in text
    assert tasks.to_json().get("Outputs", {}) == {}


def test_only_the_secret_of_the_configured_app_exists_and_it_is_created_empty(tasks):
    def names(template):
        secrets = [secret["Properties"] for secret in resources(template, "AWS::SecretsManager::Secret").values()]
        for secret in secrets:
            assert "SecretString" not in secret and "GenerateSecretString" not in secret
        return sorted(secret["Name"] for secret in secrets)

    assert names(tasks) == ["hub/asana-token", "hub/gmail-oauth"]
    assert names(synth({"tasks_destination": "todoist", "tasks_mail": "none"})["tasks"]) == ["hub/todoist-token"]


def test_the_mailbox_is_a_setting_with_its_own_secret_and_permission(tasks):
    with_mail = function_statements(tasks)
    assert with_mail["ReadTheMailSecret"]["Action"] == "secretsmanager:GetSecretValue"
    assert with_mail["ReadTheMailSecret"]["Resource"] == {"Ref": "GmailAuthorization"}
    variables = only(tasks, "AWS::Lambda::Function")["Environment"]["Variables"]
    assert variables["MAIL_SOURCE"] == "gmail"
    assert variables["MAIL_SECRET_ARN"] == {"Ref": "GmailAuthorization"}
    assert variables["MAIL_LOOKBACK_DAYS"] == "14"
    assert "MAIL_QUERY" not in variables
    # cdk.json: the mailbox is read only in a rehearsal until tasks_mail_live is "true".
    assert variables["MAIL_LIVE"] == "false"

    live = synth({"tasks_mail_live": "true", "tasks_mail_query": "-from:news@example.com"})["tasks"]
    variables = only(live, "AWS::Lambda::Function")["Environment"]["Variables"]
    assert variables["MAIL_LIVE"] == "true" and variables["MAIL_QUERY"] == "-from:news@example.com"

    without = synth({"tasks_mail": "none"})["tasks"]
    assert "ReadTheMailSecret" not in function_statements(without)
    variables = only(without, "AWS::Lambda::Function")["Environment"]["Variables"]
    assert not [name for name in variables if name.startswith("MAIL_")]
    assert "Gmail" not in json.dumps(without.to_json())
    try:
        synth({"tasks_mail": "outlook"})
    except Exception as error:
        assert "tasks_mail" in str(error)
    else:
        raise AssertionError("an unknown mailbox must fail the synth")


def test_the_function_reads_only_the_secret_of_the_configured_app(tasks):
    def secrets_and_destination(template):
        statement = function_statements(template)["ReadTheTwoSecrets"]
        variables = only(template, "AWS::Lambda::Function")["Environment"]["Variables"]
        return json.dumps(statement["Resource"]), variables

    readable, variables = secrets_and_destination(synth({"tasks_destination": "todoist"})["tasks"])
    assert "TodoistToken" in readable and "AsanaToken" not in readable
    assert variables["TASK_DESTINATION"] == "todoist"
    assert variables["TODOIST_TOKEN_SECRET_ARN"] == {"Ref": "TodoistToken"}
    assert "ASANA_TOKEN_SECRET_ARN" not in variables
    readable, variables = secrets_and_destination(synth({"tasks_destination": "asana"})["tasks"])
    assert "AsanaToken" in readable and "TodoistToken" not in readable
    assert variables["TASK_DESTINATION"] == "asana"
    assert variables["ASANA_TOKEN_SECRET_ARN"] == {"Ref": "AsanaToken"}
    try:
        synth({"tasks_destination": "notion"})
    except Exception as error:
        assert "tasks_destination" in str(error)
    else:
        raise AssertionError("an unknown destination must fail the synth")


def test_state_table(tasks):
    table = only(tasks, "AWS::DynamoDB::Table")
    assert table["TableName"] == "hub-tasks-state"
    assert table["BillingMode"] == "PAY_PER_REQUEST"
    assert table["SSESpecification"] == {"SSEEnabled": True}  # the AWS managed key
    assert table["PointInTimeRecoverySpecification"] == {"PointInTimeRecoveryEnabled": True}
    assert table["DeletionProtectionEnabled"] is True
    assert [key["AttributeName"] for key in table["KeySchema"]] == ["pk", "sk"]


def test_function_role_has_only_the_listed_permissions(tasks):
    statements = function_statements(tasks)
    assert set(statements) == {
        "WriteOwnLogs",
        "ReadTheTwoSecrets",
        "ReadTheMailSecret",
        "StateTable",
        "PutHubMetrics",
        "InvokeGlobalProfile",
        "InvokeModelInThisRegion",
        "InvokeModelGlobally",
    }
    assert statements["ReadTheTwoSecrets"]["Action"] == "secretsmanager:GetSecretValue"
    assert len(statements["ReadTheTwoSecrets"]["Resource"]) == 2
    assert set(statements["StateTable"]["Action"]) == {"dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem"}
    assert "State" in json.dumps(statements["StateTable"]["Resource"])
    assert statements["PutHubMetrics"]["Condition"] == {"StringEquals": {"cloudwatch:namespace": "Hub"}}
    assert set(statements["WriteOwnLogs"]["Action"]) == {"logs:CreateLogStream", "logs:PutLogEvents"}
    # The role of the function has no managed policy, and only this inline policy.
    role = next(r["Properties"] for r in resources(tasks, "AWS::IAM::Role").values() if r["Properties"].get("RoleName") == "hub-tasks")
    assert "ManagedPolicyArns" not in role and "Policies" not in role
    for statement in statements.values():
        if statement["Resource"] == "*":
            assert statement["Sid"] == "PutHubMetrics"


def test_bedrock_permission_is_exactly_the_configured_model(tasks):
    # The configured model has only a global profile.
    statements = function_statements(tasks)
    profile = f"arn:aws:bedrock:eu-central-1:{ACCOUNT}:inference-profile/global.amazon.ergo-1.0"
    assert statements["InvokeGlobalProfile"]["Resource"] == profile
    assert statements["InvokeModelInThisRegion"]["Resource"] == "arn:aws:bedrock:eu-central-1::foundation-model/amazon.ergo-1.0"
    assert statements["InvokeModelGlobally"]["Resource"] == "arn:aws:bedrock:::foundation-model/amazon.ergo-1.0"
    assert statements["InvokeModelGlobally"]["Condition"] == {
        "StringEquals": {"aws:RequestedRegion": "unspecified", "bedrock:InferenceProfileArn": profile}
    }
    bedrock = [s for s in statements.values() if "bedrock" in json.dumps(s["Action"])]
    assert len(bedrock) == 3 and all(s["Action"] == "bedrock:InvokeModel" for s in bedrock)


def test_a_model_change_is_a_context_change():
    template = synth({"tasks_model_id": "eu.amazon.nova-2-lite-v1:0", "tasks_dry_run": "false"})["tasks"]
    variables = only(template, "AWS::Lambda::Function")["Environment"]["Variables"]
    assert variables["MODEL_ID"] == "eu.amazon.nova-2-lite-v1:0" and variables["DRY_RUN"] == "false"
    statements = function_statements(template)
    profile = f"arn:aws:bedrock:eu-central-1:{ACCOUNT}:inference-profile/eu.amazon.nova-2-lite-v1:0"
    assert statements["InvokeGeographicProfile"]["Resource"] == profile
    through = statements["InvokeModelThroughTheProfile"]
    assert through["Resource"] == "arn:aws:bedrock:*::foundation-model/amazon.nova-2-lite-v1:0"
    assert through["Condition"] == {"StringEquals": {"bedrock:InferenceProfileArn": profile}}
    assert "ergo" not in json.dumps(statements)

    template = synth({"tasks_model_id": "amazon.nova-micro-v1:0"})["tasks"]
    statements = function_statements(template)
    assert statements["InvokeModel"]["Resource"] == "arn:aws:bedrock:eu-central-1::foundation-model/amazon.nova-micro-v1:0"


def test_schedule(tasks):
    schedule = only(tasks, "AWS::Scheduler::Schedule")
    assert schedule["ScheduleExpression"] == "cron(0 8-22/2 * * ? *)"
    assert schedule["ScheduleExpressionTimezone"] == "Europe/Berlin"
    assert schedule["FlexibleTimeWindow"] == {"Mode": "OFF"}
    assert schedule["Target"]["RetryPolicy"]["MaximumRetryAttempts"] == 0
    # In dry run the schedule is off.
    assert schedule["State"] == "DISABLED"
    assert "Function" in json.dumps(schedule["Target"]["Arn"])
    # Lambda does not try a failed asynchronous run again either.
    assert only(tasks, "AWS::Lambda::EventInvokeConfig")["MaximumRetryAttempts"] == 0

    template = synth(
        {"tasks_schedule": "cron(0 9 * * ? *)", "tasks_schedule_timezone": "UTC", "tasks_dry_run": "false"}
    )["tasks"]
    schedule = only(template, "AWS::Scheduler::Schedule")
    assert schedule["State"] == "ENABLED"
    alarms = {a["Properties"]["AlarmName"]: a["Properties"] for a in resources(template, "AWS::CloudWatch::Alarm").values()}
    assert alarms["hub-TasksNoSuccess"].get("ActionsEnabled", True) is True
    assert (schedule["ScheduleExpression"], schedule["ScheduleExpressionTimezone"]) == ("cron(0 9 * * ? *)", "UTC")


def test_alarms_notify_the_existing_topic_on_alarm_and_ok(tasks):
    alarms = {a["Properties"]["AlarmName"]: a["Properties"] for a in resources(tasks, "AWS::CloudWatch::Alarm").values()}
    assert set(alarms) == {"hub-TasksErrors", "hub-TasksNoSuccess"}
    tasks.resource_count_is("AWS::SNS::Topic", 0)
    for alarm in alarms.values():
        assert len(alarm["AlarmActions"]) == 1 and alarm["AlarmActions"] == alarm["OKActions"]
        assert "Alerts" in json.dumps(alarm["AlarmActions"])

    errors = alarms["hub-TasksErrors"]
    assert (errors["Namespace"], errors["MetricName"], errors["Statistic"]) == ("AWS/Lambda", "Errors", "Sum")
    assert errors["Period"] == 3600 and errors["EvaluationPeriods"] == 1
    assert errors["ComparisonOperator"] == "GreaterThanThreshold" and errors["Threshold"] == 0

    silent = alarms["hub-TasksNoSuccess"]
    # No notification from this alarm while the function is in dry run and the schedule is off.
    assert silent["ActionsEnabled"] is False and "ActionsEnabled" not in errors
    assert silent["EvaluationPeriods"] == 6 and silent["DatapointsToAlarm"] == 6
    assert silent["ComparisonOperator"] == "LessThanThreshold" and silent["Threshold"] == 1
    assert silent["TreatMissingData"] == "breaching"
    metrics = {m["Id"]: m for m in silent["Metrics"]}
    assert metrics["runs"]["MetricStat"]["Metric"] == {"MetricName": "TasksRunSucceeded", "Namespace": "Hub"}
    assert metrics["runs"]["MetricStat"]["Period"] == 3600
    assert metrics["succeeded"]["Expression"] == "FILL(runs, 0)"
    expression = next(m["Expression"] for m in silent["Metrics"] if m.get("ReturnData") is True)
    assert expression == "IF(HOUR(succeeded) >= 7 AND HOUR(succeeded) < 21, succeeded, 1)"


def test_log_group_keeps_7_days(tasks):
    group = only(tasks, "AWS::Logs::LogGroup")
    assert group["LogGroupName"] == "/aws/lambda/hub-tasks" and group["RetentionInDays"] == 7
    # No other function (for example a log retention helper) and no custom resource.
    tasks.resource_count_is("AWS::Lambda::Function", 1)
    assert not [t for t in tasks.to_json()["Resources"].values() if t["Type"].startswith("Custom::")]


def test_every_resource_has_the_project_tag(tasks):
    taggable = ("AWS::Lambda::Function", "AWS::DynamoDB::Table", "AWS::SecretsManager::Secret", "AWS::CloudWatch::Alarm", "AWS::IAM::Role", "AWS::Logs::LogGroup")
    for resource_type in taggable:
        for resource in resources(tasks, resource_type).values():
            assert {"Key": "Project", "Value": "hub"} in resource["Properties"]["Tags"], resource_type
