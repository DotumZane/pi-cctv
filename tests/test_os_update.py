import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cctv.os_update import reboot_reasons, run_update


class OsUpdateTests(unittest.TestCase):
    def make_state(self, path: Path) -> Path:
        state_path = path / "device.json"
        state_path.write_text(json.dumps({
            "id": "cam-1", "server": "https://server", "device_token": "secret-token",
        }))
        return state_path

    def test_runs_fixed_noninteractive_update_and_reports_success_without_rebooting(self):
        with TemporaryDirectory() as directory:
            state_path = self.make_state(Path(directory))
            completed = subprocess.CompletedProcess([], 0, stdout="packages upgraded", stderr="")
            with patch("cctv.os_update.report") as report, \
                    patch("cctv.os_update.subprocess.run", return_value=completed) as run, \
                    patch("cctv.os_update.Path.exists", return_value=False):
                self.assertEqual(run_update(state_path), 0)
            self.assertEqual(run.call_count, 3)
            self.assertEqual(run.call_args_list[0].args[0], ["apt-get", "update"])
            self.assertEqual(run.call_args_list[1].args[0][:4], ["apt-get", "-y", "--download-only", "upgrade"])
            self.assertEqual(run.call_args_list[2].args[0][:3], ["apt-get", "-y", "upgrade"])
            self.assertEqual(run.call_args_list[0].kwargs["env"]["DEBIAN_FRONTEND"], "noninteractive")
            self.assertEqual([call.args[1] for call in report.call_args_list], ["running", "succeeded"])
            self.assertFalse(report.call_args_list[-1].args[3])

    def test_stops_after_repeated_download_failure_and_reports_failure(self):
        with TemporaryDirectory() as directory:
            state_path = self.make_state(Path(directory))
            failed = subprocess.CompletedProcess([], 100, stdout="", stderr="apt failed")
            with patch("cctv.os_update.report") as report, \
                    patch("cctv.os_update.subprocess.run", return_value=failed) as run, \
                    patch("cctv.os_update.time.sleep") as sleep, \
                    patch("cctv.os_update.Path.exists", return_value=False):
                self.assertEqual(run_update(state_path), 1)
            self.assertEqual(run.call_count, 3)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [60, 60])
            self.assertEqual(report.call_args_list[-1].args[1], "failed")
            self.assertIn("apt-get exited with status 100", report.call_args_list[-1].args[2])

    def test_retries_download_after_a_brief_outage_then_installs(self):
        with TemporaryDirectory() as directory:
            state_path = self.make_state(Path(directory))
            ok = subprocess.CompletedProcess([], 0, stdout="ok", stderr="")
            outage = subprocess.CompletedProcess([], 100, stdout="", stderr="503  Connection reset by peer")
            with patch("cctv.os_update.report") as report, \
                    patch("cctv.os_update.subprocess.run", side_effect=[ok, outage, ok, ok]) as run, \
                    patch("cctv.os_update.time.sleep") as sleep, \
                    patch("cctv.os_update.Path.exists", return_value=False):
                self.assertEqual(run_update(state_path), 0)
            commands = [call.args[0][:4] for call in run.call_args_list]
            self.assertEqual(commands[1], commands[2])
            self.assertIn("--download-only", commands[2])
            self.assertEqual(commands[3][:3], ["apt-get", "-y", "upgrade"])
            sleep.assert_called_once_with(60)
            states = [call.args[1] for call in report.call_args_list]
            self.assertEqual(states, ["running", "running", "succeeded"])
            self.assertIn("retrying in 60 s", report.call_args_list[1].args[2])

    def test_install_step_is_not_repeated(self):
        with TemporaryDirectory() as directory:
            state_path = self.make_state(Path(directory))
            ok = subprocess.CompletedProcess([], 0, stdout="ok", stderr="")
            broken = subprocess.CompletedProcess([], 100, stdout="", stderr="dpkg error")
            with patch("cctv.os_update.report"), \
                    patch("cctv.os_update.subprocess.run", side_effect=[ok, ok, broken]) as run, \
                    patch("cctv.os_update.time.sleep") as sleep, \
                    patch("cctv.os_update.Path.exists", return_value=False):
                self.assertEqual(run_update(state_path), 1)
            self.assertEqual(run.call_count, 3)
            sleep.assert_not_called()

    def test_reboot_needed_after_c_library_and_boot_file_updates(self):
        output = (
            "Unpacking libc6:arm64 (2.41-12+rpt1+deb13u5) over (2.41-12+rpt1+deb13u4) ...\n"
            "Unpacking rsync (3.5.0+ds1-0+deb13u2) over (3.5.0+ds1-0+deb13u1) ...\n"
            "Setting up libgbm1:arm64 (26.2.7-1~bpo13+0~rpt1) ...\n"
            "update-initramfs: Generating /boot/initrd.img-6.18.50+rpt-rpi-v8\n"
        )
        with patch("cctv.os_update.Path.exists", return_value=False):
            self.assertEqual(reboot_reasons(output), ["C library", "boot files rebuilt"])
            self.assertEqual(reboot_reasons("Unpacking linux-image-6.18.65+rpt-rpi-v8 (1) ...\n"
                                            "Unpacking raspi-firmware (2) ...\n"), ["kernel", "boot firmware"])
            self.assertEqual(reboot_reasons("Unpacking rsync (1) ...\nUnpacking libc6-dev:arm64 (2) ...\n"), [])

    def test_success_report_carries_reboot_reasons(self):
        with TemporaryDirectory() as directory:
            state_path = self.make_state(Path(directory))
            completed = subprocess.CompletedProcess([], 0, stdout="Unpacking systemd (257) ...\n", stderr="")
            with patch("cctv.os_update.report") as report, \
                    patch("cctv.os_update.subprocess.run", return_value=completed), \
                    patch("cctv.os_update.Path.exists", return_value=False):
                self.assertEqual(run_update(state_path), 0)
            self.assertTrue(report.call_args_list[-1].args[3])
            self.assertEqual(report.call_args_list[-1].args[4], ["systemd"])

if __name__ == "__main__":
    unittest.main()
