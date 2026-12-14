#!/bin/bash
# Hub instance bootstrap. hub/instance_bundle.py renders this file: it writes the
# settings to /etc/hub/hub.conf and unpacks the other files of instance/ to /opt/hub.
# All the work happens in /opt/hub/setup.sh, which is safe to run again.
set -euo pipefail
install -d -m 0755 /etc/hub /opt/hub /var/log/hub
exec >>/var/log/hub/hub-setup.log 2>&1

cat >/etc/hub/hub.conf <<'HUB_CONF_END'
__HUB_CONF__
HUB_CONF_END
chmod 0644 /etc/hub/hub.conf

base64 -d <<'HUB_BUNDLE_END' | tar -xz -C /opt/hub --no-same-owner
__HUB_BUNDLE__
HUB_BUNDLE_END

exec /opt/hub/setup.sh
