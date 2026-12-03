import unittest

from cctv import diagnostics

CAMERA_START = [
    "2026-12-03T07:36:09-08:00 cam python3[3520]: Starting media pipeline for cctv-cam-01",
    "2026-12-03T07:36:10-08:00 cam python3[3532]: [1:47:17.038780591] [3538]  INFO IPAProxy ipa_proxy.cpp:184 Using tuning file /usr/share/libcamera/ipa/rpi/vc4/imx477.json",
    "2026-12-03T07:36:10-08:00 cam python3[3533]: Progress: (open) Opened Stream",
    "2026-12-03T07:36:10-08:00 cam python3[3533]: Setting pipeline to PLAYING ...",
    "2026-12-03T07:36:10-08:00 cam python3[3532]: Mode selection for 1920:1080:12:P(30)",
    "2026-12-03T07:36:10-08:00 cam python3[3532]:     SRGGB10_CSI2P,1332x990/120.496 - Score: 3652.97",
    "2026-12-03T07:36:10-08:00 cam python3[3532]:     SRGGB8,4056x3040/17.3907 - Score: 29573.3",
    "2026-12-03T07:36:10-08:00 cam python3[3534]: [rtsp @ 0x55799d9a20] method DESCRIBE failed: 404Not Found",
    "2026-12-03T07:36:10-08:00 cam python3[3534]: Error opening input file rtsp://127.0.0.1:8554/cctv-cam-01.",
    "2026-12-03T07:36:11-08:00 cam python3[3533]: Redistribute latency...",
    "2026-12-03T07:36:22-08:00 cam python3[3570]: [rtsp @ 0x558783e610] Timestamps are unset in a packet for stream 0.",
    "2026-12-03T07:36:22-08:00 cam python3[3570]: [vost#0:0/copy @ 0x558789df10] Non-monotonic DTS; previous: 0, current: 0",
]


def healthy_camera(**changes):
    report = {
        "role": "camera",
        "metrics": {"cpu_temperature_c": 30.2, "memory_used_percent": 30.2, "uptime_seconds": 6626,
                    "camera_module_detected": True},
        "storage": [{"path": "/", "used_percent": 14.3}],
        "network": {"media_server": "192.168.10.10", "rtsp_port_8554_reachable": True},
        "media_processes": [{"running": True, "pid": 3530}],
        "services": [{"service": "pi-cctv-agent", "active": True, "state": "active"},
                     {"service": "pi-cctv-relay", "active": True, "state": "active"}],
        "traffic": {"interface": "eth0", "upload_mbps": 5.8, "download_mbps": 0.1},
        "events": diagnostics.log_events(CAMERA_START),
    }
    report.update(changes)
    return report


