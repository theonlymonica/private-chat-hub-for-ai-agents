import json

from aws_cdk.assertions import Match, Template

from hub import config

from .conftest import synth


def resources(template: Template, resource_type: str) -> dict:
    return template.find_resources(resource_type)


def only(template: Template, resource_type: str) -> dict:
    found = resources(template, resource_type)
    assert len(found) == 1, f"expected one {resource_type}, found {len(found)}"
    return next(iter(found.values()))["Properties"]


# ---------------------------------------------------------------- network


def test_network_has_two_public_subnets_and_no_nat(infra):
    infra.has_resource_properties("AWS::EC2::VPC", {"CidrBlock": "10.40.0.0/16"})
    subnets = resources(infra, "AWS::EC2::Subnet")
    assert sorted(s["Properties"]["CidrBlock"] for s in subnets.values()) == [
        "10.40.0.0/24",
        "10.40.1.0/24",
    ]
    assert {s["Properties"]["AvailabilityZone"] for s in subnets.values()} == set(
        config.AVAILABILITY_ZONES
    )
    infra.resource_count_is("AWS::EC2::NatGateway", 0)
    infra.resource_count_is("AWS::EC2::InternetGateway", 1)


def test_no_inbound_rule_from_the_internet(infra):
    for group in resources(infra, "AWS::EC2::SecurityGroup").values():
        assert "SecurityGroupIngress" not in group["Properties"]
    ingress = resources(infra, "AWS::EC2::SecurityGroupIngress")
    assert len(ingress) == 1
    rule = next(iter(ingress.values()))["Properties"]
    assert (rule["IpProtocol"], rule["FromPort"], rule["ToPort"]) == ("tcp", 443, 443)
    assert "SourceSecurityGroupId" in rule
    assert "CidrIp" not in rule and "CidrIpv6" not in rule
    assert "22" not in json.dumps(ingress)


def test_resource_gateway_group_only_reaches_the_instance_on_443(infra):
    egress = resources(infra, "AWS::EC2::SecurityGroupEgress")
    assert len(egress) == 1
    rule = next(iter(egress.values()))["Properties"]
    assert (rule["IpProtocol"], rule["FromPort"], rule["ToPort"]) == ("tcp", 443, 443)
    assert "DestinationSecurityGroupId" in rule


# ---------------------------------------------------------------- instance


def test_instance_matches_the_design(infra):
    instance = only(infra, "AWS::EC2::Instance")
    assert instance["InstanceType"] == "t4g.small"
    assert instance["CreditSpecification"] == {"CPUCredits": "standard"}
    assert instance["DisableApiTermination"] is True
    assert "KeyName" not in instance
    assert instance["MetadataOptions"] == {"HttpPutResponseHopLimit": 1, "HttpTokens": "required"}
    interface = instance["NetworkInterfaces"][0]
    assert interface["PrivateIpAddress"] == "10.40.0.10"
    assert interface["AssociatePublicIpAddress"] is True
    assert instance["BlockDeviceMappings"] == [
        {
            "DeviceName": "/dev/sda1",
            "Ebs": {
                "DeleteOnTermination": True,
                "Encrypted": True,
                "VolumeSize": 20,
                "VolumeType": "gp3",
            },
        }
    ]
    tags = {tag["Key"]: tag["Value"] for tag in instance["Tags"]}
    assert tags["Backup"] == "hub-daily"
    assert tags["Project"] == "hub"


def test_user_data_fits_and_holds_no_secret(infra):
    user_data = only(infra, "AWS::EC2::Instance")["UserData"]["Fn::Base64"]["Fn::Join"][1]
    literal = "".join(part for part in user_data if isinstance(part, str))
    tokens = [part for part in user_data if not isinstance(part, str)]
    assert len(literal.encode()) + 200 * len(tokens) < 16 * 1024
    assert "HUB_EAB_ARN=" in literal and "HUB_ACME_DIRECTORY=" in literal
    for word in ("MacKey", "accessToken=", "recovery"):
        assert word not in literal


