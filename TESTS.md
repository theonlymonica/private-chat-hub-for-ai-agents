# Hub: acceptance tests

Run the local tests first. They check the CloudFormation templates and the instance files without any access to AWS:

```bash
.venv/bin/python -m pytest -q
```

Expected result: every test passes.

The tests below need the deployed stacks. The commands that start with `aws` or `npx` run on your computer. The commands under "On the instance" run in a Session Manager shell (see `RUNBOOK.md`, step 2).

Set these variables on your computer first:

```bash
export AWS_PROFILE=my-aws-profile AWS_REGION=eu-central-1
INSTANCE_ID=$(aws cloudformation describe-stacks --stack-name HubInfraStack \
  --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" --output text)
```

## 1. The instance accepts HTTPS only from the resource gateway

```bash
aws ec2 describe-security-groups --filters Name=group-name,Values=hub-instance,hub-resource-gateway \
  --query "SecurityGroups[].{Name:GroupName,Id:GroupId,In:IpPermissions[].{Proto:IpProtocol,From:FromPort,To:ToPort,Cidrs:IpRanges[].CidrIp,Groups:UserIdGroupPairs[].GroupId}}"
```

Expected result:

- `hub-instance` has one inbound rule: `tcp` from 443 to 443, `Cidrs` empty, and `Groups` with the ID of `hub-resource-gateway`.
- `hub-resource-gateway` has no inbound rule (`In` is empty).

## 2. Caddy answers 401 without the key and 404 on every other path

On the instance:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://hub.example.com/v0/mcp
curl -s -o /dev/null -w '%{http_code}\n' -X POST -H 'X-Hub-Key: wrong' https://hub.example.com/v0/mcp
curl -s -o /dev/null -w '%{http_code}\n' https://hub.example.com/v1/info
curl -s -o /dev/null -w '%{http_code}\n' https://hub.example.com/
```

Expected result: `401`, `401`, `404`, `404`.

## 3. The certificate comes from Amazon Trust Services and is valid

On the instance:

```bash
echo | openssl s_client -connect hub.example.com:443 -servername hub.example.com 2>/dev/null |
  openssl x509 -noout -issuer -subject -dates
curl -sS -o /dev/null -w 'tls_verify=%{ssl_verify_result}\n' -X POST https://hub.example.com/v0/mcp
```

Expected result: the issuer contains `O=Amazon`, the date `notAfter` is in the future, and `tls_verify=0`. The subject is empty: the certificate has the name `hub.example.com` only as a subject alternative name, and `tls_verify=0` confirms that the name matches.

## 4. The Gateway lists only the allowed tools

This test and the next two need an access token of the Cognito user. The simplest source is an MCP client that is already connected:

- In your MCP client, open the connector and read its tool list.
- Or run the MCP Inspector on your computer: `npx @modelcontextprotocol/inspector`, transport "Streamable HTTP", the Gateway MCP URL, OAuth with the client ID and secret of `mcp-client`.

Expected result: the tool list contains exactly these 9 names and no other Beeper tool:

```
beeper___search
beeper___search_chats
beeper___get_chat
beeper___search_messages
beeper___list_messages
beeper___download_attachment
beeper___get_accounts
beeper___search_contacts
beeper___search_docs
```

With a token in the variable `TOKEN` and the Gateway MCP URL in `GATEWAY_URL`, the same check from a terminal:

```bash
curl -s "$GATEWAY_URL" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | sed -n 's/^data: //; /^{/p' | jq -r '.result.tools[].name'
```

## 5. The Policy denies `send_message`

```bash
curl -s "$GATEWAY_URL" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"beeper___send_message","arguments":{"chatID":"test","text":"test"}}}'
```

Expected result: the answer has `"isError": true` and the text `Tool call not allowed due to policy enforcement`. No message is sent.

Without a token, the same request must return HTTP 401 with a `WWW-Authenticate` header that contains `resource_metadata`.

## 6. `search_messages` returns results through the Gateway

```bash
curl -s "$GATEWAY_URL" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"beeper___search_messages","arguments":{"query":"hello"}}}'
```

Expected result: the answer has no `isError`, and it contains messages from your chats. In your MCP client, the request "search my chats for hello" gives the same result.

## 7. A stopped Beeper Server creates alerts, and a start clears them

On the instance:

```bash
sudo -iu beeper systemctl --user stop beeper-profile-server.service
```

Expected result: within 15 minutes, two emails from `hub-alerts` arrive with `ALARM: "hub-BeeperProcess"` and `ALARM: "hub-BeeperApi"`. The alarm `hub-BeeperBridges` goes to ALARM too, because the account list is not available.

Then start the service again:

```bash
sudo -iu beeper systemctl --user start beeper-profile-server.service
```

Expected result: within 15 minutes, the emails `OK: "hub-BeeperProcess"` and `OK: "hub-BeeperApi"` arrive.

To see the alarm states without waiting for the email:

```bash
aws cloudwatch describe-alarms --alarm-name-prefix hub- --query "MetricAlarms[].[AlarmName,StateValue]" --output table
```

## 8. AWS Backup has a completed recovery point

Run this after the first daily window (03:00 UTC, the job can need one hour to start):

```bash
aws backup list-recovery-points-by-backup-vault --backup-vault-name hub-vault \
  --query "RecoveryPoints[].[CreationDate,Status,ResourceType]" --output table
