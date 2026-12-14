"""Builds the EC2 user data from the files in instance/.

The scripts stay as separate files in the repository. They are packed into one
deterministic tar.gz archive, which the bootstrap script (instance/user_data.sh)
carries as a base64 payload. This keeps the user data below the 16 KB limit of EC2.
"""

from __future__ import annotations

import base64
import gzip
import io
import tarfile
from pathlib import Path

INSTANCE_DIR = Path(__file__).resolve().parent.parent / "instance"
BOOTSTRAP = "user_data.sh"
USER_DATA_LIMIT = 16 * 1024
# Tools that the owner runs by hand and that the instance does not need at boot. They stay
# out of the user data, which is close to its limit; RUNBOOK.md says how to copy them.
MANUAL_TOOLS = frozenset({"hub-preload.sh"})


def _bundle_files() -> list[Path]:
    return sorted(
        path
        for path in INSTANCE_DIR.rglob("*")
        if path.is_file()
        and path.name != BOOTSTRAP
        and path.name not in MANUAL_TOOLS
        and not path.name.startswith(".")
    )


def build_bundle() -> str:
    """Returns the base64 text of a reproducible tar.gz archive of instance/."""
    tar_bytes = io.BytesIO()
    with tarfile.open(fileobj=tar_bytes, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path in _bundle_files():
            info = tarfile.TarInfo(path.relative_to(INSTANCE_DIR).as_posix())
            data = path.read_bytes()
            info.size = len(data)
            info.mtime = 0
            info.mode = 0o755 if path.suffix == ".sh" else 0o644
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            tar.addfile(info, io.BytesIO(data))
    gz_bytes = io.BytesIO()
    with gzip.GzipFile(fileobj=gz_bytes, mode="wb", mtime=0, compresslevel=9) as gz:
        gz.write(tar_bytes.getvalue())
    encoded = base64.b64encode(gz_bytes.getvalue()).decode("ascii")
    return "\n".join(encoded[i : i + 76] for i in range(0, len(encoded), 76))


def render_user_data(settings: dict[str, str]) -> str:
    """Renders instance/user_data.sh.

    `settings` becomes /etc/hub/hub.conf on the instance. The values can be
    CloudFormation tokens, so the size check below counts only the literal text.
    """
    template = (INSTANCE_DIR / BOOTSTRAP).read_text()
    conf_lines = "\n".join(f"{key}={value}" for key, value in settings.items())
    for marker in ("__HUB_CONF__", "__HUB_BUNDLE__"):
        if template.count(marker) != 1:
            raise ValueError(f"{BOOTSTRAP} must contain {marker} exactly once")
    rendered = template.replace("__HUB_CONF__", conf_lines).replace(
        "__HUB_BUNDLE__", build_bundle()
    )
    # Tokens render as short placeholders here; leave room for their real values.
    if len(rendered.encode()) > USER_DATA_LIMIT - 1024:
        raise ValueError(
            f"user data is {len(rendered.encode())} bytes: too close to the 16 KB limit of EC2"
        )
    return rendered
