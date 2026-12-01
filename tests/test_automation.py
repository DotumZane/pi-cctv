import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from cctv import automation
from cctv.automation import AutomationService
from cctv.server import Handler
from cctv.store import Store


class FakeCoordinator:
    def __init__(self, final_state="succeeded", error=None):
        self.final_state = final_state
        self.error = error
        self.job = None

    def start(self):
        if self.error:
            raise ValueError(self.error)
        self.job = {"id": "job-1", "state": self.final_state, "error": "",
                    "targets": [{"state": "succeeded"}, {"state": "skipped"}]}
        return self.job, True

    def status(self):
        return self.job


def schedule(**overrides):
    value = {"enabled": True, "days": [0, 2], "time": "03:00", "timezone": "UTC",
             "tasks": {"agent": True, "pi_os": True, "ubuntu": False, "server": False}}
    value.update(overrides)
    if "tasks" in overrides and all(key in automation.UPDATE_TASKS for key in overrides["tasks"]):
        value["tasks"] = {key: overrides["tasks"].get(key, False) for key in automation.UPDATE_TASKS}
    return value


def email(**overrides):
    value = {"enabled": True, "smtp_host": "smtp.example.com", "smtp_port": 587, "security": "starttls",
             "username": "", "password": "", "sender": "cctv@example.com", "recipients": ["ops@example.com"],
             "events": {"device_offline": True, "recording": True, "updates": True, "daily_summary": False},
             "offline_minutes": 5, "summary_time": "07:00", "timezone": "UTC"}
    value.update(overrides)
    return value


