"""HubEdgeStack: a custom domain in front of the AgentCore Gateway, for Amazon Quick.

Amazon Quick looks for the metadata of the authorization server only at
/.well-known/oauth-authorization-server, and Cognito publishes it only at
/.well-known/openid-configuration. A connector created from the Quick chat also needs a
registration endpoint (RFC 7591). This stack does not change Cognito or the gateway. It
adds a CloudFront distribution that:

- forwards /mcp to the gateway, which checks every token as before;
- answers 401 itself when a request to /mcp has no bearer token. Quick follows the
  WWW-Authenticate header of this answer to find the metadata, and the header of the
  gateway names the gateway host. CloudFront does not run a viewer-response function
  when the origin answers 400 or more, so the header of the gateway cannot be changed;
- answers /.well-known/oauth-protected-resource and /.well-known/oauth-authorization-server
  with fixed JSON that names this domain as the issuer and Cognito as the endpoints;
- answers POST /register with fixed JSON: the ID of the public Cognito app client for
  Quick. Nothing is registered. Cognito sends the sign-in result only to the callback URL
  of that app client, and the sign-in needs the Cognito user and MFA;
- answers 404 on every other path.

The stack is in us-east-1 because CloudFront takes certificates and sends logs only there.
"""

from __future__ import annotations

import json

from aws_cdk import Duration, RemovalPolicy, Stack
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_logs as logs
from aws_cdk import aws_route53 as route53
from aws_cdk import aws_route53_targets as targets
from constructs import Construct

from . import config

PROTECTED_RESOURCE_PATHS = [
    "/.well-known/oauth-protected-resource",
    "/.well-known/oauth-protected-resource/mcp",
]
AUTHORIZATION_SERVER_PATH = "/.well-known/oauth-authorization-server"
REGISTRATION_PATH = "/register"


def protected_resource_metadata(scope: str) -> dict:
    origin = f"https://{config.EDGE_DOMAIN_NAME}"
    return {
        "resource": f"{origin}/mcp",
        "authorization_servers": [origin],
        "scopes_supported": [scope],
        "bearer_methods_supported": ["header"],
    }


def authorization_server_metadata(scope: str) -> dict:
    cognito = f"https://{config.COGNITO_DOMAIN_PREFIX}.auth.{config.REGION}.amazoncognito.com"
    return {
        "issuer": f"https://{config.EDGE_DOMAIN_NAME}",
        "authorization_endpoint": f"{cognito}/oauth2/authorize",
        "token_endpoint": f"{cognito}/oauth2/token",
        "revocation_endpoint": f"{cognito}/oauth2/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [scope],
        "registration_endpoint": f"https://{config.EDGE_DOMAIN_NAME}{REGISTRATION_PATH}",
    }


def registration_response(scope: str, client_id: str, callback_urls: list[str]) -> dict:
    """The answer to every registration request: the one public client, never a new one."""
    return {
        "client_id": client_id,
        "client_name": "Amazon Quick",
        "redirect_uris": list(callback_urls),
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": scope,
    }


def challenge(scope: str) -> str:
    """The same form as the challenge of the gateway, with this domain."""
    return (
        f'Bearer error="invalid_token", scope="{scope}", '
        f'resource_metadata="https://{config.EDGE_DOMAIN_NAME}{PROTECTED_RESOURCE_PATHS[0]}"'
    )


def viewer_request_code(scope: str, client_id: str, callback_urls: list[str]) -> str:
    return f"""// Answers the OAuth metadata paths. Lets only /mcp with a bearer token reach the gateway.
var PROTECTED_RESOURCE = {json.dumps(json.dumps(protected_resource_metadata(scope)))};
var AUTHORIZATION_SERVER = {json.dumps(json.dumps(authorization_server_metadata(scope)))};
var REGISTRATION = {json.dumps(json.dumps(registration_response(scope, client_id, callback_urls)))};
var PROTECTED_RESOURCE_PATHS = {json.dumps(PROTECTED_RESOURCE_PATHS)};
var CHALLENGE = {json.dumps(challenge(scope))};

function answer(status, text, body) {{
  return {{
    statusCode: status,
    statusDescription: text,
    headers: {{
      'content-type': {{ value: 'application/json' }},
      'cache-control': {{ value: 'no-store' }}
    }},
    body: body
  }};
}}

function handler(event) {{
  var request = event.request;
  if (request.uri === '/mcp') {{
    var authorization = request.headers.authorization;
    if (authorization && /^bearer ./i.test(authorization.value)) {{
      return request;
    }}
    var missing = answer(401, 'Unauthorized', '{{"jsonrpc":"2.0","id":0,"error":{{"code":-32001,"message":"Missing Bearer token"}}}}');
    missing.headers['www-authenticate'] = {{ value: CHALLENGE }};
    return missing;
  }}
  if (request.uri === '{REGISTRATION_PATH}' && request.method === 'POST') {{
    return answer(201, 'Created', REGISTRATION);
  }}
  if (request.method === 'GET' || request.method === 'HEAD') {{
    if (PROTECTED_RESOURCE_PATHS.indexOf(request.uri) !== -1) {{
      return answer(200, 'OK', PROTECTED_RESOURCE);
    }}
    if (request.uri === '{AUTHORIZATION_SERVER_PATH}') {{
      return answer(200, 'OK', AUTHORIZATION_SERVER);
    }}
  }}
  return answer(404, 'Not Found', '{{"error":"not_found"}}');
}}
"""


