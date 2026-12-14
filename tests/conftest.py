"""Synthesizes the stacks once, without AWS credentials (lookups come from the context)."""

import json
from pathlib import Path

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

from hub import config
from hub.edge_stack import HubEdgeStack
from hub.gateway_stack import HubGatewayStack
from hub.infra_stack import HubInfraStack
from hub.tasks_stack import HubTasksStack

ACCOUNT = "123456789012"
LOOKUPS = {
    f"hosted-zone:account={ACCOUNT}:domainName={config.DOMAIN_NAME}:privateZone=false:region={config.REGION}": {
        "Id": "/hostedzone/Z0000000TEST",
        "Name": f"{config.DOMAIN_NAME}.",
    },
    f"ssm:account={ACCOUNT}:parameterName={config.UBUNTU_AMI_PARAMETER}:region={config.REGION}": "ami-0123456789abcdef0",
    f"availability-zones:account={ACCOUNT}:region={config.REGION}": [
        "eu-central-1a",
        "eu-central-1b",
        "eu-central-1c",
    ],
}


def synth(extra_context: dict | None = None, quick: bool = False) -> dict[str, Template]:
    """The templates of the project. quick=True is the project with Amazon Quick switched
    on (config.QUICK_ENABLED), which is off in the deployed project."""
    before = config.QUICK_ENABLED
    config.QUICK_ENABLED = quick
    try:
        return _synth(extra_context)
    finally:
        config.QUICK_ENABLED = before


def _synth(extra_context: dict | None = None) -> dict[str, Template]:
    project_flags = json.loads((Path(__file__).parent.parent / "cdk.json").read_text())["context"]
    # No bundling in the tests: the Lambda asset is the source folder as it is.
    # The test templates are in dry run, whatever cdk.json says at the moment. A test of
    # the live mode sets tasks_dry_run to "false".
    context = {
        **project_flags,
        **LOOKUPS,
        "aws:cdk:bundling-stacks": [],
        "tasks_dry_run": "true",
        **(extra_context or {}),
    }
    app = cdk.App(context=context)
    env = cdk.Environment(account=ACCOUNT, region=config.REGION)
    infra = HubInfraStack(app, "HubInfraStack", env=env)
    gateway = HubGatewayStack(
        app,
        "HubGatewayStack",
        env=env,
        vpc=infra.vpc,
        resource_gateway_sg=infra.resource_gateway_sg,
        oidc_discovery_url=infra.oidc_discovery_url,
        allowed_client_ids=list(infra.client_ids.values()),
        allowed_scope=infra.read_scope_name,
    )
    edge = None
    # As in app.py.
    if config.QUICK_ENABLED and config.QUICK_PUBLIC_CLIENT:
        edge = HubEdgeStack(
            app,
            "HubEdgeStack",
            env=cdk.Environment(account=ACCOUNT, region=config.EDGE_REGION),
            cross_region_references=True,
            hosted_zone=infra.hosted_zone,
            gateway_host=gateway.gateway_host,
            allowed_scope=infra.read_scope_name,
            quick_client_id=infra.quick_public_client_id,
            quick_callback_urls=infra.quick_callback_urls,
        )
    tasks = HubTasksStack(
        app,
        "HubTasksStack",
        env=env,
        gateway_url=gateway.gateway_url,
        token_url=infra.token_url,
        client_secret=infra.tasks_client_secret,
        alerts_topic=infra.alerts_topic,
    )
    cdk.Tags.of(app).add("Project", config.PROJECT)
    templates = {
        "tasks": Template.from_stack(tasks),
        "infra": Template.from_stack(infra),
        "gateway": Template.from_stack(gateway),
    }
    if edge is not None:
        templates["edge"] = Template.from_stack(edge)
    return templates


@pytest.fixture(scope="session")
def templates() -> dict[str, Template]:
    return synth()


@pytest.fixture(scope="session")
def infra(templates) -> Template:
    return templates["infra"]


@pytest.fixture(scope="session")
def gateway(templates) -> Template:
    return templates["gateway"]


@pytest.fixture(scope="session")
def quick_templates() -> dict[str, Template]:
    """The project with Amazon Quick switched on: the code that is kept but not deployed."""
    return synth(quick=True)


@pytest.fixture(scope="session")
def quick_infra(quick_templates) -> Template:
    return quick_templates["infra"]


@pytest.fixture(scope="session")
def edge(quick_templates) -> Template:
    return quick_templates["edge"]


@pytest.fixture(scope="session")
def tasks(templates) -> Template:
    return templates["tasks"]
