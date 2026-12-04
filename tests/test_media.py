import unittest

from cctv.media import CameraMedia, MonitorMedia, idle_monitor_pipeline, quad_pipeline


class MediaTests(unittest.TestCase):
    def test_camera_pipeline_uses_native_hardware_encoder_and_rtsp_publish(self):
        command = CameraMedia("rtsp://media:8554/cam-1").pipeline()
        self.assertIn("rpicam-vid -n -t 0 --inline --codec h264 -o -", command)
        self.assertIn("fdsrc fd=0 do-timestamp=true ! h264parse", command)
        self.assertIn("latency=0", command)
        self.assertIn("rtspclientsink", command)
        self.assertIn("h264parse config-interval=1 ! rtspclientsink", command)
        self.assertNotIn("rtph264pay", command)
        self.assertNotIn("v4l2h264enc", command)

    def test_camera_controls_are_applied_to_rpicam_encoder(self):
        command = CameraMedia(
            "rtsp://media:8554/cam-1", sharpness=0.5, exposure_mode="manual",
            shutter_us=8000, gain=2.5, exposure_profile="sport",
            white_balance="daylight", keyframe_interval=45, h264_profile="high",
        ).pipeline()
        for option in (
            "--sharpness 0.5", "--shutter 8000", "--gain 2.5", "--exposure sport",
            "--awb daylight", "--intra 45", "--profile high",
        ):
            self.assertIn(option, command)

    def test_automatic_exposure_does_not_force_manual_shutter_or_gain(self):
        command = CameraMedia("rtsp://media:8554/cam-1", exposure_mode="auto").pipeline()
        self.assertNotIn("--shutter", command)
        self.assertNotIn("--gain", command)

    def test_camera_timestamp_is_burned_before_encoding_when_enabled(self):
        command = CameraMedia("rtsp://media:8554/cam-1", burn_timestamp=True).pipeline()
        self.assertIn("--codec yuv420", command)
        self.assertIn("drawtext=", command)
        self.assertIn("%{localtime\\:%T}", command)
        self.assertIn("fontsize=24", command)
        self.assertIn("libx264", command)
        self.assertIn("-b:v 6000000", command)
        self.assertNotIn("drawtext=", CameraMedia("rtsp://media:8554/cam-1").pipeline())

    def test_monitor_pipeline_uses_hardware_decode(self):
        command = MonitorMedia("rtsp://media:8554/cam-1").pipeline()
        self.assertIn("v4l2h264dec", command)
        self.assertIn("drop-on-latency=true", command)
        self.assertIn("protocols=tcp latency=50", command)
        self.assertIn('textoverlay name=cctv_stats text="" silent=true', command)
        self.assertIn("input-selector name=cctv_selector_0", command)
        self.assertIn("cctv_selector_0.sink_0", command)
        self.assertIn("cctv_selector_0.sink_1", command)
        self.assertIn("cctv_splash_selector", command)
        self.assertIn("rsg-monitor-splash.png", command)
        self.assertIn("pngdec", command)
        self.assertIn("video/x-raw,format=I420,width=1920,height=1080,pixel-aspect-ratio=1/1,framerate=5/1", command)
        self.assertIn("identity name=cctv_live_0", command)
        self.assertIn("Camera offline", command)
        # GStreamer's parser keeps shell single quotes as text; values use its double quotes.
        self.assertNotIn("'", command.split("text=", 1)[1].split("font-desc", 1)[0])
        self.assertIn("cam-1", command)

    def test_startup_logo_matches_standby_video_format(self):
        # A format change at the logo hand-over makes kmssink blank the screen.
        from cctv.media import MonitorMedia, idle_monitor_pipeline, quad_pipeline, STANDBY_CAPS
        single = MonitorMedia("rtsp://server/cam", width=1280, height=720).pipeline()
        caps = STANDBY_CAPS.format(width=1280, height=720)
        self.assertIn(f"imagefreeze is-live=true ! {caps} ! queue max-size-buffers=2 leaky=downstream ! cctv_splash_selector.sink_1", single)
        self.assertIn(f"{caps} ! cctv_saver_0.sink_0", single)
        self.assertIn(f"pattern=black ! {caps} ! cctv_saver_0.sink_1", single)
        idle = idle_monitor_pipeline(width=1280, height=720)
        self.assertIn(f"pattern=black ! {caps} !", idle)
        self.assertIn(f"{caps} ! queue max-size-buffers=2 leaky=downstream ! cctv_splash_selector.sink_1", idle)
        quad = quad_pipeline(["rtsp://server/a"], 1920, 1080)
        self.assertIn("compositor name=compositor", quad)
        # The startup logo and the 2x2 output share one format, frame rate included,
        # so the display is not renegotiated when the logo hands over.
        output = "video/x-raw,format=I420,width=1920,height=1080,pixel-aspect-ratio=1/1,framerate=30/1"
        self.assertIn(f"! {output} ! textoverlay name=cctv_stats", quad)
        self.assertIn(f"imagefreeze is-live=true ! {output} ! queue max-size-buffers=2 leaky=downstream ! cctv_splash_selector.sink_1", quad)

    def test_offline_slate_shows_status_under_rsg_logo(self):
        command = MonitorMedia("rtsp://media:8554/cam-1", width=1280, height=720).pipeline()
        slate = command[command.index("input-selector name=cctv_saver_0"):command.index("cctv_saver_0.sink_1")]
        self.assertIn("rsg-monitor-splash.png ! pngdec", slate)
        self.assertIn("video/x-raw,format=I420,width=1280,height=720,pixel-aspect-ratio=1/1,framerate=5/1 ! cctv_saver_0.sink_0", slate)
        self.assertIn("textoverlay name=cctv_offline_0", slate)
        self.assertIn("halignment=position valignment=position xpos=0.5 ypos=0.8", slate)
        self.assertIn("draw-outline=false", slate)
        self.assertIn("! cctv_selector_0.sink_0", slate)
        # 2x2 slates run at the 2x2 rate so the compositor never waits on a
        # 5 fps tile; the logo is scaled once, before imagefreeze repeats it.
        quad = quad_pipeline(["rtsp://media:8554/cam-1"])
        tile = "video/x-raw,format=I420,width=960,height=540,pixel-aspect-ratio=1/1"
        self.assertIn(f"videoconvert ! {tile} ! imagefreeze is-live=true ! {tile},framerate=30/1 ! cctv_saver_0.sink_0", quad)
        self.assertIn(f"pattern=black ! {tile},framerate=30/1 ! cctv_saver_0.sink_1", quad)
        self.assertIn("v4l2h264dec ! video/x-raw,format=(string){I420,NV12} ! videoconvert", quad)
        self.assertIn("compositor name=compositor ignore-inactive-pads=true min-upstream-latency=100000000 ", quad)
        # The basic pipeline the agent falls back to keeps the 5 fps slates.
        basic = quad_pipeline(["rtsp://media:8554/cam-1"], basic=True)
        self.assertIn(f"{tile},framerate=5/1 ! cctv_saver_0.sink_0", basic)
        self.assertIn(f"pattern=black ! {tile},framerate=5/1 ! cctv_saver_0.sink_1", basic)
        self.assertIn("v4l2h264dec ! videoconvert", basic)

    def test_idle_monitor_has_neutral_slate_and_preview(self):
        command = idle_monitor_pipeline(preview_id="monitor-1", connector_id="42", width=1024, height=768)
        self.assertIn("No camera assigned", command)
        self.assertIn("connector-id=42", command)
        self.assertIn("pi-cctv-monitor-preview-monitor-1", command)
        self.assertIn("location=/dev/shm/pi-cctv-monitor-preview-", command)
        self.assertIn("video/x-raw,format=I420,width=1024,height=768,pixel-aspect-ratio=1/1,framerate=5/1", command)

    def test_monitor_fits_video_to_detected_display_aspect(self):
        command = MonitorMedia("rtsp://media:8554/cam-1", width=800, height=480).pipeline()
        self.assertIn("videoscale add-borders=true ! video/x-raw,width=800,height=480", command)

    def test_monitor_fill_crops_to_detected_display_aspect(self):
        command = MonitorMedia("rtsp://media:8554/cam-1", width=1024, height=768, scale_mode="fill").pipeline()
        self.assertIn("aspectratiocrop aspect-ratio=1024/768", command)
        self.assertIn("videoscale add-borders=false", command)

    def test_quad_requires_at_most_four_streams(self):
        command = quad_pipeline(["rtsp://media:8554/cam-1", "rtsp://media:8554/cam-2"])
        self.assertIn("sink_0::xpos=0 sink_0::ypos=0", command)
        self.assertIn("sink_1::xpos=960 sink_1::ypos=0", command)
        for index in range(2):
            self.assertIn(f"input-selector name=cctv_selector_{index}", command)
            self.assertIn(f"textoverlay name=cctv_offline_{index}", command)
            self.assertIn(f"identity name=cctv_live_{index}", command)
            self.assertIn(f"rtspsrc name=cctv_source_{index}", command)
        with self.assertRaises(ValueError):
            quad_pipeline([])
        with self.assertRaises(ValueError):
            quad_pipeline(["rtsp://x"] * 5)

    def test_quad_keeps_a_camera_in_its_chosen_tile(self):
        # Camera in tile 4 only: tiles 1-3 are empty, and the camera branch is number 3.
        command = quad_pipeline([None, None, None, "rtsp://media:8554/cam-4"], width=1280, height=720,
                                camera_names=["", "", "", "Saw"])
        self.assertEqual(command.count("rtspsrc "), 1)
        self.assertIn("rtspsrc name=cctv_source_3", command)
        self.assertIn("input-selector name=cctv_selector_3 sync-streams=false ! compositor.sink_3", command)
        self.assertNotIn("cctv_selector_0", command)
        self.assertEqual(command.count('text="No camera assigned"'), 3)
        # Empty tiles run at the 2x2's rate so the camera tiles beside them stay smooth.
        self.assertEqual(command.count('pixel-aspect-ratio=1/1,framerate=30/1 ! textoverlay text="No camera assigned"'), 3)
        self.assertIn("! compositor.sink_0", command)
        self.assertIn('"Saw — Camera offline"', command)
        with self.assertRaises(ValueError):
            quad_pipeline([None, None])

    def test_quad_decodes_a_camera_once_for_all_its_tiles(self):
        # A Pi 4 cannot decode the same 1080p camera three times over.
        command = quad_pipeline(["rtsp://m/a", "rtsp://m/b", "rtsp://m/a", "rtsp://m/a"], 1280, 720)
        self.assertEqual(command.count("rtspsrc "), 2)
        self.assertEqual(command.count("v4l2h264dec"), 2)
        for tile in (0, 2, 3):
            self.assertIn(f"cctv_fan_0. ! queue name=cctv_tile_{tile}_from_0 ", command)
        self.assertIn("cctv_fan_1. ! queue name=cctv_tile_1_from_1 ", command)

    def test_quad_layout_uses_detected_output_dimensions(self):
        command = quad_pipeline(["rtsp://media:8554/cam-1", "rtsp://media:8554/cam-2"], width=1280, height=720)
        self.assertIn("sink_1::xpos=640 sink_1::ypos=0", command)
        self.assertIn("video/x-raw,format=I420,width=1280,height=720,pixel-aspect-ratio=1/1,framerate=30/1 ! textoverlay name=cctv_stats", command)
        self.assertIn("video/x-raw,width=640,height=360,pixel-aspect-ratio=1/1 ! tee name=cctv_fan_0", command)
        self.assertIn("cctv_fan_0. ! queue name=cctv_tile_0_from_0 max-size-buffers=2 leaky=downstream ! identity name=cctv_live_0", command)
        self.assertIn("sink_3::xpos=640 sink_3::ypos=360", command)
        self.assertEqual(command.count('text="No camera assigned"'), 2)

    def test_quad_fill_crops_each_camera_to_its_tile(self):
        command = quad_pipeline(["rtsp://media:8554/cam-1", "rtsp://media:8554/cam-2"],
                                width=1024, height=768, scale_mode="fill")
        self.assertEqual(command.count("aspectratiocrop aspect-ratio=512/384 ! videoscale add-borders=false"), 2)
        fit = quad_pipeline(["rtsp://media:8554/cam-1"], width=1024, height=768)
        self.assertNotIn("aspectratiocrop", fit)
        self.assertIn("tee name=monitor_out", command)
        self.assertIn('textoverlay name=cctv_stats text="" silent=true', command)
        self.assertIn("monitor_out. ! queue max-size-buffers=2 leaky=downstream ! kmssink", command)


class GstStringTests(unittest.TestCase):
    def test_quotes_values_for_the_gstreamer_parser(self):
        from cctv.media import gst_string
        self.assertEqual(gst_string("trimmer-outfeed-camera — Camera offline"), '"trimmer-outfeed-camera — Camera offline"')
        self.assertEqual(gst_string('say "hi" \\ bye'), '"say \\"hi\\" \\\\ bye"')


if __name__ == "__main__":
    unittest.main()
