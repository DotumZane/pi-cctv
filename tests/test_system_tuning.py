"""Run the Pi tuning script against a fake system root with stand-in system commands."""

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from cctv.runtime import system_warnings

SCRIPT = Path(__file__).parents[1] / "scripts" / "tune-pi-system.sh"
UNIT = Path(__file__).parents[1] / "services" / "pi-cctv-agent.service"

SYSTEMCTL = """#!/bin/bash
echo "systemctl $*" >> "$CALLS"
case "$1" in
  list-unit-files) grep -qx "$3" "$UNITS" && echo "$3 enabled enabled" ;;
  is-enabled) grep -qx "$3" "$UNITS" ;;
esac
exit 0
"""


class SystemTuningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.install = root / "opt"
        (self.install / "services").mkdir(parents=True)
        shutil.copy(UNIT, self.install / "services" / "pi-cctv-agent.service")
        self.etc = root / "etc"
        (self.etc / "systemd" / "system").mkdir(parents=True)
        (self.etc / "cloud").mkdir()
        (self.etc / "rpi").mkdir()
        (self.etc / "rpi" / "swap.conf").write_text("[Main]\nMechanism=auto\n")
        (self.etc / "systemd" / "system" / "pi-cctv-agent.service").write_text(
            "[Unit]\nAfter=network-online.target\nWants=network-online.target\n")
        (self.etc / "fstab").write_text(
            "proc /proc proc defaults 0 0\n"
            "PARTUUID=ccbf244e-01 /boot/firmware vfat defaults 0 2\n"
            "PARTUUID=ccbf244e-02 / ext4 defaults 0 1\n")
        self.cloud = root / "cloud"
        (self.cloud / "instance").mkdir(parents=True)
        (self.cloud / "instance" / "boot-finished").write_text("done\n")
        self.cmdline = root / "cmdline.txt"
        self.cmdline.write_text("console=serial0,115200 root=PARTUUID=ccbf244e-02 rootwait console=tty1\n")
        self.state = root / "state"
        bin_dir = root / "bin"
        bin_dir.mkdir()
        for name, body in (("systemctl", SYSTEMCTL), ("flock", "#!/bin/bash\nexit 0\n"),
                           ("mount", "#!/bin/bash\necho \"mount $*\" >> \"$CALLS\"\n")):
            path = bin_dir / name
            path.write_text(body)
            path.chmod(path.stat().st_mode | stat.S_IEXEC)
        self.calls = root / "calls.log"
        self.units = root / "units.txt"
        self.units.write_text("apt-daily.timer\napt-daily-upgrade.timer\nbluetooth.service\nhciuart.service\n")
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "CALLS": str(self.calls),
                    "UNITS": str(self.units), "CCTV_TUNING_TEST": "1", "CCTV_INSTALL_DIR": str(self.install),
                    "CCTV_STATE_DIR": str(self.state), "CCTV_ETC_DIR": str(self.etc),
                    "CCTV_BOOT_CMDLINE": str(self.cmdline), "CCTV_CLOUD_STATE": str(self.cloud)}

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self):
        result = subprocess.run(["/bin/bash", str(SCRIPT)], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_applies_boot_and_sd_card_settings_once(self):
        output = self.run_script()
        self.assertEqual((self.etc / "systemd/system/pi-cctv-agent.service").read_text(), UNIT.read_text())
        self.assertTrue((self.etc / "cloud" / "cloud-init.disabled").exists())
        self.assertIn("Storage=volatile", (self.etc / "systemd/journald.conf.d/90-pi-cctv.conf").read_text())
        self.assertIn("PARTUUID=ccbf244e-02\t/\text4\tdefaults,noatime\t0\t1", (self.etc / "fstab").read_text())
        self.assertIn("PARTUUID=ccbf244e-01 /boot/firmware vfat defaults 0 2", (self.etc / "fstab").read_text())
        self.assertEqual((self.etc / "rpi/swap.conf.d/90-pi-cctv.conf").read_text(), "[Main]\nMechanism=zram\n")
        self.assertEqual(self.cmdline.read_text(),
                         "console=serial0,115200 root=PARTUUID=ccbf244e-02 rootwait console=tty1 quiet\n")
        calls = self.calls.read_text()
        for unit in ("apt-daily.timer", "apt-daily-upgrade.timer", "bluetooth.service", "hciuart.service"):
            self.assertIn(f"systemctl disable --now {unit}", calls)
        self.assertNotIn("avahi", calls)
        summary = json.loads((self.state / "system-tuning.json").read_text())
        self.assertIn("system logs kept in RAM instead of on the SD card", summary["changes"])
        self.assertIn("complete", output)

        self.calls.write_text("")
        self.assertEqual(self.run_script(), "")
        self.assertEqual(self.calls.read_text(), "")

    def test_leaves_unusual_boot_line_and_existing_noatime_alone(self):
        self.cmdline.write_text("root=PARTUUID=x rootwait\nsecond line\n")
        (self.etc / "fstab").write_text("PARTUUID=x / ext4 defaults,noatime 0 1\n")
        (self.cloud / "instance" / "boot-finished").unlink()
        self.run_script()
        self.assertEqual(self.cmdline.read_text(), "root=PARTUUID=x rootwait\nsecond line\n")
        self.assertEqual((self.etc / "fstab").read_text(), "PARTUUID=x / ext4 defaults,noatime 0 1\n")
        self.assertFalse((self.etc / "fstab.before-pi-cctv-noatime").exists())
        self.assertFalse((self.etc / "cloud" / "cloud-init.disabled").exists())


class SystemWarningTests(unittest.TestCase):
    def test_debug_boot_options_are_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            cmdline = Path(directory) / "cmdline"
            cmdline.write_text("console=tty1 loglevel=7 systemd.log_level=debug quiet\n")
            warnings = system_warnings(cmdline)
            self.assertEqual(len(warnings), 1)
            self.assertIn("loglevel=7, systemd.log_level=debug", warnings[0])
            cmdline.write_text("console=tty1 root=PARTUUID=x rootwait quiet\n")
            self.assertEqual(system_warnings(cmdline), [])

    def test_warning_makes_diagnostics_need_attention(self):
        from cctv import diagnostics
        from tests.test_diagnostics import healthy_camera
        summary = diagnostics.summarize(healthy_camera(system_warnings=["Troubleshooting boot logging is on (loglevel=7)"]))
        self.assertEqual(summary["status"], "attention")
        self.assertIn("Troubleshooting boot logging is on", summary["headline"])


if __name__ == "__main__":
    unittest.main()