```

Expected result: at least one row with the status `COMPLETED` and the resource type `EC2`.

## 9. The custom domain for Amazon Quick opens nothing without a token

**Only with Amazon Quick enabled** (`QUICK_ENABLED = True`, RUNBOOK.md section 10). Without it the custom domain does not exist and this test does not apply.

```bash
EDGE=https://mcp.hub.example.com
BODY='{"jsonrpc":"2.0","id":1,"method":"tools/list"}'

# 401 with this domain in the header, from CloudFront
curl -s -o /dev/null -D - -X POST -H 'content-type: application/json' -d "$BODY" "$EDGE/mcp" | grep -iE '^HTTP|www-authenticate'
# 401 from the gateway: the token goes through and the gateway refuses it
curl -s -X POST -H 'content-type: application/json' -H 'authorization: Bearer not.a.token' -d "$BODY" "$EDGE/mcp"
# The metadata, and the registration answer for a request that asks for another callback
curl -s "$EDGE/.well-known/oauth-authorization-server" | jq '{issuer, registration_endpoint}'
curl -s -X POST -H 'content-type: application/json' -d '{"redirect_uris":["https://example.com/cb"]}' "$EDGE/register" | jq '{redirect_uris, token_endpoint_auth_method}'
# Every other path
for path in / /v0/mcp /.well-known/openid-configuration; do curl -s -o /dev/null -w "$path %{http_code}\n" "$EDGE$path"; done
# Cognito has no open registration and no CIMD policy
USER_POOL_ID=$(aws cloudformation describe-stack-resources --stack-name HubInfraStack \
  --query "StackResources[?ResourceType=='AWS::Cognito::UserPool'].PhysicalResourceId" --output text)
aws cognito-idp list-cimd-policies --user-pool-id "$USER_POOL_ID" --max-results 10 --query 'length(CIMDPolicies)'
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://hub-example.auth.eu-central-1.amazoncognito.com/oauth2/register
```

Expected result: `401` and `resource_metadata="https://mcp.hub.example.com/.well-known/oauth-protected-resource"`; `Invalid Bearer token`; the issuer and the registration endpoint on `mcp.hub.example.com`; `redirect_uris` with only `https://quick.aws.com/sn/oauthcallback` (not `example.com`) and `none`; `404` three times; `0`; `404`.

## 10. Hub tasks: the machine token lists the read tools, and `send_message` is denied

```bash
TOKEN_URL=$(aws cloudformation describe-stacks --stack-name HubInfraStack \
  --query "Stacks[0].Outputs[?OutputKey=='TokenUrl'].OutputValue" --output text)
GATEWAY_URL=$(aws cloudformation describe-stacks --stack-name HubGatewayStack \
  --query "Stacks[0].Outputs[?OutputKey=='GatewayMcpUrl'].OutputValue" --output text)
SECRET=$(aws secretsmanager get-secret-value --secret-id hub/cognito/hub-tasks --query SecretString --output text)
TOKEN=$(curl -s -u "$(jq -r .client_id <<<"$SECRET"):$(jq -r .client_secret <<<"$SECRET")" \
  -d 'grant_type=client_credentials&scope=hub/read' "$TOKEN_URL" | jq -r .access_token); unset SECRET

curl -s "$GATEWAY_URL" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | sed -n 's/^data: //; /^{/p' | jq -r '.result.tools[].name'

curl -s "$GATEWAY_URL" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"beeper___send_message","arguments":{"chatID":"!hub-tasks-test-no-such-chat:invalid","text":"test"}}}' \
  | sed -n 's/^data: //; /^{/p' | jq -c '.error // .result'
```

Expected result: the 9 tool names of test 4; then an error with `Tool Execution Denied: Tool call not allowed due to policy enforcement`. The chat ID does not exist, so no message can be sent even if the policy is wrong.

A token of this client has `client_id` and `scope`, and no `username`. The policy depends on the scope only.

## 11. Hub tasks: a dry run returns items and writes nothing