class HubEdgeStack(Stack):
    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        hosted_zone: route53.IHostedZone,
        gateway_host: str,
        allowed_scope: str,
        quick_client_id: str,
        quick_callback_urls: list[str],
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        certificate = acm.Certificate(
            self,
            "Certificate",
            domain_name=config.EDGE_DOMAIN_NAME,
            validation=acm.CertificateValidation.from_dns(hosted_zone),
        )

        viewer_request = cloudfront.Function(
            self,
            "ViewerRequest",
            function_name="hub-edge-viewer-request",
            comment="Hub: OAuth metadata for Amazon Quick, only /mcp with a token reaches the gateway",
            runtime=cloudfront.FunctionRuntime.JS_2_0,
            code=cloudfront.FunctionCode.from_inline(
                viewer_request_code(allowed_scope, quick_client_id, quick_callback_urls)
            ),
        )
        distribution = cloudfront.Distribution(
            self,
            "Distribution",
            comment="Hub: custom domain in front of the AgentCore Gateway",
            domain_names=[config.EDGE_DOMAIN_NAME],
            certificate=certificate,
            minimum_protocol_version=cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021,
            http_version=cloudfront.HttpVersion.HTTP2,
            price_class=cloudfront.PriceClass.PRICE_CLASS_100,
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.HttpOrigin(
                    gateway_host,
                    protocol_policy=cloudfront.OriginProtocolPolicy.HTTPS_ONLY,
                    origin_ssl_protocols=[cloudfront.OriginSslPolicy.TLS_V1_2],
                    read_timeout=Duration.seconds(60),
                ),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.HTTPS_ONLY,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
                # Nothing is cached. This request policy forwards the Authorization header.
                cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
                compress=False,
                function_associations=[
                    cloudfront.FunctionAssociation(
                        function=viewer_request,
                        event_type=cloudfront.FunctionEventType.VIEWER_REQUEST,
                    ),
                ],
            ),
        )

        for record in (route53.ARecord, route53.AaaaRecord):
            record(
                self,
                f"Alias{record.__name__}",
                zone=hosted_zone,
                record_name=config.EDGE_DOMAIN_NAME,
                target=route53.RecordTarget.from_alias(targets.CloudFrontTarget(distribution)),
            )

        # ---------------------------------------------------- logs
        # The access log has no client address, no query string and no header with a token.
        log_group = logs.LogGroup(
            self,
            "AccessLogGroup",
            log_group_name=config.EDGE_LOG_GROUP,
            retention=logs.RetentionDays.ONE_WEEK,
            removal_policy=RemovalPolicy.DESTROY,
        )
        source = logs.CfnDeliverySource(
            self,
            "AccessLogSource",
            name="hub-edge-access-logs",
            log_type="ACCESS_LOGS",
            resource_arn=distribution.distribution_arn,
        )
        destination = logs.CfnDeliveryDestination(
            self,
            "AccessLogDestination",
            name="hub-edge-access-logs",
            delivery_destination_type="CWL",
            destination_resource_arn=log_group.log_group_arn,
        )
        delivery = logs.CfnDelivery(
            self,
            "AccessLogDelivery",
            delivery_source_name=source.name,
            delivery_destination_arn=destination.attr_arn,
            record_fields=config.EDGE_LOG_FIELDS,
        )
        delivery.node.add_dependency(source)

        self.distribution = distribution
