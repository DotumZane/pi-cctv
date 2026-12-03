"""Run a fixed, unattended Debian/Raspberry Pi OS package update."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path


DEVICE_STATE_FILE = Path(os.environ.get("CCTV_AGENT_STATE_FILE", "/var/lib/pi-cctv/device.json"))
COMMAND_TIMEOUT_SECONDS = 1800
# Package downloads go through the dashboard's cache to the internet, and a
# brief outage there fails the whole update. Downloading is safe to repeat, so
# retry it after a pause; installing only starts once everything is on the Pi.
DOWNLOAD_RETRY_DELAYS = (60, 60)
# Raspberry Pi OS never creates /var/run/reboot-required (an Ubuntu feature),
# so also decide from what the upgrade actually installed. These only take
# effect after a reboot: the kernel and boot firmware, rebuilt boot files, and
# libraries or services that every running program or the whole system uses.
REBOOT_PACKAGES = {
    "kernel": r"linux-image-\S+|raspberrypi-kernel",
    "boot firmware": r"raspi-firmware|raspberrypi-bootloader",
    "C library": r"libc6",
    "systemd": r"systemd|libsystemd0|udev|dbus",
}


def reboot_reasons(output: str) -> list[str]:
    """Return why the installed updates need a reboot (empty when they don't)."""
    installed = set(re.findall(r"^(?:Unpacking|Setting up) ([A-Za-z0-9.+-]+)", output, re.MULTILINE))
    reasons = [
        label for label, pattern in REBOOT_PACKAGES.items()
        if any(re.fullmatch(pattern, package) for package in installed)
    ]
    if "update-initramfs: Generating" in output:
        reasons.append("boot files rebuilt")
    if Path("/var/run/reboot-required").exists() and not reasons:
        reasons.append("requested by an installed package")
    return reasons


DPKG_OPTIONS = ["-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold"]


def report(state: dict, status: str, output: str = "", reboot_required: bool = False,
           reasons: list[str] | None = None) -> None:
    details = {"output": output[-12000:], "reboot_required": reboot_required}
    if reasons:
        details["reboot_reasons"] = reasons
    payload = json.dumps({"state": status, "details": details}).encode()
    request = urllib.request.Request(
        f"{state['server'].rstrip('/')}/api/devices/{state['id']}/maintenance/os-update",
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {state['device_token']}"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        response.read()


def run_update(state_path: Path = DEVICE_STATE_FILE) -> int:
    try:
        state = json.loads(state_path.read_text())
        if not all(state.get(key) for key in ("id", "server", "device_token")):
            raise ValueError("device state is missing required enrollment fields")
    except (OSError, ValueError, TypeError) as exc:
        print(f"Cannot load enrolled device state: {exc}", file=sys.stderr, flush=True)
        return 2

    output: list[str] = []
    try:
        report(state, "running")
        environment = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}

        def run(command: list[str], retry: bool) -> None:
            delays = DOWNLOAD_RETRY_DELAYS if retry else ()
            for attempt in range(len(delays) + 1):
                output.append("$ " + " ".join(command))
                result = subprocess.run(
                    command,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=COMMAND_TIMEOUT_SECONDS,
                    env=environment,
                )
                if not result.returncode:
                    output.append(result.stdout or "")
                    output.append(result.stderr or "")
                    return
                if attempt == len(delays):
                    output.append(result.stdout or "")
                    output.append(result.stderr or "")
                    raise RuntimeError(f"{command[0]} exited with status {result.returncode}")
                # Keep only the end of a failed attempt so the final attempt's
                # output still fits in the report.
                output.append((result.stderr or result.stdout or "")[-1500:])
                output.append(f"Download failed (attempt {attempt + 1} of {len(delays) + 1}); "
                              f"retrying in {delays[attempt]} s")
                try:
                    report(state, "running", "\n".join(output))
                except Exception:
                    pass
                time.sleep(delays[attempt])

        run(["apt-get", "update"], retry=True)
        run(["apt-get", "-y", "--download-only", "upgrade", *DPKG_OPTIONS], retry=True)
        run(["apt-get", "-y", "upgrade", *DPKG_OPTIONS], retry=False)
        combined = "\n".join(output)[-12000:]
        reasons = reboot_reasons("\n".join(output))
        reboot_required = bool(reasons)
        report(state, "succeeded", combined, reboot_required, reasons)
        print("Pi OS package update completed." + (" Reboot required." if reboot_required else ""), flush=True)
        return 0
    except Exception as exc:
        combined = ("\n".join(output) + f"\nUpdate failed: {exc}")[-12000:]
        try:
            reasons = reboot_reasons("\n".join(output))
            report(state, "failed", combined, bool(reasons), reasons)
        except Exception as report_error:
            print(f"Unable to report Pi OS update status: {report_error}", file=sys.stderr, flush=True)
        print(combined, file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(run_update())