def test_instance_role_has_only_the_project_permissions(infra):
    policies = resources(infra, "AWS::IAM::Policy")
    statements = [
        statement
        for policy in policies.values()
        if "InstanceRole" in json.dumps(policy["Properties"]["Roles"])
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]
    ]
    by_sid = {statement["Sid"]: statement for statement in statements}
    assert set(by_sid) == {
        "PutHubMetrics",
        "WriteHubLogs",
        "ReadGatewayKey",
        "ReadAcmeBindingCredentials",
    }
    assert by_sid["PutHubMetrics"]["Condition"] == {"StringEquals": {"cloudwatch:namespace": "Hub"}}
    assert by_sid["ReadGatewayKey"]["Action"] == "secretsmanager:GetSecretValue"
    assert by_sid["ReadGatewayKey"]["Resource"] != "*"
    assert by_sid["ReadAcmeBindingCredentials"]["Action"] == "acm:GetAcmeExternalAccountBindingCredentials"
    assert by_sid["ReadAcmeBindingCredentials"]["Resource"] != "*"


# ---------------------------------------------------------------- DNS and certificate


def test_dns_record_points_to_the_private_address(infra):
    record = only(infra, "AWS::Route53::RecordSet")
    assert record["Name"] == "hub.example.com."
    assert (record["Type"], record["TTL"], record["ResourceRecords"]) == ("A", "300", ["10.40.0.10"])
    infra.resource_count_is("AWS::Route53::HostedZone", 0)


def test_acme_validation_covers_the_exact_domain_only(infra):
    validation = only(infra, "AWS::CertificateManager::AcmeDomainValidation")
    assert validation["DomainName"] == "hub.example.com"
    assert validation["PrevalidationOptions"]["DnsPrevalidation"]["DomainScope"] == {
        "ExactDomain": "ENABLED",
        "Subdomains": "DISABLED",
        "Wildcards": "DISABLED",
    }
    binding = only(infra, "AWS::CertificateManager::AcmeExternalAccountBinding")
    assert "Expiration" not in binding


def test_acme_role_trusts_only_the_acme_service(infra):
    role = next(
        r["Properties"]
        for r in resources(infra, "AWS::IAM::Role").values()
        if r["Properties"].get("RoleName") == "hub-acme"
    )
    trust = role["AssumeRolePolicyDocument"]["Statement"]
    actions = set()
    for statement in trust:
        assert statement["Principal"] == {"Service": "acm-acme.amazonaws.com"}
        assert statement["Condition"] == {"StringLikeIfExists": {"sts:SourceIdentity": "acm-acme-*"}}
        listed = statement["Action"]
        actions.update([listed] if isinstance(listed, str) else listed)
    assert actions == {"sts:AssumeRole", "sts:TagSession", "sts:SetSourceIdentity"}
    allowed = role["Policies"][0]["PolicyDocument"]["Statement"]
    assert len(allowed) == 1
    assert allowed[0]["Action"] == ["acm:RequestCertificate", "acm:RevokeCertificate"]


# ---------------------------------------------------------------- Cognito


def test_user_pool_requires_totp_and_has_no_self_sign_up(infra):
    pool = only(infra, "AWS::Cognito::UserPool")
    assert pool["UserPoolName"] == "hub-users"
    assert pool["AdminCreateUserConfig"]["AllowAdminCreateUserOnly"] is True
    assert pool["MfaConfiguration"] == "ON"
    assert pool["EnabledMfas"] == ["SOFTWARE_TOKEN_MFA"]
    assert pool["UsernameAttributes"] == ["email"]
    assert only(infra, "AWS::Cognito::UserPoolUser")["Username"] == config.OWNER_EMAIL
    assert only(infra, "AWS::Cognito::UserPoolDomain")["Domain"] == "hub-example"


def test_amazon_quick_is_off_by_default(templates, infra):
    assert config.QUICK_ENABLED is False
    assert "edge" not in templates
    clients = [c["Properties"]["ClientName"] for c in resources(infra, "AWS::Cognito::UserPoolClient").values()]
    assert sorted(clients) == ["hub-tasks", "mcp-client"]
    # No public client is left: every app client has a secret.
    for client in resources(infra, "AWS::Cognito::UserPoolClient").values():
        assert client["Properties"]["GenerateSecret"] is True
    assert "quick" not in json.dumps(infra.to_json()).lower()


