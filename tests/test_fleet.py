import json
import threading
import time
import unittest
from datetime import datetime, timezone

from cctv.fleet import FleetAgentUpdateCoordinator, FleetOsUpdateCoordinator
from cctv.store import Store


class FleetOsUpdateTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.store.pending_register("cam-1", "Camera 1", "192.0.2.1", {"agent_version": "0.1.4"})
        self.store.adopt_pending("cam-1", "camera", "Camera 1", "")
        self.store.heartbeat("cam-1", "192.0.2.1", json.dumps({"agent_version": "0.1.4"}))
        self.coordinator = FleetOsUpdateCoordinator(self.store, "0.1.4")
        self.coordinator._launch = lambda: None

    def tearDown(self):
        self.coordinator.stop()
        self.store.close()

    def test_start_persists_eligible_devices_and_rejects_duplicate_job(self):
        job, started = self.coordinator.start()
        self.assertTrue(started)
        self.assertEqual(job["state"], "queued")
        self.assertEqual([target["device_id"] for target in job["targets"]], ["cam-1"])
        self.assertEqual(self.coordinator.status()["id"], job["id"])

        same_job, started = self.coordinator.start()
        self.assertFalse(started)
        self.assertEqual(same_job["id"], job["id"])

    def test_start_skips_offline_or_outdated_agent_devices(self):
        self.store.pending_register("cam-2", "Camera 2", "192.0.2.2", {"agent_version": "0.1.3"})
        self.store.adopt_pending("cam-2", "camera", "Camera 2", "")
        with self.assertRaisesRegex(ValueError, "No online Pis"):
            self.store.delete_device("cam-1")
            self.coordinator.start()

    def test_os_update_waits_for_completion_after_pi_temporarily_goes_offline(self):
        coordinator = FleetOsUpdateCoordinator(self.store, "0.1.4", poll_seconds=0.01, timeout_seconds=10)
        coordinator._launch = lambda: None
        job, _ = coordinator.start()
        command = self.store.queue_command("cam-1", "update_os")
        self.store.set_maintenance_run("cam-1", "os_update", "running", {})
        job["targets"][0].update({
            "command_id": command["id"],
            "queued_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "state": "running",
        })
        coordinator._save(job)

        original_devices = self.store.devices
        self.store.devices = lambda kind=None: [
            {**device, "status": "offline"} for device in original_devices(kind)
        ]
        timer = threading.Timer(
            0.03,
            lambda: self.store.set_maintenance_run("cam-1", "os_update", "succeeded", {"reboot_required": False}),
        )
        try:
            timer.start()
            coordinator._run_job()
            result = coordinator.status()
            self.assertEqual(result["state"], "succeeded")
            self.assertEqual(result["targets"][0]["state"], "succeeded")
            self.assertEqual(result["completed"], 1)
        finally:
            timer.cancel()
            self.store.devices = original_devices
            coordinator.stop()

    def test_os_update_marks_target_running_once_pi_starts_installing(self):
        coordinator = FleetOsUpdateCoordinator(self.store, "0.1.4", poll_seconds=0.01, timeout_seconds=5)
        coordinator._launch = lambda: None
        coordinator.start()
        seen = []

        def pi_reports():
            self.store.set_maintenance_run("cam-1", "os_update", "running", {})
            deadline = time.monotonic() + 5
            while coordinator.status()["targets"][0]["state"] != "running" and time.monotonic() < deadline:
                time.sleep(0.01)
            seen.append(coordinator.status()["targets"][0]["state"])
            self.store.set_maintenance_run("cam-1", "os_update", "succeeded", {})

        timer = threading.Timer(0.03, pi_reports)
        try:
            timer.start()
            coordinator._run_job()
            timer.join()
            self.assertEqual(seen, ["running"])
            result = coordinator.status()
            self.assertEqual(result["targets"][0]["state"], "succeeded")
            self.assertTrue(result["targets"][0]["running_at"])
        finally:
            timer.cancel()
            coordinator.stop()

    def test_agent_update_worker_queues_and_waits_for_latest_agent_heartbeat(self):
        coordinator = FleetAgentUpdateCoordinator(self.store, "0.1.5", poll_seconds=0.01, timeout_seconds=10)
        queue_command = self.store.queue_command

        def queue_and_report(device_id, command):
            queued = queue_command(device_id, command)
            self.store.heartbeat(device_id, "192.0.2.1", json.dumps({"agent_version": "0.1.5"}))
            return queued

        self.store.queue_command = queue_and_report
        try:
            coordinator.start()
            deadline = time.monotonic() + 10
            while coordinator.status()["state"] in {"queued", "running"} and time.monotonic() < deadline:
                time.sleep(0.01)
            job = coordinator.status()
            self.assertEqual(job["state"], "succeeded")
            self.assertEqual(job["completed"], 1)
            self.assertEqual(self.store.command_history("cam-1", 1)[0]["command"], "update")
        finally:
            coordinator.stop()

    def test_pi_only_update_prepares_software_then_targets_the_packaged_agent(self):
        packaged = {"version": "0.1.4"}

        def prepare(stop):
            packaged["version"] = "0.1.9"

        coordinator = FleetAgentUpdateCoordinator(self.store, lambda: packaged["version"], poll_seconds=0.01,
                                                  timeout_seconds=10, prepare=prepare)
        queue_command = self.store.queue_command

        def queue_and_report(device_id, command):
            queued = queue_command(device_id, command)
            self.store.heartbeat(device_id, "192.0.2.1", json.dumps({"agent_version": "0.1.9"}))
            return queued

        self.store.queue_command = queue_and_report
        try:
            job, _ = coordinator.start(package=True)
            self.assertTrue(job["preparing"])
            self.assertEqual(job["targets"], [])
            deadline = time.monotonic() + 10
            while coordinator.status()["state"] in {"queued", "running"} and time.monotonic() < deadline:
                time.sleep(0.01)
            job = coordinator.status()
            self.assertEqual(job["state"], "succeeded")
            self.assertEqual(job["target_agent_version"], "0.1.9")
            self.assertFalse(job["preparing"])
            self.assertEqual([target["device_id"] for target in job["targets"]], ["cam-1"])
        finally:
            coordinator.stop()

    def test_pi_only_update_stops_when_software_cannot_be_prepared(self):
        def prepare(stop):
            raise RuntimeError("Pi agent 0.2.0 needs server software 0.2.0 or later")

        coordinator = FleetAgentUpdateCoordinator(self.store, "0.1.4", poll_seconds=0.01, prepare=prepare)
        try:
            coordinator.start(package=True)
            deadline = time.monotonic() + 10
            while coordinator.status()["state"] in {"queued", "running"} and time.monotonic() < deadline:
                time.sleep(0.01)
            job = coordinator.status()
            self.assertEqual(job["state"], "failed")
            self.assertIn("needs server software 0.2.0", job["error"])
            self.assertEqual(self.store.command_history("cam-1", 5), [])
        finally:
            coordinator.stop()

    def test_os_update_includes_pis_newer_than_the_server_agent(self):
        self.store.heartbeat("cam-1", "192.0.2.1", json.dumps({"agent_version": "0.1.9"}))
        job, _ = self.coordinator.start()
        self.assertEqual([target["device_id"] for target in job["targets"]], ["cam-1"])

    def test_fleet_agent_update_excludes_newer_agent(self):
        self.store.pending_register("cam-new", "New camera", "192.0.2.3", {"agent_version": "0.1.62"})
        self.store.adopt_pending("cam-new", "camera", "New camera", "")
        self.store.heartbeat("cam-new", "192.0.2.3", json.dumps({"agent_version": "0.1.62"}))
        coordinator = FleetAgentUpdateCoordinator(self.store, "0.1.61")
        coordinator._launch = lambda: None
        try:
            job, _ = coordinator.start()
            self.assertEqual([target["device_id"] for target in job["targets"]], ["cam-1"])
        finally:
            coordinator.stop()

    def test_fleet_updates_skip_virtual_cameras(self):
        # Virtual test cameras run on a computer and never install updates, so a
        # fleet run waiting on one would never reach the real Pis after it.
        self.store.pending_register("virtual-1", "Virtual 1", "192.0.2.6", {"agent_version": "0.1.3"})
        self.store.adopt_pending("virtual-1", "camera", "Virtual 1", "")
        self.store.heartbeat("virtual-1", "192.0.2.6", json.dumps({"agent_version": "0.1.3", "virtual": True}))
        self.store.pending_register("virtual-2", "Virtual 2", "192.0.2.7", {"agent_version": "0.1.4"})
        self.store.adopt_pending("virtual-2", "camera", "Virtual 2", "")
        self.store.heartbeat("virtual-2", "192.0.2.7", json.dumps({"agent_version": "0.1.4", "virtual": True}))
        agent = FleetAgentUpdateCoordinator(self.store, "0.1.5")
        agent._launch = lambda: None
        try:
            job, _ = agent.start()
            self.assertEqual([target["device_id"] for target in job["targets"]], ["cam-1"])
        finally:
            agent.stop()
        job, _ = self.coordinator.start()
        self.assertEqual([target["device_id"] for target in job["targets"]], ["cam-1"])

    def test_fleet_agent_and_os_jobs_share_the_same_serial_execution_lock(self):
        lock = threading.Lock()
        agent = FleetAgentUpdateCoordinator(self.store, "0.1.5", execution_lock=lock)
        operating_system = FleetOsUpdateCoordinator(self.store, "0.1.4", execution_lock=lock)
        try:
            self.assertIs(agent.execution_lock, operating_system.execution_lock)
        finally:
            agent.stop()
            operating_system.stop()


if __name__ == "__main__":
    unittest.main()
