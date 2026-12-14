#!/bin/bash
# Publishes the health metrics BeeperProcess, BeeperApi and BeeperBridges to CloudWatch
# and writes one line to the hub-health log. Runs as root every 5 minutes.
set -uo pipefail
# shellcheck source=instance/hub-lib.sh
source /opt/hub/hub-lib.sh

LOG_FILE=/var/log/hub/hub-health.log
process=0
api=0
bridges=0
detail=""

if as_beeper systemctl --user is-active --quiet "$BEEPER_UNIT"; then
  process=1
fi

if read_beeper_target --file-only 2>/dev/null; then
  code="$(curl -s -o /dev/null -m 10 -w '%{http_code}' \
    -H "Authorization: Bearer $BEEPER_TOKEN" "http://127.0.0.1:$BEEPER_PORT/v1/info" || true)"
  [[ "$code" == "200" ]] && api=1
  detail="info_http=${code:-none}"
else
  detail="target=missing"
fi

# Each bridge lists its accounts. An account is healthy when its status is "connected",
# or "backfilling" (connected, and loading the history). No account at all is not healthy.
statuses="$(as_beeper timeout 60 beeper bridges list -t "$BEEPER_TARGET" --json 2>/dev/null |
  jq -r '[(.data // .)[] | .accounts[]? | .status // "unknown"] | join(",")' 2>/dev/null || true)"
if [[ -n "$statuses" ]]; then
  bridges=1
  IFS=',' read -ra items <<<"$statuses"
  for status in "${items[@]}"; do
    [[ "$status" == "connected" || "$status" == "backfilling" ]] || bridges=0
  done
fi
detail="$detail accounts=${statuses:-none}"

dimensions="[{\"Name\":\"Host\",\"Value\":\"$HUB_METRIC_HOST\"}]"
metric_data="[
  {\"MetricName\":\"BeeperProcess\",\"Dimensions\":$dimensions,\"Value\":$process},
  {\"MetricName\":\"BeeperApi\",\"Dimensions\":$dimensions,\"Value\":$api},
  {\"MetricName\":\"BeeperBridges\",\"Dimensions\":$dimensions,\"Value\":$bridges}
]"
published=yes
aws cloudwatch put-metric-data --namespace "$HUB_METRIC_NAMESPACE" --metric-data "$metric_data" || published=no

echo "$(date -Is) BeeperProcess=$process BeeperApi=$api BeeperBridges=$bridges published=$published $detail" >>"$LOG_FILE"
[[ "$published" == "yes" ]]
