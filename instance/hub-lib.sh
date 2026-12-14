#!/bin/bash
# Shared settings and helpers. Source this file; do not run it.

# shellcheck source=/dev/null
source /etc/hub/hub.conf
export AWS_DEFAULT_REGION="$HUB_REGION"

BEEPER_USER=beeper
BEEPER_TARGET=server
BEEPER_UNIT="beeper-profile-${BEEPER_TARGET}.service"
BEEPER_HOME="$(getent passwd "$BEEPER_USER" | cut -d: -f6)"
BEEPER_TARGET_FILE="$BEEPER_HOME/.beeper/targets/${BEEPER_TARGET}.json"
BEEPER_PATH="$BEEPER_HOME/.local/bin:$BEEPER_HOME/.beeper/bin:/usr/local/bin:/usr/bin:/bin"

# Runs a command as the user beeper, with the environment of its systemd user session.
# TMPDIR stays on the root volume: the Beeper CLI downloads large files and then
# renames them into the home directory, which fails across file systems.
as_beeper() {
  local uid
  uid="$(id -u "$BEEPER_USER")"
  runuser -u "$BEEPER_USER" -- env -i \
    HOME="$BEEPER_HOME" USER="$BEEPER_USER" LOGNAME="$BEEPER_USER" \
    PATH="$BEEPER_PATH" LANG=C.UTF-8 \
    TMPDIR="$BEEPER_HOME/.cache/hub-tmp" \
    XDG_RUNTIME_DIR="/run/user/$uid" \
    DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
    "$@"
}

# Sets BEEPER_PORT and BEEPER_TOKEN from the Beeper CLI target "server".
# "beeper targets show server --json" prints the target, access token included. If the
# command fails, the function reads the same data from the target file, whose path and
# fields belong to the current CLI version (checked with 0.6.5).
read_beeper_target() {
  local json=""
  if [[ "${1:-}" != "--file-only" ]]; then
    json="$(as_beeper timeout 30 beeper targets show "$BEEPER_TARGET" --json 2>/dev/null || true)"
  fi
  if ! jq -e '(.data // .) | .auth.accessToken' >/dev/null 2>&1 <<<"$json"; then
    if [[ ! -r "$BEEPER_TARGET_FILE" ]]; then
      echo "Beeper target file not found: $BEEPER_TARGET_FILE. Run the Beeper setup of the runbook first." >&2
      return 1
    fi
    json="$(cat "$BEEPER_TARGET_FILE")"
  fi
  BEEPER_TOKEN="$(jq -r '(.data // .) | .auth.accessToken // empty' <<<"$json")"
  BEEPER_PORT="$(jq -r '(.data // .) | (.port // .runtime.port // (.baseURL // "" | capture(":(?<p>[0-9]+)/?$").p) // empty)' <<<"$json" 2>/dev/null || true)"
  if [[ -z "$BEEPER_TOKEN" ]]; then
    echo "Field auth.accessToken is missing in the Beeper target \"$BEEPER_TARGET\". Sign in to Beeper Server again, or check if the CLI changed its format." >&2
    return 1
  fi
  if [[ ! "$BEEPER_PORT" =~ ^[0-9]+$ ]]; then
    echo "The port of the Beeper target \"$BEEPER_TARGET\" is missing (fields port and baseURL)." >&2
    return 1
  fi
}
