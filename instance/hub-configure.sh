#!/bin/bash
# Writes /etc/caddy/hub.env with the current Beeper port and token, the gateway key and
# the ACME credentials, and reloads Caddy if the file changed. Run as root.
set -euo pipefail
# shellcheck source=instance/hub-lib.sh
source /opt/hub/hub-lib.sh

ENV_FILE=/etc/caddy/hub.env

fail() {
  echo "hub-configure: $*" >&2
  exit 1
}

[[ $EUID -eq 0 ]] || fail "run this script as root"

read_beeper_target || fail "cannot read the port and the token of Beeper Server"

HUB_KEY="$(aws secretsmanager get-secret-value --secret-id "$HUB_GATEWAY_KEY_SECRET" \
  --query SecretString --output text)" || fail "cannot read the secret $HUB_GATEWAY_KEY_SECRET"

eab_json="$(aws acm get-acme-external-account-binding-credentials \
  --acme-external-account-binding-arn "$HUB_EAB_ARN" --output json)" ||
  fail "cannot read the ACME external account binding credentials"
EAB_KID="$(jq -r '.KeyId // empty' <<<"$eab_json")"
EAB_HMAC="$(jq -r '.MacKey // empty' <<<"$eab_json")"
unset eab_json

# The values go into a systemd environment file and into the Caddyfile without quotes.
for name in BEEPER_PORT BEEPER_TOKEN HUB_KEY HUB_ACME_DIRECTORY EAB_KID EAB_HMAC; do
  [[ "${!name}" =~ ^[A-Za-z0-9._~:/+=-]+$ ]] || fail "$name is empty or contains unexpected characters"
done

umask 077
new_file="$(mktemp /etc/caddy/hub.env.XXXXXX)"
trap 'rm -f "$new_file"' EXIT
cat >"$new_file" <<ENV_END
BEEPER_PORT=$BEEPER_PORT
BEEPER_TOKEN=$BEEPER_TOKEN
HUB_KEY=$HUB_KEY
ACME_DIRECTORY=$HUB_ACME_DIRECTORY
EAB_KID=$EAB_KID
EAB_HMAC=$EAB_HMAC
ENV_END

changed=0
if ! cmp -s "$new_file" "$ENV_FILE"; then
  chown root:root "$new_file"
  chmod 0600 "$new_file"
  mv -f "$new_file" "$ENV_FILE"
  changed=1
fi

# Caddy runs as the user caddy: a log file that root created stops it at start.
[[ ! -e /var/log/caddy/access.log ]] || chown caddy:caddy /var/log/caddy/access.log
systemctl enable caddy.service >/dev/null 2>&1
if ! systemctl is-active --quiet caddy.service; then
  systemctl start caddy.service
  echo "hub-configure: Caddy started (Beeper port $BEEPER_PORT)"
elif [[ $changed -eq 1 ]]; then
  systemctl reload caddy.service
  echo "hub-configure: $ENV_FILE changed, Caddy reloaded (Beeper port $BEEPER_PORT)"
else
  echo "hub-configure: no change"
fi
