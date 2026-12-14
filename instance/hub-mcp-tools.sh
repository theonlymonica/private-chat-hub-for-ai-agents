#!/bin/bash
# Prints the names of the MCP tools that Beeper Server serves, one per line. Run as root.
# Compare the list with READ_ONLY_TOOLS in hub/config.py before the deploy of HubGatewayStack.
set -euo pipefail
# shellcheck source=instance/hub-lib.sh
source /opt/hub/hub-lib.sh
read_beeper_target --file-only

curl -fsS -m 30 "http://127.0.0.1:$BEEPER_PORT/v0/mcp" \
  -H @<(printf 'Authorization: Bearer %s' "$BEEPER_TOKEN") \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' |
  sed -n 's/^data: //; /^{/p' | jq -r '.result.tools[].name' | sort
