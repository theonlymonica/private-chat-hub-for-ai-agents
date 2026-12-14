"""Static checks of the files in instance/."""

import base64
import gzip
import io
import re
import tarfile
from pathlib import Path

from hub.instance_bundle import INSTANCE_DIR, build_bundle, render_user_data


def test_bundle_is_reproducible_and_complete():
    assert build_bundle() == build_bundle()
    archive = tarfile.open(fileobj=io.BytesIO(gzip.decompress(base64.b64decode(build_bundle()))))
    names = set(archive.getnames())
    for expected in (
        "setup.sh",
        "hub-lib.sh",
        "hub-configure.sh",
        "hub-health.sh",
        "beeper-update.sh",
        "beeper-cli-install.sh",
        "beeper-signin.sh",
        "Caddyfile.tmpl",
        "amazon-cloudwatch-agent.json",
        "systemd/hub-health.timer",
        "systemd/beeper-update.timer",
    ):
        assert expected in names
    assert "user_data.sh" not in names
    assert "hub-preload.sh" not in names  # copied by hand, see RUNBOOK.md
    assert archive.getmember("setup.sh").mode == 0o755


def test_user_data_renders_the_settings():
    rendered = render_user_data({"HUB_REGION": "eu-central-1", "HUB_DOMAIN": "example.test"})
    assert rendered.startswith("#!/bin/bash")
    assert "HUB_REGION=eu-central-1\nHUB_DOMAIN=example.test" in rendered
    assert "__HUB_" not in rendered


def test_bash_scripts_are_strict():
    for script in INSTANCE_DIR.glob("*.sh"):
        text = script.read_text()
        if script.name == "hub-lib.sh":  # sourced by the other scripts
            continue
        # The two periodic scripts must reach their last step after a failed command.
        expected = "set -uo pipefail" if script.name in ("hub-health.sh", "beeper-update.sh") else "set -euo pipefail"
        assert expected in text, script.name


def test_caddyfile_exposes_only_the_mcp_path():
    caddyfile = (INSTANCE_DIR / "Caddyfile.tmpl").read_text()
    assert "@mcp path /v0/mcp" in caddyfile
    assert "respond 401" in caddyfile and "respond 404" in caddyfile
    assert "header_up -X-Hub-Key" in caddyfile
    assert "request>headers>Authorization delete" in caddyfile
    assert "request>headers>X-Hub-Key delete" in caddyfile
    assert "auto_https disable_redirects" in caddyfile
    assert "disable_http_challenge" in caddyfile
    assert len(re.findall(r"reverse_proxy", caddyfile)) == 1


def test_cloudwatch_agent_sends_only_the_two_allowed_log_files():
    import json

    agent = json.loads((INSTANCE_DIR / "amazon-cloudwatch-agent.json").read_text())
    files = [item["file_path"] for item in agent["logs"]["logs_collected"]["files"]["collect_list"]]
    assert files == ["/var/log/hub/hub-health.log", "/var/log/caddy/access.log"]
    collected = agent["metrics"]["metrics_collected"]
    assert collected["mem"]["measurement"] == ["mem_used_percent"]
    assert collected["disk"]["measurement"] == ["disk_used_percent"]
    assert collected["disk"]["resources"] == ["/"]
    assert agent["agent"]["metrics_collection_interval"] == 60


def test_signin_script_keeps_secrets_out_of_command_lines():
    script = (INSTANCE_DIR / "beeper-signin.sh").read_text()
    # The token and the recovery key reach curl and jq through files or stdin.
    assert "--arg t" not in script and "--arg k" not in script
    assert '-H "Authorization' not in script
    assert "read -r -s" in script
    # No email address is written in the script: the owner types it.
    assert "@" not in re.sub(r"@<\(|@-", "", script.replace("${data[@]}", ""))


def test_preload_script_prints_no_chat_content():
    text = (INSTANCE_DIR / "hub-preload.sh").read_text()
    # The output has counts and dates only: no message text, no chat title, no chat ID.
    assert ".text" not in text and ".title" not in text
    for line in text.splitlines():
        if line.lstrip().startswith("echo"):
            assert "$id" not in line and "$page" not in line
    # The token goes to curl through a file descriptor, not through the command line.
    assert "-H @<(" in text and '-H "Authorization' not in text


def test_preload_script_is_slow_by_default():
    text = (INSTANCE_DIR / "hub-preload.sh").read_text()
    assert re.search(r"\bpause=30\b", text)
    assert 'nap "$pause"' in text and "nap $((pause * 3))" in text
    assert "MAX_SILENT_CHATS=3" in text and "exit 1" in text
    assert not re.search(r"&\s*$", text, re.M)  # nothing runs in the background
