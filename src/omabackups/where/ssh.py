"""SSH to the backup server: one shared connection per job, our own key and
our own known-hosts file, the host key filed under one fixed name (so the
home address and the away address check the same key, D17).
chacha20 is OpenSSH's default and the fastest on a Pi (D25): left as is.
"""

import os
from pathlib import Path

from omabackups.core import paths

ACCOUNT = "omabackups-gate"


def common(control_dir: Path) -> list[str]:
    return [
        "-o", f"HostKeyAlias={paths.SERVER_ALIAS}",
        "-o", "ControlMaster=auto",
        "-o", f"ControlPath={control_dir}/ssh-%C",
        "-o", "ControlPersist=60",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4",
        "-o", "ConnectTimeout=15",
    ]


def gatekeeper_ssh() -> list[str]:
    """The root jobs' SSH program and options (no target): this computer's key."""
    control = paths.system_run_dir()
    control.mkdir(parents=True, exist_ok=True)
    return ["ssh", "-T", "-o", "BatchMode=yes",
            "-o", "IdentitiesOnly=yes", "-i", str(paths.keys_dir() / "ssh_key"),
            "-o", f"UserKnownHostsFile={paths.known_hosts_file()}",
            "-o", "StrictHostKeyChecking=yes", "-o", "GlobalKnownHostsFile=/dev/null",
            *common(control)]


def target(address: str) -> str:
    return f"{ACCOUNT}@{address}"


def rsync_target(address: str) -> str:
    """rsync's user@host (D73): an IPv6 address in [brackets], or rsync cuts
    it at its first colon. SSH itself takes the bare address."""
    return target(f"[{address}]" if ":" in address else address)


def as_gatekeeper(address: str) -> list[str]:
    """The full SSH command to the gatekeeper (add the request after it)."""
    return [*gatekeeper_ssh(), target(address)]


def as_user(address: str, login: str, known_hosts: Path) -> list[str]:
    """Setup's SSH: the user's own login on the server, typed passwords. A new
    server's host key is kept the first time (as 1.x: accept-new), in
    `known_hosts` for the root jobs; a key that changes later is refused.
    No raw "yes/no/[fingerprint]" question, no "Permanently added" line:
    ssh says only real errors (15 Nov 2026)."""
    control = paths.runtime_dir()
    control.mkdir(parents=True, exist_ok=True)
    os.chmod(control, 0o700)
    return ["ssh", "-o", f"UserKnownHostsFile={known_hosts}",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR", *common(control), f"{login}@{address}"]
