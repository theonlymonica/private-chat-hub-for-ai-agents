"""HubInfraStack: network, instance, DNS, ACM ACME, Cognito, monitoring, backups, secrets."""

from __future__ import annotations

from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    SecretValue,
    Stack,
    Tags,
)
from aws_cdk import aws_backup as backup
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_events as events
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_route53 as route53
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subscriptions
from constructs import Construct

from . import config
from .instance_bundle import render_user_data


class HubInfraStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self._network()
        self._gateway_key()
        self._acme()
        self._logs()
        self._instance()
        self._dns()
        self._cognito()
        self._monitoring()
        self._backups()

    # ------------------------------------------------------------------ network

    def _network(self) -> None:
        self.vpc = ec2.Vpc(
            self,
            "Vpc",
            vpc_name="hub",
            ip_addresses=ec2.IpAddresses.cidr(config.VPC_CIDR),
            availability_zones=config.AVAILABILITY_ZONES,
            nat_gateways=0,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="public",
                    subnet_type=ec2.SubnetType.PUBLIC,
                    cidr_mask=24,
                    map_public_ip_on_launch=True,
                )
            ],
            restrict_default_security_group=False,
        )

        self.instance_sg = ec2.SecurityGroup(
            self,
            "InstanceSg",
            vpc=self.vpc,
            security_group_name="hub-instance",
            description="Hub instance: HTTPS only from the AgentCore resource gateway",
            allow_all_outbound=True,
        )
        self.resource_gateway_sg = ec2.SecurityGroup(
            self,
            "ResourceGatewaySg",
            vpc=self.vpc,
            security_group_name="hub-resource-gateway",
            description="AgentCore resource gateway: HTTPS only to the Hub instance",
            allow_all_outbound=False,
        )
        self.instance_sg.add_ingress_rule(
            self.resource_gateway_sg,
            ec2.Port.tcp(443),
            "HTTPS from the AgentCore resource gateway",
        )
        self.resource_gateway_sg.add_egress_rule(
            self.instance_sg,
            ec2.Port.tcp(443),
            "HTTPS to the Hub instance",
        )

        CfnOutput(self, "VpcId", value=self.vpc.vpc_id)
        CfnOutput(
            self,
            "SubnetIds",
            value=",".join(subnet.subnet_id for subnet in self.vpc.public_subnets),
        )
        CfnOutput(
            self,
            "ResourceGatewaySecurityGroupId",
            value=self.resource_gateway_sg.security_group_id,
        )

    # ------------------------------------------------------------------ secrets

    def _gateway_key(self) -> None:
        self.gateway_key = secretsmanager.Secret(
            self,
            "GatewayKey",
            secret_name=config.GATEWAY_KEY_SECRET_NAME,
            description="Key that AgentCore Gateway sends to Caddy in the X-Hub-Key header",
            generate_secret_string=secretsmanager.SecretStringGenerator(
                password_length=48,
                exclude_punctuation=True,
                include_space=False,
            ),
            removal_policy=RemovalPolicy.DESTROY,
        )

    # ------------------------------------------------------------------ ACM ACME

    def _acme(self) -> None:
        self.hosted_zone = route53.HostedZone.from_lookup(
            self,
            "HostedZone",
            domain_name=config.DOMAIN_NAME,
            private_zone=False,
        )

        endpoint = acm.CfnAcmeEndpoint(
            self,
            "AcmeEndpoint",
            authorization_behavior="PRE_APPROVED",
            contact="NOT_REQUIRED",
            certificate_authority=acm.CfnAcmeEndpoint.CertificateAuthorityProperty(
                public_certificate_authority=acm.CfnAcmeEndpoint.PublicCertificateAuthorityProperty(
                    allowed_key_algorithms=["EC_secp384r1"],
                )
            ),
        )

        # CloudFormation does not return the validation CNAME as an attribute, and
        # DescribeAcmeDomainValidation returns it only some seconds after the creation.
        # With HostedZoneId, ACM creates the CNAME in the hosted zone by itself.
        acm.CfnAcmeDomainValidation(
            self,
            "AcmeDomainValidation",
            acme_endpoint_arn=endpoint.attr_acme_endpoint_arn,
            domain_name=config.DOMAIN_NAME,
            prevalidation_options=acm.CfnAcmeDomainValidation.PrevalidationOptionsProperty(
                dns_prevalidation=acm.CfnAcmeDomainValidation.DnsPrevalidationOptionsProperty(
                    domain_scope=acm.CfnAcmeDomainValidation.DomainScopeProperty(
                        exact_domain="ENABLED",
                        subdomains="DISABLED",
                        wildcards="DISABLED",
                    ),
                    hosted_zone_id=self.hosted_zone.hosted_zone_id,
                )
            ),
        )

        acme_role = iam.Role(
            self,
            "AcmeRole",
            role_name="hub-acme",
            description="Role that ACM uses to issue and revoke the Hub certificate through ACME",
            assumed_by=iam.ServicePrincipal(
                "acm-acme.amazonaws.com",
                conditions={"StringLikeIfExists": {"sts:SourceIdentity": "acm-acme-*"}},
            ),
            inline_policies={
                "certificates": iam.PolicyDocument(
                    statements=[
                        iam.PolicyStatement(
                            actions=["acm:RequestCertificate", "acm:RevokeCertificate"],
                            resources=["*"],
                        )
                    ]
                )
            },
        )
        acme_role.assume_role_policy.add_statements(
            iam.PolicyStatement(
                actions=["sts:TagSession", "sts:SetSourceIdentity"],
                principals=[iam.ServicePrincipal("acm-acme.amazonaws.com")],
                conditions={"StringLikeIfExists": {"sts:SourceIdentity": "acm-acme-*"}},
            )
        )

        binding = acm.CfnAcmeExternalAccountBinding(
            self,
            "AcmeExternalAccountBinding",
            acme_endpoint_arn=endpoint.attr_acme_endpoint_arn,
            role_arn=acme_role.role_arn,
        )
        binding.node.add_dependency(acme_role)

        self.acme_directory_url = endpoint.attr_endpoint_url
        self.acme_binding_arn = binding.attr_acme_external_account_binding_arn

        CfnOutput(self, "AcmeDirectoryUrl", value=self.acme_directory_url)
        CfnOutput(self, "AcmeExternalAccountBindingArn", value=self.acme_binding_arn)

    # ------------------------------------------------------------------ logs

    def _logs(self) -> None:
        self.health_log_group = logs.LogGroup(
            self,
            "HealthLogGroup",
            log_group_name=config.HEALTH_LOG_GROUP,
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.caddy_log_group = logs.LogGroup(
            self,
            "CaddyLogGroup",
            log_group_name=config.CADDY_LOG_GROUP,
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )

    # ------------------------------------------------------------------ instance

    def _instance(self) -> None:
        role = iam.Role(
            self,
            "InstanceRole",
            role_name="hub-instance",
            assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name("AmazonSSMManagedInstanceCore")
            ],
        )
        # hub-health.sh and the CloudWatch agent both publish to the namespace Hub.
        role.add_to_policy(
            iam.PolicyStatement(
                sid="PutHubMetrics",
                actions=["cloudwatch:PutMetricData"],
                resources=["*"],
                conditions={"StringEquals": {"cloudwatch:namespace": config.METRIC_NAMESPACE}},
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="WriteHubLogs",
                actions=[
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                    "logs:DescribeLogStreams",
                ],
                resources=[
                    self.health_log_group.log_group_arn,
                    f"{self.health_log_group.log_group_arn}:*",
                    self.caddy_log_group.log_group_arn,
                    f"{self.caddy_log_group.log_group_arn}:*",
                ],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadGatewayKey",
                actions=["secretsmanager:GetSecretValue"],
                resources=[self.gateway_key.secret_arn],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadAcmeBindingCredentials",
                actions=["acm:GetAcmeExternalAccountBindingCredentials"],
                resources=[self.acme_binding_arn],
            )
        )

        user_data = render_user_data(
            {
                "HUB_REGION": self.region,
                "HUB_DOMAIN": config.DOMAIN_NAME,
                "HUB_EMAIL": config.OWNER_EMAIL,
                "HUB_ACME_DIRECTORY": self.acme_directory_url,
                "HUB_EAB_ARN": self.acme_binding_arn,
                "HUB_GATEWAY_KEY_SECRET": config.GATEWAY_KEY_SECRET_NAME,
                "HUB_METRIC_NAMESPACE": config.METRIC_NAMESPACE,
                "HUB_METRIC_HOST": config.METRIC_HOST,
                "HUB_HEALTH_LOG_GROUP": config.HEALTH_LOG_GROUP,
                "HUB_CADDY_LOG_GROUP": config.CADDY_LOG_GROUP,
                "HUB_BEEPER_CLI_SOURCE": config.BEEPER_CLI_SOURCE,
            }
        )

        self.instance = ec2.Instance(
            self,
            "Instance",
            instance_name="hub",
            vpc=self.vpc,
            vpc_subnets=ec2.SubnetSelection(subnets=[self.vpc.public_subnets[0]]),
            private_ip_address=config.INSTANCE_PRIVATE_IP,
            associate_public_ip_address=True,
            instance_type=ec2.InstanceType(config.INSTANCE_TYPE),
            credit_specification=ec2.CpuCredits.STANDARD,
            # The AMI ID is read once and kept in cdk.context.json. A new Ubuntu image must
            # not replace the instance at a later deploy: unattended-upgrades keeps it current.
            machine_image=ec2.MachineImage.from_ssm_parameter(
                config.UBUNTU_AMI_PARAMETER,
                os=ec2.OperatingSystemType.LINUX,
                cached_in_context=True,
            ),
            security_group=self.instance_sg,
            role=role,
            block_devices=[
                ec2.BlockDevice(
                    device_name="/dev/sda1",
                    volume=ec2.BlockDeviceVolume.ebs(
                        config.ROOT_VOLUME_GIB,
                        volume_type=ec2.EbsDeviceVolumeType.GP3,
                        encrypted=True,
                        delete_on_termination=True,
                    ),
                )
            ],
            http_tokens=ec2.HttpTokens.REQUIRED,
            http_put_response_hop_limit=1,
            disable_api_termination=True,
            user_data=ec2.UserData.custom(user_data),
            user_data_causes_replacement=False,
        )
        Tags.of(self.instance).add(config.BACKUP_TAG_KEY, config.BACKUP_TAG_VALUE)

        CfnOutput(self, "InstanceId", value=self.instance.instance_id)

    # ------------------------------------------------------------------ DNS

    def _dns(self) -> None:
        # The record is public but it only reveals a private address.
        route53.ARecord(
            self,
            "ApexRecord",
            zone=self.hosted_zone,
            target=route53.RecordTarget.from_ip_addresses(config.INSTANCE_PRIVATE_IP),
            ttl=Duration.seconds(300),
        )

    # ------------------------------------------------------------------ Cognito

    def _cognito(self) -> None:
        pool = cognito.UserPool(
            self,
            "UserPool",
            user_pool_name="hub-users",
            self_sign_up_enabled=False,
            sign_in_aliases=cognito.SignInAliases(email=True),
            sign_in_case_sensitive=False,
            mfa=cognito.Mfa.REQUIRED,
            mfa_second_factor=cognito.MfaSecondFactor(sms=False, otp=True),
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
            removal_policy=RemovalPolicy.DESTROY,
        )
        cognito.CfnUserPoolUser(
            self,
            "Owner",
            user_pool_id=pool.user_pool_id,
            username=config.OWNER_EMAIL,
            desired_delivery_mediums=["EMAIL"],
            user_attributes=[
                cognito.CfnUserPoolUser.AttributeTypeProperty(
                    name="email", value=config.OWNER_EMAIL
                ),
                cognito.CfnUserPoolUser.AttributeTypeProperty(
                    name="email_verified", value="true"
                ),
            ],
        )
        domain = pool.add_domain(
            "Domain",
            cognito_domain=cognito.CognitoDomainOptions(
                domain_prefix=config.COGNITO_DOMAIN_PREFIX
            ),
        )

        read_scope = cognito.ResourceServerScope(
            scope_name="read", scope_description="Read chats through the Hub gateway"
        )
        resource_server = pool.add_resource_server(
            "ResourceServer",
            identifier=config.PROJECT,
            user_pool_resource_server_name=config.PROJECT,
            scopes=[read_scope],
        )
        scopes = [
            cognito.OAuthScope.OPENID,
            cognito.OAuthScope.EMAIL,
            cognito.OAuthScope.resource_server(resource_server, read_scope),
        ]

        quick_callback_url = (self.node.try_get_context("quick_callback_url") or "").strip()
        callbacks = {"mcp-client": [config.MCP_CLIENT_CALLBACK_URL]}
        if config.QUICK_ENABLED:
            # Until the owner sets quick_callback_url, the URL of the MCP client is a placeholder.
            callbacks["amazon-quick"] = [quick_callback_url or config.MCP_CLIENT_CALLBACK_URL]

        # Public clients have no secret. Only the client that the registration endpoint of
        # HubEdgeStack gives to Amazon Quick is public.
        public_clients: set[str] = set()
        self.quick_callback_urls = (
            [quick_callback_url] if quick_callback_url else list(config.QUICK_CALLBACK_URLS)
        )
        if config.QUICK_ENABLED and config.QUICK_PUBLIC_CLIENT:
            callbacks[config.QUICK_PUBLIC_CLIENT_NAME] = self.quick_callback_urls
            public_clients.add(config.QUICK_PUBLIC_CLIENT_NAME)

        self.client_ids: dict[str, str] = {}
        for name, callback_urls in callbacks.items():
            logical = "".join(part.capitalize() for part in name.split("-"))
            client = pool.add_client(
                f"{logical}Client",
                user_pool_client_name=name,
                generate_secret=name not in public_clients,
                o_auth=cognito.OAuthSettings(
                    flows=cognito.OAuthFlows(authorization_code_grant=True),
                    scopes=scopes,
                    callback_urls=callback_urls,
                ),
                supported_identity_providers=[cognito.UserPoolClientIdentityProvider.COGNITO],
                prevent_user_existence_errors=True,
            )
            if name not in public_clients:
                secretsmanager.Secret(
                    self,
                    f"{logical}ClientSecret",
                    secret_name=f"hub/cognito/{name}",
                    description=f"OAuth client ID and secret of the Cognito app client {name}",
                    secret_object_value={
                        "client_id": SecretValue.unsafe_plain_text(client.user_pool_client_id),
                        # The ClientSecret attribute of CloudFormation, not
                        # client.user_pool_client_secret: that one adds a Lambda function.
                        "client_secret": SecretValue.resource_attribute(
                            client.node.default_child.attr_client_secret
                        ),
                    },
                    removal_policy=RemovalPolicy.DESTROY,
                )
            self.client_ids[name] = client.user_pool_client_id
            CfnOutput(self, f"{logical}ClientId", value=client.user_pool_client_id)

        self.quick_public_client_id = self.client_ids.get(config.QUICK_PUBLIC_CLIENT_NAME)

        # Machine-to-machine client of the hub-tasks Lambda function: client credentials
        # grant only, and only the scope hub/read. It has no callback URL and no user flow.
        tasks_client = pool.add_client(
            "HubTasksClient",
            user_pool_client_name=config.TASKS_CLIENT_NAME,
            generate_secret=True,
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(client_credentials=True),
                scopes=[cognito.OAuthScope.resource_server(resource_server, read_scope)],
            ),
            supported_identity_providers=[cognito.UserPoolClientIdentityProvider.COGNITO],
            prevent_user_existence_errors=True,
        )
        # Without this, Cognito also enables the SRP and custom sign-in flows on the client.
        tasks_client.node.default_child.explicit_auth_flows = ["ALLOW_REFRESH_TOKEN_AUTH"]
        self.tasks_client_secret = secretsmanager.Secret(
            self,
            "HubTasksClientSecret",
            secret_name=f"hub/cognito/{config.TASKS_CLIENT_NAME}",
            description=f"OAuth client ID and secret of the Cognito app client {config.TASKS_CLIENT_NAME}",
            secret_object_value={
                "client_id": SecretValue.unsafe_plain_text(tasks_client.user_pool_client_id),
                "client_secret": SecretValue.resource_attribute(
                    tasks_client.node.default_child.attr_client_secret
                ),
            },
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.client_ids[config.TASKS_CLIENT_NAME] = tasks_client.user_pool_client_id
        self.token_url = f"{domain.base_url()}/oauth2/token"
        CfnOutput(self, "HubTasksClientId", value=tasks_client.user_pool_client_id)

        self.oidc_discovery_url = (
            f"https://cognito-idp.{self.region}.amazonaws.com/"
            f"{pool.user_pool_id}/.well-known/openid-configuration"
        )
        self.read_scope_name = f"{config.PROJECT}/read"

        CfnOutput(self, "UserPoolId", value=pool.user_pool_id)
        CfnOutput(self, "OidcDiscoveryUrl", value=self.oidc_discovery_url)
        CfnOutput(self, "AuthorizationUrl", value=f"{domain.base_url()}/oauth2/authorize")
        CfnOutput(self, "TokenUrl", value=f"{domain.base_url()}/oauth2/token")

    # ------------------------------------------------------------------ monitoring

    def _monitoring(self) -> None:
        topic = sns.Topic(
            self, "Alerts", topic_name=config.ALERTS_TOPIC_NAME, display_name="Hub alerts"
        )
        topic.add_subscription(subscriptions.EmailSubscription(config.OWNER_EMAIL))
        self.alerts_topic = topic
        notify = cw_actions.SnsAction(topic)

        def alarm(alarm_id: str, **kwargs) -> cloudwatch.Alarm:
            created = cloudwatch.Alarm(self, alarm_id, **kwargs)
            created.add_alarm_action(notify)
            created.add_ok_action(notify)
            return created

        hub_dimensions = {"Host": config.METRIC_HOST}
        instance_dimensions = {"InstanceId": self.instance.instance_id}
        five_minutes = Duration.minutes(5)

        for name in ("BeeperProcess", "BeeperApi", "BeeperBridges"):
            alarm(
                f"{name}Alarm",
                alarm_name=f"hub-{name}",
                alarm_description=f"{name} is lower than 1, or hub-health.sh sends no data",
                metric=cloudwatch.Metric(
                    namespace=config.METRIC_NAMESPACE,
                    metric_name=name,
                    dimensions_map=hub_dimensions,
                    statistic="Minimum",
                    period=five_minutes,
                ),
                comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
                threshold=1,
                evaluation_periods=2,
                treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
            )

        for name, metric_name in (("Memory", "mem_used_percent"), ("Disk", "disk_used_percent")):
            alarm(
                f"{name}Alarm",
                alarm_name=f"hub-{name}Used",
                alarm_description=f"{metric_name} is higher than 80 for 15 minutes",
                metric=cloudwatch.Metric(
                    namespace=config.METRIC_NAMESPACE,
                    metric_name=metric_name,
                    dimensions_map=hub_dimensions,
                    statistic="Average",
                    period=five_minutes,
                ),
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
                threshold=80,
                evaluation_periods=3,
            )

        alarm(
            "CpuCreditAlarm",
            alarm_name="hub-CpuCreditBalance",
            alarm_description="CPUCreditBalance is lower than 20 for 30 minutes",
            metric=cloudwatch.Metric(
                namespace="AWS/EC2",
                metric_name="CPUCreditBalance",
                dimensions_map=instance_dimensions,
                statistic="Average",
                period=five_minutes,
            ),
            comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
            threshold=20,
            evaluation_periods=6,
        )

        system_check = alarm(
            "SystemCheckAlarm",
            alarm_name="hub-StatusCheckFailedSystem",
            alarm_description="EC2 system status check failed: the instance is recovered",
            metric=cloudwatch.Metric(
                namespace="AWS/EC2",
                metric_name="StatusCheckFailed_System",
                dimensions_map=instance_dimensions,
                statistic="Maximum",
                period=Duration.minutes(1),
            ),
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            threshold=1,
            evaluation_periods=2,
        )
        system_check.add_alarm_action(cw_actions.Ec2Action(cw_actions.Ec2InstanceAction.RECOVER))

        alarm(
            "InstanceCheckAlarm",
            alarm_name="hub-StatusCheckFailedInstance",
            alarm_description="EC2 instance status check failed",
            metric=cloudwatch.Metric(
                namespace="AWS/EC2",
                metric_name="StatusCheckFailed_Instance",
                dimensions_map=instance_dimensions,
                statistic="Maximum",
                period=Duration.minutes(1),
            ),
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            threshold=1,
            evaluation_periods=2,
        )

        CfnOutput(self, "AlertsTopicArn", value=topic.topic_arn)

    # ------------------------------------------------------------------ backups

    def _backups(self) -> None:
        vault = backup.BackupVault(self, "Vault", backup_vault_name="hub-vault")
        plan = backup.BackupPlan(self, "BackupPlan", backup_plan_name="hub-daily")
        plan.add_rule(
            backup.BackupPlanRule(
                rule_name="daily",
                backup_vault=vault,
                schedule_expression=events.Schedule.cron(minute="0", hour="3"),
                delete_after=Duration.days(7),
            )
        )
        plan.add_selection(
            "ByTag",
            backup_selection_name="hub-daily",
            resources=[
                backup.BackupResource.from_tag(config.BACKUP_TAG_KEY, config.BACKUP_TAG_VALUE)
            ],
        )
