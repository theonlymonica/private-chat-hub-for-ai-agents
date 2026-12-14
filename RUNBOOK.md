# Hub: runbook for the owner

These steps happen once, after `HubInfraStack` is deployed. Do them in order.

Commands that start with `aws` or `npx` run on your computer, in the repository folder. Set the profile first:

```bash
export AWS_PROFILE=my-aws-profile AWS_REGION=eu-central-1
```

Until step 5 is complete, the alarms `hub-BeeperProcess`, `hub-BeeperApi` and `hub-BeeperBridges` are in the ALARM state. This is expected.

## 1. Confirm the alert subscription

Open the email "AWS Notification - Subscription Confirmation" that AWS sent to `owner@example.com` and select **Confirm subscription**.

A second email, from `no-reply@verificationemail.com`, contains the temporary password of the Cognito user. Keep it for step 9. The temporary password is valid for 7 days. To get a new one:

```bash
aws cognito-idp admin-create-user --message-action RESEND --username owner@example.com \
  --user-pool-id "$(aws cloudformation describe-stacks --stack-name HubInfraStack \
    --query "Stacks[0].Outputs[?OutputKey=='UserPoolId'].OutputValue" --output text)"
```

## 2. Open a shell on the instance

```bash
INSTANCE_ID=$(aws cloudformation describe-stacks --stack-name HubInfraStack \
  --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" --output text)
aws ssm start-session --target "$INSTANCE_ID"
```

The Session Manager plugin of the AWS CLI must be installed on your computer. In the session, switch to the user `beeper` with a login shell:

```bash
sudo -iu beeper
beeper --version
```

Expected result: a line that starts with `@beeper/cli/`.

## 3. Install and authenticate Beeper Server

As the user `beeper`, install and start the server:

```bash
beeper setup --server --install
```

The command installs Beeper Server in `~/.beeper/apps/server/` (a download of about 240 MB), starts it and shows the state `needs login`.

Do not use `beeper setup --email`. In Beeper CLI 0.6.3, 0.6.4 and 0.6.5 it stops with the error `undefined is not an object (evaluating 'client.app.login.start')`: the CLI calls a name that its own SDK does not have. The commands `beeper verify recovery-key` and `beeper verify reset-recovery-key` have the same defect. After this error the server is installed and running, and nothing is damaged.

Sign in with the script of this project. It uses the setup API of the local Beeper Server, which is the API that the CLI tries to call:

```bash
/opt/hub/beeper-signin.sh
```

The script does these things:

1. It asks for the email address of your Beeper account. Beeper sends a code to this address.
2. It asks for the code. You have three attempts.
3. If no Beeper account exists for this email, it asks for a username and for your agreement to the Beeper terms, and it creates the account.
4. It saves the access token in `~/.beeper/targets/server.json`, where the CLI and the scripts of this project read it.
5. It prepares the encryption keys. The step depends on the account:
   - **New account, or account without keys.** The script shows a new recovery key and asks you to confirm that you saved it. Save it in your password manager, outside the instance and AWS. It is the only way to read your encrypted messages on a new device or after a new installation. The script does not store it.
   - **Existing account.** The script offers three choices: type the recovery key of the account (the text is not shown), create a new recovery key, or stop and verify from another signed-in device. A new recovery key can make the encrypted history of the old devices unreadable. No other device and no phone app is required.
6. It waits for the first sync, for 10 minutes at most.
7. Beeper Server can create the encryption keys itself during the sign-in, without showing the recovery key. This happens with a new account on Beeper Server 4.3.418. The script then shows a note and ends with `Beeper Server is ready`. The next section tells how to get a recovery key in this case.

### If the recovery key was not shown

The sign-in is complete, but you have no copy of the recovery key. The facts are these:

- The recovery key exists. Beeper Server keeps it encrypted in its database (`~/.beeper/profiles/server/server/account.db`). It is not in any log.
- In the state `ready`, the server refuses to create a new key (`HTTP 409: Beeper Desktop is already set up`), and it has no API that shows the stored key.

To get a recovery key, sign in again with an empty profile. This procedure was tested with Beeper Server 4.3.418. Do it before you connect the chat accounts (step 5), because it deletes the local data of Beeper Server. As the user `beeper`:

```bash
systemctl --user stop beeper-profile-server.service
```

```bash
mkdir -m 700 ~/hub-old-profile && mv ~/.beeper/profiles/server ~/hub-old-profile/profile && cp -p ~/.beeper/targets/server.json ~/hub-old-profile/server.json
```

```bash
(umask 077; jq 'del(.auth)' ~/.beeper/targets/server.json > ~/server.json.new && mv ~/server.json.new ~/.beeper/targets/server.json)
```

```bash
systemctl --user start beeper-profile-server.service
```

```bash
/opt/hub/beeper-signin.sh
```

If the server does not run under systemd yet (before step 4), use `beeper targets stop server` and `beeper targets start server` instead of the two `systemctl` commands.

The script asks for the email and the code again. The account now has keys that this new sign-in cannot read, so the script shows the three choices: choose `2` (create a new recovery key), save the key, and confirm. When the script ends with `Beeper Server is ready`, delete the old profile:

```bash
rm -rf ~/hub-old-profile
```

If the script fails, you can go back to the old sign-in: stop the service, delete `~/.beeper/profiles/server`, move `~/hub-old-profile/profile` back to `~/.beeper/profiles/server`, copy `~/hub-old-profile/server.json` back to `~/.beeper/targets/server.json`, and start the service. This way back was not tested.