class ValidationTests(unittest.TestCase):
    def test_schedule_validation(self):
        self.assertEqual(automation.validate_schedule(schedule(days=[2, 0, 2]))["days"], [0, 2])
        for bad in (schedule(days=[]), schedule(days=[7]), schedule(time="3am"), schedule(timezone="Mars/Base"),
                    schedule(tasks={"agent": False, "pi_os": False, "ubuntu": False, "server": False}),
                    schedule(tasks={"unknown": True})):
            with self.assertRaises(ValueError):
                automation.validate_schedule(bad)
        # A disabled schedule may be saved without days or tasks.
        automation.validate_schedule(schedule(enabled=False, days=[], tasks={"agent": False}))

    def test_schedule_window_and_next_run(self):
        monday_0310 = datetime(2026, 11, 30, 3, 10, tzinfo=timezone.utc)
        self.assertEqual(automation.schedule_slot(schedule(), monday_0310), "2026-11-30")
        self.assertIsNone(automation.schedule_slot(schedule(), monday_0310 + timedelta(hours=1)))
        self.assertIsNone(automation.schedule_slot(schedule(), monday_0310 + timedelta(days=1)))
        self.assertIsNone(automation.schedule_slot(schedule(enabled=False), monday_0310))
        local = schedule(timezone="America/Los_Angeles")
        self.assertEqual(automation.schedule_slot(local, datetime(2026, 11, 30, 11, 5, tzinfo=timezone.utc)), "2026-11-30")
        self.assertEqual(automation.next_scheduled_run(schedule(), monday_0310), "2026-12-02T03:00+00:00")

    def test_email_validation_keeps_password_and_checks_addresses(self):
        existing = email(username="user", password="secret")
        saved = automation.validate_email_settings(email(username="user", recipients="a@example.com, b@example.com\na@example.com"), existing)
        self.assertEqual(saved["password"], "secret")
        self.assertEqual(saved["recipients"], ["a@example.com", "b@example.com"])
        for bad in (email(recipients=["not-an-address"]), email(smtp_host=""), email(recipients=[]),
                    email(smtp_port=0), email(security="tls1"), email(username="user")):
            with self.assertRaises(ValueError):
                automation.validate_email_settings(bad, {})
        public = automation.public_email_settings(saved)
        self.assertNotIn("password", public)
        self.assertTrue(public["password_configured"])


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.host = tempfile.TemporaryDirectory()
        self.recordings = tempfile.TemporaryDirectory()
        self.sent = []
        self.now = datetime(2026, 11, 30, 3, 5, tzinfo=timezone.utc)

    def tearDown(self):
        self.store.close()
        self.host.cleanup()
        self.recordings.cleanup()

    def service(self, agent=None, pi_os=None, supervisor=None):
        return AutomationService(
            self.store, agent or FakeCoordinator(), pi_os or FakeCoordinator(), Path(self.host.name),
            Path(self.recordings.name), supervisor, step_poll_seconds=0.01,
            sender=lambda settings, subject, body: self.sent.append((subject, body)), clock=lambda: self.now)

    def wait_for_run(self, service):
        service._run_thread.join(timeout=5)
        return service.last_run()

    def test_scheduled_run_updates_pis_once_per_slot_and_emails_result(self):
        self.store.set_system_setting(automation.AUTO_UPDATE_KEY, schedule())
        self.store.set_system_setting(automation.EMAIL_KEY, email())
        service = self.service(pi_os=FakeCoordinator(error="No online Pis with the current CCTV agent"))
        service.tick()
        run = self.wait_for_run(service)
        self.assertEqual(run["state"], "succeeded")
        self.assertEqual(run["slot"], "2026-11-30")
        self.assertEqual([step["state"] for step in run["steps"]], ["succeeded", "skipped"])
        self.assertIn("1 of 2 Pis updated, 1 skipped", run["steps"][0]["message"])
        self.assertEqual(self.sent[-1][0], "[Pi CCTV] Automatic updates succeeded")
        service.tick()
        self.assertEqual(service.last_run()["id"], run["id"])

    def test_failed_fleet_job_marks_run_failed(self):
        self.store.set_system_setting(automation.AUTO_UPDATE_KEY, schedule(tasks={"agent": True}))
        service = self.service(agent=FakeCoordinator(final_state="failed"))
        service.start_run()
        self.assertEqual(self.wait_for_run(service)["state"], "failed")

    def test_server_update_waits_for_host_result_across_restart(self):
        host = Path(self.host.name)
        (host / "installed").write_text("")
        self.store.set_system_setting(automation.AUTO_UPDATE_KEY, schedule(tasks={"server": True}))
        service = self.service()
        service.start_run()
        run = self.wait_for_run(service)
        self.assertEqual(run["state"], "waiting_server")
        request = json.loads((host / "request.json").read_text())
        self.assertEqual(request["action"], "update")
        with self.assertRaises(ValueError):
            service.start_run()
        # The update restarts the server; a new service finishes the run from the helper's status file.
        (host / "request.json").unlink()
        (host / "status.json").write_text(json.dumps({"request_id": request["id"], "state": "succeeded"}))
        restarted = self.service()
        restarted.tick()
        run = restarted.last_run()
        self.assertEqual(run["state"], "succeeded")
        self.assertEqual(run["steps"][0]["state"], "succeeded")

    def test_ubuntu_step_is_skipped_without_helper(self):
        self.store.set_system_setting(automation.AUTO_UPDATE_KEY, schedule(tasks={"ubuntu": True}))
        service = self.service()
        service.start_run()
        run = self.wait_for_run(service)
        self.assertEqual(run["steps"][0]["state"], "skipped")
        self.assertEqual(run["state"], "succeeded")

    def test_offline_and_recovery_emails_after_baseline(self):
        self.store.set_system_setting(automation.EMAIL_KEY, email())
        self.store.register({"id": "cam-1", "kind": "camera", "name": "infeed", "location": "Mill"})
        self.store.register({"id": "cam-2", "kind": "camera", "name": "outfeed"})
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        self.store.db.execute("UPDATE devices SET last_seen=? WHERE id='cam-2'", (old,))
        self.store.db.commit()
        self.now = datetime.now(timezone.utc)
        service = self.service()
        service.tick()  # baseline: cam-2 was already offline, so no email
        self.assertEqual(self.sent, [])
        self.store.db.execute("UPDATE devices SET last_seen=? WHERE id='cam-1'", (old,))
        self.store.db.commit()
        service.tick()
        self.assertEqual(self.sent[-1][0], "[Pi CCTV] infeed offline")
        self.assertIn("infeed (camera · Mill)", self.sent[-1][1])
        service.tick()
        self.assertEqual(len(self.sent), 1)
        self.store.heartbeat("cam-1")
        service.tick()
        self.assertEqual(self.sent[-1][0], "[Pi CCTV] infeed back online")

    def test_recording_alert_needs_two_checks_and_reports_recovery(self):
        self.store.set_system_setting(automation.EMAIL_KEY, email())
        alerts = []
        service = self.service(supervisor=object())
        with mock.patch.object(automation, "nvr_alerts", side_effect=lambda *args, **kwargs: list(alerts)):
            service.tick()  # baseline
            alerts.append("Recorder service is unavailable")
            service.tick()
            self.assertEqual(self.sent, [])
            service.tick()
            self.assertEqual(self.sent[-1][0], "[Pi CCTV] Recording problem")
            alerts.clear()
            service.tick()
            self.assertEqual(self.sent[-1][0], "[Pi CCTV] Recording recovered")

    def test_daily_summary_once_per_day(self):
        self.store.set_system_setting(automation.EMAIL_KEY, email(
            events={"device_offline": False, "recording": False, "updates": False, "daily_summary": True}))
        service = self.service()
        self.now = datetime(2026, 11, 30, 7, 10, tzinfo=timezone.utc)
        service.tick()  # baseline
        service.tick()
        service.tick()
        self.assertEqual([subject for subject, _ in self.sent], ["[Pi CCTV] Daily status summary"])

    def test_send_failure_is_recorded(self):
        self.store.set_system_setting(automation.EMAIL_KEY, email())

        def fail(settings, subject, body):
            raise OSError("connection refused")

        service = AutomationService(self.store, FakeCoordinator(), FakeCoordinator(), Path(self.host.name),
                                    Path(self.recordings.name), sender=fail, clock=lambda: self.now)
        self.assertFalse(service.notify("updates", "x", "y"))
        self.assertEqual(service.notification_state()["last_error"], "connection refused")