def test_app_clients(quick_infra, infra):
    clients = {
        c["Properties"]["ClientName"]: c["Properties"]
        for c in resources(quick_infra, "AWS::Cognito::UserPoolClient").values()
    }
    assert set(clients) == {"mcp-client", "amazon-quick", "amazon-quick-public", "hub-tasks"}
    # The two clients that stay are the same with and without Amazon Quick.
    without = {
        c["Properties"]["ClientName"]: c["Properties"]
        for c in resources(infra, "AWS::Cognito::UserPoolClient").values()
    }
    assert without == {name: clients[name] for name in ("mcp-client", "hub-tasks")}
    tasks = clients.pop("hub-tasks")
    for name, client in clients.items():
        # Only the client for connectors created from the Quick chat is public.
        assert client["GenerateSecret"] is (name != "amazon-quick-public")
        assert client["AllowedOAuthFlows"] == ["code"]
        scopes = client["AllowedOAuthScopes"]
        assert len(scopes) == 3 and "openid" in scopes and "email" in scopes
        assert "/read" in json.dumps(scopes)
    assert clients["mcp-client"]["CallbackURLs"] == [config.MCP_CLIENT_CALLBACK_URL]
    # Without quick_callback_url, the URL of the MCP client is the placeholder.
    assert clients["amazon-quick"]["CallbackURLs"] == [config.MCP_CLIENT_CALLBACK_URL]
    # The client of the Lambda function has no user flow: a secret, the client credentials
    # grant, the read scope alone, no callback and no sign-in with a password.
    assert tasks["GenerateSecret"] is True
    assert tasks["AllowedOAuthFlows"] == ["client_credentials"]
    assert len(tasks["AllowedOAuthScopes"]) == 1 and "/read" in json.dumps(tasks["AllowedOAuthScopes"])
    assert "CallbackURLs" not in tasks
    assert tasks["ExplicitAuthFlows"] == ["ALLOW_REFRESH_TOKEN_AUTH"]


def test_quick_callback_url_comes_from_the_context():
    url = "https://eu-central-1.quicksight.aws.amazon.com/sn/oauthcallback"
    template = synth({"quick_callback_url": url}, quick=True)["infra"]
    clients = {
        c["Properties"]["ClientName"]: c["Properties"]
        for c in resources(template, "AWS::Cognito::UserPoolClient").values()
    }
    assert clients["amazon-quick"]["CallbackURLs"] == [url]
    assert clients["mcp-client"]["CallbackURLs"] == [config.MCP_CLIENT_CALLBACK_URL]
    # One known URL replaces the list of regions on the public client.
    assert clients["amazon-quick-public"]["CallbackURLs"] == [url]


def test_secrets(infra):
    names = {s["Properties"]["Name"] for s in resources(infra, "AWS::SecretsManager::Secret").values()}
    assert names == {
        "hub/gateway-key",
        "hub/cognito/mcp-client",
        "hub/cognito/hub-tasks",
    }
    infra.has_resource_properties(
        "AWS::SecretsManager::Secret",
        {
            "Name": "hub/gateway-key",
            "GenerateSecretString": {"PasswordLength": 48, "ExcludePunctuation": True},
        },
    )


def test_no_secret_in_outputs(infra, gateway, tasks):
    for template in (infra, gateway, tasks):
        resource_types = {
            name: resource["Type"] for name, resource in template.to_json()["Resources"].items()
        }
        for name, output in template.to_json().get("Outputs", {}).items():
            text = json.dumps(output)
            # No attribute of a resource that is a secret value, and no dynamic reference.
            assert '"ClientSecret"]' not in text, name
            assert "secretsmanager" not in text, name
            assert "MacKey" not in text, name
            if "ClientSecret" in text:
                # The ARN of a Secrets Manager secret, for HubTasksStack. Not its value.
                assert output["Value"].keys() == {"Ref"}, name
                assert resource_types[output["Value"]["Ref"]] == "AWS::SecretsManager::Secret", name


# ---------------------------------------------------------------- monitoring, logs, backups


