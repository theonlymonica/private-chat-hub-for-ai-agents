#!/bin/bash
# Daily update of the Beeper CLI and of Beeper Server. Runs as root from
# beeper-update.timer; the Beeper commands run as the user beeper.
# A failed step never stops the server: the health alarms report a broken update.
set -uo pipefail
# shellcheck source=instance/hub-lib.sh
source /opt/hub/hub-lib.sh

SERVER_LINK="$BEEPER_HOME/.beeper/bin/beeper-server"

echo "beeper-update: updating the CLI"
as_beeper timeout 900 /opt/hub/beeper-cli-install.sh || echo "beeper-update: the CLI update failed"

if [[ ! -e "$SERVER_LINK" ]]; then
  echo "beeper-update: Beeper Server is not installed yet, nothing more to do"
  exit 0
fi

before="$(readlink -f "$SERVER_LINK" || true)"
echo "beeper-update: updating Beeper Server"
# "beeper update --server" installs the new version. It restarts only the servers that
# the CLI started itself: a server that runs as a systemd service keeps the old version
# (checked in the CLI source, 0.6.2 and 0.6.5). The restart below covers that case.
as_beeper timeout 1800 beeper update --server || echo "beeper-update: 'beeper update --server' reported an error"
after="$(readlink -f "$SERVER_LINK" || true)"

if as_beeper systemctl --user is-enabled --quiet "$BEEPER_UNIT" 2>/dev/null; then
  if [[ "$before" != "$after" ]]; then
    echo "beeper-update: new Beeper Server version, restarting $BEEPER_UNIT"
    as_beeper systemctl --user restart "$BEEPER_UNIT" || echo "beeper-update: the restart failed"
  elif ! as_beeper systemctl --user is-active --quiet "$BEEPER_UNIT"; then
    echo "beeper-update: $BEEPER_UNIT is not active, starting it"
    as_beeper systemctl --user start "$BEEPER_UNIT" || echo "beeper-update: the start failed"
  fi
  sleep 20
fi

/opt/hub/hub-configure.sh || echo "beeper-update: hub-configure.sh failed"
exit 0
