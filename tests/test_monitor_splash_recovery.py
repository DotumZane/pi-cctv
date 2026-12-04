import tempfile
from datetime import datetime, timedelta, timezone
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cctv.monitor_player import MonitorPlayer, _bounce, display_name, slate_markup


class SplashRecoveryTests(unittest.TestCase):
    def test_broken_rtsp_link_rebuilds_player_once(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.Gst = Mock()
        player.GLib = Mock()
        player.loop = Mock()
        player.reconnect_seconds = 5
        player.rebuild_scheduled = False
        source = Mock()
        player.cameras = {0: {"source": source, "restarting": True}}
        message = Mock()
        message.type = player.Gst.MessageType.ERROR
        message.src = source
        message.parse_error.return_value = ("stream failed", "streaming stopped, reason not-linked (-1)")
        player._on_bus_message(None, message)
        player._on_bus_message(None, message)
        player.GLib.timeout_add.assert_called_once_with(5000, player._rebuild_player)
        self.assertFalse(player._rebuild_player())
        player.loop.quit.assert_called_once()

    def test_reconnected_camera_pad_is_reattached_without_restarting_player(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.Gst = Mock()
        depay_sink = Mock()
        depay_sink.is_linked.return_value = False
        depay = Mock()
        depay.get_static_pad.return_value = depay_sink
        player.cameras = {0: {"depay": depay, "heading": "Camera"}}
        pad = Mock()
        pad.get_current_caps.return_value.get_size.return_value = 1
        structure = pad.get_current_caps.return_value.get_structure.return_value
        structure.get_name.return_value = "application/x-rtp"
        structure.get_string.return_value = "video"
        pad.is_linked.return_value = False
        pad.link.return_value = player.Gst.PadLinkReturn.OK
        player._on_rtp_pad(None, pad, 0)
        pad.link.assert_called_once_with(depay_sink)

        # The first pad is linked by the pipeline itself; leave it alone.
        pad.reset_mock()
        pad.is_linked.return_value = True
        player._on_rtp_pad(None, pad, 0)
        pad.link.assert_not_called()

    def test_clean_camera_stream_end_reconnects_instead_of_quitting(self):
        # A camera restarting after a settings change ends its stream cleanly.
        # That end must not reach the display, or the whole player exits and
        # the screen goes black before the logo and picture come back.
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.Gst = Mock()
        player.GLib = Mock()
        player.lock = threading.Lock()
        player._restart_source = Mock()
        player.cameras = {0: {"heading": "Saw", "restarting": False, "last_frame": 5.0}}
        info = Mock()
        info.get_event.return_value.type = player.Gst.EventType.EOS
        self.assertEqual(player._on_camera_event(None, info, 0), player.Gst.PadProbeReturn.DROP)
        player.GLib.idle_add.assert_called_once_with(player._on_camera_ended, 0)
        self.assertFalse(player._on_camera_ended(0))
        player._restart_source.assert_called_once_with(0)
        self.assertIsNone(player.cameras[0]["last_frame"])

        other = Mock()
        other.get_event.return_value.type = player.Gst.EventType.CAPS
        self.assertEqual(player._on_camera_event(None, other, 0), player.Gst.PadProbeReturn.OK)

    def test_tile_stream_that_never_starts_falls_back_to_the_full_stream(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        source = Mock()
        source.get_property.return_value = "rtsp://192.0.2.1:8554/cam-1/tile"
        camera = {"source": source, "heading": "Saw", "retry_count": 2}
        player._fall_back_from_tile_stream(camera)
        source.set_property.assert_not_called()
        camera["retry_count"] = 3
        player._fall_back_from_tile_stream(camera)
        source.set_property.assert_called_once_with("location", "rtsp://192.0.2.1:8554/cam-1")
        self.assertEqual(camera["retry_count"], 0)
        # A tile stream that worked but keeps failing (the camera Pi's copy
        # stalling) is replaced too, after the same number of failed retries.
        source.reset_mock()
        camera.update(retry_count=2, source_delivered=True)
        player._fall_back_from_tile_stream(camera)
        source.set_property.assert_not_called()
        camera["retry_count"] = 3
        player._fall_back_from_tile_stream(camera)
        source.set_property.assert_called_once_with("location", "rtsp://192.0.2.1:8554/cam-1")

    def test_tile_without_video_switches_to_the_fallback_camera_and_back(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.GLib = Mock()
        player.started_at = 0.0
        player.slate_splash = False
        player._restart_source = Mock()
        camera = {"heading": "Saw", "showing_live": False, "restarting": True, "offline_since": 100.0,
                  "main_location": "rtsp://192.0.2.1:8554/saw/tile",
                  "fallback_location": "rtsp://192.0.2.9:8554/backup", "on_fallback": False}
        player.cameras = {0: camera}
        player._maybe_use_fallback(0, 104.0)
        player._restart_source.assert_not_called()
        # Mid-reconnect is normal for a dead camera; the switch still happens.
        player._maybe_use_fallback(0, 105.0)
        self.assertTrue(camera["on_fallback"])
        self.assertEqual(camera["next_location"], "rtsp://192.0.2.9:8554/backup")
        player._restart_source.assert_called_once_with(0)
        player._maybe_use_fallback(0, 200.0)
        player._restart_source.assert_called_once()

        self.assertFalse(player._return_to_main(0))
        self.assertFalse(camera["on_fallback"])
        # Back to the camera's full stream at once; its tile copy is still starting.
        self.assertEqual(camera["next_location"], "rtsp://192.0.2.1:8554/saw")
        self.assertEqual(camera["tile_location"], "rtsp://192.0.2.1:8554/saw/tile")

    def test_tile_already_on_the_fallback_camera_has_no_fallback(self):
        from cctv.monitor_player import _stream_base
        self.assertEqual(_stream_base("rtsp://h:8554/cam/tile"), "rtsp://h:8554/cam")
        self.assertEqual(_stream_base("rtsp://h:8554/cam"), "rtsp://h:8554/cam")

    def test_not_linked_error_retries_source_before_rebuilding(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.Gst = Mock()
        player.GLib = Mock()
        player.loop = Mock()
        player.reconnect_seconds = 5
        player.rebuild_scheduled = False
        player._restart_source = Mock()
        source = Mock()
        player.cameras = {0: {"source": source, "restarting": False, "depay": Mock(), "not_linked_errors": 0}}
        message = Mock()
        message.type = player.Gst.MessageType.ERROR
        message.src = source
        message.parse_error.return_value = ("stream failed", "streaming stopped, reason not-linked (-1)")
        for _ in range(3):
            player._on_bus_message(None, message)
        self.assertEqual(player._restart_source.call_count, 3)
        player.GLib.timeout_add.assert_not_called()
        player._on_bus_message(None, message)
        player.GLib.timeout_add.assert_called_once_with(5000, player._rebuild_player)

    def test_offline_slate_reads_plainly_and_escapes_the_name(self):
        now = datetime(2026, 12, 3, 12, 9, tzinfo=timezone.utc)
        markup = slate_markup("Saw & <Edger>", now - timedelta(minutes=5), now)
        self.assertIn(">Saw &amp; &lt;Edger&gt;</span>", markup)
        self.assertIn("Last video 12:04 PM · 5 min ago", markup)
        self.assertNotIn("'", markup.split("</span>")[0].rsplit(">", 1)[1])
        self.assertIn("Last video Dec 1, 9:30 AM · 2 days ago",
                      slate_markup("Cam", datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc), now))
        self.assertIn("2 h 15 min ago", slate_markup("Cam", now - timedelta(hours=2, minutes=15), now))
        self.assertIn("No video received yet", slate_markup("Cam", None, now))

    def test_slate_name_is_tidied_for_display(self):
        self.assertEqual(display_name("trimmer-outfeed-camera"), "Trimmer Outfeed Camera")
        self.assertEqual(display_name("edger_infeed--cam2"), "Edger Infeed Cam2")
        self.assertEqual(display_name("Saw CAM-02 NVR"), "Saw CAM 02 NVR")
        self.assertEqual(display_name("---"), "---")
        now = datetime(2026, 12, 3, 12, 9, tzinfo=timezone.utc)
        self.assertIn(">Trimmer Outfeed Camera</span>", slate_markup("trimmer-outfeed-camera", None, now))

    def _saver_player(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.lock = threading.Lock()
        player.slate_splash = False
        player.started_at = 0.0
        saver, offline, selector = Mock(), Mock(), Mock()
        offline.get_property.side_effect = TypeError("no such property")
        player.cameras = {0: {"last_frame": None, "last_received": None, "selector": selector, "offline": offline,
                              "showing_live": False, "restarting": False, "heading": "trimmer-outfeed-camera",
                              "last_slate_text": None, "saver": saver, "saver_on": False,
                              "offline_since": 0.0, "drift": None}}
        return player, saver, offline, selector

    def test_long_outage_switches_to_dark_drifting_screen_then_back(self):
        player, saver, offline, selector = self._saver_player()
        with patch("cctv.monitor_player.time.monotonic", return_value=599.0):
            player._show_offline(0)
        saver.set_property.assert_not_called()
        self.assertIn("#1f2a24", offline.set_property.call_args.args[1])
        with patch("cctv.monitor_player.time.monotonic", return_value=600.0):
            player._show_offline(0)
        saver.set_property.assert_called_with("active-pad", saver.get_static_pad.return_value)
        saver.get_static_pad.assert_called_with("sink_1")
        self.assertIn("#8c948f", offline.set_property.call_args.args[1])
        x, y = player.cameras[0]["drift"][:2]
        with patch("cctv.monitor_player.time.monotonic", return_value=601.0):
            self.assertTrue(player._drift_slates())
        moved = {call.args[0]: call.args[1] for call in offline.set_property.call_args_list[-2:]}
        self.assertAlmostEqual(abs(moved["xpos"] - x), 0.010, places=6)
        self.assertAlmostEqual(abs(moved["ypos"] - y), 0.014, places=6)

        player.cameras[0]["last_frame"] = 700.0
        with patch("cctv.monitor_player.time.monotonic", return_value=700.5):
            player._show_live(0)
        saver.get_static_pad.assert_called_with("sink_0")
        offline.set_property.assert_any_call("xpos", 0.5)
        offline.set_property.assert_any_call("ypos", 0.8)
        self.assertFalse(player.cameras[0]["saver_on"])

    def test_outage_timer_restarts_when_live_video_drops(self):
        player, saver, _, _ = self._saver_player()
        player.cameras[0]["showing_live"] = True
        with patch("cctv.monitor_player.time.monotonic", return_value=5000.0):
            player._show_offline(0)
        self.assertEqual(player.cameras[0]["offline_since"], 5000.0)
        saver.set_property.assert_not_called()

    def test_slate_drawing_error_cannot_freeze_the_monitor(self):
        # Pi OS 0.1.78-0.1.80: setting the slate text raised, the camera check
        # timer died, and the monitor stayed on the last camera frame.
        player, _, offline, selector = self._saver_player()
        player.cameras[0].update({"showing_live": True, "last_frame": 1.0, "last_retry_at": 0.0, "retry_count": 0})
        offline.set_property.side_effect = TypeError("object of type `GstTextOverlay' does not have property `markup'")
        player._restart_source = Mock(side_effect=RuntimeError("boom"))
        with patch("cctv.monitor_player.time.monotonic", return_value=20.0), patch("builtins.print"):
            self.assertTrue(player._check_cameras())
            self.assertTrue(player._check_cameras())
        selector.set_property.assert_called_once_with("active-pad", selector.get_static_pad.return_value)
        selector.get_static_pad.assert_called_with("sink_0")
        self.assertFalse(player.cameras[0]["showing_live"])

    def test_drifting_text_bounces_off_edges(self):
        self.assertEqual(_bounce(0.5, 0.01, 0.2), (0.5, 0.01))
        position, velocity = _bounce(0.85, 0.01, 0.2)
        self.assertAlmostEqual(position, 0.75)
        self.assertLess(velocity, 0)
        position, velocity = _bounce(0.15, -0.01, 0.2)
        self.assertAlmostEqual(position, 0.25)
        self.assertGreater(velocity, 0)
        self.assertEqual(_bounce(0.3, 0.01, 0.6), (0.5, 0.01))

    def test_stale_queued_frame_does_not_restore_live_display(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.lock = threading.Lock()
        selector = Mock()
        player.cameras = {0: {"last_frame": 10.0, "selector": selector, "showing_live": False, "restarting": False, "heading": "Camera"}}
        with patch("cctv.monitor_player.time.monotonic", return_value=20.0):
            player._show_live(0)
        selector.set_property.assert_not_called()
        self.assertFalse(player.cameras[0]["showing_live"])

    def test_source_retries_quickly_then_backs_off(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.Gst = Mock()
        player.GLib = Mock()
        player.reconnect_seconds = 5
        player._show_offline = Mock()
        source = Mock()
        player._stop_source = lambda camera, then: (camera["source"].set_state(None), then())
        player.cameras = {0: {"source": source, "heading": "Camera", "retry_count": 0}}
        for _ in range(7):
            player._restart_source(0)
        delays = [call.args[0] for call in player.GLib.timeout_add.call_args_list]
        self.assertEqual(delays, [250, 500, 1000, 2000, 4000, 5000, 5000])
        self.assertEqual(source.set_state.call_count, 7)

    def test_stopping_a_stream_never_blocks_the_main_loop(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.Gst = Mock()
        player.GLib = Mock()
        release = threading.Event()
        source = Mock()
        source.set_state.side_effect = lambda _state: release.wait(5)
        camera = {"source": source, "heading": "Saw"}
        then = Mock()
        player._stop_source(camera, then)  # returns although set_state is still blocked
        wait = player.GLib.timeout_add.call_args.args[1]
        self.assertTrue(wait())
        then.assert_not_called()
        player._stop_source(camera, then)  # a second stop while one runs is ignored
        self.assertEqual(player.GLib.timeout_add.call_count, 1)
        release.set()
        for _ in range(100):
            if not wait():
                break
            threading.Event().wait(0.01)
        then.assert_called_once()
        self.assertFalse(camera["stopping"])

    def test_wedged_stream_stop_restarts_the_player(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.Gst = Mock()
        player.GLib = Mock()
        release = threading.Event()
        source = Mock()
        source.set_state.side_effect = lambda _state: release.wait(5)
        player._stop_source({"source": source, "heading": "Saw"}, Mock())
        wait = player.GLib.timeout_add.call_args.args[1]
        try:
            with patch("cctv.monitor_player.time.monotonic", return_value=1e12), \
                    patch("cctv.monitor_player.os._exit", side_effect=SystemExit) as exit_:
                with self.assertRaises(SystemExit):
                    wait()
            exit_.assert_called_once_with(3)
        finally:
            release.set()

    def test_slow_camera_that_is_still_published_does_not_fall_back(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.GLib = Mock()
        player.started_at = 0.0
        player.slate_splash = False
        player._restart_source = Mock()
        camera = {"heading": "Saw", "showing_live": False, "restarting": False, "offline_since": 100.0,
                  "main_location": "rtsp://192.0.2.1:8554/saw", "main_published": True,
                  "fallback_location": "rtsp://192.0.2.9:8554/backup", "on_fallback": False}
        player.cameras = {0: camera}
        player._maybe_use_fallback(0, 120.0)
        self.assertFalse(camera["on_fallback"])
        player._maybe_use_fallback(0, 131.0)
        self.assertTrue(camera["on_fallback"])

    def test_stable_video_resets_retry_backoff(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.lock = threading.Lock()
        player._show_offline = Mock()
        player._restart_source = Mock()
        player.cameras = {0: {"last_frame": 20.0, "healthy_since": 9.0, "retry_count": 4, "last_retry_at": 0, "restarting": False}}
        with patch("cctv.monitor_player.time.monotonic", return_value=21.0):
            player._check_cameras()
        self.assertEqual(player.cameras[0]["retry_count"], 0)
        player._restart_source.assert_not_called()

    def test_single_camera_logo_holds_text_and_live_video_without_switching(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.lock = threading.Lock()
        player.slate_splash = True
        player.splash_until = 14.0
        selector, offline = Mock(), Mock()
        player.cameras = {0: {"last_frame": 13.0, "last_received": None, "selector": selector, "offline": offline,
                              "showing_live": False, "restarting": False, "heading": "Camera",
                              "last_slate_text": None}}
        with patch("cctv.monitor_player.time.monotonic", return_value=13.5):
            player._show_offline(0)
            player._show_live(0)
        offline.set_property.assert_not_called()
        selector.set_property.assert_not_called()
        player.cameras[0]["last_frame"] = 14.5
        with patch("cctv.monitor_player.time.monotonic", return_value=15.0):
            player._show_live(0)
        self.assertTrue(player.cameras[0]["showing_live"])
        player.cameras[0]["showing_live"] = False
        with patch("cctv.monitor_player.time.monotonic", return_value=15.0):
            player._show_offline(0)
        self.assertEqual(offline.set_property.call_args.args[0], "text")
        self.assertIn("Camera offline — reconnecting", offline.set_property.call_args.args[1])

    def test_stalled_output_restarts_without_splash(self):
        with tempfile.TemporaryDirectory() as directory:
            player = MonitorPlayer.__new__(MonitorPlayer)
            player.splash_switched_at = 10.0
            player.last_video_buffer_at = 9.0
            player.lock = threading.Lock()
            player.loop = Mock()
            player.splash_fallback_file = Path(directory) / "fallback"
            with patch("cctv.monitor_player.time.monotonic", return_value=21.0):
                self.assertFalse(player._check_splash_output())
            self.assertTrue(player.splash_fallback_file.exists())
            player.loop.quit.assert_called_once()

    def test_recent_output_does_not_restart(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.splash_switched_at = 10.0
        player.last_video_buffer_at = 20.0
        player.lock = threading.Lock()
        player.loop = Mock()
        with patch("cctv.monitor_player.time.monotonic", return_value=21.0):
            self.assertFalse(player._check_splash_output())
        player.loop.quit.assert_not_called()

    def _gst_states(self):
        gst = Mock()
        gst.State.PLAYING, gst.State.PAUSED, gst.State.VOID_PENDING = "playing", "paused", "void"
        gst.StateChangeReturn.FAILURE, gst.StateChangeReturn.SUCCESS = "failure", "success"
        gst.MessageType.STATE_CHANGED, gst.MessageType.ERROR = "state-changed", "error"
        gst.CLOCK_TIME_NONE = -1
        return gst

    def test_cameras_start_only_after_the_display_is_playing(self):
        # A camera error during the display's start cancelled it and froze the
        # screen on its first slate frame, so cameras wait until it plays.
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.Gst = self._gst_states()
        player.pipeline = Mock()
        player.pipeline.get_base_time.return_value = 1234
        source = Mock()
        player.cameras = {0: {"source": source, "owner": 0, "restarting": False},
                          1: {"source": source, "owner": 0, "restarting": False}}
        message = Mock(type="state-changed", src=player.pipeline)
        message.parse_state_changed.return_value = ("paused", "playing", "void")
        player._on_bus_message(None, message)
        player._on_bus_message(None, message)
        source.set_base_time.assert_called_once_with(1234)
        source.set_state.assert_called_once_with("playing")

    def test_paused_display_is_started_again_then_player_restarts(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.Gst = self._gst_states()
        player.pipeline = Mock()
        player.pipeline.get_state.return_value = ("failure", "paused", "void")
        player.loop = Mock()
        player.cameras = {}
        player._check_output(100.0)
        player._check_output(103.0)
        player.pipeline.set_state.assert_called_once_with("playing")
        player.loop.quit.assert_not_called()
        player._check_output(116.0)
        player.loop.quit.assert_called_once()
        player.pipeline.get_state.return_value = ("success", "playing", "void")
        player._check_output(117.0)
        self.assertIsNone(player.not_playing_since)

    def test_frozen_main_loop_exits_so_the_agent_restarts_the_player(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.alive_at = 0.0
        with patch("cctv.monitor_player.time.sleep"), \
                patch("cctv.monitor_player.time.monotonic", return_value=25.0), \
                patch("cctv.monitor_player.os._exit", side_effect=SystemExit) as exit_:
            with self.assertRaises(SystemExit):
                player._watch_main_loop()
        exit_.assert_called_once_with(3)

    def test_camera_delay_comes_from_the_relay_sender_time(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.ntp_caps = object()
        buffer = Mock()
        sent = 1_800_000_000.0  # unix seconds
        buffer.get_reference_timestamp_meta.return_value = Mock(timestamp=int((sent + 2208988800) * 1e9))
        with patch("cctv.monitor_player.time.time", return_value=sent + 0.18):
            self.assertAlmostEqual(player._camera_delay(buffer), 0.18, places=3)
        # Clocks out of step (a negative or huge delay) show nothing.
        with patch("cctv.monitor_player.time.time", return_value=sent - 1):
            self.assertIsNone(player._camera_delay(buffer))
        buffer.get_reference_timestamp_meta.return_value = None
        self.assertIsNone(player._camera_delay(buffer))

    def test_overlay_lists_each_live_cameras_delay(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.lock = threading.Lock()
        player.cameras = {
            0: {"heading": "trimmer-outfeed-camera", "camera_delay": 0.1804, "showing_live": True},
            1: {"heading": "Saw", "camera_delay": 0.09, "showing_live": False},
            2: {"heading": "edger", "showing_live": True},
        }
        self.assertEqual(player._camera_delay_text(), "Trimmer Outfeed Camera 180 ms")
        player.cameras[0]["showing_live"] = False
        self.assertEqual(player._camera_delay_text(), "unavailable")

    def test_end_of_stream_from_a_2x2_tile_is_kept_from_the_display(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.Gst = Mock()
        player.Gst.EventType.EOS = "eos"
        player.Gst.PadProbeReturn.DROP = "drop"
        player.Gst.PadProbeReturn.OK = "ok"
        eos = Mock(); eos.get_event.return_value = Mock(type="eos")
        other = Mock(); other.get_event.return_value = Mock(type="segment")
        with patch("builtins.print") as printed:
            self.assertEqual(player._on_tile_event(None, eos, "sink_2"), "drop")
            self.assertEqual(player._on_tile_event(None, eos, "sink_2"), "drop")
        printed.assert_called_once()  # logged once, not every time
        self.assertEqual(player._on_tile_event(None, other, "sink_2"), "ok")

    def test_tile_on_the_full_stream_goes_back_to_its_tile_stream_once_it_runs(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.GLib = Mock()
        player._restart_source = Mock()
        camera = {"heading": "Saw", "on_fallback": False, "showing_live": True,
                  "main_location": "rtsp://192.0.2.1:8554/saw",
                  "tile_location": "rtsp://192.0.2.1:8554/saw/tile", "tile_checks": 0}
        player.cameras = {0: camera}
        with patch("cctv.monitor_player._stream_available", return_value=False):
            player._check_tile_return(0, camera)
        self.assertEqual(camera["tile_checks"], 0)
        with patch("cctv.monitor_player._stream_available", return_value=True) as available:
            player._check_tile_return(0, camera)
            player.GLib.idle_add.assert_not_called()
            player._check_tile_return(0, camera)  # two answers in a row
        available.assert_called_with("rtsp://192.0.2.1:8554/saw/tile")
        player.GLib.idle_add.assert_called_once_with(player._return_to_tile, 0)
        self.assertFalse(player._return_to_tile(0))
        self.assertEqual(camera["main_location"], "rtsp://192.0.2.1:8554/saw/tile")
        self.assertEqual(camera["next_location"], "rtsp://192.0.2.1:8554/saw/tile")
        self.assertIsNone(camera["tile_location"])
        player._restart_source.assert_called_once_with(0)

    def test_tile_return_waits_while_on_the_fallback_camera_or_offline(self):
        player = MonitorPlayer.__new__(MonitorPlayer)
        player.GLib = Mock()
        camera = {"on_fallback": True, "showing_live": True, "main_location": "rtsp://h/saw",
                  "tile_location": "rtsp://h/saw/tile", "tile_checks": 1}
        with patch("cctv.monitor_player._stream_available", return_value=True) as available:
            player._check_tile_return(0, camera)
            camera.update(on_fallback=False, showing_live=False)
            player._check_tile_return(0, camera)
        available.assert_not_called()
        self.assertEqual(camera["tile_checks"], 0)