```bash
aws lambda invoke --function-name hub-tasks --cli-binary-format raw-in-base64-out \
  --payload '{"dry_run": true, "lookback_days": 2}' --cli-read-timeout 1860 /tmp/hub-tasks-dry-run.json
jq -c '{dry_run, counts, errors, items: (.items | length)}' /tmp/hub-tasks-dry-run.json; rm /tmp/hub-tasks-dry-run.json
aws dynamodb scan --table-name hub-tasks-state --select COUNT --query Count --output text
```

Expected result: `"dry_run": true`, counts for chats and messages, `"errors": {}` and a number of items. One matter has one item with the action `create`; more information about it is an item with the action `update` and the same `task_id`, and a matter that the chat shows as done is an item with the action `complete`. Each item is in the language that the owner writes in that chat. Before the first real run the table has `0` items, and after it the number does not change. The task app has no new task and no new comment.

## 12. Hub tasks: a real run creates tasks, and a second run creates nothing

After step 4 of the runbook section 11:

```bash
aws lambda invoke --function-name hub-tasks --cli-read-timeout 1860 /dev/stdout | jq -c 'select(.counts) | {dry_run, counts, errors}'
```

Expected result: `"dry_run": false` and `tasks_created` greater than 0 at the first runs. In the task app, the project `Chat` has the tasks. In Todoist urgent tasks show as P1 (red), important tasks as P2 (orange), and normal tasks have no priority flag (the API values are 4, 3 and 1). In Asana the priority is a tag, `Urgent` or `Important`, and a normal task has no tag. Only an urgent task has a time. A normal task has no due date. The description ends with `chat: <name of the chat>`. A task is in the language of its chat. New information about a matter that already has an open task is a comment on that task, with the name of the chat that it comes from. This is also true for a task that you wrote yourself in the project `Chat`: write one, send yourself a message about the same matter, run the function, and expect a comment on your task and no new task. The counts have `open_tasks` and `open_tasks_of_the_owner`.

Run the command again when no new message arrived. Expected result: `tasks_created` is absent, and `chats_without_news` is equal to `chats_listed`.

## 13. Hub tasks: the logs hold no content

```bash
aws logs filter-log-events --log-group-name /aws/lambda/hub-tasks \
  --start-time $(( ($(date +%s) - 86400) * 1000 )) --query 'events[].message' --output json \
  | jq -r '.[]' | grep -v '^$' | grep -vE '^(INIT_START|START|END|REPORT|\[tls-profile\]|\{"counts": )'
```

Expected result: no output after successful runs. Every line of the function is one JSON object with counts, timings and error types. After a failed run there is also a line `{"error": "<type>", "event": "run_failed"}` and the Python traceback of `RunFailed`, without message text, task titles or names.

## 14. Hub tasks: the two alarms exist and send to `hub-alerts`

```bash
aws cloudwatch describe-alarms --alarm-name-prefix hub-Tasks \
  --query 'MetricAlarms[].[AlarmName,StateValue,ActionsEnabled,AlarmActions[0],OKActions[0]]' --output text
aws scheduler get-schedule --name hub-tasks --query '[State,ScheduleExpression,ScheduleExpressionTimezone]' --output text
```

Expected result: `hub-TasksErrors` and `hub-TasksNoSuccess`, both with the ARN of `hub-alerts` twice. In dry run `hub-TasksNoSuccess` has `False` for the actions and the schedule is `DISABLED`; after step 4 they are `True` and `ENABLED`. The schedule is `cron(0 8-22/2 * * ? *)` in `Europe/Berlin`.

## Additional checks

These checks confirm the security requirements.

```bash
# IMDSv2 required, hop limit 1, no key pair, termination protection
aws ec2 describe-instances --instance-ids "$INSTANCE_ID" \
  --query "Reservations[0].Instances[0].{Tokens:MetadataOptions.HttpTokens,Hops:MetadataOptions.HttpPutResponseHopLimit,Key:KeyName,Ip:PrivateIpAddress}"
aws ec2 describe-instance-attribute --instance-id "$INSTANCE_ID" --attribute disableApiTermination \
  --query DisableApiTermination.Value

# Root volume encrypted
aws ec2 describe-volumes --filters Name=attachment.instance-id,Values="$INSTANCE_ID" \
  --query "Volumes[].[VolumeType,Size,Encrypted]" --output text

# Every Hub log group keeps 7 days
aws logs describe-log-groups --query "logGroups[?contains(logGroupName,'hub')].[logGroupName,retentionInDays]" --output table

# The ACME domain validation is valid
aws acm list-acme-endpoints --query "AcmeEndpoints[].AcmeEndpointArn" --output text |
  xargs -n1 aws acm list-acme-domain-validations --acme-endpoint-arn |
  jq -r '.AcmeDomainValidations[] | [.DomainName, .Status] | @tsv'
```

Expected result: `required`, `1`, no key name, `10.40.0.10`, `true`; `gp3 20 True`; `7` for each log group; `hub.example.com VALID`.