The access token changes with each sign-in. If Caddy is already configured (step 6), run `sudo /opt/hub/hub-configure.sh` after the new sign-in.

You can run the script again at any time: it continues from the current state.

The recovery key appears on the screen of the Session Manager session. Check first that session logging is off in your account (the Session Manager preferences of the Region): with logging on, the screen content of each session, the recovery key included, goes to S3 or CloudWatch.

This command shows the state at any time:

```bash
beeper verify status -t server
```

The script was tested with Beeper Server 4.3.418: creation of a new account, sign-in to an existing account, and creation of a new recovery key. The choice to type an existing recovery key was tested only with a simulated setup API.

## 4. Enable the service at boot

The setup started the server as a normal process. Stop that process, then enable the systemd service:

```bash
beeper targets stop server
beeper targets enable server
systemctl --user status beeper-profile-server.service --no-pager
```

Expected result: `Active: active (running)`.

## 5. Connect the chat accounts

Use the **local** bridges only. Beeper has two bridges for most networks:

| Network | Local bridge (use this) | Cloud bridge (do not use) |
|---|---|---|
| WhatsApp | `local-whatsapp` | `whatsapp` |
| Telegram | `local-telegram` | `telegram` |
| LinkedIn | `local-linkedin` | `linkedin` |
| Instagram | `local-instagram` | `instagramgo` |

A local bridge runs on the instance and connects from the instance to the chat network. A cloud bridge runs on the servers of Beeper, so the session of your chat account is on those servers. The short names `whatsapp`, `telegram`, `linkedin` and `instagramgo` are the identifiers of the cloud bridges: `beeper accounts add whatsapp` connects the cloud bridge.

Still as the user `beeper`:

```bash
beeper accounts add local-whatsapp
```

```bash
beeper accounts add local-telegram
```

```bash
beeper accounts add local-linkedin
```

```bash
beeper accounts add local-instagram
```

Each command asks for the values in the terminal. Each bridge has two sign-in methods. To choose one, add `--flow <id>`:

- **WhatsApp**: `qr` shows a QR code. Scan it in WhatsApp on your phone: Settings, Linked devices, Link a device. If the QR code does not fit in the window, make the browser window larger or the font smaller. `phone` asks for your phone number and shows a pairing code to type in WhatsApp.
- **Telegram**: `phone` asks for your phone number and for the code that Telegram sends. `qr` shows a QR code to scan in Telegram on your phone.
- **LinkedIn**: `cookies` asks for the values of the LinkedIn cookies of a browser session. `password` asks for the email address and the password of LinkedIn.
- **Instagram**: `instagram` (shown as "Cookies") asks for the cookies of a browser session on instagram.com. `android` asks for the user name and the password.

### Sign in with cookies (LinkedIn and Instagram)

The command asks for the values one at a time and does not show what you paste.

1. Open Chrome in an Incognito window and sign in to the network. A separate session for the bridge does not end when you sign out in your normal browser. Chrome is needed for LinkedIn, because other browsers do not send the `sec-ch-ua` headers.
2. Copy each value that the command asks for (see below) and paste it in the terminal.
3. Before you send the last value, close the Incognito window. Do not sign out: a sign-out ends the session of the bridge too.

**LinkedIn** asks for eight request headers. Open the developer tools, tab Network, filter Fetch/XHR, type `voyager` in the filter box, and click a request. The column Name shows only the end of the address; the full address is in Headers, General. Copy the values from Request Headers:

| The command asks | Request header |
|---|---|
| `fi.mau.linkedin.login.cookie_header` | `cookie` |
| `fi.mau.linkedin.login.x_li_track` | `x-li-track` |
| `fi.mau.linkedin.login.x_li_page_instance` | `x-li-page-instance` |
| `fi.mau.linkedin.login.header.user-agent` | `user-agent` |
| `fi.mau.linkedin.login.header.sec-ch-ua` | `sec-ch-ua` |
| `fi.mau.linkedin.login.header.sec-ch-ua-platform` | `sec-ch-ua-platform` |
| `fi.mau.linkedin.login.header.sec-ch-ua-mobile` | `sec-ch-ua-mobile` |
| `fi.mau.linkedin.login.header.sec-ch-prefers-color-scheme` | `sec-ch-prefers-color-scheme` |

**Instagram** asks for cookies by name. Open the developer tools, tab Application, Storage, Cookies, `https://www.instagram.com`, and copy the column Value. Instagram does not always set the cookies `shbid` and `shbts`: when they are missing, press Enter with no value. The sign-in works without them.

The chat networks see the session from an AWS address in Frankfurt. A network can ask for a check or end the session.


Do not put passwords, codes or cookies in the command line with `--field` or `--cookie`: the shell keeps the command line in its history. Type them when the command asks.

Then check that every account is connected and that every bridge is local:

```bash
beeper bridges list --provider local
```

```bash
beeper accounts list
```

In the first command, each bridge that you connected must show `accounts 1`. If you connected a cloud bridge by mistake, remove that account (`beeper accounts --help` shows the command) and add the local one.

The identifiers and the sign-in methods were read from Beeper Server 4.3.418.

The local bridges use memory on the instance. As a measure with Beeper Server 4.3.418: about 620 MB before the accounts, about 700 MB with two accounts and about 1000 MB with four. A `t4g.micro` (903 MB) can run out of memory during a sign-in, so the instance is a `t4g.small` (1834 MB). If the alarm `hub-MemoryUsed` stays in the state ALARM after the sync, see "Memory alarm" in the section Operations.

