import unittest

from cctv import __agent_version__
from cctv.virtual_cameras import TILE_SCRIPT, heartbeat_payload, publisher_command, relay_config_text


class VirtualCameraTests(unittest.TestCase):
    def test_relay_uses_the_camera_config_with_this_checkouts_tile_script(self):
        text = relay_config_text(8555)
        self.assertIn(f"runOnDemand: /bin/sh {TILE_SCRIPT}", text)
        self.assertIn("rtspAddress: :8555", text)
        self.assertNotIn("/opt/pi-cctv", text)

    def test_test_picture_is_labelled_and_encoded_like_a_camera(self):
        command = publisher_command("virtual-cam-1", "Virtual Cam 1", 0)
        self.assertEqual(command[:2], ["gst-launch-1.0", "-e"])
        self.assertIn("text=Virtual Cam 1", command)
        self.assertIn("video/x-raw,width=1920,height=1080,framerate=30/1", command)
        self.assertIn("key-int-max=30", command)
        self.assertIn("location=rtsp://127.0.0.1:8554/virtual-cam-1", command)
        self.assertNotEqual(publisher_command("a", "a", 0)[4], publisher_command("b", "b", 1)[4])

    def test_check_in_reports_a_current_camera_with_a_tile_stream(self):
        payload = heartbeat_payload()
        self.assertEqual(payload["agent_version"], __agent_version__)
        self.assertTrue(payload["direct_rtsp_ready"])
        self.assertTrue(payload["tile_stream_ready"])
        self.assertTrue(payload["virtual"])


if __name__ == "__main__":
    unittest.main()
