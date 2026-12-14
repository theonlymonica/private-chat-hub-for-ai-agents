# Private chat hub for AI agents

One small server keeps a person's chats (WhatsApp, Telegram, LinkedIn, Instagram) reachable for that person's AI agents, **read-only** and with no door open to the internet. A scheduled function reads the same chats, and the Gmail inbox, and keeps a to-do list up to date.

This repository is a reference architecture and a worked example, not a product: there is no support, and nothing here is affiliated with Beeper, AWS, Asana, Todoist or Google. The names are examples (`hub.example.com`, `owner@example.com`, `my-aws-profile`). "The owner" in the documents is the person the hub belongs to. Versions and behaviours of the services are those of December 2026.

```
MCP client (an AI assistant that takes a remote MCP server)
    |  HTTPS + OAuth (Cognito, the owner signs in with password and TOTP)
    v
AgentCore Gateway  --- AgentCore Policy: nine read tools, everything else denied
        |  private endpoint, HTTPS to hub.example.com:443, header X-Hub-Key
        v
EC2 t4g.small (Ubuntu 26.04 ARM64), no inbound rule from the internet
  Caddy :443  -->  Beeper Server on 127.0.0.1  -->  the chat networks
```

The second client of the gateway is Hub tasks:

```
EventBridge Scheduler (every 2 h, 08-22 in the owner's time zone)
        |
        v
Lambda hub-tasks ---- Cognito token endpoint (client credentials, scope hub/read)
   |   |   |   |
   |   |   |   +----> AgentCore Gateway --- Policy (read tools) ---> Beeper Server
   |   |   +--------> Bedrock Converse: text in, JSON out, no tools
   |   +------------> Asana or Todoist: tasks, comments, completion (token in Secrets Manager)
   +----------------> Gmail API, scope gmail.readonly: sender, subject and preview of new emails
   |
   DynamoDB hub-tasks-state (cursors, task references, no content)
```

## The ideas worth copying

- **Read-only is enforced at the gateway, not in the client.** Beeper Server accepts only full-access tokens. An AgentCore Policy in enforce mode permits nine read tools and denies everything else, whatever the client does (`hub/gateway_stack.py`).
- **Nothing listens on the internet.** The instance has no inbound rule, no SSH and no key pair. AgentCore reaches it through a managed private endpoint; people reach it through Systems Manager.
- **The model gets text and returns JSON.** The function reads the chats with fixed requests and hands the text to a Bedrock model that has no tools. A prompt injection in a message can at most produce a wrong task (`tasks/hub_tasks/model.py`).
- **State and logs hold no content.** DynamoDB keeps identifiers, times and hashes. The logs keep counts, timings and error types (`tasks/hub_tasks/state.py`, `run.py`).
- **A dry run before anything is written**, over the same history as the real run, and a separate rehearsal for the mailbox (RUNBOOK.md, section 11).
- **The model, the task app and the mailbox are settings.** The IAM policy follows each setting in the same deploy (`hub/tasks_stack.py`).
- **A client that needs dynamic client registration, without opening registration.** The Amazon Quick path, off by default, is a worked example: a fixed registration endpoint on CloudFront in front of the gateway (`hub/edge_stack.py`, RUNBOOK.md section 10).

## Documents

- `RUNBOOK.md`: the one-time steps after the first deploy (Beeper sign-in, chat accounts, the MCP client, the task app, Gmail), and the operations.
- `TESTS.md`: the acceptance tests, each with a command and an expected result.

## Layout

| Path | Content |
|---|---|
| `app.py` | CDK app with the stacks |
| `hub/config.py` | Every fixed value of the project |
| `hub/infra_stack.py` | `HubInfraStack`: network, instance, DNS, certificate (ACM through ACME), Cognito, monitoring, backups, secrets |
| `hub/gateway_stack.py` | `HubGatewayStack`: AgentCore Gateway, target, credential provider, Policy, gateway logs |
| `hub/tasks_stack.py` | `HubTasksStack`: the Lambda function `hub-tasks`, its schedule, the state table, the secrets of the task app and of the mailbox, two alarms |
| `hub/edge_stack.py` | `HubEdgeStack` (`us-east-1`): CloudFront in front of the gateway, with the OAuth metadata that Amazon Quick needs. Off by default (`QUICK_ENABLED` in `hub/config.py`) |
| `tasks/` | Source of the Lambda function: `handler.py`, the package `hub_tasks`, `requirements.txt` |
| `tools/gmail_authorize.py` | Run once by the owner: authorizes read-only access to the Gmail mailbox and stores it in a secret (RUNBOOK.md, "Read the mailbox") |
| `hub/instance_bundle.py` | Packs `instance/` into the EC2 user data |
| `instance/` | Bash scripts and configuration files of the instance |
| `tests/` | Local tests of the templates, of the instance files and of the Lambda function (with fake services). No network and no AWS account |

## Make it yours