Leave the shell of `beeper`:

```bash
exit
```

## 6. Configure Caddy and get the certificate

As the Session Manager user (not `beeper`):

```bash
sudo /opt/hub/hub-configure.sh
```

Expected result: `hub-configure: Caddy started (Beeper port 23374)`. The port can be different.

Caddy now requests the certificate from ACM. This can take two minutes. Check the result:

```bash
sudo journalctl -u caddy --since "10 min ago" --no-pager | grep -E "certificate obtained|error" | tail -5
curl -sS -o /dev/null -w '%{http_code}\n' -X POST https://hub.example.com/v0/mcp
```

Expected result: a line with `certificate obtained successfully`, then `401`. ACM usually issues the certificate in seconds.

If the log shows `badCSR - CSR key algorithm ... is not supported`, the key type of Caddy is wrong: ACM issues ACME certificates only for RSA 2048 and ECDSA P-384 keys. The Caddyfile of this project sets `key_type p384`.

## 7. Check the MCP server of Beeper

```bash
PORT=$(sudo sed -n 's/^BEEPER_PORT=//p' /etc/caddy/hub.env)
curl -s "http://127.0.0.1:$PORT/v1/info" | jq '.server'
sudo /opt/hub/hub-mcp-tools.sh
sudo /opt/hub/hub-health.sh; tail -n 1 /var/log/hub/hub-health.log
```

Expected result:

- `"mcp_enabled": true`.
- A list of tool names that contains these 9 names: `download_attachment`, `get_accounts`, `get_chat`, `list_messages`, `search`, `search_chats`, `search_contacts`, `search_docs`, `search_messages`. If one of them is missing, remove it from `READ_ONLY_TOOLS` in `hub/config.py` before the next step: AgentCore rejects a policy that names a tool the server does not have.
- A log line with `BeeperProcess=1 BeeperApi=1 BeeperBridges=1`.

Close the session with `exit`.

## 8. Deploy the gateway

On your computer:

```bash
npx cdk@latest deploy HubGatewayStack --exclusively
```

The creation of the private endpoint can take some minutes. The output `HubGatewayStack.GatewayMcpUrl` is the Gateway MCP URL.

The Gateway MCP URL has the form `https://<gateway-id>.gateway.bedrock-agentcore.eu-central-1.amazonaws.com/mcp`; the stack output gives the real one. A new creation of the stack gives a new URL.

If a resource fails at the creation, CloudFormation removes the whole stack, and you can deploy again after the correction.

| Failed resource | Probable cause | Correction |
|---|---|---|
| `BeeperTarget` | The gateway cannot read the tool list from `https://hub.example.com/v0/mcp` | Do steps 6 and 7 again. The certificate must be valid and the answer without key must be `401` |
| `ReadOnlyPolicy`, with "Action ... is not defined in the schema" | A tool of `READ_ONLY_TOOLS` does not exist in this Beeper Server version | Compare `hub/config.py` with the output of `hub-mcp-tools.sh` |
| `ReadOnlyPolicy`, with "Overly Permissive" or other validation findings | The semantic analysis of AgentCore Policy rejects the statement. It rejects a `permit` without a condition, so the statement has a condition on the OAuth scope | Read the finding in the CloudFormation event and correct `cedar_read_only_policy` in `hub/gateway_stack.py` |
| `GatewayLogDelivery` | A record field is not accepted | Compare `LOG_FIELDS_WITHOUT_PAYLOADS` with `aws logs describe-configuration-templates --service bedrock-agentcore --log-types APPLICATION_LOGS` |

## 9. Connect your MCP client

The first client of the gateway is the AI assistant that you use, if it takes a remote MCP server with OAuth and a client ID and secret that you provide. Cognito sends the sign-in result only to the callback URL of that assistant: take the URL from its documentation, set it as `MCP_CLIENT_CALLBACK_URL` in `hub/config.py`, and deploy `HubInfraStack` before this step.

Read the client ID and the client secret:

```bash
aws secretsmanager get-secret-value --secret-id hub/cognito/mcp-client --query SecretString --output text
```

In the assistant, add a remote MCP server (often named a custom connector):

- **URL**: the Gateway MCP URL.
- **OAuth client ID and client secret**: the two values above.

Start the connection. The Cognito sign-in page opens:

1. Sign in with `owner@example.com` and the temporary password from step 1.
2. Set a new password.
3. Scan the QR code with an authenticator app and type the code. Cognito asks for a code from this app at every sign-in.

Then run the tests 4, 5 and 6 of `TESTS.md`.

## 10. Optional: connect Amazon Quick

Amazon Quick is an optional third client, off by default (`QUICK_ENABLED = False` in `hub/config.py`). With the switch off there is no app client for Quick and no `HubEdgeStack`, and you can skip this section: The MCP client of section 9 and the function of section 11 use nothing of it.

To enable it, set `QUICK_ENABLED = True` in `hub/config.py`, then:

```bash
npx cdk@latest deploy HubInfraStack --exclusively
npx cdk@latest deploy HubGatewayStack --exclusively
npx cdk@latest deploy HubEdgeStack --exclusively
```

After a removal and a new deploy the app clients have new IDs and a new secret, so a connector made in Quick before must be made again.

Read the values for the integration:

```bash
aws secretsmanager get-secret-value --secret-id hub/cognito/amazon-quick --query SecretString --output text
aws cloudformation describe-stacks --stack-name HubInfraStack \
  --query "Stacks[0].Outputs[?OutputKey=='AuthorizationUrl' || OutputKey=='TokenUrl'].[OutputKey,OutputValue]" --output text
```

1. In Amazon Quick, create an MCP integration with the Gateway MCP URL and user authentication (OAuth). Type the client ID, the client secret, the token URL and the authorization URL.
2. Copy the redirect URL that Quick shows. The expected value is `https://eu-central-1.quicksight.aws.amazon.com/sn/oauthcallback`, but use the one on the screen.
3. Set it as `quick_callback_url` in the `context` section of `cdk.json`, then redeploy:

   ```bash
   npx cdk@latest deploy HubInfraStack --exclusively
   ```

   This deploy changes only the callback URL of the app client `amazon-quick`. The instance does not restart.
4. Complete the integration in Quick and sign in with the Cognito user.

### If Quick has no fields for a client ID and a secret

Some Amazon Quick account types have no custom connector, so step 10 above is not possible. A connector created from the Quick chat works only when the server has no authentication or when the authorization server has dynamic client registration. Cognito can do that only with open registration, where anyone creates app clients. Hub does not enable it. For that case the project has this path:

- The app client `amazon-quick-public` is a public client (no secret). Cognito sends the sign-in result only to its callback URL, `https://quick.aws.com/sn/oauthcallback` (`QUICK_CALLBACK_URLS` in `hub/config.py`). This is the URL that Quick sends for such a connector (December 2026). It is not the per-region URL of the Quick documentation.
- `HubEdgeStack` (region `us-east-1`) puts the name `mcp.hub.example.com` in front of the gateway. CloudFront forwards `/mcp` to the gateway when the request has a bearer token, and answers 401 itself when it has none. Every other path gets 404, except the three below.
- `/.well-known/oauth-protected-resource` and `/.well-known/oauth-authorization-server` have the metadata in the form that Quick reads. Cognito does not have the second path.
- `POST /register` registers nothing. It always answers with the ID of `amazon-quick-public`.
- The gateway accepts the tokens of this client. The sign-in with the Cognito user and MFA, the scope `hub/read` and the read-only policy do not change.

For Quick, the MCP URL is `https://mcp.hub.example.com/mcp`. The MCP client of section 9 keeps the Gateway MCP URL.

1. In the Amazon Quick chat, ask for a connector to `https://mcp.hub.example.com/mcp`.
2. Quick opens the Cognito page. Sign in with the Cognito user.
3. If Cognito shows `redirect_mismatch`, Quick sent another callback. The error page does not show it, but CloudTrail does (wait some minutes after the attempt):

   ```bash
   aws cloudtrail lookup-events --lookup-attributes AttributeKey=EventName,AttributeValue=OAuth2_Authorize_GET \
     --max-results 20 --query 'Events[].CloudTrailEvent' --output json |
     jq -r '.[] | fromjson | [.eventTime, .additionalEventData.requestParameters.redirect_uri[0]] | @tsv'
   ```

   Put the URL in `QUICK_CALLBACK_URLS` and deploy `HubInfraStack` and `HubEdgeStack`. The same events (`OAuth2_Authorize_GET`, `Login_POST`, `Token_POST`, `Error_GET`) show how far a sign-in went.

Sign in on the Cognito page only when you started the connection in Quick yourself. The Quick client is public: every Amazon Quick account can start a connection to this URL. If you open a sign-in link from another person and sign in, that person's Quick account can get the access.

To see what Quick asks (method, path and status only, no client address):

```bash
aws logs tail /aws/vendedlogs/cloudfront/hub-edge --region us-east-1 --since 1h
```

To close this path, destroy the edge stack first, while `QUICK_ENABLED` is still `True`, then set `QUICK_ENABLED = False` in `hub/config.py` and deploy the gateway before the infrastructure, because the gateway reads the client IDs from the infrastructure stack:

```bash
npx cdk@latest destroy HubEdgeStack --exclusively
# now set QUICK_ENABLED = False
npx cdk@latest deploy HubGatewayStack --exclusively
npx cdk@latest deploy HubInfraStack --exclusively
```

This deletes the CloudFront distribution, its certificate, its alias DNS records and both app clients of Quick. Tokens that Quick already has stop working at the gateway. The gateway is updated in place and keeps its URL. One record stays in the hosted zone: the CNAME that proved the ownership of the name to ACM (`_….mcp.hub.example.com`). CloudFormation does not delete it. It gives access to nothing.

## 11. Hub tasks: chat commitments in a to-do app

The Lambda function `hub-tasks` reads the chats through the gateway, asks a Bedrock model for tasks, and writes them in the project `Chat` of the task app: Asana or Todoist (`tasks_destination` in `cdk.json`). It only reads chats. In the task app it creates tasks, adds comments, raises a priority or a due date, and completes a task that it created when a chat shows that the matter is done. It never deletes a task and never changes a title. The settings are the `tasks_*` values in `cdk.json`.

Rules of the function:

- **One task for each matter.** Every detail of the same matter (for example a trip: what to book, the address) goes in one task. A commitment with its own action or its own date (for example the payment of the deposit) is a separate task. When a later message, in the same chat or in another chat, adds information about a matter that already has an open task, the function adds a comment to that task and creates nothing.
- **Every open task of the project counts.** At each run the function reads all the open tasks of the project `Chat`: the tasks that it created, and the tasks that you wrote there by hand or with another tool. New information about the matter of one of your tasks becomes a comment on your task. The function also reads the description and the comments of a task before it adds to it, so it does not repeat what the task already says. Tasks in other projects are not read.
- **Only what still makes sense today.** The function reads old messages too, and judges every item as of the day of the run. It makes no task for a dinner, a trip, an event or a deadline of the past, for a plan that later messages cancelled, or for something that the chat shows as done. A date that has passed with an obligation that still stands (money still owed, an answer that someone waits for) is a task without a due date. The code also refuses any new task with a due date before today, whatever the model answers.
- **Done means closed.** When a later message, in any chat, shows without doubt that the matter of an open task is done, the function adds a comment that says what happened, and completes the task. It does this only for the tasks that it created: a task that you wrote gets the comment and stays open. A completed task stays in the task app, and you can reopen it. The function does not complete a task only because its date has passed.
- **Organised by area.** Each task of the function is in a section of the project `Chat`: one section for each area of `tasks_areas` in `cdk.json`, in that order. The model chooses the area from what the matter is about, and uses the last area (`Other`) when no other fits. To see the areas side by side, open the project with the board layout: each section is a column. A task is filed once: you can drag it to another section, and the function leaves it there. The function never moves a task that you wrote. To change the areas, edit `tasks_areas` and deploy `HubTasksStack`; the function creates the sections that do not exist yet. To rename an area, rename the section in the task app and change the name in `tasks_areas` in the same way, or the function creates a new section with the configured name. Existing tasks stay in the section that they have.
- **The tone counts.** The function makes no task from a joke, from irony or sarcasm, from a hypothesis, or from words said in an argument. When it is not clear that you really have something to do, it makes no task.
- **The language of the chat.** A task is in the language that you write in that chat. `tasks_language` is used only when the language is not clear. A comment on an existing task is in the language of that task.

### Step 1: deploy

```bash
npx cdk@latest deploy HubInfraStack HubGatewayStack HubTasksStack
```

The first two stacks get the app client `hub-tasks` and its ID in the allowed clients of the gateway. `HubTasksStack` needs `uv` or Docker on your computer to pack the libraries of the function.

With `"tasks_dry_run": "true"` in `cdk.json` the function writes nothing, the schedule is off, and the alarm `hub-TasksNoSuccess` sends no notification. Use this value for the first deploy, and keep it until you have read a dry run of the whole lookback period (step 4).

### Step 2: the token of the task app

The stack creates one secret, empty, for the configured app: `hub/asana-token` or `hub/todoist-token`. Only that secret exists, and the function can read only that one.

**Asana.** Create an Asana account (the free plan is enough). Open https://app.asana.com/0/my-apps (the developer console), "Create new token", give it a name, and copy it. Asana shows it once. In Asana the priority is a tag (`Urgent`, `Important`), because a task has no priority field in the free plan.

**Todoist.** Create a Todoist account (the free plan is enough). Open Settings, Integrations, Developer, and copy the API token.

Store the token in the secret of the app. In the AWS console: Secrets Manager, the secret, "Retrieve secret value", "Set secret value", Plaintext, paste the token alone, Save. Or in a terminal (the token is not shown and does not stay in the shell history):

```bash
read -rs TOKEN && aws secretsmanager put-secret-value --secret-id hub/asana-token \
  --secret-string "$TOKEN" --query VersionId --output text; unset TOKEN
```

Never put the token in a chat, in `cdk.json` or in the repository.

### Step 3: dry run

This run reads the last 2 days and returns the proposed tasks. It does not need the token of the task app: without it the answer has `"todoist_not_configured": 1` in the counts and the run knows no existing task. With the token, the dry run also reads your open tasks in the project `Chat` and proposes additions to them.

```bash
aws lambda invoke --function-name hub-tasks --cli-binary-format raw-in-base64-out \
  --payload '{"dry_run": true, "lookback_days": 2}' --cli-read-timeout 1860 /tmp/hub-tasks-dry-run.json
jq -r '.items[] | (if .action == "create" then "[\(.priority)] \(.title)  (\(.chat), \(.task_id))" else "  + added to \(.task_id), from \(.chat)" end) + (if .due_date then "  due \(.due_date) \(.due_time // "")" else "" end) + "\n    \(.context | gsub("\n"; "\n    "))\n"' /tmp/hub-tasks-dry-run.json
rm /tmp/hub-tasks-dry-run.json
```

An item with the action `complete` (shown like an addition) is a task that a real run would close. A line that starts with `+ added to` is new information for a task of the list (`proposed-1`, `proposed-2` and so on) or for a task that is already in the task app: in a real run it becomes a comment on that task. The file holds text from your chats: delete it after you read it. The proposed items are only in this answer. The function never writes them to its logs. The event can turn a dry run on, but it cannot turn it off, and only a dry run accepts `lookback_days`.

### Step 4: go live

Before this step, run the dry run of step 3 with `"lookback_days": 42`, the period that the first real run reads: a dry run of 2 days does not show what the function makes of old messages. When the proposed tasks look right, set `"tasks_dry_run": "false"` in `cdk.json`, and deploy:

```bash
npx cdk@latest deploy HubTasksStack --exclusively
```

The schedule starts: every 2 hours from 08:00 to 22:00, Europe/Berlin. The first runs read the last 42 days. Each run takes no new chat after 26 minutes (the function timeout is 30 minutes, the maximum of Lambda), so the first history can need more than one run. This is expected. In Asana the first run creates the project `Chat` as a board, with one column for each area; a new Asana project also has an empty first column that Asana names by itself, which you can delete.

