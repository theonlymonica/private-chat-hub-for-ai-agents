#!/bin/bash
# Installs or updates the Beeper CLI to the latest release. Runs as the user beeper.
#
# HUB_BEEPER_CLI_SOURCE selects the source:
#   npm     the npm package beeper-cli, with a prefix inside the home directory
#   github  the release archive of github.com/beeper/cli
# The npm launcher only downloads that same archive, but the npm package can be older
# than the latest release (see hub/config.py).
set -euo pipefail
# shellcheck source=/dev/null
source /etc/hub/hub.conf

PREFIX="$HOME/.local"
export TMPDIR="$HOME/.cache/hub-tmp"
mkdir -p "$PREFIX/bin" "$TMPDIR"

case "$HUB_BEEPER_CLI_SOURCE" in
npm)
  npm install --global --prefix "$PREFIX" --no-fund --no-audit beeper-cli@latest
  ;;
github)
  release="$(curl -fsSL --retry 3 -m 60 https://api.github.com/repos/beeper/cli/releases/latest)"
  tag="$(jq -r '.tag_name' <<<"$release")"
  [[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "unexpected release tag: $tag" >&2; exit 1; }
  version="${tag#v}"
  file="beeper-cli-${version}-linux-arm64.tar.gz"
  dest="$PREFIX/lib/beeper-cli/$version"
  if [[ ! -x "$dest/bin/beeper" ]]; then
    work="$(mktemp -d "$TMPDIR/cli.XXXXXX")"
    trap 'rm -rf "$work"' EXIT
    curl -fsSL --retry 3 -m 600 -o "$work/$file" \
      "https://github.com/beeper/cli/releases/download/$tag/$file"
    digest="$(jq -r --arg file "$file" '.assets[] | select(.name == $file) | .digest // empty' <<<"$release")"
    if [[ "$digest" == sha256:* ]]; then
      echo "${digest#sha256:}  $work/$file" | sha256sum --check --quiet
    fi
    mkdir "$work/out"
    tar -xzf "$work/$file" -C "$work/out"
    [[ -x "$work/out/bin/beeper" ]] || { echo "bin/beeper is missing in $file" >&2; exit 1; }
    mkdir -p "$PREFIX/lib/beeper-cli"
    rm -rf "$dest"
    mv "$work/out" "$dest"
  fi
  ln -sfn "$dest/bin/beeper" "$PREFIX/bin/beeper"
  find "$PREFIX/lib/beeper-cli" -mindepth 1 -maxdepth 1 -type d ! -name "$version" -exec rm -rf {} +
  ;;
*)
  echo "unknown HUB_BEEPER_CLI_SOURCE: $HUB_BEEPER_CLI_SOURCE" >&2
  exit 1
  ;;
esac

echo "Beeper CLI: $("$PREFIX/bin/beeper" --version 2>/dev/null | head -n 1)"
