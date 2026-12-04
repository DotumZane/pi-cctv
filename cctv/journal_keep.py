"""Keep each Pi's system log across reboots.

By default Pi OS keeps the journal in memory, so a reboot erased the history
the dashboard's "Download 48-hour logs" is meant to show (a temperature step
at 4 AM could not be traced after a 10:45 restart). journald is told to store
it on the SD card instead, capped small and kept no longer than the
dashboard's own 7-day history, so the card is not worn by log writes.
Nothing here waits on the network.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

CONF_DIR = Path("/etc/systemd/journald.conf.d")
CONF_NAME = "90-pi-cctv.conf"
JOURNALD_BINARIES = (Path("/usr/lib/systemd/systemd-journald"), Path("/lib/systemd/systemd-journald"))
CONFIG_TEXT = (
    "# Installed by the Pi CCTV agent: keep the system log across reboots.\n"
    "[Journal]\n"
    "Storage=persistent\n"
    "SystemMaxUse=64M\n"
    "MaxRetentionSec=7day\n"
)


def configure(conf_dir: Path | None = None, journald_present: bool | None = None) -> bool:
    """Write the persistent-journal setting; returns True when it changed."""
    if journald_present is None:
        journald_present = any(path.exists() for path in JOURNALD_BINARIES)
    if not journald_present:
        return False  # a development machine, or a system without journald
    conf_dir = conf_dir or CONF_DIR
    path = conf_dir / CONF_NAME
    try:
        if path.read_text() == CONFIG_TEXT:
            return False
    except OSError:
        pass
    conf_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{CONF_NAME}-", dir=conf_dir, text=True)
    try:
        os.fchmod(descriptor, 0o644)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(CONFIG_TEXT)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return True


def apply() -> None:
    """Restart journald so it moves this boot's log from memory onto the card."""
    subprocess.run(["systemctl", "restart", "systemd-journald.service"],
                   capture_output=True, text=True, timeout=30, check=False)
    subprocess.run(["journalctl", "--flush"], capture_output=True, text=True, timeout=30, check=False)
