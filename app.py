#!/usr/bin/env python3
"""Hub: read-only agent access to personal chats. See README.md."""

import os

import aws_cdk as cdk

from hub import config
from hub.edge_stack import HubEdgeStack
from hub.gateway_stack import HubGatewayStack
from hub.infra_stack import HubInfraStack
from hub.tasks_stack import HubTasksStack

app = cdk.App()
env = cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region=config.REGION)

infra = HubInfraStack(
    app,
    "HubInfraStack",
    env=env,
    description="Hub: network, instance, DNS, certificate, Cognito, monitoring, backups",
)
gateway = HubGatewayStack(
    app,
    "HubGatewayStack",
    env=env,
    description="Hub: AgentCore Gateway with a read-only policy in front of Beeper Server",
    vpc=infra.vpc,
    resource_gateway_sg=infra.resource_gateway_sg,
    oidc_discovery_url=infra.oidc_discovery_url,
    allowed_client_ids=list(infra.client_ids.values()),
    allowed_scope=infra.read_scope_name,
)
if config.QUICK_ENABLED and config.QUICK_PUBLIC_CLIENT:
    HubEdgeStack(
        app,
        "HubEdgeStack",
        env=cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region=config.EDGE_REGION),
        description="Hub: custom domain in front of the gateway, with OAuth metadata for Amazon Quick",
        cross_region_references=True,
        hosted_zone=infra.hosted_zone,
        gateway_host=gateway.gateway_host,
        allowed_scope=infra.read_scope_name,
        quick_client_id=infra.quick_public_client_id,
        quick_callback_urls=infra.quick_callback_urls,
    )
HubTasksStack(
    app,
    "HubTasksStack",
    env=env,
    description="Hub: scheduled function that turns chat commitments into Todoist tasks",
    gateway_url=gateway.gateway_url,
    token_url=infra.token_url,
    client_secret=infra.tasks_client_secret,
    alerts_topic=infra.alerts_topic,
)

cdk.Tags.of(app).add("Project", config.PROJECT)
app.synth()
