import json
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest import mock

from cctv import store as store_module
from cctv.server import Handler
from cctv.store import Store


def beat(store, device_id, at, temperature=40.0, memory=30.0, **extra):
    with mock.patch.object(store_module, "now", return_value=at.isoformat(timespec="seconds")):
        store.heartbeat(device_id, "10.0.0.2", json.dumps({"metrics": {
            "cpu_temperature_c": temperature, "memory_used_percent": memory, **extra}}))


class MetricHistoryStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.store.register({"id": "cam-1", "kind": "camera", "name": "cam-1"})

    def tearDown(self):
        self.store.close()

    def test_keeps_every_heartbeat_reading(self):
        start = datetime.now(timezone.utc) - timedelta(minutes=10)
        for seconds in range(0, 180, 5):
            beat(self.store, "cam-1", start + timedelta(seconds=seconds), temperature=40 + seconds / 100)
        samples = self.store.metric_history("cam-1")
        self.assertEqual(len(samples), 36)
        self.assertEqual(samples[0]["cpu_temperature_c"], 40.0)
        self.assertEqual(samples[-1]["cpu_temperature_c"], 41.75)
        self.assertEqual(samples[0]["memory_used_percent"], 30.0)

    def test_duplicate_post_in_same_second_is_ignored(self):
        at = datetime.now(timezone.utc) - timedelta(minutes=1)
        beat(self.store, "cam-1", at)
        beat(self.store, "cam-1", at)
        self.assertEqual(len(self.store.metric_history("cam-1")), 1)

    def test_old_samples_are_pruned_and_filtered(self):
        current = datetime.now(timezone.utc)
        beat(self.store, "cam-1", current - timedelta(hours=30))
        beat(self.store, "cam-1", current - timedelta(hours=23))
        beat(self.store, "cam-1", current - timedelta(minutes=30))
        stored = self.store.db.execute("SELECT COUNT(*) FROM device_metrics").fetchone()[0]
        self.assertEqual(stored, 2)
        self.assertEqual(len(self.store.metric_history("cam-1", hours=24)), 2)
        self.assertEqual(len(self.store.metric_history("cam-1", hours=1)), 1)

    def test_heartbeat_without_metrics_records_nothing(self):
        self.store.heartbeat("cam-1", "10.0.0.2", json.dumps({"metrics": {"cpu_temperature_c": "hot"}}))
        self.store.heartbeat("cam-1", "10.0.0.2", "{}")
        self.assertEqual(self.store.metric_history("cam-1"), [])

    def test_sd_card_and_network_readings_are_kept(self):
        beat(self.store, "cam-1", datetime.now(timezone.utc) - timedelta(minutes=2),
             disk_used_percent=14.3, network_tx_mbps=5.8, network_rx_mbps=0.12)
        sample = self.store.metric_history("cam-1")[0]
        self.assertEqual((sample["disk_used_percent"], sample["network_tx_mbps"], sample["network_rx_mbps"]), (14.3, 5.8, 0.12))

    def test_older_metric_table_gains_new_columns(self):
        import sqlite3, tempfile, os
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "old.db")
            old = sqlite3.connect(path)
            old.execute("CREATE TABLE device_metrics (device_id TEXT NOT NULL, recorded_at TEXT NOT NULL, "
                        "cpu_temperature_c REAL, memory_used_percent REAL)")
            old.commit(); old.close()
            store = Store(path)
            columns = {row[1] for row in store.db.execute("PRAGMA table_info(device_metrics)")}
            store.close()
        self.assertTrue({"disk_used_percent", "network_tx_mbps", "network_rx_mbps"} <= columns)

    def test_samples_removed_with_device(self):
        beat(self.store, "cam-1", datetime.now(timezone.utc))
        self.store.delete_device("cam-1")
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM device_metrics").fetchone()[0], 0)


class MetricHistoryApiTests(unittest.TestCase):
    def setUp(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.store = Store(":memory:")
        self.httpd.store.register({"id": "cam-1", "kind": "camera", "name": "cam-1"})
        beat(self.httpd.store, "cam-1", datetime.now(timezone.utc) - timedelta(minutes=5), temperature=51.5, memory=42.0)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.httpd.store.close()

    def get(self, path):
        connection = HTTPConnection("127.0.0.1", self.httpd.server_port)
        connection.request("GET", path)
        response = connection.getresponse()
        body = json.loads(response.read())
        connection.close()
        return response.status, body

    def test_returns_samples(self):
        status, body = self.get("/api/devices/cam-1/metrics?hours=24")
        self.assertEqual(status, 200)
        self.assertEqual(body["hours"], 24)
        self.assertEqual(body["fields"], ["time", "cpu_temperature_c", "memory_used_percent", "disk_used_percent",
                                          "network_tx_mbps", "network_rx_mbps"])
        stamp, temperature, memory, *_rest = body["points"][0]
        self.assertAlmostEqual(stamp, (datetime.now(timezone.utc) - timedelta(minutes=5)).timestamp(), delta=5)
        self.assertEqual((temperature, memory), (51.5, 42.0))

    def test_dashboard_script_is_served(self):
        connection = HTTPConnection("127.0.0.1", self.httpd.server_port)
        connection.request("GET", "/metric-history.js")
        response = connection.getresponse()
        body = response.read().decode()
        connection.close()
        self.assertEqual(response.status, 200)
        self.assertIn("openMetricHistory", body)

    def test_unknown_device(self):
        status, _ = self.get("/api/devices/missing/metrics")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