class AutomationApiTests(unittest.TestCase):
    def setUp(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.store = Store(":memory:")
        self.host = tempfile.TemporaryDirectory()
        self.recordings = tempfile.TemporaryDirectory()
        self.httpd.host_update_dir = self.host.name
        self.httpd.recordings_dir = self.recordings.name
        self.sent = []
        self.httpd.automation = AutomationService(
            self.httpd.store, FakeCoordinator(), FakeCoordinator(), Path(self.host.name), Path(self.recordings.name),
            sender=lambda settings, subject, body: self.sent.append((settings, subject)))
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd.store.close()
        self.host.cleanup()
        self.recordings.cleanup()

    def call(self, method, path, payload=None):
        connection = HTTPConnection("127.0.0.1", self.httpd.server_port)
        data = json.dumps(payload).encode() if payload is not None else None
        connection.request(method, path, data, {"Content-Type": "application/json"} if data else {})
        response = connection.getresponse()
        body = json.loads(response.read())
        connection.close()
        return response.status, body

    def test_schedule_round_trip(self):
        status, body = self.call("GET", "/api/automation/updates")
        self.assertEqual(status, 200)
        self.assertFalse(body["schedule"]["enabled"])
        self.assertFalse(body["available"]["server"])
        status, body = self.call("PUT", "/api/automation/updates", schedule())
        self.assertEqual(status, 200)
        self.assertTrue(body["schedule"]["enabled"])
        self.assertTrue(body["next_run"])
        status, body = self.call("PUT", "/api/automation/updates", schedule(days=[]))
        self.assertEqual(status, 400)

    def test_email_settings_hide_password_and_send_test(self):
        status, body = self.call("PUT", "/api/notifications/email", email(username="user", password="secret"))
        self.assertEqual(status, 200)
        self.assertNotIn("password", body["settings"])
        self.assertTrue(body["settings"]["password_configured"])
        status, body = self.call("PUT", "/api/notifications/email", email(username="user", password=""))
        self.assertEqual(status, 200)
        self.assertEqual(self.httpd.store.system_setting(automation.EMAIL_KEY)["password"], "secret")
        status, body = self.call("POST", "/api/notifications/email/test", email(username="user", password="", enabled=False))
        self.assertEqual(status, 200)
        self.assertEqual(self.sent[-1][0]["password"], "secret")
        status, body = self.call("POST", "/api/notifications/email/test", email(recipients=[]))
        self.assertEqual(status, 400)

    def test_manual_run_and_script_served(self):
        self.call("PUT", "/api/automation/updates", schedule(tasks={"agent": True}))
        status, body = self.call("POST", "/api/automation/updates/run")
        self.assertEqual(status, 202)
        self.httpd.automation._run_thread.join(timeout=5)
        connection = HTTPConnection("127.0.0.1", self.httpd.server_port)
        connection.request("GET", "/automation-settings.js")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIn(b"loadAutomationSettings", response.read())
        connection.close()


if __name__ == "__main__":
    unittest.main()
