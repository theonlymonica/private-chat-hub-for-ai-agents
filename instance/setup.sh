#!/bin/bash
# Configures the Hub instance. user_data.sh runs it at the first boot; it is safe to
# run again as root at any time (for example after an instance replacement).
#
# It does not install or configure Beeper Server: the owner does that in the runbook,
# because the Beeper sign-in needs an email code and a device verification.
set -euo pipefail

# shellcheck source=/dev/null
source /etc/hub/hub.conf
export DEBIAN_FRONTEND=noninteractive

HUB_DIR=/opt/hub
BEEPER_USER=beeper
WORK_DIR="$(mktemp -d /var/tmp/hub-setup.XXXXXX)"
trap 'rm -rf "$WORK_DIR"' EXIT

log() {
  echo "[hub-setup $(date -Is)] $*"
}

render() {
  # render <source> <destination> <mode>: replaces the __NAME__ words of a template.
  sed \
    -e "s|__HUB_EMAIL__|$HUB_EMAIL|g" \
    -e "s|__HUB_DOMAIN__|$HUB_DOMAIN|g" \
    -e "s|__HUB_METRIC_NAMESPACE__|$HUB_METRIC_NAMESPACE|g" \
    -e "s|__HUB_METRIC_HOST__|$HUB_METRIC_HOST|g" \
    -e "s|__HUB_HEALTH_LOG_GROUP__|$HUB_HEALTH_LOG_GROUP|g" \
    -e "s|__HUB_CADDY_LOG_GROUP__|$HUB_CADDY_LOG_GROUP|g" \
    -e "s|__BEEPER_HOME__|$BEEPER_HOME|g" \
    -e "s|__BEEPER_UID__|$BEEPER_UID|g" \
    "$1" >"$WORK_DIR/render"
  install -m "$3" "$WORK_DIR/render" "$2"
}

# ---------------------------------------------------------------- base system

log "time zone and packages"
timedatectl set-timezone Europe/Berlin

packages=(unattended-upgrades jq curl unzip ca-certificates gnupg logrotate)
if [[ "$HUB_BEEPER_CLI_SOURCE" == "npm" ]]; then
  # Node.js and npm are needed only when the Beeper CLI comes from npm.
  packages+=(nodejs npm)
fi
apt-get update
apt-get install -y --no-install-recommends "${packages[@]}"

install -m 0644 "$HUB_DIR/apt-hub-unattended-upgrades" /etc/apt/apt.conf.d/52hub-unattended-upgrades
install -m 0644 "$HUB_DIR/apt-hub-auto-upgrades" /etc/apt/apt.conf.d/20auto-upgrades
systemctl enable --now unattended-upgrades.service

# Administrative access is Session Manager only: no SSH server on port 22.
systemctl mask --now ssh.socket ssh.service

log "AWS CLI v2"
curl -fsSL --retry 3 -o "$WORK_DIR/awscliv2.zip" \
  https://awscli.amazonaws.com/awscli-exe-linux-aarch64.zip
unzip -q -o "$WORK_DIR/awscliv2.zip" -d "$WORK_DIR"
"$WORK_DIR/aws/install" --update
aws --version

log "CloudWatch agent"
curl -fsSL --retry 3 -o "$WORK_DIR/amazon-cloudwatch-agent.deb" \
  https://amazoncloudwatch-agent.s3.amazonaws.com/ubuntu/arm64/latest/amazon-cloudwatch-agent.deb
dpkg -i "$WORK_DIR/amazon-cloudwatch-agent.deb"

# ---------------------------------------------------------------- user beeper

log "user $BEEPER_USER"
if ! id "$BEEPER_USER" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "/home/$BEEPER_USER" --shell /bin/bash "$BEEPER_USER"
fi
BEEPER_HOME="$(getent passwd "$BEEPER_USER" | cut -d: -f6)"
BEEPER_UID="$(id -u "$BEEPER_USER")"
# With lingering, the systemd user services of beeper run without a login session.
loginctl enable-linger "$BEEPER_USER"
install -d -o "$BEEPER_USER" -g "$BEEPER_USER" -m 0700 \
  "$BEEPER_HOME/.cache" "$BEEPER_HOME/.cache/hub-tmp" "$BEEPER_HOME/.local" "$BEEPER_HOME/.local/bin"

# Environment of an interactive shell of beeper ("sudo -iu beeper" in the runbook).
cat >/etc/profile.d/hub-beeper.sh <<'PROFILE_END'
if [ "$(id -un)" = "beeper" ]; then
  export PATH="$HOME/.local/bin:$HOME/.beeper/bin:$PATH"
  export TMPDIR="$HOME/.cache/hub-tmp"
  export XDG_RUNTIME_DIR="/run/user/$(id -u)"
  export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
fi
PROFILE_END

# The systemd user manager of beeper must run before "systemctl --user" works.
systemctl start "user@$BEEPER_UID.service"

log "Beeper CLI (source: $HUB_BEEPER_CLI_SOURCE)"
# shellcheck source=instance/hub-lib.sh
source "$HUB_DIR/hub-lib.sh"
as_beeper "$HUB_DIR/beeper-cli-install.sh"

# ---------------------------------------------------------------- Caddy

log "Caddy"
if [[ ! -f /usr/share/keyrings/caddy-stable-archive-keyring.gpg ]]; then
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key |
    gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  chmod 0644 /usr/share/keyrings/caddy-stable-archive-keyring.gpg
fi
curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt \
  >/etc/apt/sources.list.d/caddy-stable.list
chmod 0644 /etc/apt/sources.list.d/caddy-stable.list
apt-get update
apt-get install -y caddy

install -d -m 0755 /etc/systemd/system/caddy.service.d
install -m 0644 "$HUB_DIR/systemd/caddy-hub.conf" /etc/systemd/system/caddy.service.d/hub.conf
render "$HUB_DIR/Caddyfile.tmpl" /etc/caddy/Caddyfile 0644
systemctl daemon-reload
if [[ ! -f /etc/caddy/hub.env ]]; then
  # The package starts Caddy with its default site on port 80. Stop it: Caddy starts
  # again when hub-configure.sh has written /etc/caddy/hub.env.
  systemctl stop caddy.service
fi

# ---------------------------------------------------------------- logs and metrics

log "logs, CloudWatch agent configuration"
install -d -m 0755 /var/log/hub
touch /var/log/hub/hub-health.log
render "$HUB_DIR/logrotate-hub" /etc/logrotate.d/hub 0644
render "$HUB_DIR/amazon-cloudwatch-agent.json" "$WORK_DIR/amazon-cloudwatch-agent.json" 0644
/opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
  -a fetch-config -m ec2 -s -c "file:$WORK_DIR/amazon-cloudwatch-agent.json"

# ---------------------------------------------------------------- services

log "systemd units"
for unit in hub-health.service hub-health.timer beeper-update.service beeper-update.timer hub-configure.service; do
  render "$HUB_DIR/systemd/$unit" "/etc/systemd/system/$unit" 0644
done
systemctl daemon-reload
systemctl enable --now hub-health.timer beeper-update.timer
systemctl enable hub-configure.service

# After an instance replacement from a backup, Beeper Server is already configured.
if [[ -f "$BEEPER_HOME/.beeper/targets/server.json" ]]; then
  log "Beeper Server is configured: running hub-configure.sh"
  "$HUB_DIR/hub-configure.sh" || log "hub-configure.sh failed"
fi

log "done"