The project is for one person and one account. Before a deploy, change at least:

| Where | Value | Why |
|---|---|---|
| `hub/config.py` | `DOMAIN_NAME` | A name in a public Route 53 hosted zone that already exists in the account. The stack looks the zone up and never creates it |
| `hub/config.py` | `OWNER_EMAIL` | The Cognito user and the address of the alerts |
| `hub/config.py` | `COGNITO_DOMAIN_PREFIX` | Must be unique in the Region |
| `hub/config.py` | `REGION`, `AVAILABILITY_ZONES` | AgentCore managed private endpoints work only in some zone IDs (`euc1-az1` and `euc1-az3` in Frankfurt), and the names of those zones differ for each account: check with `aws ec2 describe-availability-zones` |
| `cdk.json` | the `tasks_*` values | Model, schedule and time zone, look-back, task app, areas, language, mailbox. The values in the file are examples |
| the commands | `my-aws-profile` | Your AWS profile |

Some tests check these fixed values, so they change with them. `cdk.context.json` is not in this repository: the first `cdk synth` creates it with the lookups of your account (hosted zone, Availability Zones, Ubuntu AMI). It contains no secret. Commit it in your copy: the pinned AMI ID prevents a replacement of the instance when Canonical publishes a new image.

The file has `"tasks_dry_run": "true"` and `"tasks_mail_live": "false"`: the function writes no task and reads the mailbox only in a rehearsal, until you read a dry run and change them (RUNBOOK.md, section 11). Set `"tasks_mail": "none"` when you want no mailbox at all.

## Commands

```bash
uv venv --python 3.15 .venv && uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/python -m pytest -q

export AWS_PROFILE=my-aws-profile
npx cdk@latest diff
npx cdk@latest deploy HubInfraStack --exclusively
npx cdk@latest deploy HubGatewayStack --exclusively   # only after the Beeper setup in RUNBOOK.md
npx cdk@latest deploy HubTasksStack --exclusively     # Hub tasks, see RUNBOOK.md section 11
```

`HubTasksStack` packs the libraries of the function at synthesis time: with `uv` when it is installed (Linux ARM64 wheels for Python 3.15), else with Docker.

## Cost

About 19 USD each month in `eu-central-1`: the instance (about 14 USD for `t4g.small`), the public IPv4 address (about 3.65 USD), the EBS volume and its snapshots (1 to 2 USD), the certificate renewals (about 1 USD).

Hub tasks adds about 1.50 USD each month without the model: the secrets (0.40 USD each), about 240 Cognito machine tokens (0.54 USD at 0.00225 USD for each token request, the rate in the examples of the Cognito pricing page), and Lambda, DynamoDB and the scheduler inside their free tiers at 8 runs each day. The model is the variable part, and it depends on how much the owner chats. The output includes the reasoning of the model. The list of open tasks is part of every request, so the input grows with the number of open tasks. The first real run reads 42 days at once.

## Known limits

- Beeper Server is not documented on developers.beeper.com. Its behavior can change between versions. The automatic updates accept this risk, and the health alarms report a failure.
- Beeper recommends the Desktop API for personal use only.
- Beeper Server keeps about 50 messages for each chat and loads older messages on request (see "An agent sees only the last 50 messages of a chat" in RUNBOOK.md). An agent that stops at the first empty page sees only those messages, and a search does not find older messages that were never loaded.
- Beeper Server accepts only full-access tokens. Read-only access depends on the AgentCore Policy. The Policy covers tools only: AgentCore does not filter MCP prompts and resources.
- Hub tasks: the model in `cdk.json`, `global.amazon.ergo-1.0`, has only a global inference profile, so Bedrock can process the chat text outside the EU. With a model that has an EU inference profile (an ID that starts with `eu.`), Bedrock processes it in EU Regions.
- Hub tasks: voice messages and attachments are not read. The model sees only a placeholder for them.
- Hub tasks: task quality depends on the model. The dry run is the place to check it before the first real run, with the same lookback period as the real run. Whether an item still makes sense today, and whether a sentence is ironic, are judgements of the model: expect some wrong ones in both directions. The rules prefer a missing task to a useless one. This includes the decision that two messages are about the same matter: the code only merges items with the same title, the model decides the rest. A task that the function created for another chat is matched by its title only.
- Hub tasks: the function reads the tasks of one project of the task app (`tasks_todoist_project`, for Asana too). A task that the owner keeps in another project is not known, and the function can create a second task for its matter.
- Hub tasks: the Todoist free plan sends reminders only for tasks with a date and a time, so only urgent tasks with an explicit time get one.
- Hub tasks: the chat list comes from text that Beeper writes for a person, read with fixed patterns (`tasks/hub_tasks/chats.py`). A Beeper update can change it; the function then fails and the alarm reports it.
- Hub tasks: the function reads only what Beeper Server has loaded (see the limit of about 50 messages above and `instance/hub-preload.sh`).