def test_alarms_notify_on_alarm_and_ok(infra):
    alarms = {
        a["Properties"]["AlarmName"]: a["Properties"]
        for a in resources(infra, "AWS::CloudWatch::Alarm").values()
    }
    assert set(alarms) == {
        "hub-BeeperProcess",
        "hub-BeeperApi",
        "hub-BeeperBridges",
        "hub-MemoryUsed",
        "hub-DiskUsed",
        "hub-CpuCreditBalance",
        "hub-StatusCheckFailedSystem",
        "hub-StatusCheckFailedInstance",
    }
    for name, alarm in alarms.items():
        assert len(alarm["OKActions"]) == 1, name
        assert len(alarm["AlarmActions"]) >= 1, name
    for name in ("hub-BeeperProcess", "hub-BeeperApi", "hub-BeeperBridges"):
        alarm = alarms[name]
        assert alarm["Namespace"] == "Hub"
        assert alarm["Dimensions"] == [{"Name": "Host", "Value": "hub"}]
        assert (alarm["Period"], alarm["EvaluationPeriods"], alarm["Threshold"]) == (300, 2, 1)
        assert alarm["ComparisonOperator"] == "LessThanThreshold"
        assert alarm["TreatMissingData"] == "breaching"
    for name in ("hub-MemoryUsed", "hub-DiskUsed"):
        alarm = alarms[name]
        assert alarm["Period"] * alarm["EvaluationPeriods"] == 900 and alarm["Threshold"] == 80
    credit = alarms["hub-CpuCreditBalance"]
    assert credit["Period"] * credit["EvaluationPeriods"] == 1800 and credit["Threshold"] == 20
    system = alarms["hub-StatusCheckFailedSystem"]
    assert len(system["AlarmActions"]) == 2
    assert "ec2:recover" in json.dumps(system["AlarmActions"])


def test_alert_topic(infra):
    assert only(infra, "AWS::SNS::Topic")["TopicName"] == "hub-alerts"
    subscription = only(infra, "AWS::SNS::Subscription")
    assert (subscription["Protocol"], subscription["Endpoint"]) == ("email", config.OWNER_EMAIL)


def test_every_log_group_keeps_7_days_and_nothing_creates_others(infra, gateway):
    for template in (infra, gateway):
        for group in resources(template, "AWS::Logs::LogGroup").values():
            assert group["Properties"]["RetentionInDays"] == 7
        # A Lambda function would create a log group without retention.
        template.resource_count_is("AWS::Lambda::Function", 0)


def test_backups(infra):
    assert only(infra, "AWS::Backup::BackupVault")["BackupVaultName"] == "hub-vault"
    rule = only(infra, "AWS::Backup::BackupPlan")["BackupPlan"]["BackupPlanRule"][0]
    assert rule["ScheduleExpression"] == "cron(0 3 * * ? *)"
    assert rule["Lifecycle"] == {"DeleteAfterDays": 7}
    selection = only(infra, "AWS::Backup::BackupSelection")["BackupSelection"]
    assert selection["ListOfTags"] == [
        {"ConditionKey": "Backup", "ConditionType": "STRINGEQUALS", "ConditionValue": "hub-daily"}
    ]


def test_quick_public_client_returns_only_to_quick(quick_infra):
    infra = quick_infra
    clients = {
        c["Properties"]["ClientName"]: c["Properties"]
        for c in infra.find_resources("AWS::Cognito::UserPoolClient").values()
    }
    public = clients["amazon-quick-public"]
    # Exactly the callback that Quick sends. No list of guesses and no wildcard.
    assert public["CallbackURLs"] == ["https://quick.aws.com/sn/oauthcallback"]
    assert public["CallbackURLs"] == config.QUICK_CALLBACK_URLS
    assert public["AllowedOAuthFlows"] == ["code"]
    assert public["SupportedIdentityProviders"] == ["COGNITO"]
    # No secret in Secrets Manager for a client that has none.
    names = [s["Properties"].get("Name") for s in infra.find_resources("AWS::SecretsManager::Secret").values()]
    assert "hub/cognito/amazon-quick-public" not in names
    # No open door in Cognito itself: no CIMD policy, and no dynamic client registration.
    assert not infra.find_resources("AWS::Cognito::CIMDPolicy")
    pool = next(iter(infra.find_resources("AWS::Cognito::UserPool").values()))["Properties"]
    assert "DcrConfiguration" not in pool
