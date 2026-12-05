import json
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from http.client import HTTPConnection, HTTPSConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from cctv.server import Handler, TLSThreadingHTTPServer
from cctv import __agent_version__, __version__
from cctv.fleet import FleetAgentUpdateCoordinator, FleetOsUpdateCoordinator
from cctv.store import Store


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.store = Store(":memory:")
        self.httpd.fleet_agent_updater = FleetAgentUpdateCoordinator(self.httpd.store, __agent_version__)
        self.httpd.fleet_os_updater = FleetOsUpdateCoordinator(self.httpd.store, __agent_version__)
        self.httpd.bootstrap_token = "bootstrap-token"
        self.recordings = tempfile.TemporaryDirectory()
        self.host_updates = tempfile.TemporaryDirectory()
        self.httpd.host_update_dir = self.host_updates.name
        self.httpd.recordings_dir = self.recordings.name
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = ("127.0.0.1", self.httpd.server_port)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd.fleet_agent_updater.stop()
        self.httpd.fleet_os_updater.stop()
        self.httpd.store.close()
        self.recordings.cleanup()
        self.host_updates.cleanup()

    def call(self, method, path, payload=None, token="", bootstrap=""):
        connection = HTTPConnection(*self.base)
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {"Content-Type": "application/json"} if data else {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if bootstrap:
            headers["X-Bootstrap-Token"] = bootstrap
        connection.request(method, path, data, headers)
        response = connection.getresponse()
        body = json.loads(response.read())
        connection.close()
        return response.status, body

    @unittest.skipUnless(shutil.which("openssl"), "openssl is required to test HTTPS")
    def test_dashboard_is_http_only_while_device_https_remains_available(self):
        root = Path(self.recordings.name)
        cert, key = root / "server.crt", root / "server.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "1", "-subj", "/CN=localhost"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server = TLSThreadingHTTPServer(("127.0.0.1", 0), Handler, context)
        server.store = self.httpd.store
        server.tls_ca_cert = str(cert)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def get(connection, path):
            connection.request("GET", path)
            response = connection.getresponse()
            body = response.read()
            status = response.status
            connection.close()
            return status, body

        try:
            for path in ("/", "/timeline-enhancements.js", "/settings-enhancements.js", "/playback-engine.js", "/vendor/hls.light.min.js"):
                self.assertEqual(get(HTTPConnection(*self.base), path)[0], 200)
                self.assertEqual(get(HTTPSConnection("127.0.0.1", server.server_port, context=ssl._create_unverified_context()), path)[0], 404)
            self.assertEqual(get(HTTPSConnection("127.0.0.1", server.server_port, context=ssl._create_unverified_context()), "/api/health")[0], 200)
            status, body = get(HTTPSConnection("127.0.0.1", server.server_port, context=ssl._create_unverified_context()), "/ca.crt")
            self.assertEqual(status, 200)
            self.assertIn(b"BEGIN CERTIFICATE", body)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_register_and_assign(self):
        self.assertEqual(self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})[0], 201)
        self.assertEqual(self.call("POST", "/api/devices", {"id": "mon-1", "kind": "monitor", "name": "Control"})[0], 201)
        status, assignment = self.call("PUT", "/api/monitors/mon-1/assignment", {"layout": "single", "cameras": ["cam-1"]})
        self.assertEqual(status, 200)
        self.assertEqual(assignment["layout"], "single")
        self.assertEqual(json.loads(assignment["cameras"]), ["cam-1"])

    def test_monitor_preview_expires_when_frames_stop_arriving(self):
        self.httpd.store.register({"id": "mon-1", "kind": "monitor", "name": "Monitor"})
        self.httpd.previews_dir = self.recordings.name
        preview = Path(self.recordings.name) / "mon-1.jpg"
        preview.write_bytes(b"\xff\xd8frame\xff\xd9")

        def fetch():
            connection = HTTPConnection(*self.base)
            connection.request("GET", "/api/devices/mon-1/preview")
            response = connection.getresponse()
            result = response.status, response.read()
            connection.close()
            return result

        self.assertEqual(fetch(), (200, b"\xff\xd8frame\xff\xd9"))
        old = time.time() - 30
        os.utime(preview, (old, old))
        status, body = fetch()
        self.assertEqual(status, 404)
        self.assertIn(b"stale", body)

    def test_monitor_assignment_includes_offline_routes_and_online_fallback(self):
        self.httpd.store.register({"id": "cam-primary", "kind": "camera", "name": "Primary"})
        self.httpd.store.register({"id": "cam-backup", "kind": "camera", "name": "Backup"})
        self.httpd.store.register({"id": "mon-1", "kind": "monitor", "name": "Monitor"})
        self.httpd.store.db.execute("UPDATE devices SET last_seen=? WHERE id=?", ("2000-01-01T00:00:00+00:00", "cam-primary"))
        self.httpd.store.db.commit()
        self.httpd.store.heartbeat("cam-backup", "192.0.2.20", json.dumps({"agent_version": "0.1.14"}))
        self.httpd.store.update_settings("mon-1", {"fallback_camera": "cam-backup"})
        self.httpd.store.set_assignment("mon-1", "single", ["cam-primary"])
        device_token = "monitor-runtime-token"
        self.httpd.store.db.execute(
            "UPDATE devices SET token_hash=? WHERE id=?",
            (self.httpd.store.hash_token(device_token), "mon-1"),
        )
        self.httpd.store.db.commit()

        status, assignment = self.call("GET", "/api/monitors/mon-1/assignment", token=device_token)
        self.assertEqual(status, 200)
        self.assertEqual(assignment["offline_cameras"], ["cam-primary"])
        self.assertEqual(assignment["fallback_camera"], "cam-backup")
        self.assertEqual(assignment["camera_sources"], {})

        self.httpd.store.heartbeat("cam-backup", "192.0.2.20", json.dumps({"agent_version": __agent_version__, "direct_rtsp_ready": True}))
        status, assignment = self.call("GET", "/api/monitors/mon-1/assignment", token=device_token)
        self.assertEqual(status, 200)
        self.assertEqual(assignment["camera_sources"], {"cam-backup": "192.0.2.20"})

        self.httpd.store.heartbeat("cam-backup", "192.0.2.20", json.dumps({"agent_version": __agent_version__, "direct_rtsp_ready": False}))
        status, assignment = self.call("GET", "/api/monitors/mon-1/assignment", token=device_token)
        self.assertEqual(assignment["camera_sources"], {"cam-backup": "192.0.2.20"})

    def test_monitor_change_wait_answers_as_soon_as_its_layout_changes(self):
        self.httpd.store.register({"id": "cam-1", "kind": "camera", "name": "Saw"})
        self.httpd.store.register({"id": "mon-1", "kind": "monitor", "name": "Monitor"})
        self.httpd.store.create_user("admin", "correct-horse-battery")
        device_token = "monitor-change-token"
        self.httpd.store.db.execute("UPDATE devices SET token_hash=? WHERE id=?",
                                    (self.httpd.store.hash_token(device_token), "mon-1"))
        self.httpd.store.db.commit()
        self.assertEqual(self.call("GET", "/api/devices/mon-1/changes?wait=1")[0], 401)
        # An unknown version (first call, or one from before a restart) answers at once.
        status, first = self.call("GET", "/api/devices/mon-1/changes?wait=5", token=device_token)
        self.assertEqual(status, 200)
        started = time.monotonic()
        status, same = self.call("GET", f"/api/devices/mon-1/changes?since={first['version']}&wait=0.2", token=device_token)
        self.assertEqual(same["version"], first["version"])
        self.assertGreaterEqual(time.monotonic() - started, 0.15)

        threading.Timer(0.2, self.httpd.store.set_assignment, ("mon-1", "2x2", ["cam-1"])).start()
        started = time.monotonic()
        status, changed = self.call("GET", f"/api/devices/mon-1/changes?since={first['version']}&wait=10", token=device_token)
        self.assertEqual(status, 200)
        self.assertNotEqual(changed["version"], first["version"])
        self.assertLess(time.monotonic() - started, 5)

    def test_two_by_two_tile_choice_is_kept_with_empty_tiles_before_it(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw"})
        self.call("POST", "/api/devices", {"id": "mon-1", "kind": "monitor", "name": "Monitor"})
        status, saved = self.call("PUT", "/api/monitors/mon-1/assignment", {"layout": "2x2", "cameras": ["cam-1", "", "", "cam-1"]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(saved["cameras"]), ["cam-1", "", "", "cam-1"])
        for cameras in (["cam-1", ""], ["", "nope"]):
            self.assertEqual(self.call("PUT", "/api/monitors/mon-1/assignment", {"layout": "2x2", "cameras": cameras})[0], 400)
        self.assertEqual(self.call("PUT", "/api/monitors/mon-1/assignment", {"layout": "single", "cameras": [""]})[0], 400)

        # A monitor Pi too old to leave a tile empty gets the cameras packed together.
        self.httpd.store.heartbeat("mon-1", "192.0.2.9", json.dumps({"agent_version": "0.1.83"}))
        self.assertEqual(json.loads(self.call("GET", "/api/monitors/mon-1/assignment")[1]["cameras"]), ["cam-1", "cam-1"])
        self.httpd.store.heartbeat("mon-1", "192.0.2.9", json.dumps({"agent_version": "0.1.84"}))
        self.assertEqual(json.loads(self.call("GET", "/api/monitors/mon-1/assignment")[1]["cameras"]), ["cam-1", "", "", "cam-1"])

        # Removing a camera empties its tiles without moving the others.
        self.call("POST", "/api/devices", {"id": "cam-2", "kind": "camera", "name": "Edger"})
        self.httpd.store.set_assignment("mon-1", "2x2", ["cam-2", "cam-1", "", "cam-2"])
        self.httpd.store.delete_device("cam-2")
        self.assertEqual(json.loads(self.httpd.store.assignment("mon-1")["cameras"]), ["", "cam-1"])

    def test_layout_save_restarts_the_display_once(self):
        store = self.httpd.store
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw"})
        self.call("POST", "/api/devices", {"id": "mon-1", "kind": "monitor", "name": "Monitor"})
        # An older Pi checks every few seconds and needs the forced restart.
        store.heartbeat("mon-1", "192.0.2.9", json.dumps({"agent_version": "0.1.82"}))
        self.call("PUT", "/api/monitors/mon-1/assignment", {"layout": "single", "cameras": ["cam-1"]})
        self.assertTrue(store.pending_command("mon-1", "restart_media"))
        store.consume_commands("mon-1")
        # A current Pi rebuilds the display itself; a second restart would blank it again.
        store.heartbeat("mon-1", "192.0.2.9", json.dumps({"agent_version": "0.1.85"}))
        self.call("PUT", "/api/monitors/mon-1/assignment", {"layout": "2x2", "cameras": ["cam-1", "", "cam-1"]})
        self.assertFalse(store.pending_command("mon-1", "restart_media"))

    def test_monitor_learns_which_cameras_offer_a_tile_stream(self):
        store = self.httpd.store
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw"})
        self.call("POST", "/api/devices", {"id": "cam-2", "kind": "camera", "name": "Edger"})
        self.call("POST", "/api/devices", {"id": "mon-1", "kind": "monitor", "name": "Monitor"})
        store.heartbeat("cam-1", "192.0.2.1", json.dumps({"agent_version": __agent_version__, "tile_stream_ready": True}))
        store.heartbeat("cam-2", "192.0.2.2", json.dumps({"agent_version": __agent_version__, "tile_stream_ready": False}))
        status, assignment = self.call("GET", "/api/monitors/mon-1/assignment")
        self.assertEqual(status, 200)
        self.assertEqual(assignment["tile_sources"], ["cam-1"])

    def test_device_changes_reach_the_right_devices(self):
        store = self.httpd.store
        store.register({"id": "cam-1", "kind": "camera", "name": "Saw"})
        store.register({"id": "mon-1", "kind": "monitor", "name": "Monitor"})
        camera, monitor = store.device_change_version("cam-1"), store.device_change_version("mon-1")
        store.update_settings("cam-1", {"fps": 25})
        self.assertNotEqual(store.device_change_version("cam-1"), camera)
        self.assertEqual(store.device_change_version("mon-1"), monitor)
        store.queue_command("mon-1", "restart_media")
        self.assertNotEqual(store.device_change_version("mon-1"), monitor)
        monitor = store.device_change_version("mon-1")
        # Camera names are drawn on monitors, so a rename wakes them too.
        store.update_profile("cam-1", "Edger", "")
        self.assertNotEqual(store.device_change_version("mon-1"), monitor)

    def test_admin_can_update_device_name_and_location_without_overwriting_metadata(self):
        self.httpd.store.create_user("admin", "correct-horse-battery")
        token = self.httpd.store.create_session("admin")
        self.call("POST", "/api/devices", {
            "id": "cam-1", "kind": "camera", "name": "Camera 1", "metadata": json.dumps({"agent_version": "0.1.9"})
        }, token)
        status, _ = self.call("PUT", "/api/devices/cam-1/profile", {"name": "Saw Entrance", "location": "North line"})
        self.assertEqual(status, 401)
        status, device = self.call("PUT", "/api/devices/cam-1/profile", {"name": "Saw Entrance", "location": "North line"}, token)
        self.assertEqual(status, 200)
        self.assertEqual(device["name"], "Saw Entrance")
        self.assertEqual(device["location"], "North line")
        self.assertEqual(device["kind"], "camera")
        self.assertEqual(json.loads(device["metadata"])["agent_version"], "0.1.9")
        self.assertEqual(self.httpd.store.audit_entries(1)[0]["action"], "device.profile.update")
        status, _ = self.call("PUT", "/api/devices/cam-1/profile", {"name": "  ", "location": "North line"}, token)
        self.assertEqual(status, 400)
        status, _ = self.call("PUT", "/api/devices/missing/profile", {"name": "Missing", "location": ""}, token)
        self.assertEqual(status, 404)

    def test_rejects_unknown_camera(self):
        self.call("POST", "/api/devices", {"id": "mon-1", "kind": "monitor", "name": "Control"})
        status, _ = self.call("PUT", "/api/monitors/mon-1/assignment", {"layout": "single", "cameras": ["missing"]})
        self.assertEqual(status, 400)

    def test_two_display_monitor_requires_one_camera_per_output(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        self.call("POST", "/api/devices", {"id": "cam-2", "kind": "camera", "name": "Saw 2"})
        self.call("POST", "/api/devices", {"id": "mon-1", "kind": "monitor", "name": "Control"})
        self.call("POST", "/api/devices/mon-1/heartbeat", {"displays": [{"id": "HDMI-A-1"}, {"id": "HDMI-A-2"}]})
        status, _ = self.call("PUT", "/api/monitors/mon-1/assignment", {"layout": "2x2", "cameras": ["cam-1", "cam-2"]})
        self.assertEqual(status, 400)
        status, assignment = self.call("PUT", "/api/monitors/mon-1/assignment", {
            "layout": "single", "cameras": ["cam-1", "cam-2"],
            "outputs": [
                {"display_id": "HDMI-A-1", "layout": "single", "cameras": ["cam-1"]},
                {"display_id": "HDMI-A-2", "layout": "single", "cameras": ["cam-2"]},
            ],
        })
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(assignment["outputs"])), 2)

    def test_monitor_settings_are_persisted(self):
        self.call("POST", "/api/devices", {"id": "mon-1", "kind": "monitor", "name": "Control"})
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Camera 1"})
        status, device = self.call("PUT", "/api/monitors/mon-1/settings", {
            "scale_mode": "fill", "orientation": 0, "width": 1920, "height": 1080,
            "refresh_hz": 60, "auto_resolution": True, "kiosk": True, "prevent_blanking": True,
            "show_camera_name": True, "show_timestamp": True,
            "reconnect_seconds": 5,
            "fallback_camera": "", "schedule_enabled": True,
            "schedules": [{"day": 0, "start": "09:00", "end": "17:00", "layout": "single", "cameras": ["cam-1"]}],
        })
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(device["metadata"])["settings"]["orientation"], 0)
        self.assertTrue(json.loads(device["metadata"])["settings"]["auto_resolution"])
        self.assertEqual(json.loads(device["metadata"])["settings"]["schedules"][0]["cameras"], ["cam-1"])
        status, device = self.call("PUT", "/api/monitors/mon-1/settings", {"orientation": 90})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(device["metadata"])["settings"]["orientation"], 90)

    def test_optional_admin_token_protects_mutations(self):
        self.httpd.admin_token = "test-token"
        self.assertEqual(self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})[0], 401)
        self.assertEqual(self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"}, "test-token")[0], 201)

    def test_read_token_allows_inventory_but_not_mutations(self):
        self.httpd.admin_token = "admin-token"
        self.httpd.read_token = "read-token"
        self.assertEqual(self.call("GET", "/api/devices", token="read-token")[0], 200)
        self.assertEqual(self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"}, "read-token")[0], 401)

    def test_camera_settings_are_persisted(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        status, device = self.call("PUT", "/api/cameras/cam-1/settings", {
            "width": 1280, "height": 720, "fps": 30, "bitrate": 4000000,
            "gain": 2.5, "exposure_profile": "sport", "live_profile": "high",
        })
        self.assertEqual(status, 200)
        metadata = json.loads(device["metadata"])
        self.assertEqual(metadata["settings"]["width"], 1280)
        self.assertEqual(metadata["settings"]["gain"], 2.5)
        self.assertEqual(metadata["settings"]["exposure_profile"], "sport")

    def test_camera_settings_reject_options_that_the_encoder_does_not_support(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        status, _ = self.call("PUT", "/api/cameras/cam-1/settings", {"bitrate_mode": "vbr"})
        self.assertEqual(status, 400)

    def test_camera_timestamp_setting_requires_boolean(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        self.assertEqual(self.call("PUT", "/api/cameras/cam-1/settings", {"burn_timestamp": True})[0], 200)
        self.assertTrue(json.loads(self.call("GET", "/api/devices/cam-1")[1]["metadata"])["settings"]["burn_timestamp"])
        self.assertEqual(self.call("PUT", "/api/cameras/cam-1/settings", {"burn_timestamp": "true"})[0], 400)

    def test_heartbeat_metrics_do_not_overwrite_camera_settings(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        self.call("PUT", "/api/cameras/cam-1/settings", {"width": 1280})
        self.call("POST", "/api/devices/cam-1/heartbeat", {"metrics": {"cpu_temperature_c": 55.2}})
        device = self.call("GET", "/api/devices/cam-1")[1]
        metadata = json.loads(device["metadata"])
        self.assertEqual(metadata["settings"]["width"], 1280)
        self.assertEqual(metadata["metrics"]["cpu_temperature_c"], 55.2)

    def test_server_keeps_a_seven_day_log_history_per_device(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        self.call("POST", "/api/devices/cam-1/heartbeat", {"recent_logs": ["2026-11-13T20:00:00+00:00 first", "same"]})
        self.call("POST", "/api/devices/cam-1/heartbeat", {"recent_logs": ["same", "2026-11-13T20:01:00+00:00 second"]})
        status, result = self.call("GET", "/api/devices/cam-1/logs?history=7d")
        self.assertEqual(status, 200)
        self.assertEqual(result["retention"], "7d")
        self.assertEqual(result["logs"], ["2026-11-13T20:00:00+00:00 first", "same", "2026-11-13T20:01:00+00:00 second"])

    def test_device_summary_omits_history_but_retains_settings_and_logs(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        self.call("PUT", "/api/cameras/cam-1/settings", {"width": 1280})
        self.call("POST", "/api/devices/cam-1/heartbeat", {"recent_logs": ["a log entry"]})
        _, summary = self.call("GET", "/api/devices?summary=1")
        metadata = json.loads(summary["devices"][0]["metadata"])
        self.assertNotIn("server_log_history", metadata)
        self.assertEqual(metadata["settings"]["width"], 1280)
        _, full = self.call("GET", "/api/devices")
        self.assertIn("server_log_history", json.loads(full["devices"][0]["metadata"]))
        self.assertEqual(self.call("GET", "/api/devices/cam-1/logs?history=7d")[1]["logs"], ["a log entry"])

    def test_device_facing_replies_leave_out_the_saved_log_history(self):
        # A Pi checks in and reads its settings every few seconds; the full
        # record with 48 h of saved logs cost each Pi megabits a second.
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        self.call("PUT", "/api/cameras/cam-1/settings", {"width": 1280})
        _, reply = self.call("POST", "/api/devices/cam-1/heartbeat", {"recent_logs": ["a log entry"]})
        self.assertNotIn("server_log_history", json.loads(reply["metadata"]))
        _, device = self.call("GET", "/api/devices/cam-1")
        metadata = json.loads(device["metadata"])
        self.assertNotIn("server_log_history", metadata)
        self.assertEqual(metadata["settings"]["width"], 1280)
        # The history is still kept for the dashboard's log views.
        self.assertEqual(self.call("GET", "/api/devices/cam-1/logs?history=7d")[1]["logs"], ["a log entry"])

    def test_mutations_create_audit_entries(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        status, entries = self.call("GET", "/api/audit")
        self.assertEqual(status, 200)
        self.assertEqual(entries["entries"][0]["action"], "device.register")

    def test_device_delete_removes_device_and_assignment(self):
        self.call("POST", "/api/devices", {"id": "mon-1", "kind": "monitor", "name": "Control"})
        self.httpd.store.set_assignment("mon-1", "single", ["cam-1"])
        status, result = self.call("DELETE", "/api/devices/mon-1")
        self.assertEqual(status, 200)
        self.assertEqual(result["deleted"], "mon-1")
        self.assertEqual(self.call("GET", "/api/devices/mon-1")[0], 404)
        self.assertEqual(self.httpd.store.all_assignments(), [])

    def test_deleting_camera_clears_it_from_monitor_routes(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Camera"})
        self.call("POST", "/api/devices", {"id": "mon-1", "kind": "monitor", "name": "Monitor"})
        self.httpd.store.set_assignment("mon-1", "single", ["cam-1"], [{"cameras": ["cam-1"]}])

        status, result = self.call("DELETE", "/api/devices/cam-1")

        self.assertEqual(status, 200)
        self.assertEqual(result["deleted"], "cam-1")
        assignment = self.httpd.store.assignment("mon-1")
        self.assertEqual(json.loads(assignment["cameras"]), [])
        self.assertEqual(json.loads(assignment["outputs"]), [{"cameras": []}])

    def test_recording_index_and_safe_download(self):
        recording = Path(self.recordings.name) / "cam-01" / "2026-11-04" / "06-00-00.mkv"
        recording.parent.mkdir(parents=True)
        recording.write_bytes(b"test-video")
        old_time = time.time() - 20
        os.utime(recording, (old_time, old_time))
        status, index = self.call("GET", "/api/recordings?camera_id=cam-01")
        self.assertEqual(status, 200)
        self.assertEqual(index["recordings"][0]["path"], "cam-01/2026-11-04/06-00-00.mkv")

    def test_recording_index_limits_camera_and_time_without_walking_caches(self):
        root = Path(self.recordings.name)
        for path in ("cam-01/2026-11-04/06-00-00.mp4", "cam-01/2026-11-05/06-00-00.mp4",
                     "cam-02/2026-11-04/06-00-00.mp4", ".preview-track/cam-01/hidden.mp4"):
            recording = root / path
            recording.parent.mkdir(parents=True, exist_ok=True)
            recording.write_bytes(b"video")
            os.utime(recording, (time.time() - 30, time.time() - 30))
        start = datetime(2026, 11, 4).astimezone()
        end = (datetime(2026, 11, 4) + timedelta(days=1)).astimezone()
        query = urlencode({"camera_id": "cam-01", "start": start.isoformat(), "end": end.isoformat()})
        real_scandir = os.scandir
        visited = []
        def scandir(path):
            visited.append(str(path))
            return real_scandir(path)
        with patch("cctv.server.os.scandir", side_effect=scandir):
            status, data = self.call("GET", "/api/recordings?" + query)
        self.assertEqual(status, 200)
        self.assertEqual([item["path"] for item in data["recordings"]], ["cam-01/2026-11-04/06-00-00.mp4"])
        self.assertFalse(any(".preview-track" in path or "cam-02" in path or "2026-11-05" in path for path in visited))
        self.assertEqual(self.call("GET", "/api/recordings?camera_id=../cam-02")[0], 400)
        self.assertEqual(self.call("GET", "/api/recordings?start=invalid")[0], 400)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is required")
    def test_recording_index_reports_actual_mp4_duration(self):
        recording = Path(self.recordings.name) / "cam-01" / "2026-11-04" / "06-00-00.mp4"
        recording.parent.mkdir(parents=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        "color=c=red:s=64x64:r=2:d=45", "-c:v", "mpeg4", str(recording)], check=True)
        os.utime(recording, (time.time() - 30, time.time() - 30))
        status, index = self.call("GET", "/api/recordings?camera_id=cam-01")
        self.assertEqual(status, 200)
        self.assertAlmostEqual(index["recordings"][0]["duration"], 45.0, delta=0.1)

    def test_health_reports_server_and_agent_versions_separately(self):
        status, health = self.call("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["version"], __version__)
        self.assertEqual(health["latest_agent_version"], __agent_version__)

    def test_recording_download_requires_read_authorization(self):
        recording = Path(self.recordings.name) / "cam-01" / "2026-11-04" / "06-00-00.mp4"
        recording.parent.mkdir(parents=True)
        recording.write_bytes(b"test-video")
        self.httpd.store.create_user("admin", "correct-horse", "admin")
        self.assertEqual(self.call("GET", "/recordings/cam-01/2026-11-04/06-00-00.mp4")[0], 401)

        self.httpd.read_token = "read-only-token"
        connection = HTTPConnection(*self.base)
        connection.request(
            "GET", "/recordings/cam-01/2026-11-04/06-00-00.mp4",
            headers={"Authorization": "Bearer read-only-token"},
        )
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.read(), b"test-video")
        connection.close()

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg is required')
    def test_compatible_recording_can_be_opened_with_byte_ranges(self):
        encoders = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'], capture_output=True, text=True, check=True).stdout
        if 'libx264' not in encoders:
            self.skipTest('libx264 is required')
        recording = Path(self.recordings.name) / 'cam-01' / '2026-11-04' / '06-00-00.mp4'
        recording.parent.mkdir(parents=True)
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc=size=160x90:rate=10:duration=2', '-c:v', 'mpeg4', str(recording)],
                       capture_output=True, check=True)
        connection = HTTPConnection(*self.base)
        connection.request('GET', '/recordings/cam-01/2026-11-04/06-00-00.mp4?format=mp4',
                           headers={'Range': 'bytes=0-127'})
        response = connection.getresponse()
        self.assertEqual(response.status, 206)
        self.assertEqual(response.getheader('Content-Type'), 'video/mp4')
        self.assertEqual(len(response.read()), 128)
        connection.close()
        cached = Path(self.recordings.name) / '.playback-cache/cam-01/2026-11-04/06-00-00.mp4'
        result = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                                 'stream=codec_name', '-of', 'default=noprint_wrappers=1:nokey=1', str(cached)],
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), 'h264')

    def test_restart_media_command_is_queued_and_consumed(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        status, command = self.call("POST", "/api/devices/cam-1/commands", {"command": "restart_media"})
        self.assertEqual(status, 202)
        self.assertEqual(command["command"], "restart_media")
        status, pending = self.call("GET", "/api/devices/cam-1/commands")
        self.assertEqual(status, 200)
        self.assertEqual(pending["commands"][0]["id"], command["id"])
        self.assertEqual(self.call("GET", "/api/devices/cam-1/commands")[1]["commands"], [])

    def test_collect_logs_command_preserves_request_id_through_export_download(self):
        self.httpd.store.register({"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        device_token = "camera-log-export-token"
        self.httpd.store.db.execute(
            "UPDATE devices SET token_hash=? WHERE id=?",
            (self.httpd.store.hash_token(device_token), "cam-1"),
        )
        self.httpd.store.db.commit()
        request_id = "log-request-42"
        status, command = self.call("POST", "/api/devices/cam-1/commands", {
            "command": "collect_logs",
            "payload": {"since_hours": 48, "request_id": request_id},
        })
        self.assertEqual(status, 202)
        self.assertEqual(command["command"], "collect_logs")
        status, queued = self.call("GET", "/api/devices/cam-1/commands", token=device_token)
        self.assertEqual(status, 200)
        self.assertEqual(queued["commands"][0]["payload"], {"since_hours": 48, "request_id": request_id})

        self.call("POST", "/api/devices/cam-1/heartbeat", {
            "log_export": {"request_id": request_id, "since_hours": 48, "state": "succeeded", "logs": ["captured log"]}
        }, device_token)
        status, result = self.call(
            "GET", f"/api/devices/cam-1/logs?hours=48&request_id={request_id}"
        )
        self.assertEqual(status, 200)
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["logs"], ["captured log"])

    def test_collect_logs_rejects_missing_request_id(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        status, result = self.call("POST", "/api/devices/cam-1/commands", {
            "command": "collect_logs", "payload": {"since_hours": 48},
        })
        self.assertEqual(status, 400)
        self.assertIn("request ID", result["error"])

    def test_stats_overlay_command_is_monitor_only(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Camera"})
        self.call("POST", "/api/devices", {"id": "mon-1", "kind": "monitor", "name": "Monitor"})
        status, _ = self.call("POST", "/api/devices/cam-1/commands", {"command": "show_stats"})
        self.assertEqual(status, 400)
        status, command = self.call("POST", "/api/devices/mon-1/commands", {"command": "show_stats"})
        self.assertEqual(status, 202)
        self.assertEqual(command["command"], "show_stats")

    def test_set_hostname_is_admin_only_and_validated(self):
        self.httpd.store.register({"id": "cam-1", "kind": "camera", "name": "Camera"})
        device_token = "hostname-device-token"
        self.httpd.store.db.execute(
            "UPDATE devices SET token_hash=? WHERE id=?",
            (self.httpd.store.hash_token(device_token), "cam-1"),
        )
        self.httpd.store.db.commit()
        self.httpd.store.create_user("admin", "correct-horse", "admin")
        admin_token = self.httpd.store.create_session("admin")
        self.assertEqual(self.call("POST", "/api/devices/cam-1/commands", {"command": "set_hostname", "hostname": "front-door"})[0], 401)
        self.assertEqual(self.call("POST", "/api/devices/cam-1/commands", {"command": "set_hostname", "hostname": "Bad Name"}, admin_token)[0], 400)
        status, command = self.call("POST", "/api/devices/cam-1/commands", {"command": "set_hostname", "hostname": " Front-Door "}, admin_token)
        self.assertEqual(status, 202)
        self.assertEqual(command["command"], "set_hostname")
        status, commands = self.call("GET", "/api/devices/cam-1/commands", token=device_token)
        self.assertEqual(status, 200)
        self.assertEqual(commands["commands"][0]["payload"], {"hostname": "front-door"})

    def test_server_address_change_is_admin_only_validated_and_delivered_as_json(self):
        self.httpd.store.register({"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        device_token = "address-change-device-token"
        self.httpd.store.db.execute(
            "UPDATE devices SET token_hash=? WHERE id=?",
            (self.httpd.store.hash_token(device_token), "cam-1"),
        )
        self.httpd.store.db.commit()
        self.httpd.store.create_user("admin", "correct-horse", "admin")
        admin_token = self.httpd.store.create_session("admin")
        request = {"command": "change_server_address", "server": "https://cctv.example:8443", "media_server": "192.168.10.10"}
        self.assertEqual(self.call("POST", "/api/devices/cam-1/commands", request)[0], 401)
        status, queued = self.call("POST", "/api/devices/cam-1/commands", request, admin_token)
        self.assertEqual(status, 202)
        status, commands = self.call("GET", "/api/devices/cam-1/commands", token=device_token)
        self.assertEqual(status, 200)
        self.assertEqual(commands["commands"][0]["id"], queued["id"])
        self.assertEqual(commands["commands"][0]["payload"], {
            "server": "https://cctv.example:8443", "media_server": "192.168.10.10",
        })
        self.assertEqual(self.call("POST", "/api/devices/cam-1/commands", {
            **request, "media_server": "bad host/other",
        }, admin_token)[0], 400)

    def test_agent_update_status_is_visible_and_reported_by_device(self):
        self.httpd.store.register({"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        device_token = "agent-update-device-token"
        self.httpd.store.db.execute(
            "UPDATE devices SET token_hash=? WHERE id=?",
            (self.httpd.store.hash_token(device_token), "cam-1"),
        )
        self.httpd.store.db.commit()
        self.httpd.store.create_user("admin", "correct-horse", "admin")
        admin_token = self.httpd.store.create_session("admin")
        status, queued = self.call("POST", "/api/devices/cam-1/commands", {"command": "update"}, admin_token)
        self.assertEqual(status, 202)
        self.assertEqual(queued["command"], "update")
        self.assertEqual(self.call("POST", "/api/devices/cam-1/commands", {"command": "update"}, admin_token)[0], 409)
        self.assertEqual(self.call("GET", "/api/devices/cam-1/maintenance/agent-update", token=admin_token)[1]["maintenance"]["state"], "queued")
        self.assertEqual(self.call("POST", "/api/devices/cam-1/maintenance/agent-update", {
            "state": "running", "details": {"message": "Pulling update"},
        })[0], 401)
        status, result = self.call("POST", "/api/devices/cam-1/maintenance/agent-update", {
            "state": "running", "details": {"message": "Pulling update"},
        }, device_token)
        self.assertEqual(status, 200)
        self.assertEqual(result["maintenance"]["state"], "running")
        self.assertEqual(result["maintenance"]["details"]["message"], "Pulling update")

    def test_pi_reboot_has_admin_status_and_device_boot_confirmation(self):
        self.httpd.store.register({"id": "cam-1", "kind": "camera", "name": "Camera 1"})
        device_token = "reboot-device-token"
        self.httpd.store.db.execute(
            "UPDATE devices SET token_hash=? WHERE id=?",
            (self.httpd.store.hash_token(device_token), "cam-1"),
        )
        self.httpd.store.db.commit()
        self.httpd.store.create_user("admin", "correct-horse", "admin")
        admin_token = self.httpd.store.create_session("admin")
        self.assertEqual(self.call("POST", "/api/devices/cam-1/commands", {"command": "reboot"}, admin_token)[0], 202)
        self.assertEqual(self.call("POST", "/api/devices/cam-1/commands", {"command": "reboot"}, admin_token)[0], 409)
        # If an agent update consumes the command before rebooting, the queued
        # maintenance state must not permanently block a retry.
        self.httpd.store.consume_commands("cam-1")
        self.assertEqual(self.call("POST", "/api/devices/cam-1/commands", {"command": "reboot"}, admin_token)[0], 202)
        self.assertEqual(self.call("GET", "/api/devices/cam-1/maintenance/reboot", token=device_token)[1]["maintenance"]["state"], "queued")
        self.assertEqual(self.call("POST", "/api/devices/cam-1/maintenance/reboot", {
            "state": "running", "details": {"boot_id": "old-boot", "message": "Reboot requested"},
        }, device_token)[0], 200)
        status, result = self.call("GET", "/api/devices/cam-1/maintenance/reboot", token=admin_token)
        self.assertEqual(status, 200)
        self.assertEqual(result["maintenance"]["details"]["boot_id"], "old-boot")

    def test_diagnostics_commands_are_allowlisted_and_history_is_available(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        status, _ = self.call("POST", "/api/devices/cam-1/commands", {"command": "shell"})
        self.assertEqual(status, 400)
        status, command = self.call("POST", "/api/devices/cam-1/commands", {"command": "diagnostics"})
        self.assertEqual(status, 202)
        status, history = self.call("GET", "/api/devices/cam-1/command-history")
        self.assertEqual(status, 200)
        self.assertEqual(history["commands"][0]["id"], command["id"])

    def test_pending_enrollment_requires_https(self):
        status, _ = self.call("POST", "/api/enroll", {"id": "pending-pi", "name": "New Pi"}, bootstrap="bootstrap-token")
        self.assertEqual(status, 426)
        status, _ = self.call("GET", "/api/enroll/pending-pi", bootstrap="bootstrap-token")
        self.assertEqual(status, 426)

    def test_pending_device_can_be_adopted_and_claims_device_token(self):
        self.httpd.store.pending_register("pending-pi", "New Pi", "127.0.0.1", {})
        status, adopted = self.call("POST", "/api/pending/pending-pi/adopt", {"kind": "camera", "name": "Saw 1", "location": "Line 1"})
        self.assertEqual(status, 201)
        claim = self.httpd.store.claim_adoption("pending-pi")
        self.assertTrue(claim["issued_token"])
        self.assertEqual(self.call("POST", "/api/devices/pending-pi/heartbeat", {"test": True}, claim["issued_token"])[0], 200)

    def test_server_wifi_settings_work_over_http_without_returning_password(self):
        self.httpd.store.create_user("admin", "correct-horse", "admin")
        self.httpd.admin_token = "test-token"
        profile = {"enabled": True, "ssid": "PiCCTV-Setup", "password": "secret-pass", "country": "US", "channel": 6, "revision": "1"}
        self.httpd.store.set_system_setting("setup_ap_profile", profile)
        status, settings = self.call("GET", "/api/server/setup-ap", token="test-token")
        self.assertEqual(status, 200)
        self.assertTrue(settings["password_configured"])
        self.assertNotIn("password", settings)
        status, result = self.call("PUT", "/api/server/setup-ap", {**profile, "password": "new-password"})
        self.assertEqual(status, 401)
        self.assertEqual(self.httpd.store.system_setting("setup_ap_profile")["password"], "secret-pass")
        self.httpd.tls_enabled = True
        status, saved = self.call("PUT", "/api/server/setup-ap", {
            "enabled": True, "ssid": "PiCCTV-Field", "password": "new-password",
            "country": "US", "channel": 11,
        }, token="test-token")
        self.assertEqual(status, 200)
        self.assertNotIn("password", saved)
        self.assertEqual(saved["revision"], "2")
        self.assertEqual(self.httpd.store.system_setting("setup_ap_profile")["password"], "new-password")

    def test_server_logs_download_requires_admin_and_includes_maintenance_output(self):
        self.httpd.store.create_user("admin", "admin-password", "admin")
        self.httpd.store.create_user("operator", "operator-password", "operator")
        admin = self.httpd.store.create_session("admin")
        operator = self.httpd.store.create_session("operator")
        log_path = Path(self.recordings.name) / "server.log"
        self.httpd.server_log_path = log_path
        log_path.write_text("management event\n")
        Path(str(log_path) + ".1").write_text("earlier event\n")
        (Path(self.host_updates.name) / "status.json").write_text(json.dumps({"state": "failed", "log": "update details", "error": "update failed"}))

        def fetch(token=""):
            conn = HTTPConnection(*self.base)
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            conn.request("GET", "/api/server/logs", headers=headers)
            response = conn.getresponse()
            result = response.status, response.getheader("Content-Disposition"), response.read()
            conn.close()
            return result

        self.assertEqual(fetch()[0], 401)
        self.assertEqual(fetch(operator)[0], 401)
        status, disposition, body = fetch(admin)
        self.assertEqual(status, 200)
        self.assertIn("attachment", disposition)
        self.assertIn(b"earlier event", body)
        self.assertIn(b"management event", body)
        self.assertIn(b"update details", body)

    def test_server_update_over_http_queues_only_when_helper_is_installed(self):
        self.httpd.store.create_user("admin", "correct-horse-battery")
        token = self.httpd.store.create_session("admin")
        status, body = self.call("POST", "/api/server/update", {}, token)
        self.assertEqual(status, 503)

        state_dir = Path(self.host_updates.name)
        (state_dir / "installed").touch()
        (state_dir / "status.json").write_text('{"state":"idle"}\n')
        status, body = self.call("POST", "/api/server/update", {}, token)
        self.assertEqual(status, 202)
        self.assertEqual(body["state"], "queued")
        request = json.loads((state_dir / "request.json").read_text())
        self.assertEqual(request, {"id": body["request_id"], "action": "update"})
        self.assertEqual(self.httpd.store.audit_entries(1)[0]["action"], "server.update.request")

        (state_dir / "status.json").write_text('{"state":"running"}\n')
        status, body = self.call("POST", "/api/server/update", {}, token)
        self.assertEqual(status, 409)
        self.assertEqual(body["state"], "running")

    def test_user_can_change_own_password_over_http(self):
        self.httpd.store.create_user("admin", "old-password", "admin")
        token = self.httpd.store.create_session("admin")
        status, body = self.call("PUT", "/api/auth/password", {
            "current_password": "old-password", "new_password": "updated-password",
        })
        self.assertEqual(status, 401)
        status, body = self.call("PUT", "/api/auth/password", {
            "current_password": "wrong-password", "new_password": "updated-password",
        }, token)
        self.assertEqual(status, 401)
        status, body = self.call("PUT", "/api/auth/password", {
            "current_password": "old-password", "new_password": "updated-password",
        }, token)
        self.assertEqual(status, 200)
        self.assertEqual(body["username"], "admin")
        self.assertTrue(self.httpd.store.authenticate_user("admin", "updated-password"))
        self.assertIsNone(self.httpd.store.authenticate_user("admin", "old-password"))
        self.assertEqual(self.httpd.store.session_user(token)["username"], "admin")

    def test_admin_can_reset_another_users_password_and_revoke_sessions(self):
        self.httpd.store.create_user("admin", "admin-password", "admin")
        self.httpd.store.create_user("operator", "operator-password", "operator")
        admin_token = self.httpd.store.create_session("admin")
        operator_token = self.httpd.store.create_session("operator")
        path = "/api/users/operator/password"
        status, body = self.call("PUT", path, {"new_password": "temporary-password"})
        self.assertEqual(status, 401)
        status, body = self.call("PUT", path, {"new_password": "temporary-password"}, admin_token)
        self.assertEqual(status, 200)
        status, body = self.call("PUT", "/api/users/admin/password", {"new_password": "bad-self-reset"}, admin_token)
        self.assertEqual(status, 400)
        self.assertIn("Change my password", body["error"])
        self.assertTrue(self.httpd.store.authenticate_user("operator", "temporary-password"))
        self.assertIsNone(self.httpd.store.session_user(operator_token))
        self.assertEqual(body["error"], "use Change my password to update your own account")
        self.assertEqual(self.httpd.store.audit_entries(1)[0]["action"], "user.password_reset")

    def test_stale_queued_server_update_reports_waiting_for_helper(self):
        self.httpd.store.create_user("admin", "correct-horse-battery")
        token = self.httpd.store.create_session("admin")
        state_dir = Path(self.host_updates.name)
        (state_dir / "installed").touch()
        (state_dir / "request.json").write_text('{}')
        (state_dir / "status.json").write_text(json.dumps({"state": "queued", "requested_at": "2000-01-01T00:00:00+00:00"}))
        status, body = self.call("GET", "/api/server/update", token=token)
        self.assertEqual(status, 200)
        self.assertEqual(body["state"], "queued")
        self.assertIn("waiting for the host update service", body["message"])
        self.assertTrue((state_dir / "request.json").exists())

    def test_server_update_reports_missing_host_helper(self):
        self.httpd.store.create_user("admin", "correct-horse-battery")
        token = self.httpd.store.create_session("admin")
        status, body = self.call("GET", "/api/server/update", token=token)
        self.assertEqual(status, 200)
        self.assertFalse(body["installed"])
        self.assertEqual(body["state"], "not_installed")

    def test_nvr_camera_schedules_round_trip_and_validate(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        schedule = {"mode": "daily", "start": "22:00", "end": "06:00", "timezone": "America/Los_Angeles"}
        status, result = self.call("PUT", "/api/nvr/settings", {"camera_schedules": {"cam-1": schedule}})
        self.assertEqual(status, 200)
        self.assertEqual(result["settings"]["camera_schedules"]["cam-1"], schedule)
        status, result = self.call("GET", "/api/nvr/settings")
        self.assertEqual(status, 200)
        self.assertEqual(result["settings"]["camera_schedules"]["cam-1"], schedule)
        schedule["timezone"] = "invalid/timezone"
        status, _ = self.call("PUT", "/api/nvr/settings", {"camera_schedules": {"cam-1": schedule}})
        self.assertEqual(status, 400)

    def test_server_health_requires_read_auth_and_reports_runtime_and_storage(self):
        self.httpd.read_token = "read-token"
        status, _ = self.call("GET", "/api/server/health")
        self.assertEqual(status, 401)
        status, body = self.call("GET", "/api/server/health", token="read-token")
        self.assertEqual(status, 200)
        self.assertIn("version", body)
        self.assertGreaterEqual(body["process_uptime_seconds"], 0)
        self.assertIn("memory_total_bytes", body)
        self.assertIsNotNone(body["recordings_storage"])
        self.assertGreater(body["recordings_storage"]["total_bytes"], 0)
        self.assertGreaterEqual(body["database_bytes"], 0)

    def test_server_stream_addresses_are_admin_managed_and_used_for_live_urls(self):
        self.httpd.store.create_user("admin", "correct-horse-battery")
        token = self.httpd.store.create_session("admin")
        self.httpd.public_media_url = "http://media.example:8888"
        self.httpd.public_webrtc_url = "http://media.example:8889"
        status, settings = self.call("GET", "/api/server/network", token=token)
        self.assertEqual(status, 200)
        self.assertEqual(settings["media_url"], "http://media.example:8888")

        payload = {"media_url": "https://streams.example/hls", "webrtc_url": "https://streams.example/webrtc"}
        status, body = self.call("PUT", "/api/server/network", payload)
        self.assertEqual(status, 401)
        status, body = self.call("PUT", "/api/server/network", payload, token)
        self.assertEqual(status, 200)
        self.assertEqual(body, payload)

        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Camera"}, token)
        status, live = self.call("GET", "/api/cameras/cam-1/live", token=token)
        self.assertEqual(status, 200)
        self.assertEqual(live["hls_url"], "https://streams.example/hls/cam-1/index.m3u8")
        self.assertEqual(live["webrtc_url"], "https://streams.example/webrtc/cam-1/whep")

        status, body = self.call("PUT", "/api/server/network", {"media_url": "javascript:alert(1)", "webrtc_url": payload["webrtc_url"]}, token)
        self.assertEqual(status, 400)

    def test_server_os_update_over_http_queues_fixed_action(self):
        self.httpd.store.create_user("admin", "correct-horse-battery")
        token = self.httpd.store.create_session("admin")
        state_dir = Path(self.host_updates.name)
        (state_dir / "os-installed").touch()
        (state_dir / "os-status.json").write_text('{"state":"idle"}\n')
        status, body = self.call("POST", "/api/server/os-update", {})
        self.assertEqual(status, 401)

        status, body = self.call("POST", "/api/server/os-update", {}, token)
        self.assertEqual(status, 202)
        self.assertEqual(body["state"], "queued")
        request = json.loads((state_dir / "os-request.json").read_text())
        self.assertEqual(request, {"id": body["request_id"], "action": "os_update"})
        self.assertEqual(self.httpd.store.audit_entries(1)[0]["action"], "server.os_update.request")

        (state_dir / "installed").touch()
        (state_dir / "os-status.json").write_text('{"state":"running"}\n')
        status, body = self.call("POST", "/api/server/update", {}, token)
        self.assertEqual(status, 409)
        self.assertEqual(body["state"], "running")

    def test_server_os_update_reports_missing_helper(self):
        self.httpd.store.create_user("admin", "correct-horse-battery")
        token = self.httpd.store.create_session("admin")
        status, body = self.call("GET", "/api/server/os-update", token=token)
        self.assertEqual(status, 200)
        self.assertFalse(body["installed"])
        self.assertEqual(body["state"], "not_installed")

    def test_server_reboot_over_http_queues_fixed_request(self):
        self.httpd.store.create_user("admin", "correct-horse-battery")
        token = self.httpd.store.create_session("admin")
        state_dir = Path(self.host_updates.name)
        (state_dir / "reboot-installed").touch()
        (state_dir / "reboot-status.json").write_text('{"state":"idle"}\n')
        status, body = self.call("POST", "/api/server/reboot", {})
        self.assertEqual(status, 401)

        status, body = self.call("POST", "/api/server/reboot", {}, token)
        self.assertEqual(status, 202)
        self.assertEqual(body["state"], "queued")
        request = json.loads((state_dir / "reboot-request.json").read_text())
        self.assertEqual(request, {"id": body["request_id"], "action": "reboot"})
        self.assertEqual(self.httpd.store.audit_entries(1)[0]["action"], "server.reboot.request")

        (state_dir / "reboot-status.json").write_text('{"state":"rebooting"}\n')
        (state_dir / "os-installed").touch()
        status, body = self.call("POST", "/api/server/os-update", {}, token)
        self.assertEqual(status, 409)
        self.assertEqual(body["state"], "rebooting")

    def test_server_reboot_reports_missing_helper(self):
        self.httpd.store.create_user("admin", "correct-horse-battery")
        token = self.httpd.store.create_session("admin")
        status, body = self.call("GET", "/api/server/reboot", token=token)
        self.assertEqual(status, 200)
        self.assertFalse(body["installed"])
        self.assertEqual(body["state"], "not_installed")

    def test_setup_ap_sync_command_is_allowlisted(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        device_token = "device-setup-token"
        self.httpd.store.db.execute(
            "UPDATE devices SET token_hash=? WHERE id=?",
            (self.httpd.store.hash_token(device_token), "cam-1"),
        )
        self.httpd.store.db.commit()
        self.httpd.store.create_user("admin", "correct-horse", "admin")
        admin_token = self.httpd.store.create_session("admin")
        status, command = self.call("POST", "/api/devices/cam-1/commands", {"command": "sync_setup_ap"}, admin_token)
        self.assertEqual(status, 202)
        self.assertEqual(command["command"], "sync_setup_ap")
        self.assertEqual(self.httpd.store.maintenance_run("cam-1", "setup_ap_sync")["state"], "queued")
        self.assertEqual(self.call("POST", "/api/devices/cam-1/maintenance/setup-ap-sync", {
            "state": "running", "details": {"message": "Checking profile"},
        })[0], 401)
        status, _ = self.call("POST", "/api/devices/cam-1/maintenance/setup-ap-sync", {
            "state": "running", "details": {"message": "Checking profile"},
        }, device_token)
        self.assertEqual(status, 200)
        status, result = self.call("GET", "/api/devices/cam-1/maintenance/setup-ap-sync", token=admin_token)
        self.assertEqual(status, 200)
        self.assertEqual(result["maintenance"]["state"], "running")
        self.assertEqual(result["maintenance"]["details"]["message"], "Checking profile")
        self.assertEqual(self.call("POST", "/api/devices/cam-1/maintenance/setup-ap-sync", {
            "state": "mystery", "details": {},
        }, device_token)[0], 400)

    def test_fleet_pi_os_update_requires_admin_and_persists_a_server_job(self):
        self.assertEqual(self.call("GET", "/api/fleet/os-update")[0], 200)
        self.httpd.admin_token = "admin-token"
        self.assertEqual(self.call("POST", "/api/fleet/os-update")[0], 401)
        self.httpd.admin_token = ""
        self.httpd.store.pending_register("cam-1", "Camera 1", "192.0.2.1", {"agent_version": __agent_version__})
        self.httpd.store.adopt_pending("cam-1", "camera", "Camera 1", "")
        self.httpd.store.heartbeat("cam-1", "192.0.2.1", json.dumps({"agent_version": __agent_version__}))
        self.httpd.fleet_os_updater._launch = lambda: None
        status, result = self.call("POST", "/api/fleet/os-update")
        self.assertEqual(status, 202)
        self.assertEqual(result["job"]["targets"][0]["device_id"], "cam-1")
        self.assertEqual(self.call("GET", "/api/fleet/os-update")[1]["job"]["id"], result["job"]["id"])
        self.assertEqual(self.httpd.store.audit_entries(1)[0]["action"], "fleet.os_update.request")

    def test_fleet_agent_update_requires_admin_and_persists_server_job(self):
        self.httpd.admin_token = "admin-token"
        self.assertEqual(self.call("POST", "/api/fleet/agent-update")[0], 401)
        self.httpd.admin_token = ""
        self.httpd.store.pending_register("cam-old", "Old camera", "192.0.2.2", {"agent_version": "0.0.1"})
        self.httpd.store.adopt_pending("cam-old", "camera", "Old camera", "")
        self.httpd.store.heartbeat("cam-old", "192.0.2.2", json.dumps({"agent_version": "0.0.1"}))
        self.httpd.fleet_agent_updater._launch = lambda: None
        status, result = self.call("POST", "/api/fleet/agent-update")
        self.assertEqual(status, 202)
        self.assertEqual(result["job"]["targets"][0]["device_id"], "cam-old")
        self.assertEqual(self.call("GET", "/api/fleet/agent-update")[1]["job"]["id"], result["job"]["id"])
        self.assertEqual(self.httpd.store.audit_entries(1)[0]["action"], "fleet.agent_update.request")

    def test_pi_os_update_is_allowlisted_and_reports_authenticated_status(self):
        self.httpd.store.register({"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        device_token = "device-update-token"
        self.httpd.store.db.execute(
            "UPDATE devices SET token_hash=? WHERE id=?",
            (self.httpd.store.hash_token(device_token), "cam-1"),
        )
        self.httpd.store.db.commit()
        self.httpd.store.create_user("admin", "correct-horse", "admin")
        admin_token = self.httpd.store.create_session("admin")

        self.assertEqual(self.call("POST", "/api/devices/cam-1/commands", {"command": "update_os"}, admin_token)[0], 409)
        self.call("POST", "/api/devices/cam-1/heartbeat", {"agent_version": __agent_version__}, device_token)
        self.assertEqual(self.call("POST", "/api/devices/cam-1/commands", {"command": "update_os"}, admin_token)[0], 202)
        self.assertEqual(self.call("POST", "/api/devices/cam-1/commands", {"command": "update_os"}, admin_token)[0], 409)
        self.assertEqual(self.call("POST", "/api/devices/cam-1/maintenance/os-update", {
            "state": "running", "details": {},
        })[0], 401)
        status, _ = self.call("POST", "/api/devices/cam-1/maintenance/os-update", {
            "state": "running", "details": {},
        }, device_token)
        self.assertEqual(status, 200)
        status, result = self.call("GET", "/api/devices/cam-1/maintenance/os-update", token=admin_token)
        self.assertEqual(status, 200)
        self.assertEqual(result["maintenance"]["state"], "running")
        self.call("POST", "/api/devices/cam-1/maintenance/os-update", {
            "state": "succeeded", "details": {"reboot_required": True, "reboot_reasons": ["C library", "x" * 200]},
        }, device_token)
        details = self.call("GET", "/api/devices/cam-1/maintenance/os-update", token=admin_token)[1]["maintenance"]["details"]
        self.assertTrue(details["reboot_required"])
        self.assertEqual(details["reboot_reasons"], ["C library", "x" * 60])
        self.assertEqual(self.call("POST", "/api/devices/cam-1/maintenance/os-update", {
            "state": "unknown", "details": {},
        }, device_token)[0], 400)

    def test_hls_proxy_requires_dashboard_session_and_allows_viewers(self):
        self.httpd.store.register({"id": "cam-1", "kind": "camera", "name": "Camera"})
        self.httpd.store.create_user("admin", "admin-password", "admin")
        self.httpd.store.create_user("viewer", "viewer-password", "viewer")
        viewer = self.httpd.store.create_session("viewer")
        remote = Mock()
        remote.__enter__ = Mock(return_value=remote)
        remote.__exit__ = Mock(return_value=None)
        remote.headers = {"Content-Type": "application/vnd.apple.mpegurl"}
        remote.read.return_value = b"#EXTM3U\n"

        def fetch(cookie=""):
            connection = HTTPConnection(*self.base)
            connection.request("GET", "/api/cameras/cam-1/hls/index.m3u8", headers={"Cookie": cookie} if cookie else {})
            response = connection.getresponse()
            result = response.status, response.read()
            connection.close()
            return result

        with patch("cctv.server.urllib_request.urlopen", return_value=remote) as upstream:
            self.assertEqual(fetch()[0], 401)
            upstream.assert_not_called()
            status, body = fetch(f"cctv_session={viewer}")
            self.assertEqual(status, 200)
            self.assertEqual(body, b"#EXTM3U\n")
            upstream.assert_called_once()

    def test_camera_live_urls_are_available(self):
        self.call("POST", "/api/devices", {"id": "cam-1", "kind": "camera", "name": "Saw 1"})
        status, live = self.call("GET", "/api/cameras/cam-1/live")
        self.assertEqual(status, 200)
        self.assertTrue(live["hls_url"].endswith("/cam-1/index.m3u8"))


if __name__ == "__main__":
    unittest.main()


class DeviceDetailPageTests(unittest.TestCase):
    def test_current_device_page_offers_remove_to_admins(self):
        html = (Path(__file__).resolve().parents[1] / "cctv" / "dashboard.html").read_text()
        # The later openDevice override is the page users see; it must keep the remove button.
        current = html[html.index("openDevice=async function(id){const d=state.devices"):]
        current = current[:current.index("\n")]
        self.assertIn("removeDevice('${esc(d.id)}')", current)
        self.assertIn("authUi.user?.role==='admin'", current)