### Change the task app

`tasks_destination` in `cdk.json` chooses the app. The rules, the areas and the project name `Chat` are the same for both. A deploy with the other value creates the secret of the new app, empty, and deletes the secret of the old one with its token.

1. Rehearse: deploy with `npx cdk@latest deploy HubTasksStack --exclusively -c tasks_destination=asana -c tasks_dry_run=true` (or `todoist`), store the token as in step 2, and run the dry run of step 3. A dry run reads the app and writes nothing there.
2. Decide what happens to the tasks that are open in the old app. The state table knows them by the identifiers of that app, which mean nothing in the other. The clean way is to empty the state table (cursors and task references), so that the first real run reads the whole look-back window again and builds the tasks in the new app from the chats. The tasks in the old app stay there until you delete them.
3. Go live: set `tasks_destination` in `cdk.json` and deploy without the `-c` options.

### Read the mailbox (Gmail, read-only)

The function can also read the new emails of your Gmail inbox. An email can add a comment to a task, complete it (for example the confirmation of an order for a task that says to buy that thing), or, rarely, open a task. The function asks Gmail for the sender, the subject and the short preview of each new email, never for the whole text or an attachment. The authorization has one scope, `gmail.readonly`: the function cannot send, move or delete an email. The search does not rely on the inbox categories of Gmail: advertising and newsletters reach the model with everything else, and the model is told to drop them.

Settings in `cdk.json`: `tasks_mail` (`gmail` or `none`), `tasks_mail_live` (`false`: only a dry run reads the mailbox; `true`: every run does), `tasks_mail_lookback_days` (how far back the first read goes, 14), `tasks_mail_query` (added to the search, in the format of the Gmail search box: `-from:news@example.com` keeps a sender out).

**Step 1: a Google Cloud project.** Done once, at https://console.cloud.google.com with the Google account of the mailbox. The labels below are the ones of the Google guides in December 2026.

1. Open the Personal mode page, https://console.cloud.google.com/auth/overview/personal (the "Personal mode onboarding page" of the Google help article 15549945). It makes a new project of its own and creates the OAuth client in one step: do not create a project first (the page asks for a new project even when one exists). Do not use "Google Auth platform", "Branding", "Get Started" either: its Audience step offers only Internal and External. Google describes Personal as limited to the one account that created the app, with no verification, no user cap and no authorization that expires after 7 days. It is chosen once, for a new application: an app already configured as External or Internal cannot be switched.
2. Download the JSON file of the client that the page created. If the page asks for the kind of client, choose "Desktop app". If it asks for scopes, add `https://www.googleapis.com/auth/gmail.readonly`.
3. Enable the Gmail API in that new project: menu, "APIs & Services", "Library", the Gmail API, "Enable". Check the project name at the top of the page first. Without this, the script of step 2 stops and says so.

If the Personal page is not offered to your account, the other way is: Audience External, then "Publish app" so that the status is "In production" (Google ties the 7-day expiry to the status "Testing"), the scope under "Data Access", "Add or Remove Scopes", and a client under "Clients", "Create Client", "Desktop app". Google then shows a warning that the app is not verified before the consent page; its guide says that verification is not needed when you are the only user of your app. This way was not tested.

**Step 2: authorize.** In the repository folder:

```bash
.venv/bin/python tools/gmail_authorize.py ~/Downloads/<the client file>.json
```

The script opens the Google consent page, receives the answer on your computer, checks that the Gmail API answers, and stores the authorization in the secret `hub/gmail-oauth`. It prints no token. Then delete the downloaded file. Nothing of the Hub keeps running on your computer.

**Step 3: rehearse.** This reads the emails of the last 14 days and returns what a real run would do. It reads no chat, writes nothing and moves no cursor. The schedule keeps running meanwhile; if a scheduled run is in progress, the command is refused and you try again later.

```bash
aws lambda invoke --function-name hub-tasks --cli-binary-format raw-in-base64-out \
  --payload '{"dry_run": true, "only": "mail", "lookback_days": 14}' --cli-read-timeout 1860 /tmp/hub-tasks-mail.json
jq '.counts, .errors' /tmp/hub-tasks-mail.json
jq -r '.items[] | "[\(.action)] \(.title)  (\(.task_id))\n    \(.context | gsub("\n"; "\n    "))\n"' /tmp/hub-tasks-mail.json
rm /tmp/hub-tasks-mail.json
```

`complete` is a task that a real run would close with that comment, `update` a comment on a task, `create` a new task. The file holds text from your emails: delete it after you read it.

**Step 4: go live.** Set `"tasks_mail_live": "true"` in `cdk.json` and deploy `HubTasksStack`. From the next run the mailbox is read after the chats. The first real read goes back 14 days.

**If it stops.** After a change of your Google password, or if you remove the access, Google refuses the stored authorization: the run fails with the error `MailAuthorizationRefused`, the alarm `hub-TasksErrors` tells you, and the tasks from the chats are still written. Run step 2 again. To turn the mailbox off, set `tasks_mail_live` to `false` (or `tasks_mail` to `none`, which also deletes the secret) and deploy. To take the access away at Google, remove the app at https://myaccount.google.com/connections.

### The Beeper tools that the function calls

As `tools/list` returns them through the gateway (Beeper Server 4.3, December 2026). The function calls only these two tools.

