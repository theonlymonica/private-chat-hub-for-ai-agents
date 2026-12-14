import json

from hub import config
from hub.gateway_stack import cedar_read_only_policy

from .conftest import synth
from .test_infra_stack import only

WRITE_TOOLS = [
    "send_message",
    "upload_file",
    "start_chat",
    "edit_message",
    "delete_message",
    "react",
    "archive_chat",
    "set_chat_reminder",
    "clear_chat_reminder",
    "focus_app",
]


def test_cedar_policy_permits_exactly_the_read_only_tools():
    statement = cedar_read_only_policy(
        "arn:aws:bedrock-agentcore:eu-central-1:123456789012:gateway/hub-abc", "hub/read"
    )
    assert statement.count("permit(") == 1
    assert statement.count("AgentCore::Action::") == len(config.READ_ONLY_TOOLS) == 9
    for tool in config.READ_ONLY_TOOLS:
        assert f'AgentCore::Action::"beeper___{tool}"' in statement
    for tool in WRITE_TOOLS:
        assert f'"beeper___{tool}"' not in statement
    assert "resource == AgentCore::Gateway::" in statement
    # A permit without a condition is rejected by AgentCore Policy as overly permissive.
    assert 'principal.getTag("scope") like "*hub/read*"' in statement
    assert statement.rstrip().endswith("};")


def test_gateway_uses_cognito_and_enforces_the_policy(gateway):
    properties = only(gateway, "AWS::BedrockAgentCore::Gateway")
    assert properties["ProtocolType"] == "MCP"
    assert properties["AuthorizerType"] == "CUSTOM_JWT"
    authorizer = properties["AuthorizerConfiguration"]["CustomJWTAuthorizer"]
    # The MCP client of the owner and the hub-tasks function. Amazon Quick is off by default.
    assert len(authorizer["AllowedClients"]) == 2
    assert authorizer["AllowedScopes"] == ["hub/read"]
    assert "openid-configuration" in json.dumps(authorizer["DiscoveryUrl"])
    assert properties["PolicyEngineConfiguration"]["Mode"] == "ENFORCE"


def test_with_amazon_quick_the_gateway_allows_its_two_clients_too(quick_templates):
    properties = only(quick_templates["gateway"], "AWS::BedrockAgentCore::Gateway")
    assert len(properties["AuthorizerConfiguration"]["CustomJWTAuthorizer"]["AllowedClients"]) == 4


def test_target_is_private_and_sends_the_key_header(gateway):
    properties = only(gateway, "AWS::BedrockAgentCore::GatewayTarget")
    assert properties["Name"] == "beeper"
    assert properties["TargetConfiguration"]["Mcp"]["McpServer"]["Endpoint"] == (
        "https://hub.example.com/v0/mcp"
    )
    credentials = properties["CredentialProviderConfigurations"]
    assert len(credentials) == 1 and credentials[0]["CredentialProviderType"] == "API_KEY"
    api_key = credentials[0]["CredentialProvider"]["ApiKeyCredentialProvider"]
    assert api_key["CredentialLocation"] == "HEADER"
    assert api_key["CredentialParameterName"] == "X-Hub-Key"
    assert "CredentialPrefix" not in api_key
    endpoint = properties["PrivateEndpoint"]["ManagedVpcResource"]
    assert endpoint["EndpointIpAddressType"] == "IPV4"
    assert len(endpoint["SubnetIds"]) == 2 and len(endpoint["SecurityGroupIds"]) == 1


def test_api_key_is_a_dynamic_reference(gateway):
    properties = only(gateway, "AWS::BedrockAgentCore::ApiKeyCredentialProvider")
    assert properties["ApiKey"] == "{{resolve:secretsmanager:hub/gateway-key:SecretString:::}}"


def test_policy_is_created_after_the_target(gateway):
    policies = gateway.find_resources("AWS::BedrockAgentCore::Policy")
    assert len(policies) == 1
    policy = next(iter(policies.values()))
    target_id = next(iter(gateway.find_resources("AWS::BedrockAgentCore::GatewayTarget")))
    assert target_id in policy["DependsOn"]
    assert policy["Properties"]["EnforcementMode"] == "ACTIVE"
    statement = json.dumps(policy["Properties"]["Definition"]["Cedar"]["Statement"])
    assert "beeper___search_messages" in statement and "send_message" not in statement


def test_gateway_logs_leave_out_payloads_by_default(gateway):
    delivery = only(gateway, "AWS::Logs::Delivery")
    assert "body" not in delivery["RecordFields"]
    assert "attributes" not in delivery["RecordFields"]
    assert only(gateway, "AWS::Logs::DeliverySource")["LogType"] == "APPLICATION_LOGS"
    with_payloads = synth({"gateway_log_payloads": "true"})["gateway"]
    assert "body" in only(with_payloads, "AWS::Logs::Delivery")["RecordFields"]
