#!/usr/bin/env bash
# Interactive sign-in to the Beeper account, through the setup API of the local
# Beeper Server. It replaces `beeper setup --email`, which fails in Beeper CLI
# 0.6.3-0.6.5 ("client.app.login" is undefined). Run it as the user `beeper`.
# Secrets are never passed as command arguments and never written to a log.
set -euo pipefail

die() { echo "beeper-signin: $*" >&2; exit 1; }
[[ "$(id -un)" == "beeper" ]] || die "run this script as the user beeper (sudo -iu beeper)"
[[ -t 0 ]] || die "this script needs an interactive terminal"

TARGET_FILE="$HOME/.beeper/targets/server.json"
[[ -f "$TARGET_FILE" ]] || die "$TARGET_FILE not found: run 'beeper setup --server --install' first"
BASE="$(jq -r '.baseURL // empty' "$TARGET_FILE")"
[[ -n "$BASE" ]] || die "no baseURL in $TARGET_FILE"
BEARER="$(jq -r '.auth.accessToken // empty' "$TARGET_FILE")"

# call <GET|POST> <path> [json body]: sets API_STATUS and API_BODY.
call() {
  local out body="${3:-}" data=()
  [[ "$1" == "GET" ]] || data=(-H 'Content-Type: application/json' --data-binary @-)
  out="$(printf '%s' "${body:-{\}}" | curl -sS -m 90 -X "$1" "${data[@]}" \
    -H @<(printf 'Authorization: Bearer %s' "$BEARER") -w '\n%{http_code}' "$BASE$2")" \
    || die "Beeper Server does not answer at $BASE (check: beeper targets status server)"
  API_STATUS="${out##*$'\n'}"
  API_BODY="${out%$'\n'*}"
}
ok() { [[ "$API_STATUS" == 2* ]] || die "$1 failed (HTTP $API_STATUS): $(jq -r '.message // empty' <<<"$API_BODY" 2>/dev/null)"; }
state() { call GET /v1/app/setup; ok "status request"; jq -r '.state' <<<"$API_BODY"; }
confirm() { local a; read -r -p "$1 [y/N] " a; [[ "$a" == [yY]* ]]; }

sign_in() {
  local email code id username
  BEARER="setup-login-public-client"
  read -r -p "Email of the Beeper account: " email
  call POST /v1/app/setup/start; ok "start"
  id="$(jq -r '.setupRequestID' <<<"$API_BODY")"
  call POST /v1/app/setup/email "$(jq -n --arg i "$id" --arg e "$email" '{setupRequestID:$i,email:$e}')"; ok "email step"
  for _ in 1 2 3; do
    read -r -p "Code received by email: " code
    call POST /v1/app/setup/response "$(jq -n --arg i "$id" --arg c "${code// /}" '{setupRequestID:$i,response:$c}')"
    [[ "$API_STATUS" == 2* ]] && break
    echo "The code was not accepted: $(jq -r '.message // empty' <<<"$API_BODY" 2>/dev/null)"
  done
  ok "code check"
  if [[ "$(jq -r '.registrationRequired // false' <<<"$API_BODY")" == "true" ]]; then
    echo "No Beeper account exists for this email. Suggested usernames: $(jq -r '(.usernameSuggestions // []) | join(", ")' <<<"$API_BODY")"
    read -r -p "Username for the new account: " username
    echo "Terms of use: https://www.beeper.com/terms-onboarding  Privacy policy: https://www.beeper.com/privacy"
    confirm "Do you accept the Beeper terms and create the account?" || die "cancelled"
    call POST /v1/app/setup/register "$(jq --arg u "$username" '{acceptTerms:true,leadToken,setupRequestID,username:$u}' <<<"$API_BODY")"; ok "registration"
  fi
  [[ -n "$(jq -r '.matrix.accessToken // empty' <<<"$API_BODY")" ]] || die "the server returned no access token"
  # Store the token like the CLI does (the token never appears in a command line).
  local tmp; umask 077; tmp="$(mktemp "$TARGET_FILE.XXXXXX")"
  jq -s '.[0] + {auth:{accessToken:.[1].matrix.accessToken,source:"manual",tokenType:"Bearer"}}' \
    "$TARGET_FILE" <(printf '%s' "$API_BODY") >"$tmp"
  mv "$tmp" "$TARGET_FILE"
  BEARER="$(jq -r '.auth.accessToken' "$TARGET_FILE")"
  echo "Signed in as $(jq -r '.matrix.userID' <<<"$API_BODY")."
}

new_recovery_key() {
  local key
  call POST /v1/app/setup/verification/recovery-key/reset; ok "recovery key creation"
  key="$(jq -r '.recoveryKey' <<<"$API_BODY")"
  printf '\nNew recovery key (save it now in your password manager, it is not stored here):\n\n  %s\n\n' "$key"
  confirm "Did you save the recovery key? It becomes the key of this account." || die "cancelled: the account keeps its previous state"
  call POST /v1/app/setup/verification/recovery-key/reset/confirm "$(printf '%s' "$key" | jq -Rs '{recoveryKey:.}')"; ok "recovery key confirmation"
}

existing_recovery_key() {
  local key
  read -r -s -p "Recovery key (not shown): " key; echo
  call POST /v1/app/setup/verification/recovery-key "$(printf '%s' "$key" | jq -Rs '{recoveryKey:.}')"; ok "recovery key check"
}

[[ -n "$BEARER" ]] && call GET /v1/app/setup && [[ "$API_STATUS" == 2* ]] || BEARER=""
if [[ -z "$BEARER" || "$(state)" == "needs-login" ]]; then sign_in; fi

for _ in $(seq 1 40); do
  s="$(state)"
  case "$s" in
    ready)
      # Beeper Server can create the keys itself at sign-in, without showing the recovery key.
      # In the state "ready" it refuses a new key (HTTP 409), and no API shows the stored one.
      call GET /v1/app/setup
      if [[ "$(jq -r '.e2ee.hasBackedUpRecoveryKey' <<<"$API_BODY")" == "false" ]]; then
        echo "Note: Beeper Server created the recovery key itself and did not show it (see RUNBOOK.md, step 3)."
      fi
      echo "Beeper Server is ready."; exit 0 ;;
    needs-cross-signing-setup)
      echo "This account has no encryption keys yet: a new recovery key is created."
      new_recovery_key ;;
    needs-verification | verification-in-progress | needs-recovery-key | needs-secrets)
      echo "State: $s. This device must be verified to read encrypted messages."
      echo "  1. Type the recovery key of the account"
      echo "  2. Create a new recovery key (older encrypted history can become unreadable)"
      echo "  3. Stop here and verify from another signed-in device (run: beeper setup -t server)"
      read -r -p "Choose [1]: " choice
      case "${choice:-1}" in 1) existing_recovery_key ;; 2) new_recovery_key ;; *) exit 0 ;; esac ;;
    initializing | needs-first-sync | login-in-progress) echo "State: $s. Waiting..."; sleep 15 ;;
    *) die "unexpected state: $s" ;;
  esac
done
echo "Beeper Server is still in state '$s'. Check later with: beeper verify status -t server"