| Tool | Arguments that the function sends | Answer |
|---|---|---|
| `beeper___search_chats` | `lastActivityAfter` (ISO time, UTC), `limit` (200), and for an older page `cursor` with `direction: "before"` | Markdown text. One block for each chat: `## <title> (chatID: <number>)`, `Chat on <network> (...)`, `**Type**: single` or `group`, `**Last Activity**: <ISO time>`. A line `Next page (older): cursor='...', direction='before'` when there are more chats |
| `beeper___list_messages` | `chatID`, and `cursor` with `direction` (`"after"` for newer messages, `"before"` for older ones) | JSON text: `items` (20 for each call, newest first), `hasMore`, `oldestCursor`, `newestCursor`. Each item has `id`, `sortKey`, `chatID`, `timestamp`, `senderName`, `isSender` (true for a message of the owner), `type`, and when present `text` and `attachments` |

The cursor of a chat is the `sortKey` of its last processed message. `list_messages` has no time argument: for a chat without a cursor the function reads backwards from the newest message until it passes the start of the lookback period.

The answer of `search_chats` is text for a person, not a documented format. If a Beeper update changes it, the function fails with `FormatError` and the alarm `hub-TasksErrors` reports it.

### Operations

```bash
# The last runs: counts, timings and error types only
aws logs tail /aws/lambda/hub-tasks --since 6h

# Run now, without waiting for the schedule
aws lambda invoke --function-name hub-tasks --cli-read-timeout 1860 /dev/stdout

# Cursors and task references (identifiers and hashes, no text)
aws dynamodb scan --table-name hub-tasks-state --select COUNT
```

- **Compare two models.** Deploy with the other model for one dry run, without a change of `cdk.json`: `npx cdk@latest deploy HubTasksStack --exclusively -c tasks_model_id=eu.amazon.nova-2-lite-v1:0 -c tasks_dry_run=true`, run the dry run of step 3, then deploy again without the `-c` options. Each item of a dry run has `chat_position`, the place of its chat in the order of the run: a run of 15 minutes does not always reach every chat, so compare the items up to the lower position that both runs reached.
- **Change the model.** Set `tasks_model_id` in `cdk.json` and deploy `HubTasksStack`. The environment variable and the IAM policy change together. Check first that the model answers in this account: `aws bedrock-runtime converse --model-id <ID> --messages '[{"role":"user","content":[{"text":"ok"}]}]'`.
- **Stop the function.** Set `"tasks_dry_run": "true"` and deploy `HubTasksStack`: the schedule is off again. This does not stop a run that is already in progress. To stop a run in progress, deny everything to its role, wait until the run reaches its timeout of 30 minutes, then remove the policy:

  ```bash
  aws iam put-role-policy --role-name hub-tasks --policy-name emergency-stop \
    --policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Deny","Action":"*","Resource":"*"}]}'
  # 30 minutes later, with the schedule off:
  aws iam delete-role-policy --role-name hub-tasks --policy-name emergency-stop
  ```

  A deny on `bedrock:InvokeModel` alone is not enough: in a test it did not stop the model calls of a running function for at least 3 minutes. The deny on every action does: each chat starts with a read of DynamoDB.
- **Read a period again.** Only a dry run does this (`lookback_days` in the event). A real run always continues from the cursors.
- **A task that you complete or delete in the task app** is not created again for the same message, and it gets no more comments. The function sees the change at its next run with news in a chat. If the same matter comes up again later, the function creates a new task.
- **A task that you move to another project** stays known to the function if the function created it: it still gets comments. A task that you wrote yourself is read only while it is in the project `Chat`.
- **A task that you rename** keeps its new title: the function never changes a title.
- **The model made two tasks for one matter.** The function cannot merge tasks, and it never deletes one. Delete or complete the extra task in the task app, and keep the other: later information goes to the task that is still open.
- **Alarms.** `hub-TasksErrors`: a run failed in the last hour (the log line `run_finished` or `run_failed` has the error types). `hub-TasksNoSuccess`: no successful run in 6 hours. This alarm counts only the hours from 07:00 to 21:00 UTC, which is 08:00 to 22:00 in Berlin in winter and 09:00 to 23:00 in summer, so it does not fire at night.
- **Remove everything.** `npx cdk@latest destroy HubTasksStack`, then remove the client from the allowed clients (delete the `hub-tasks` client block in `hub/infra_stack.py`) and deploy the other stacks. The table `hub-tasks-state` has deletion protection and stays: delete it by hand if you want.

## Operations

### Where things are on the instance

| Item | Location |
|---|---|
| Hub scripts | `/opt/hub/` |
| Hub settings (no secret) | `/etc/hub/hub.conf` |
| Caddy environment (secrets, mode 0600) | `/etc/caddy/hub.env` |
| Setup log | `/var/log/hub/hub-setup.log` |
| Health log | `/var/log/hub/hub-health.log` |
| Caddy access log | `/var/log/caddy/access.log` |
| Beeper Server logs (they stay on the instance) | `/home/beeper/.beeper/logs/profiles/` and `/home/beeper/.beeper/profiles/server/server/logs/` |
| Beeper data | `/home/beeper/.beeper/` |

### Useful commands

```bash
# Beeper Server service
sudo -iu beeper systemctl --user status beeper-profile-server.service --no-pager
sudo -iu beeper systemctl --user restart beeper-profile-server.service

# Timers: health every 5 minutes, Beeper update at 04:30
systemctl list-timers hub-health.timer beeper-update.timer --no-pager
sudo journalctl -u beeper-update.service --since yesterday --no-pager

# Run the daily update now
sudo systemctl start beeper-update.service

# Apply the configuration again (safe at any time)
sudo /opt/hub/setup.sh
```

