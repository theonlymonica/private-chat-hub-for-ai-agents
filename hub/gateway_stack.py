"""HubGatewayStack: AgentCore Gateway, target, credential provider, Policy, gateway logs.

Deploy this stack after the Beeper configuration of the runbook. AgentCore Gateway reads
the tool list of the MCP server when it creates the target, and the Policy is checked
against that list, so Beeper Server must already answer on /v0/mcp.
"""

from __future__ import annotations

from aws_cdk import CfnOutput, RemovalPolicy, SecretValue, Stack
from aws_cdk import aws_bedrockagentcore as agentcore
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from constructs import Construct

from . import config

CREDENTIAL_PROVIDER_NAME = "hub-gateway-key"

# Fields of the gateway application logs that carry no message content. The field "body"
# holds the request and the response of each MCP operation (tool arguments and results),
# and "attributes" is free-form, so both stay out unless gateway_log_payloads is true.
LOG_FIELDS_WITHOUT_PAYLOADS = [
    "resource_arn",
    "event_timestamp",
    "gateway_id",
    "account_id",
    "request_id",
    "trace_id",
    "span_id",
    "severityText",
    "severityNumber",
]
LOG_FIELDS_WITH_PAYLOADS = LOG_FIELDS_WITHOUT_PAYLOADS + ["body", "attributes"]


def cedar_read_only_policy(gateway_arn: str, scope: str) -> str:
    """One permit for the read-only tools. AgentCore Policy denies everything else.

    The permit has a condition on the OAuth scope of the token. Without a condition,
    the semantic validation of AgentCore Policy rejects the statement as "Overly
    Permissive".
    """
    # The gateway exposes each tool as <target name>___<tool name> (three underscores).
    actions = ",\n".join(
        f'    AgentCore::Action::"{config.GATEWAY_TARGET_NAME}___{tool}"'
        for tool in config.READ_ONLY_TOOLS
    )
    return (
        "permit(\n"
        "  principal is AgentCore::OAuthUser,\n"
        f"  action in [\n{actions}\n  ],\n"
        f'  resource == AgentCore::Gateway::"{gateway_arn}"\n'
        ")\n"
        "when {\n"
        '  principal.hasTag("scope") &&\n'
        f'  principal.getTag("scope") like "*{scope}*"\n'
        "};"
    )


class HubGatewayStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        vpc: ec2.IVpc,
        resource_gateway_sg: ec2.ISecurityGroup,
        oidc_discovery_url: str,
        allowed_client_ids: list[str],
        allowed_scope: str,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        arn_prefix = f"arn:{self.partition}:bedrock-agentcore:{self.region}:{self.account}"
        gateway_arn_pattern = f"{arn_prefix}:gateway/{config.GATEWAY_NAME}-*"
        workload_identity_arns = [
            f"{arn_prefix}:workload-identity-directory/default",
            f"{arn_prefix}:workload-identity-directory/default/workload-identity/{config.GATEWAY_NAME}-*",
        ]

        # ---------------------------------------------------- credential provider
        # The API key value is a dynamic reference: CloudFormation reads hub/gateway-key
        # at deploy time, and the value is not in the template.
        provider = agentcore.CfnApiKeyCredentialProvider(
            self,
            "GatewayKeyProvider",
            name=CREDENTIAL_PROVIDER_NAME,
            api_key=SecretValue.secrets_manager(config.GATEWAY_KEY_SECRET_NAME).unsafe_unwrap(),
        )

        # ---------------------------------------------------- policy engine
        engine = agentcore.CfnPolicyEngine(
            self,
            "PolicyEngine",
            name="hub_policy_engine",
            description="Read-only access to the Beeper tools",
        )

        # ---------------------------------------------------- gateway role
        role = iam.Role(
            self,
            "GatewayRole",
            role_name="hub-gateway",
            assumed_by=iam.ServicePrincipal(
                "bedrock-agentcore.amazonaws.com",
                conditions={
                    "StringEquals": {"aws:SourceAccount": self.account},
                    "ArnLike": {"aws:SourceArn": gateway_arn_pattern},
                },
            ),
        )
        gateway_policy = iam.Policy(
            self,
            "GatewayRolePolicy",
            roles=[role],
            statements=[
                iam.PolicyStatement(
                    sid="PolicyEngineConfiguration",
                    actions=["bedrock-agentcore:GetPolicyEngine"],
                    resources=[engine.attr_policy_engine_arn],
                ),
                iam.PolicyStatement(
                    sid="PolicyEngineAuthorization",
                    actions=[
                        "bedrock-agentcore:AuthorizeAction",
                        "bedrock-agentcore:PartiallyAuthorizeActions",
                    ],
                    resources=[engine.attr_policy_engine_arn, gateway_arn_pattern],
                ),
                iam.PolicyStatement(
                    sid="GetWorkloadAccessToken",
                    actions=["bedrock-agentcore:GetWorkloadAccessToken"],
                    resources=workload_identity_arns,
                ),
                iam.PolicyStatement(
                    sid="GetResourceApiKey",
                    actions=["bedrock-agentcore:GetResourceApiKey"],
                    resources=[
                        *workload_identity_arns,
                        f"{arn_prefix}:token-vault/default",
                        provider.attr_credential_provider_arn,
                    ],
                ),
                iam.PolicyStatement(
                    sid="GetApiKeySecret",
                    actions=["secretsmanager:GetSecretValue"],
                    resources=[
                        f"arn:{self.partition}:secretsmanager:{self.region}:{self.account}:secret:"
                        f"bedrock-agentcore-identity!default/apikey/{CREDENTIAL_PROVIDER_NAME}-*"
                    ],
                ),
            ],
        )

        # ---------------------------------------------------- gateway
        gateway = agentcore.CfnGateway(
            self,
            "Gateway",
            name=config.GATEWAY_NAME,
            description="Read-only access to personal chats through Beeper Server",
            protocol_type="MCP",
            role_arn=role.role_arn,
            authorizer_type="CUSTOM_JWT",
            authorizer_configuration=agentcore.CfnGateway.AuthorizerConfigurationProperty(
                custom_jwt_authorizer=agentcore.CfnGateway.CustomJWTAuthorizerConfigurationProperty(
                    discovery_url=oidc_discovery_url,
                    # Cognito access tokens carry client_id, not aud.
                    allowed_clients=allowed_client_ids,
                    allowed_scopes=[allowed_scope],
                )
            ),
            policy_engine_configuration=agentcore.CfnGateway.GatewayPolicyEngineConfigurationProperty(
                arn=engine.attr_policy_engine_arn,
                mode="ENFORCE",
            ),
        )
        gateway.node.add_dependency(gateway_policy)

        # ---------------------------------------------------- target
        target = agentcore.CfnGatewayTarget(
            self,
            "BeeperTarget",
            name=config.GATEWAY_TARGET_NAME,
            description="MCP server of Beeper Server, behind Caddy on the Hub instance",
            gateway_identifier=gateway.attr_gateway_identifier,
            target_configuration=agentcore.CfnGatewayTarget.TargetConfigurationProperty(
                mcp=agentcore.CfnGatewayTarget.McpTargetConfigurationProperty(
                    mcp_server=agentcore.CfnGatewayTarget.McpServerTargetConfigurationProperty(
                        endpoint=f"https://{config.DOMAIN_NAME}{config.MCP_PATH}",
                    )
                )
            ),
            credential_provider_configurations=[
                agentcore.CfnGatewayTarget.CredentialProviderConfigurationProperty(
                    credential_provider_type="API_KEY",
                    credential_provider=agentcore.CfnGatewayTarget.CredentialProviderProperty(
                        api_key_credential_provider=agentcore.CfnGatewayTarget.ApiKeyCredentialProviderProperty(
                            provider_arn=provider.attr_credential_provider_arn,
                            credential_location="HEADER",
                            credential_parameter_name=config.GATEWAY_KEY_HEADER,
                            # No credential_prefix: the header carries the key alone.
                        )
                    ),
                )
            ],
            private_endpoint=agentcore.CfnGatewayTarget.PrivateEndpointProperty(
                managed_vpc_resource=agentcore.CfnGatewayTarget.ManagedVpcResourceProperty(
                    vpc_identifier=vpc.vpc_id,
                    subnet_ids=[subnet.subnet_id for subnet in vpc.public_subnets],
                    security_group_ids=[resource_gateway_sg.security_group_id],
                    endpoint_ip_address_type="IPV4",
                )
            ),
        )

        # ---------------------------------------------------- policy
        # The policy is checked against the tools of the gateway, so it comes after the target.
        policy = agentcore.CfnPolicy(
            self,
            "ReadOnlyPolicy",
            name="hub_read_only",
            description="Permits the read-only Beeper tools. Every other tool is denied by default.",
            policy_engine_id=engine.attr_policy_engine_id,
            definition=agentcore.CfnPolicy.PolicyDefinitionProperty(
                cedar=agentcore.CfnPolicy.CedarPolicyProperty(
                    statement=cedar_read_only_policy(gateway.attr_gateway_arn, allowed_scope)
                )
            ),
            validation_mode="FAIL_ON_ANY_FINDINGS",
            enforcement_mode="ACTIVE",
        )
        policy.node.add_dependency(target)

        # ---------------------------------------------------- logs
        log_payloads = str(self.node.try_get_context("gateway_log_payloads")).lower() == "true"
        log_group = logs.LogGroup(
            self,
            "GatewayLogGroup",
            log_group_name=f"/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/{config.GATEWAY_NAME}",
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        source = logs.CfnDeliverySource(
            self,
            "GatewayLogSource",
            name="hub-gateway-application-logs",
            log_type="APPLICATION_LOGS",
            resource_arn=gateway.attr_gateway_arn,
        )
        destination = logs.CfnDeliveryDestination(
            self,
            "GatewayLogDestination",
            name="hub-gateway-application-logs",
            delivery_destination_type="CWL",
            destination_resource_arn=log_group.log_group_arn,
        )
        delivery = logs.CfnDelivery(
            self,
            "GatewayLogDelivery",
            delivery_source_name=source.name,
            delivery_destination_arn=destination.attr_arn,
            record_fields=LOG_FIELDS_WITH_PAYLOADS if log_payloads else LOG_FIELDS_WITHOUT_PAYLOADS,
        )
        delivery.node.add_dependency(source)

        self.gateway_host = (
            f"{gateway.attr_gateway_identifier}.gateway.bedrock-agentcore.{self.region}.amazonaws.com"
        )
        self.gateway_url = gateway.attr_gateway_url
        CfnOutput(self, "GatewayMcpUrl", value=gateway.attr_gateway_url)
        CfnOutput(self, "GatewayId", value=gateway.attr_gateway_identifier)
