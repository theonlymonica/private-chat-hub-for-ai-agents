#!/bin/bash
# Loads the older messages of chats into Beeper Server, slowly. Runs as root.
#
# Beeper keeps about 50 messages for each chat and loads older ones only on request:
# this script asks for them, page after page. It prints counts and dates, never text.
#
# The script is slow on purpose, so that the chat networks see the same requests as from
# a person who scrolls back in a chat:
#   - one request at a time, never two chats together;
#   - after each request that went to the chat network, a pause of PAUSE to 2 x PAUSE
#     seconds (random); after each chat, a pause three times longer;
#   - when a chat network gives nothing for 3 chats in a row, the script stops.
# Pages that are already on the instance need no request to the network and no pause.
#
# How Beeper Server 4.3.418 behaves (checked in December 2026):
#   - a request beyond the oldest local message returns an empty page with hasMore, and
#     makes the bridge fetch older messages (Telegram: 2 or 3 batches of 50 messages);
#   - the messages arrive a few seconds later, but the same request stays empty and
#     makes the bridge fetch again. A request from two pages before finds them.
# So after an empty page the script waits, goes back two pages, and continues from there.
#
# Usage: hub-preload.sh [--months N] [--chats FILE] [--pause SECONDS]
#   --months N    stop at messages older than N months (default 12; 0 = whole history)
#   --chats FILE  one chat per line: chat ID, a tab, an optional label for the output
#                 (default: every chat of the local bridges)
#   --pause N     base pause in seconds (default 30)
set -euo pipefail
# shellcheck source=instance/hub-lib.sh
source /opt/hub/hub-lib.sh

# A page that Beeper already has comes back at once. A slower answer means that Beeper
# asked the chat network for older messages (it waits from 1 to 10 seconds for them).
NETWORK_MS=800
MAX_STALL=3 # requests to the network in a row that bring no new message
MAX_SILENT_CHATS=3

months=12 chats_file="" pause=30
while (($#)); do
  case "$1" in
    --months | --chats | --pause)
      [[ $# -ge 2 ]] || { echo "$1 needs a value" >&2; exit 2; }
      case "$1" in --months) months="$2" ;; --chats) chats_file="$2" ;; *) pause="$2" ;; esac
      shift 2 ;;
    *) echo "usage: hub-preload.sh [--months N] [--chats FILE] [--pause SECONDS]" >&2; exit 2 ;;
  esac
done
[[ "$months" =~ ^[0-9]+$ && "$pause" =~ ^[0-9]+$ ]] || { echo "--months and --pause need a number" >&2; exit 2; }
cutoff=""
((months == 0)) || cutoff="$(date -u -d "-$months months" +%F)"

read_beeper_target --file-only
api() {
  curl -sS -m 60 -H @<(printf 'Authorization: Bearer %s' "$BEEPER_TOKEN") "http://127.0.0.1:$BEEPER_PORT$1"
}
uri() { jq -rn --arg v "$1" '$v | @uri'; }
now_ms() { echo $(($(date +%s%N) / 1000000)); }
nap() { sleep $(($1 + RANDOM % ($1 + 1))); } # from N to 2N seconds

list="$(mktemp)"
trap 'rm -f "$list"' EXIT
if [[ -n "$chats_file" ]]; then
  grep -v '^[[:space:]]*$' "$chats_file" >"$list"
else
  cursor=""
  while :; do
    page="$(api "/v1/chats?limit=200${cursor:+&direction=before&cursor=$(uri "$cursor")}")"
    jq -r '.items[] | select(.accountID | startswith("local-")) | .id' <<<"$page" >>"$list"
    [[ "$(jq -r '.hasMore and (.items | length > 0)' <<<"$page")" == true ]] || break
    cursor="$(jq -r '.oldestCursor' <<<"$page")"
  done
fi
total="$(wc -l <"$list")"
echo "$(date -Is) start chats=$total cutoff=${cutoff:-none} pause=${pause}s"

i=0 loaded=0 requests=0 silent=0
while IFS=$'\t' read -r id label; do
  i=$((i + 1)) count=0 cursor="" errors=0 chat_requests=0 oldest="" end="start of the chat"
  stall=0 edge_count=-1 first_edge=-1
  page_cursors=() page_counts=() # the cursor of each request, and the messages it returned
  enc="$(uri "$id")"
  while :; do
    started="$(now_ms)"
    page="$(api "/v1/chats/$enc/messages${cursor:+?direction=before&cursor=$(uri "$cursor")}" || true)"
    took=$(($(now_ms) - started))
    n="$(jq -r '.items | length' <<<"$page" 2>/dev/null || true)"
    if [[ ! "$n" =~ ^[0-9]+$ ]]; then
      # Beeper Server can restart (daily update): wait and ask again.
      ((++errors <= 5)) || { end="error from the Beeper API"; break; }
      sleep 60
      continue
    fi
    more="$(jq -r '.hasMore' <<<"$page")"
    if ((n == 0)); then
      [[ "$more" == true ]] || break
      # The end of the local messages: Beeper asked the chat network for older ones.
      chat_requests=$((chat_requests + 1))
      ((first_edge >= 0)) || first_edge=$count
      if ((count > edge_count)); then stall=0; else stall=$((stall + 1)); fi
      edge_count=$count
      ((stall < MAX_STALL)) || { end="no answer from the network"; break; }
      nap "$pause"
      for _ in 1 2; do # go back two pages
        last=$((${#page_counts[@]} - 1))
        ((last >= 0)) || break
        cursor="${page_cursors[last]}" count=$((count - page_counts[last]))
        unset "page_cursors[last]" "page_counts[last]"
      done
      continue
    fi
    errors=0 count=$((count + n))
    page_cursors+=("$cursor") page_counts+=("$n")
    oldest="$(jq -r '[.items[].timestamp] | min | .[0:10]' <<<"$page")"
    next="$(jq -r '.items | min_by(.sortKey | tonumber) | .sortKey' <<<"$page")"
    [[ "$next" != "$cursor" ]] || { end="no progress"; break; }
    cursor="$next"
    [[ -z "$cutoff" || ! "$oldest" < "$cutoff" ]] || { end="cutoff"; break; }
    [[ "$more" == true ]] || break
    if ((took >= NETWORK_MS)); then
      chat_requests=$((chat_requests + 1))
      nap "$pause"
    fi
  done
  new=0
  ((first_edge < 0)) || new=$((count - first_edge))
  loaded=$((loaded + count)) requests=$((requests + chat_requests))
  echo "$(date -Is) chat $i/$total ${label:-} messages=$count new=$new oldest=${oldest:-none} network_requests=$chat_requests end=$end"
  if [[ "$end" == "no answer from the network" ]] && ((new == 0)); then
    silent=$((silent + 1))
    if ((silent >= MAX_SILENT_CHATS)); then
      echo "$(date -Is) stopped: $silent chats in a row got nothing from the network. Check the accounts (for WhatsApp, the phone must be online) and run the script again later."
      exit 1
    fi
  else
    silent=0
  fi
  ((chat_requests == 0)) || nap $((pause * 3))
done <"$list"
echo "$(date -Is) done chats=$total messages=$loaded network_requests=$requests"