### After a change in `instance/`

A deploy with a changed user data stops and starts the instance, but the new user data does not run again by itself. After the deploy, open a session and run the new user data:

```bash
TOKEN=$(curl -s -X PUT -H "X-aws-ec2-metadata-token-ttl-seconds: 60" http://169.254.169.254/latest/api/token)
curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/user-data | sudo bash
tail -n 5 /var/log/hub/hub-setup.log
```

Expected result: the last line of the log ends with `done`.

### A chat account disconnects

The alarm `hub-BeeperBridges` reports it. Open a session, switch to `beeper`, run `beeper accounts list`, and connect the account again with the local bridge, for example `beeper accounts add local-whatsapp` (see step 5).

### An agent sees only the last 50 messages of a chat

Beeper Server keeps about 50 messages for each chat and loads older messages on request. When an agent asks for older messages, the first answer can be an empty page with `hasMore: true`. The older messages arrive a few seconds later. The agent must then ask again: with the same cursor first and, if the page is still empty, from the newest message of the chat (Telegram needs this). Write this rule in the instructions of the agent:

```text
When list_messages of the Hub returns no items and hasMore is true, wait 30 seconds and call it again with the same cursor. If it is still empty, read the chat again from the newest message: the older messages are then in the pages. Do this at most 3 times for a chat. search_messages finds only messages that were already loaded: to search an old period of a chat, first load it with list_messages.
```

For WhatsApp, the phone must be online: the older messages come from the phone.

### Load older messages on the instance

`instance/hub-preload.sh` asks Beeper Server for the older messages of chats, so that the agents and `search_messages` find them at once. It is slow on purpose: one request at a time, a random pause of 30 to 60 seconds after each request that goes to the chat network, a longer pause after each chat. It stops when a chat network gives nothing for 3 chats in a row. It prints counts and dates only.

Each request makes the bridge fetch 100 to 150 older messages. In a test the Telegram bridge made about 3 fetches of 50 messages each minute. The WhatsApp bridge took the older messages from the history that the phone sent when the account was connected, without a new request to the phone.

The script is not in the user data (the user data is close to its size limit). Copy it to the instance from the repository:

```bash
aws ssm send-command --instance-ids "$INSTANCE_ID" --document-name AWS-RunShellScript \
  --parameters "commands=[\"echo $(base64 < instance/hub-preload.sh | tr -d '\n') | base64 -d > /opt/hub/hub-preload.sh && chmod 755 /opt/hub/hub-preload.sh\"]"
```

Run it in the background, in a session on the instance:

```bash
sudo systemd-run --unit=hub-preload --collect --property=Nice=10 \
  --property=StandardOutput=append:/var/log/hub/hub-preload.log \
  --property=StandardError=append:/var/log/hub/hub-preload.log \
  /opt/hub/hub-preload.sh --months 12
```

- `--months N`: how far back (default 12; `0` is the whole history).
- `--chats FILE`: only the chats of the file. Each line has a chat ID (field `id` of `GET /v1/chats` of Beeper Server), a tab, and an optional label for the output. Without this option the script takes every chat of the local bridges.
- `--pause N`: the base pause in seconds (default 30). Do not make it shorter.

Follow it, or stop it:

```bash
tail -f /var/log/hub/hub-preload.log
sudo systemctl stop hub-preload.service
```

Each chat gives one line, for example `chat 3/20 chat-3 messages=800 new=750 oldest=2021-05-01 network_requests=8 end=start of the chat` (`new` counts the messages that this run loaded). The values of `end`:

| `end` | Meaning |
|---|---|
| `start of the chat` | The whole history is on the instance. |
| `cutoff` | The script reached the limit of `--months`. |
| `no answer from the network` | Three requests in a row gave no older messages. For WhatsApp, check that the phone is online. Run the script again later. |
| `error from the Beeper API` | Beeper Server did not answer for 5 minutes. |

A second run is safe: the messages that are already on the instance need no request to the chat network. A restart of the instance stops the run; start it again.

### The Beeper sign-in changes

After a new sign-in to Beeper Server, the access token changes. Run `sudo /opt/hub/hub-configure.sh`. The daily update at 04:30 also does it.

### Memory alarm

If `hub-MemoryUsed` stays in ALARM, change `INSTANCE_TYPE` in `hub/config.py` to the next size (`t4g.medium` after `t4g.small`) and deploy `HubInfraStack`. The instance stops and starts; the data stays on the volume. `cdk diff` says "may be replaced", but CloudFormation only restarts an instance with an EBS root volume when the two types are compatible, and the instance has termination protection. A change from `t4g.micro` to `t4g.small` keeps the same instance and volume. Start `hub-preload.sh` again if it was running.

When the memory runs out, the kernel stops Beeper Server and systemd starts it again. A sign-in that was open at that moment fails with `404 Bridge login session not found`: start it again.

### Restore from a backup

1. In AWS Backup, restore the latest recovery point of the vault `hub-vault` as a new instance, or create an AMI from it.
2. Termination protection is on. To replace the instance through CDK, turn it off first in the EC2 console.
3. On the restored instance, run `sudo /opt/hub/setup.sh`. It finds the Beeper configuration and runs `hub-configure.sh`.
4. A chat network can ask for a new sign-in after a restore. Check with `beeper accounts list`.