class DiagnosticsTests(unittest.TestCase):
    def test_start_up_chatter_is_filtered_but_real_messages_stay(self):
        kept = [line for line in CAMERA_START if not diagnostics.is_noise(line)]
        self.assertEqual(len(kept), 3)
        self.assertIn("Starting media pipeline", kept[0])
        self.assertIn("404Not Found", kept[1])

    def test_events_count_starts_and_errors(self):
        events = diagnostics.log_events(CAMERA_START)
        self.assertEqual(events["video_starts"], 1)
        self.assertEqual(events["last_video_start"], "2026-12-03T07:36:09")
        self.assertEqual(events["error_lines"], 2)
        self.assertEqual(events["startup_error_lines"], 2)
        self.assertEqual(events["latest_errors"][0], "Error opening input file rtsp://127.0.0.1:8554/cctv-cam-01.")

    def test_healthy_camera_summary(self):
        summary = diagnostics.summarize(healthy_camera())
        self.assertEqual(summary["status"], "healthy")
        self.assertEqual(summary["headline"], "Healthy · no problems found")
        self.assertIn("Sending about 5.8 Mbit/s of video", summary["notes"])
        self.assertIn("Up 1 h 50 min", summary["notes"])
        self.assertIn("2 error message(s) while the video was starting (usually harmless)", summary["notes"])
        self.assertFalse(any("in the last 60 min" in note for note in summary["notes"]))

    def test_errors_long_after_start_are_reported_separately(self):
        late = CAMERA_START + ["2026-12-03T07:50:00-08:00 cam python3[1]: Unable to upload monitor preview: timed out"]
        summary = diagnostics.summarize(healthy_camera(events=diagnostics.log_events(late)))
        self.assertIn("1 error message(s) in the last 60 min", summary["notes"])

    def test_problems_are_listed_worst_first(self):
        report = healthy_camera(
            services=[{"service": "pi-cctv-relay", "active": False, "state": "failed"}],
            metrics={"cpu_temperature_c": 82.0, "camera_module_detected": False},
            events={**diagnostics.log_events(CAMERA_START * 3), "publisher_restarts": 2},
        )
        summary = diagnostics.summarize(report)
        self.assertEqual(summary["status"], "attention")
        self.assertEqual(summary["headline"], "Service pi-cctv-relay is failed")
        self.assertIn("The camera module is not detected", summary["problems"])
        self.assertIn("Camera stream restarted 2 time(s) in the last 60 min", summary["problems"])
        self.assertIn("Video pipeline started 3 times in the last 60 min", summary["problems"])
        self.assertTrue(any("very hot" in problem for problem in summary["problems"]))

    def test_camera_sending_no_video_needs_attention(self):
        summary = diagnostics.summarize(healthy_camera(traffic={"upload_mbps": 0.01, "download_mbps": 0}))
        self.assertEqual(summary["status"], "attention")
        self.assertIn("Almost no video is leaving the Pi", summary["headline"])

    def test_monitor_lost_feed_needs_attention(self):
        lines = ["2026-12-03T07:40:00-08:00 mon python3[1]: Camera cam-1 offline; showing local slate"] * 2
        report = healthy_camera(role="monitor", events=diagnostics.log_events(lines),
                                metrics={"display_detected": True}, traffic={"download_mbps": 4.2})
        summary = diagnostics.summarize(report)
        self.assertEqual(summary["problems"], ["Lost the camera feed 2 time(s) in the last 60 min"])
        self.assertIn("Receiving about 4.2 Mbit/s", summary["notes"])

    def test_network_traffic_measures_busiest_interface(self):
        samples = iter([
            "h\nh\n  lo: 100 0 0 0 0 0 0 0 100 0\n eth0: 1000 0 0 0 0 0 0 0 2000 0\n",
            "h\nh\n  lo: 900 0 0 0 0 0 0 0 900 0\n eth0: 251000 0 0 0 0 0 0 0 1502000 0\n",
        ])
        traffic = diagnostics.network_traffic(2.0, read=lambda: next(samples), sleep=lambda _s: None)
        self.assertEqual(traffic, {"interface": "eth0", "upload_mbps": 6.0, "download_mbps": 1.0, "sample_seconds": 2.0})


class HeartbeatMetricTests(unittest.TestCase):
    def test_network_rate_comes_from_the_change_since_the_last_heartbeat(self):
        from cctv import runtime
        runtime._network_sample.clear()
        samples = iter([
            "h\nh\n eth0: 1000 0 0 0 0 0 0 0 2000 0\n wlan0: 0 0 0 0 0 0 0 0 0 0\n",
            "h\nh\n eth0: 1001000 0 0 0 0 0 0 0 2002000 0\n wlan0: 0 0 0 0 0 0 0 0 0 0\n",
            "h\nh\n eth0: 1002000 0 0 0 0 0 0 0 2003000 0\n wlan0: 0 0 0 0 0 0 0 0 0 0\n",
        ])
        times = iter([100.0, 105.0, 105.5])
        clock, read = (lambda: next(times)), (lambda: next(samples))
        self.assertEqual(runtime.network_rate_metrics(clock, read), {})
        self.assertEqual(runtime.network_rate_metrics(clock, read), {"network_tx_mbps": 3.2, "network_rx_mbps": 1.6})
        self.assertEqual(runtime.network_rate_metrics(clock, read), {})  # half a second later: too soon
        runtime._network_sample.clear()

    def test_heartbeat_metrics_include_sd_card_use(self):
        from cctv import runtime
        self.assertIn("disk_used_percent", runtime.system_metrics())


if __name__ == "__main__":
    unittest.main()
