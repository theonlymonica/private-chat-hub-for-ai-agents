"""HubEdgeStack: the custom domain in front of the gateway, for Amazon Quick."""

import json

from hub import config
from hub.edge_stack import (
    authorization_server_metadata,
    challenge,
    protected_resource_metadata,
    registration_response,
    viewer_request_code,
)

ORIGIN = f"https://{config.EDGE_DOMAIN_NAME}"
CODE = viewer_request_code("hub/read", "client123", config.QUICK_CALLBACK_URLS)


def resources(template, type_name):
    return template.find_resources(type_name)


def only(template, type_name):
    found = resources(template, type_name)
    assert len(found) == 1, f"{type_name}: {len(found)}"
    return next(iter(found.values()))["Properties"]


def test_stack_is_in_the_region_of_cloudfront_certificates():
    assert config.EDGE_REGION == "us-east-1"
    assert config.EDGE_DOMAIN_NAME.endswith("." + config.DOMAIN_NAME)


def test_distribution_is_https_only_and_caches_nothing(edge):
    dist = only(edge, "AWS::CloudFront::Distribution")["DistributionConfig"]
    assert dist["Aliases"] == [config.EDGE_DOMAIN_NAME]
    assert dist["ViewerCertificate"]["MinimumProtocolVersion"] == "TLSv1.2_2021"
    behavior = dist["DefaultCacheBehavior"]
    assert behavior["ViewerProtocolPolicy"] == "https-only"
    # Managed policy CachingDisabled: an answer for one token never goes to another request.
    assert behavior["CachePolicyId"] == "4135ea2d-6df8-44a3-9df3-4b5a84be39ad"
    assert "CacheBehaviors" not in dist
    assert len(dist["Origins"]) == 1
    origin = dist["Origins"][0]
    assert origin["CustomOriginConfig"]["OriginProtocolPolicy"] == "https-only"
    assert origin["CustomOriginConfig"]["OriginSSLProtocols"] == ["TLSv1.2"]
    assert "gateway.bedrock-agentcore" in json.dumps(origin["DomainName"])
    events = sorted(a["EventType"] for a in behavior["FunctionAssociations"])
    # CloudFront runs no viewer-response function when the origin answers 400 or more.
    assert events == ["viewer-request"]
    assert "WebACLId" not in dist and "Logging" not in dist


def test_certificate_and_alias_records_use_the_existing_zone(edge):
    certificate = only(edge, "AWS::CertificateManager::Certificate")
    assert certificate["DomainName"] == config.EDGE_DOMAIN_NAME
    assert certificate["ValidationMethod"] == "DNS"
    assert not resources(edge, "AWS::Route53::HostedZone")
    records = resources(edge, "AWS::Route53::RecordSet").values()
    assert sorted(r["Properties"]["Type"] for r in records) == ["A", "AAAA"]
    for record in records:
        assert record["Properties"]["Name"] == config.EDGE_DOMAIN_NAME + "."
        assert record["Properties"]["HostedZoneId"] == "Z0000000TEST"


def test_metadata_names_this_domain_and_the_cognito_endpoints():
    resource = protected_resource_metadata("hub/read")
    assert resource["resource"] == f"{ORIGIN}/mcp"
    assert resource["authorization_servers"] == [ORIGIN]
    assert resource["scopes_supported"] == ["hub/read"]
    server = authorization_server_metadata("hub/read")
    assert server["issuer"] == ORIGIN
    cognito = f"https://{config.COGNITO_DOMAIN_PREFIX}.auth.{config.REGION}.amazoncognito.com"
    assert server["authorization_endpoint"] == f"{cognito}/oauth2/authorize"
    assert server["token_endpoint"] == f"{cognito}/oauth2/token"
    assert server["code_challenge_methods_supported"] == ["S256"]
    assert server["token_endpoint_auth_methods_supported"] == ["none"]
    # The registration endpoint is on this domain, not the one of Cognito.
    assert server["registration_endpoint"] == f"{ORIGIN}/register"
    assert "client_id_metadata_document_supported" not in server
    # No OpenID scope: the ID token names Cognito as issuer.
    assert server["scopes_supported"] == ["hub/read"]


def test_registration_always_answers_with_the_one_public_client():
    answer = registration_response("hub/read", "client123", config.QUICK_CALLBACK_URLS)
    assert answer["client_id"] == "client123"
    assert answer["redirect_uris"] == config.QUICK_CALLBACK_URLS
    assert answer["token_endpoint_auth_method"] == "none"
    assert answer["scope"] == "hub/read"
    assert "client_secret" not in answer
    # The function cannot read the request, so nothing from the request is in the answer.
    assert "request.body" not in CODE and "querystring" not in CODE
    assert "if (request.uri === '/register' && request.method === 'POST')" in CODE
    assert "answer(201, 'Created', REGISTRATION)" in CODE


def test_edge_function_has_the_id_of_the_public_client(edge):
    functions = edge.find_resources("AWS::CloudFront::Function")
    assert len(functions) == 1
    code = json.dumps(next(iter(functions.values()))["Properties"]["FunctionCode"])
    assert "AmazonQuickPublicClient" in code and "Fn::GetStackOutput" in code
    assert "AmazonQuickClient" not in code.replace("AmazonQuickPublicClient", "")


def test_viewer_request_lets_only_mcp_with_a_token_reach_the_gateway():
    code = CODE
    assert "if (request.uri === '/mcp')" in code
    assert code.count("return request;") == 1
    assert "request.headers.authorization" in code
    assert "answer(401" in code and "answer(404" in code
    assert "/.well-known/oauth-authorization-server" in code
    assert "/.well-known/oauth-protected-resource" in code
    # The OpenID path stays out: this domain is not an OpenID provider.
    assert "openid-configuration" not in code


def test_challenge_names_this_domain_and_not_the_gateway():
    value = challenge("hub/read")
    assert f'resource_metadata="{ORIGIN}/.well-known/oauth-protected-resource"' in value
    assert 'scope="hub/read"' in value
    assert "bedrock-agentcore" not in value
    assert "bedrock-agentcore" not in CODE


def test_access_log_keeps_seven_days_and_no_client_address(edge):
    group = only(edge, "AWS::Logs::LogGroup")
    assert group["RetentionInDays"] == 7
    assert group["LogGroupName"] == config.EDGE_LOG_GROUP
    fields = only(edge, "AWS::Logs::Delivery")["RecordFields"]
    assert fields == config.EDGE_LOG_FIELDS
    for private in ("c-ip", "cs-uri-query", "cs(Cookie)", "x-forwarded-for", "cs(Referer)"):
        assert private not in fields


def test_every_edge_resource_that_takes_tags_has_the_project_tag(edge):
    for type_name in ("AWS::CloudFront::Distribution", "AWS::CertificateManager::Certificate", "AWS::Logs::LogGroup"):
        tags = only(edge, type_name).get("Tags", [])
        assert {"Key": "Project", "Value": config.PROJECT} in tags
