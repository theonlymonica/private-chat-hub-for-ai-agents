"""Fixed values of the Hub project."""

PROJECT = "hub"
REGION = "eu-central-1"

DOMAIN_NAME = "hub.example.com"
OWNER_EMAIL = "owner@example.com"

VPC_CIDR = "10.40.0.0/16"
INSTANCE_PRIVATE_IP = "10.40.0.10"
# AgentCore managed private endpoints (VPC Lattice resource gateways) work only in the
# zone IDs euc1-az1 and euc1-az3 in Frankfurt. The mapping of zone IDs to zone names differs for each account: these two
# names are an example (check: aws ec2 describe-availability-zones). The first zone hosts the instance.
AVAILABILITY_ZONES = ["eu-central-1b", "eu-central-1c"]

INSTANCE_TYPE = "t4g.small"
UBUNTU_AMI_PARAMETER = (
    "/aws/service/canonical/ubuntu/server/resolute/stable/current/arm64/hvm/ebs-gp3/ami-id"
)
ROOT_VOLUME_GIB = 20

METRIC_NAMESPACE = "Hub"
METRIC_HOST = "hub"
LOG_RETENTION_DAYS = 7
HEALTH_LOG_GROUP = "/hub/hub-health"
CADDY_LOG_GROUP = "/hub/caddy-access"

GATEWAY_KEY_SECRET_NAME = "hub/gateway-key"
GATEWAY_KEY_HEADER = "X-Hub-Key"

COGNITO_DOMAIN_PREFIX = "hub-example"
# The OAuth callback URL of the MCP client that the owner uses (an AI assistant that takes
# a remote MCP server with OAuth). Take it from the documentation of that client.
MCP_CLIENT_CALLBACK_URL = "https://assistant.example.com/oauth/callback"

BACKUP_TAG_KEY = "Backup"
BACKUP_TAG_VALUE = "hub-daily"

# Source of the Beeper CLI on the instance: "github" or "npm".
# In December 2026 the npm package beeper-cli is at 0.6.2
# (May 2026), and that version installs Beeper Server from the staging feed of Beeper, on
# the nightly channel. The GitHub release 0.6.5 installs the stable production build.
# The npm launcher only downloads the GitHub release archive of its own version, so the
# two sources give the same program. Set "npm" when the npm package is current again.
BEEPER_CLI_SOURCE = "github"

GATEWAY_NAME = "hub"
GATEWAY_TARGET_NAME = "beeper"
MCP_PATH = "/v0/mcp"
# The only Beeper tools that the AgentCore Policy permits. Everything else is denied by default.
READ_ONLY_TOOLS = [
    "search",
    "search_chats",
    "get_chat",
    "search_messages",
    "list_messages",
    "download_attachment",
    "get_accounts",
    "search_contacts",
    "search_docs",
]

# Amazon Quick is an optional third client, off by default. False means no Cognito app
# client for Quick and no HubEdgeStack. True and a deploy create both (see RUNBOOK.md).
# Before setting False on a deployed project, destroy HubEdgeStack.
QUICK_ENABLED = False

# Amazon Quick account types without custom connectors cannot take a client ID and a
# secret: a connector created from the Quick chat works only with dynamic client
# registration. Cognito can do that only with open registration, where anyone creates
# clients. So Hub has one public app client (no secret) for Quick, and HubEdgeStack has a
# registration endpoint that registers nothing and always answers with the ID of this
# client. Used only when QUICK_ENABLED is True.
QUICK_PUBLIC_CLIENT = True
QUICK_PUBLIC_CLIENT_NAME = "amazon-quick-public"
# Cognito sends the sign-in result only to the callback URLs of the app client. This is
# the callback that Quick sends for a connector created from the chat (December 2026;
# read it in CloudTrail, event OAuth2_Authorize_GET of cognito-idp). It is not the
# per-region URL of the Quick documentation,
# https://<region>.quicksight.aws.amazon.com/sn/oauthcallback, which Cognito refused with
# redirect_mismatch. The context value quick_callback_url replaces this list.
QUICK_CALLBACK_URLS = ["https://quick.aws.com/sn/oauthcallback"]

# Amazon Quick reads the metadata of the authorization server only at
# /.well-known/oauth-authorization-server, and Cognito does not have this path. HubEdgeStack
# puts a CloudFront distribution with this name in front of the gateway. It forwards /mcp
# and answers the metadata paths and the registration path itself. CloudFront needs its
# certificate in us-east-1.
EDGE_REGION = "us-east-1"
EDGE_DOMAIN_NAME = f"mcp.{DOMAIN_NAME}"
EDGE_LOG_GROUP = "/aws/vendedlogs/cloudfront/hub-edge"
# No client address and no query string in the access log.
EDGE_LOG_FIELDS = [
    "date",
    "time",
    "cs-method",
    "cs-uri-stem",
    "sc-status",
    "cs(User-Agent)",
    "x-edge-result-type",
    "time-taken",
]

# Hub tasks: a scheduled Lambda function reads the chats through the gateway and writes
# tasks in Todoist. Its app client has the client credentials grant only: no user, no
# sign-in page. The client is in HubInfraStack and not in HubTasksStack, because the
# gateway needs its ID in the allowed clients before HubTasksStack is deployed.
TASKS_CLIENT_NAME = "hub-tasks"
TASKS_FUNCTION_NAME = "hub-tasks"
TASKS_STATE_TABLE = "hub-tasks-state"
TASKS_TODOIST_SECRET_NAME = "hub/todoist-token"
TASKS_ASANA_SECRET_NAME = "hub/asana-token"
TASKS_DESTINATIONS = ("todoist", "asana")
# The mailbox that the function can also read, read-only: "none" or "gmail". The secret
# holds the OAuth client and the refresh token of the owner, scope gmail.readonly only.
TASKS_MAIL_SOURCES = ("none", "gmail")
TASKS_GMAIL_SECRET_NAME = "hub/gmail-oauth"
TASKS_SUCCESS_METRIC = "TasksRunSucceeded"
ALERTS_TOPIC_NAME = "hub-alerts"
# Defaults of the CDK context values of HubTasksStack (key: default).
TASKS_CONTEXT_DEFAULTS = {
    "tasks_model_id": "global.amazon.ergo-1.0",
    "tasks_schedule": "cron(0 8-22/2 * * ? *)",
    "tasks_schedule_timezone": "Europe/Berlin",
    "tasks_lookback_days": "42",
    # The app that holds the tasks: "todoist" or "asana". The project name below is the
    # name of the project in that app.
    "tasks_destination": "todoist",
    "tasks_todoist_project": "Chat",
    "tasks_language": "en",
    # The areas of life that the tasks are filed in: one section of the Todoist project
    # for each, in this order. The last one is for what fits no other area. The value
    # "none" turns the sections off.
    "tasks_areas": "Home, Work, Family and friends, Health, Money and paperwork, Travel and events, Other",
    "tasks_dry_run": "false",
    # The mailbox: "none" or "gmail". With "gmail" the secret and the permission exist.
    "tasks_mail": "none",
    # "false": only a dry run reads the mailbox. "true": every run reads it.
    "tasks_mail_live": "false",
    # How far back the first read of the mailbox goes.
    "tasks_mail_lookback_days": "14",
    # Added to the search of new emails, in the format of the Gmail search box.
    "tasks_mail_query": "",
}
