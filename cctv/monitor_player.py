"""GStreamer monitor player with an on-demand, non-disruptive stats overlay."""

from __future__ import annotations

import argparse
import html
import json
import os
import random
import shlex
import signal
import socket
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit


OVERLAY_SECONDS = 60
OFFLINE_AFTER_SECONDS = 3.0
MAX_CAMERA_BRANCHES = 4
# Reconnect attempts on a camera's small 2x2 tile stream before using its full stream.
TILE_FALLBACK_RETRIES = 3
# A tile with no video from its camera for this long shows the monitor's
# fallback camera instead, until its own camera is sending video again.
FALLBACK_AFTER_SECONDS = 5.0
# How often the player checks whether a camera on fallback is back, and how
# many answers in a row it needs before switching back to it.
MAIN_CHECK_SECONDS = 3.0
MAIN_CHECKS_TO_RETURN = 2
# A camera whose stream is still published may just be slow to show its first
# picture (decoder start, first keyframe); give it this long before falling back.
FALLBACK_WHEN_PUBLISHED_SECONDS = 30.0
# Stopping a camera's stream runs off the main loop; if it has not finished in
# this long the decoder is wedged and the player restarts.
SOURCE_STOP_TIMEOUT = 4.0
RECONNECT_AFTER_SECONDS = 8.0
# Elements whose end of stream would be unexpected (see _trace_end_of_stream).
TRACED_EOS_FACTORIES = {"imagefreeze", "input-selector", "textoverlay", "queue", "identity",
                        "tee", "videotestsrc", "compositor"}
# Seconds between 1900 (NTP's epoch, used by RTCP sender reports) and 1970.
NTP_UNIX_OFFSET = 2208988800
# The player restarts itself if the display has not been playing this long,
# or if its main loop stops answering for this long.
OUTPUT_STALL_SECONDS = 15.0
MAIN_LOOP_STALL_SECONDS = 20.0


# Offline slate text on the white RSG standby image: the camera name in bold,
# the status in amber so it reads as a warning, details in a quieter grey.
SLATE_NAME_COLOR = "#1f2a24"
SLATE_STATUS_COLOR = "#b45309"
SLATE_DETAIL_COLOR = "#5b6560"
# After a long outage the slate turns into a dark screen whose text drifts
# slowly and bounces off the edges, like an old DVD player, so nothing stays
# still long enough to leave a ghost on the panel over a weekend. The standby
# video runs at 5 fps, so the drift is kept slow to look smooth.
SAVER_AFTER_SECONDS = 600
SAVER_SPEED = (0.010, 0.014)  # fraction of the picture per second (x, y)
SAVER_TICK_MS = 200
SAVER_COLORS = ("#8c948f", "#9a6a2a", "#5f6662")
SLATE_XPOS, SLATE_YPOS = 0.5, 0.8


def _clock(moment: datetime) -> str:
    return f"{moment.hour % 12 or 12}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


def _elapsed(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min ago" if minutes else f"{hours} h ago"
    days = hours // 24
    return f"{days} day{'s' if days != 1 else ''} ago"


def display_name(name: str) -> str:
    """Turn a device-style name into a heading: "trimmer-outfeed-camera" -> "Trimmer Outfeed Camera".

    Words that already contain a capital (CAM2, NVR) are left as typed.
    """
    words = name.replace("-", " ").replace("_", " ").split()
    return " ".join(word if any(c.isupper() for c in word) else word[:1].upper() + word[1:] for word in words) or name


def slate_markup(heading: str, received: datetime | None, now: datetime, dark: bool = False) -> str:
    """Pango markup for a camera's offline slate (dimmer colours on the dark screen)."""
    name_color, status_color, detail_color = (
        SAVER_COLORS if dark else (SLATE_NAME_COLOR, SLATE_STATUS_COLOR, SLATE_DETAIL_COLOR)
    )
    if received is None:
        detail = "No video received yet"
    else:
        when = _clock(received) if received.date() == now.date() else f"{received:%b} {received.day}, {_clock(received)}"
        detail = f"Last video {when} · {_elapsed((now - received).total_seconds())}"
    return (
        f'<span foreground="{name_color}" weight="bold" size="large">{html.escape(display_name(heading), quote=False)}</span>\n'
        f'<span foreground="{status_color}" weight="bold">Camera offline — reconnecting</span>\n'
        f'<span foreground="{detail_color}" size="small">{html.escape(detail, quote=False)}</span>'
    )


def _bounce(position: float, velocity: float, half: float) -> tuple[float, float]:
    """Keep a text centre inside [half, 1 - half], reversing at the edges."""
    low, high = half, 1.0 - half
    if low >= high:
        return 0.5, velocity
    if position < low:
        return low + (low - position), abs(velocity)
    if position > high:
        return high - (position - high), -abs(velocity)
    return position, velocity


def _format_rate(bits_per_second: float) -> str:
    if bits_per_second >= 1_000_000:
        return f"{bits_per_second / 1_000_000:.1f} Mbps"
    if bits_per_second >= 1_000:
        return f"{bits_per_second / 1_000:.0f} Kbps"
    return f"{bits_per_second:.0f} bps"


def _fallback_to_gst_launch(pipeline: str) -> int:
    """Keep the monitor video working when optional Python GI bindings are absent."""
    if "cctv_selector_" in pipeline:
        # The source selection and recovery loop require GI. Running this as a
        # plain gst-launch pipeline would leave the offline pad selected forever.
        print("Monitor requires python3-gi to switch camera video and offline slates.", flush=True)
        return 1
    print("Python GStreamer bindings are missing; running video without the stats overlay.", flush=True)
    child = subprocess.Popen(["gst-launch-1.0", "-e", *shlex.split(pipeline)])

    def forward(signum: int, _frame: object) -> None:
        if child.poll() is None:
            child.send_signal(signum)

    signal.signal(signal.SIGTERM, forward)
    signal.signal(signal.SIGINT, forward)
    return child.wait()


def _stream_base(url: str) -> str:
    """A camera's full stream address; its small 2x2 tile stream is <camera>/tile."""
    return url[:-len("/tile")] if url.endswith("/tile") else url


def _stream_available(url: str, timeout: float = 1.5) -> bool:
    """Ask the camera relay whether a stream is being published (RTSP DESCRIBE), without playing it."""
    try:
        parts = urlsplit(url)
        with socket.create_connection((parts.hostname, parts.port or 8554), timeout=timeout) as connection:
            connection.settimeout(timeout)
            connection.sendall(f"DESCRIBE {url} RTSP/1.0\r\nCSeq: 1\r\nAccept: application/sdp\r\n\r\n".encode())
            return connection.recv(64).split(b"\r\n", 1)[0].endswith(b" 200 OK")
    except (OSError, ValueError, TypeError):
        return False


class MonitorPlayer:
    # A single-camera monitor's standby slate is the same RSG logo as the startup
    # splash, so startup shows that slate with its text held back instead of
    # switching the display between two sources (which blanks kmssink briefly).
    slate_splash = False
    splash_until = 0.0

    def __init__(self, pipeline_description: str, control_file: str, reconnect_seconds: int = 5,
                 fallback_url: str = "") -> None:
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import GLib, Gst

        self.GLib = GLib
        self.Gst = Gst
        Gst.init(None)
        self.pipeline = Gst.parse_launch(pipeline_description)
        self.overlay = self.pipeline.get_by_name("cctv_stats")
        if self.overlay is None:
            raise RuntimeError("monitor pipeline is missing its stats text overlay")
        self.control_file = Path(control_file)
        self.loop = GLib.MainLoop()
        self.lock = threading.Lock()
        self.request_id = self._read_request_id()
        self.visible_until = 0.0
        self.bytes_in_window = 0
        self.window_started = time.monotonic()
        self.bitrate = 0.0
        self.frames_in_window = 0
        self.last_fps_update = time.monotonic()
        self.fps = 0.0
        self.width = 0
        self.height = 0
        self.age_seconds: float | None = None
        self.last_video_buffer_at: float | None = None
        self.started_at = time.monotonic()
        self.reconnect_seconds = max(1, reconnect_seconds)
        self.rebuild_scheduled = False
        self.splash_selector = self.pipeline.get_by_name("cctv_splash_selector")
        self.splash_until = self.started_at + 4.0
        self.splash_fallback_file = self.control_file.with_name(self.control_file.name + ".splash-fallback")
        self.splash_switched_at = None
        if self.splash_selector is not None:
            for name in ("sink_0", "sink_1"):
                self.splash_selector.get_static_pad(name).set_property("always-ok", True)
            fallback = self.splash_fallback_file.exists()
            self.splash_selector.set_property("active-pad", self.splash_selector.get_static_pad("sink_0" if fallback else "sink_1"))
            if fallback:
                print("Monitor splash disabled after output stalled; using normal output", flush=True)
        self.ntp_caps = Gst.Caps.from_string("timestamp/x-ntp")
        self.cameras = {}
        # A 2×2 tile can be empty, so camera branches need not be numbered
        # consecutively (a camera in tile 4 alone is branch 3).
        for index in range(MAX_CAMERA_BRANCHES):
            selector = self.pipeline.get_by_name(f"cctv_selector_{index}")
            if selector is None:
                continue
            live = self.pipeline.get_by_name(f"cctv_live_{index}")
            offline = self.pipeline.get_by_name(f"cctv_offline_{index}")
            owner = self._source_owner(index)
            source = self.pipeline.get_by_name(f"cctv_source_{owner}")
            if live is None or offline is None or source is None:
                raise RuntimeError(f"monitor camera branch {index} is incomplete")
            # strip() also cleans names from pipelines built before values used
            # GStreamer quoting, which kept a shell quote mark on screen.
            heading = offline.get_property("text").split(" — Camera offline", 1)[0].strip("'\"")
            self.cameras[index] = {
                "selector": selector, "offline": offline, "source": source,
                "heading": heading, "last_frame": None, "last_received": None,
                "showing_live": False, "restarting": False, "last_retry_at": self.started_at,
                "last_slate_text": None, "retry_count": 0, "healthy_since": None,
                "depay": self.pipeline.get_by_name(f"cctv_depay_{owner}"), "not_linked_errors": 0,
                # Tiles showing the same camera share one source; "owner" is the
                # tile whose index names it.
                "owner": owner,
                "saver": self.pipeline.get_by_name(f"cctv_saver_{index}"), "saver_on": False,
                "offline_since": self.started_at, "drift": None,
            }
            if self.cameras[index]["saver"] is not None:
                saver = self.cameras[index]["saver"]
                for name in ("sink_0", "sink_1"):
                    saver.get_static_pad(name).set_property("always-ok", True)
                saver.set_property("active-pad", saver.get_static_pad("sink_0"))
            pad = live.get_static_pad("src")
            pad.add_probe(Gst.PadProbeType.BUFFER, self._on_camera_buffer, index)
            for name in ("sink_0", "sink_1"):
                selector.get_static_pad(name).set_property("always-ok", True)
            # The standby pad is linked first. It is the only source allowed on
            # screen until a decoded frame from this camera actually arrives.
            selector.set_property("active-pad", selector.get_static_pad("sink_0"))
        fallback = self.splash_fallback_file.exists()
        self.slate_splash = (
            self.splash_selector is not None and not fallback
            and len(self.cameras) == 1 and self.pipeline.get_by_name("compositor") is None
        )
        if self.slate_splash:
            self.splash_selector.set_property("active-pad", self.splash_selector.get_static_pad("sink_0"))
            self.cameras[0]["offline"].set_property("text", "")
        self.fallback_url = fallback_url
        for index, camera in self.cameras.items():
            if camera.get("owner", index) != index:
                continue
            main = camera["source"].get_property("location") or ""
            camera["main_location"] = main
            camera["on_fallback"] = False
            camera["main_checks"] = 0
            # A tile already showing the fallback camera has nothing to fall back to.
            camera["fallback_location"] = (
                fallback_url if fallback_url and _stream_base(fallback_url) != _stream_base(main) else ""
            )
        if any(camera.get("fallback_location") or (camera.get("main_location") or "").endswith("/tile")
               for camera in self.cameras.values()):
            threading.Thread(target=self._watch_main_cameras, daemon=True).start()
        for index, camera in self.cameras.items():
            if camera.get("owner", index) != index:
                continue  # a shared source is watched once, by its owner tile
            # A camera that is unreachable when the player starts (both Pis
            # rebooting after an update) fails its state change. Inside the
            # pipeline's own change that failure left the whole pipeline paused,
            # so the screen froze on its first slate frame for good. The player
            # starts and restarts every camera source itself instead.
            camera["source"].set_locked_state(True)
            # RTCP sender reports carry the camera relay's clock time for each
            # frame; with both Pis' clocks set from the dashboard, that gives a
            # true camera-to-screen delay. Set here, not in the pipeline text,
            # so a GStreamer without the property still builds the pipeline.
            if camera["source"].find_property("add-reference-timestamp-meta") is not None:
                camera["source"].set_property("add-reference-timestamp-meta", True)
            camera["source"].connect("pad-added", self._on_rtp_pad, index)
            depay_sink = camera["depay"].get_static_pad("sink") if camera["depay"] is not None else None
            if depay_sink is not None:
                depay_sink.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self._on_camera_event, index)
        # A 2x2 tile never legitimately ends (cameras are reconnected above).
        # On the Pi's GStreamer an end of stream reached the display from the
        # 2x2 and stopped the player; keep it out of the compositor, and log
        # where the first ones come from.
        compositor = self.pipeline.get_by_name("compositor")
        if compositor is not None:
            for pad in compositor.sinkpads:
                pad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self._on_tile_event, pad.get_name())
        self._trace_end_of_stream()
        tee = self.pipeline.get_by_name("monitor_out")
        if tee:
            sink_pad = tee.get_static_pad("sink")
            if sink_pad:
                sink_pad.add_probe(Gst.PadProbeType.BUFFER, self._on_video_buffer)
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_bus_message)
        GLib.timeout_add(200, self._read_control)
        GLib.timeout_add(1000, self._update_overlay)
        GLib.timeout_add(500, self._check_cameras)
        GLib.timeout_add(SAVER_TICK_MS, self._drift_slates)
        if self.splash_selector is not None and not fallback and not self.slate_splash:
            GLib.timeout_add(250, self._hide_splash)

    def _source_owner(self, index: int) -> int:
        """Index of the tile whose source feeds tile ``index`` (itself unless shared)."""
        for owner in range(MAX_CAMERA_BRANCHES):
            if self.pipeline.get_by_name(f"cctv_tile_{index}_from_{owner}") is not None:
                return owner
        return index

    def _tiles_sharing(self, index: int) -> list[int]:
        owner = self.cameras[index].get("owner", index)
        return [tile for tile, camera in self.cameras.items() if camera.get("owner", tile) == owner]

    def _hide_splash(self) -> bool:
        if self.splash_selector is None or time.monotonic() < self.splash_until:
            return True
        self.splash_selector.set_property("active-pad", self.splash_selector.get_static_pad("sink_0"))
        self.splash_switched_at = time.monotonic()
        self.GLib.timeout_add(1000, self._check_splash_output)
        print("Monitor splash finished; showing normal display output", flush=True)
        return False

    def _check_splash_output(self) -> bool:
        now = time.monotonic()
        if now - self.splash_switched_at < 10:
            return True
        with self.lock:
            last = self.last_video_buffer_at
        if last is not None and last >= self.splash_switched_at and now - last < 3:
            return False
        try:
            self.splash_fallback_file.parent.mkdir(parents=True, exist_ok=True)
            self.splash_fallback_file.touch()
        except OSError as error:
            print(f"Monitor output stalled; could not enable splash fallback: {error}", flush=True)
            return False
        print("Monitor output stalled after splash; restarting without splash", flush=True)
        self.loop.quit()
        return False

    def _on_camera_buffer(self, _pad, info, index):
        if info.get_buffer():
            with self.lock:
                camera = self.cameras[index]
                camera["last_frame"] = time.monotonic()
                if camera.get("healthy_since") is None:
                    camera["healthy_since"] = camera["last_frame"]
                camera["last_received"] = datetime.now().astimezone()
                camera["not_linked_errors"] = 0
                self.cameras.get(camera.get("owner", index), camera)["source_delivered"] = True
                delay = self._camera_delay(info.get_buffer())
                if delay is not None:
                    previous = camera.get("camera_delay")
                    camera["camera_delay"] = delay if previous is None else previous * 0.9 + delay * 0.1
                should_switch = not camera["showing_live"]
            if should_switch:
                self.GLib.idle_add(self._show_live, index)
        return self.Gst.PadProbeReturn.OK

    def _camera_delay(self, buffer) -> float | None:
        """Seconds since the camera relay sent this frame, from its RTCP sender time."""
        try:
            meta = buffer.get_reference_timestamp_meta(self.__dict__.get("ntp_caps"))
        except Exception:  # noqa: BLE001 - older bindings, or no caps in a test
            return None
        if not meta:
            return None
        delay = time.time() - (meta.timestamp / 1e9 - NTP_UNIX_OFFSET)
        # Outside this range the two Pis' clocks are not in step; show nothing.
        return delay if 0 <= delay <= 10 else None

    def _show_live(self, index: int) -> bool:
        camera = self.cameras[index]
        with self.lock:
            last_frame = camera["last_frame"]
        # An idle callback may run after the stream has already stalled.
        if last_frame is None or time.monotonic() - last_frame > OFFLINE_AFTER_SECONDS:
            return False
        if self._holding_splash():
            # The next decoded frame queues another switch once the logo has had its time.
            return False
        if not camera["showing_live"] and not camera["restarting"]:
            camera["selector"].set_property("active-pad", camera["selector"].get_static_pad("sink_1"))
            camera["showing_live"] = True
            print(f"Camera {camera['heading']} delivering video", flush=True)
            self._stop_saver(camera)
        return False

    def _holding_splash(self) -> bool:
        return self.slate_splash and time.monotonic() < self.splash_until

    def _show_offline(self, index: int) -> None:
        if self._holding_splash():
            return
        camera = self.cameras[index]
        with self.lock:
            received = camera["last_received"]
        if camera["showing_live"]:
            # Switch away from the frozen camera picture first: drawing the
            # slate text must never be able to stop this.
            camera["offline_since"] = time.monotonic()
            camera["selector"].set_property("active-pad", camera["selector"].get_static_pad("sink_0"))
            camera["showing_live"] = False
            print(f"Camera {camera['heading']} offline; showing local slate", flush=True)
        try:
            if (not camera.get("saver_on") and camera.get("saver") is not None
                    and time.monotonic() - camera.get("offline_since", self.started_at) >= SAVER_AFTER_SECONDS):
                self._start_saver(camera)
            slate_text = slate_markup(camera["heading"], received, datetime.now().astimezone(), bool(camera.get("saver_on")))
            if camera["last_slate_text"] != slate_text:
                # textoverlay renders its "text" property as Pango markup;
                # there is no separate "markup" property on Pi OS GStreamer.
                camera["offline"].set_property("text", slate_text)
                camera["last_slate_text"] = slate_text
        except Exception as error:  # noqa: BLE001 - keep the monitor switching
            self._log_once(f"slate:{index}", f"Could not draw offline slate for {camera['heading']}: {error}")

    def _start_saver(self, camera: dict) -> None:
        saver = camera["saver"]
        saver.set_property("active-pad", saver.get_static_pad("sink_1"))
        camera["saver_on"] = True
        # Start near the centre: a random spot could put wide text partly off
        # screen, and the first bounce would then jump instead of drift.
        camera["drift"] = [
            random.uniform(0.45, 0.55), random.uniform(0.45, 0.55),
            random.choice((-1, 1)) * SAVER_SPEED[0], random.choice((-1, 1)) * SAVER_SPEED[1],
            time.monotonic(),
        ]
        print(f"Camera {camera['heading']} offline for {SAVER_AFTER_SECONDS // 60} min; "
              "showing dark screen with drifting text", flush=True)

    def _stop_saver(self, camera: dict) -> None:
        if not camera.get("saver_on"):
            return
        camera["saver"].set_property("active-pad", camera["saver"].get_static_pad("sink_0"))
        camera["offline"].set_property("xpos", SLATE_XPOS)
        camera["offline"].set_property("ypos", SLATE_YPOS)
        camera["saver_on"] = False
        camera["drift"] = None
        camera["last_slate_text"] = None

    def _text_half_size(self, overlay) -> tuple[float, float]:
        """Half the text block's size as a fraction of the picture, plus a small margin."""
        try:
            structure = overlay.get_static_pad("src").get_current_caps().get_structure(0)
            width = structure.get_int("width")[1]
            height = structure.get_int("height")[1]
            text_width = overlay.get_property("text-width")
            text_height = overlay.get_property("text-height")
            if width > 0 and height > 0 and text_width > 0 and text_height > 0:
                return min(0.5, text_width / width / 2 + 0.02), min(0.5, text_height / height / 2 + 0.02)
        except Exception:
            pass
        return 0.27, 0.13

    def _log_once(self, key: str, message: str) -> None:
        logged = self.__dict__.setdefault("_logged_errors", {})
        if logged.get(key) != message:
            logged[key] = message
            print(message, flush=True)

    def _drift_slates(self) -> bool:
        now = time.monotonic()
        for index, camera in self.cameras.items():
            try:
                drift = camera.get("drift")
                if not camera.get("saver_on") or drift is None:
                    continue
                x, y, vx, vy, last = drift
                dt = min(now - last, 1.0)
                half_w, half_h = self._text_half_size(camera["offline"])
                x, vx = _bounce(x + vx * dt, vx, half_w)
                y, vy = _bounce(y + vy * dt, vy, half_h)
                camera["drift"] = [x, y, vx, vy, now]
                camera["offline"].set_property("xpos", x)
                camera["offline"].set_property("ypos", y)
            except Exception as error:  # noqa: BLE001 - a timer that raises is never called again
                self._log_once(f"drift:{index}", f"Could not move offline slate text: {error}")
        return True

    def _check_cameras(self) -> bool:
        # GLib drops a timer whose callback raises, which would leave the
        # monitor frozen on the last frame. Keep every camera's check isolated.
        now = time.monotonic()
        try:
            self._check_output(now)
        except Exception as error:  # noqa: BLE001
            self._log_once("output", f"Monitor output check failed: {error}")
        for index, camera in self.cameras.items():
            try:
                with self.lock:
                    last_frame = camera["last_frame"]
                if last_frame is None or now - last_frame > OFFLINE_AFTER_SECONDS:
                    camera["healthy_since"] = None
                    self._show_offline(index)
                elif camera.get("healthy_since") is not None and now - camera["healthy_since"] >= 10:
                    camera["retry_count"] = 0
                self._maybe_use_fallback(index, now)
                retry_anchor = max(last_frame or 0, camera["last_retry_at"])
                if not camera["restarting"] and now - retry_anchor > RECONNECT_AFTER_SECONDS:
                    self._restart_source(index)
            except Exception as error:  # noqa: BLE001
                self._log_once(f"check:{index}", f"Camera check failed for {camera.get('heading', index)}: {error}")
        return True

    def _restart_source(self, index: int) -> None:
        camera = self.cameras[index]
        # Every tile fed by this source goes to its slate and waits together.
        for tile in self._tiles_sharing(index):
            self.cameras[tile]["restarting"] = True
            self.cameras[tile]["last_retry_at"] = time.monotonic()
            self.cameras[tile]["healthy_since"] = None
            self._show_offline(tile)
        camera["retry_count"] = camera.get("retry_count", 0) + 1
        delay_ms = min(self.reconnect_seconds * 1000, 250 * (2 ** min(camera["retry_count"] - 1, 8)))
        print(f"Reconnecting camera {camera['heading']} in {delay_ms} ms", flush=True)
        self._stop_source(camera, lambda: self.GLib.timeout_add(delay_ms, self._resume_source, index))

    def _stop_source(self, camera: dict, then) -> None:
        """Stop a camera's stream without blocking the main loop, then call ``then`` on it.

        On the Pi, stopping a stream can wait forever on the hardware decoder
        (seen when leaving the fallback camera). Done on the main loop, that
        froze the slate and every other tile; here the main loop keeps running
        and the player restarts itself if the stop never finishes.
        """
        if camera.get("stopping"):
            return
        camera["stopping"] = True
        done = threading.Event()

        def stop() -> None:
            camera["source"].set_state(self.Gst.State.NULL)
            done.set()

        threading.Thread(target=stop, daemon=True).start()
        started = time.monotonic()

        def wait() -> bool:
            if done.is_set():
                camera["stopping"] = False
                then()
                return False
            if time.monotonic() - started > SOURCE_STOP_TIMEOUT:
                print(f"Camera {camera['heading']} stream did not stop; restarting the player", flush=True)
                os._exit(3)
            return True

        self.GLib.timeout_add(50, wait)

    def _start_source(self, camera: dict) -> None:
        # Camera sources are locked out of the pipeline's own state changes
        # (see __init__), so give each one the pipeline's clock times itself.
        source = camera["source"]
        source.set_base_time(self.pipeline.get_base_time())
        source.set_start_time(self.Gst.CLOCK_TIME_NONE)
        source.set_state(self.Gst.State.PLAYING)

    def _resume_source(self, index: int) -> bool:
        camera = self.cameras[index]
        tiles = self._tiles_sharing(index)
        with self.lock:
            for tile in tiles:
                self.cameras[tile]["last_frame"] = None
        next_location = camera.pop("next_location", None)
        if next_location:
            camera["source"].set_property("location", next_location)
        else:
            self._fall_back_from_tile_stream(camera)
        self._start_source(camera)
        for tile in tiles:
            self.cameras[tile]["last_retry_at"] = time.monotonic()
            self.cameras[tile]["restarting"] = False
        return False

    def _fall_back_from_tile_stream(self, camera: dict) -> None:
        """Switch a 2x2 tile to the camera's full stream when its small tile stream keeps failing."""
        try:
            location = camera["source"].get_property("location") or ""
            # A tile stream that never starts, or that keeps failing after it
            # worked (the camera Pi's copy stalling), is replaced by the
            # camera's full stream, which the camera itself keeps publishing.
            if location.endswith("/tile") and camera.get("retry_count", 0) >= TILE_FALLBACK_RETRIES:
                camera["source"].set_property("location", location[:-len("/tile")])
                if camera.get("main_location") == location:
                    camera["main_location"] = location[:-len("/tile")]
                # Keep checking the tile stream and go back to it once it runs.
                camera["tile_location"] = location
                camera["tile_checks"] = 0
                camera["retry_count"] = 0
                print(f"Camera {camera['heading']} tile stream unavailable; using its full stream", flush=True)
        except Exception as error:  # noqa: BLE001 - never stop the reconnect
            self._log_once(f"tile:{camera.get('heading')}", f"Could not switch {camera.get('heading')} to its full stream: {error}")

    def _maybe_use_fallback(self, index: int, now: float) -> None:
        camera = self.cameras[index]
        owner = self.cameras.get(camera.get("owner", index), camera)
        if owner is not camera or not camera.get("fallback_location") or camera.get("on_fallback"):
            return
        # A dead camera is nearly always between reconnect attempts, so this
        # must not wait for "restarting" to clear; the switch replaces them.
        if camera["showing_live"] or self._holding_splash():
            return
        waited = now - camera.get("offline_since", self.started_at)
        if waited < FALLBACK_AFTER_SECONDS:
            return
        if camera.get("main_published") and waited < FALLBACK_WHEN_PUBLISHED_SECONDS:
            return  # its camera is up and only slow to start; switching would interrupt it
        camera["on_fallback"] = True
        camera["main_checks"] = 0
        print(f"Camera {camera['heading']} has no video; showing the fallback camera", flush=True)
        self._switch_location(index, camera["fallback_location"])

    def _return_to_main(self, index: int) -> bool:
        camera = self.cameras.get(index)
        try:
            if camera and camera.get("on_fallback"):
                camera["on_fallback"] = False
                camera["main_checks"] = 0
                print(f"Camera {camera['heading']} is back; leaving the fallback camera", flush=True)
                main = camera["main_location"]
                if main.endswith("/tile"):
                    # The camera's tile copy starts on demand and takes several
                    # seconds, while its full stream is already up: show that
                    # now and move to the tile copy once it is running.
                    camera["tile_location"] = main
                    camera["tile_checks"] = 0
                    camera["main_location"] = main = _stream_base(main)
                self._switch_location(index, main)
        except Exception as error:  # noqa: BLE001 - an idle callback must not stop the player
            self._log_once(f"return:{index}", f"Could not switch back to {camera.get('heading')}: {error}")
        return False

    def _return_to_tile(self, index: int) -> bool:
        camera = self.cameras.get(index)
        try:
            tile = camera.get("tile_location") if camera else None
            if tile and not camera.get("on_fallback") and camera.get("main_location") != tile:
                camera["main_location"] = tile
                camera["tile_location"] = None
                camera["tile_checks"] = 0
                print(f"Camera {camera['heading']} tile stream is running; switching back to it", flush=True)
                self._switch_location(index, tile)
        except Exception as error:  # noqa: BLE001 - an idle callback must not stop the player
            self._log_once(f"tile-return:{index}", f"Could not switch {camera.get('heading')} back to its tile stream: {error}")
        return False

    def _switch_location(self, index: int, location: str) -> None:
        camera = self.cameras[index]
        camera["next_location"] = location
        camera["retry_count"] = 0
        camera["source_delivered"] = False
        if camera.get("stopping"):
            return  # the reconnect already under way picks up next_location
        self._restart_source(index)

    def _check_tile_return(self, index: int, camera: dict) -> None:
        """A tile moved to the full stream goes back to the smaller tile stream once it runs again.

        Asking the camera relay for the tile stream also starts the camera's
        on-demand tile copy, so these checks warm it up.
        """
        tile = camera.get("tile_location")
        if not tile or camera.get("on_fallback") or camera.get("main_location") == tile:
            return
        if not camera.get("showing_live"):
            camera["tile_checks"] = 0
            return
        if _stream_available(tile):
            camera["tile_checks"] = camera.get("tile_checks", 0) + 1
            if camera["tile_checks"] == MAIN_CHECKS_TO_RETURN:
                self.GLib.idle_add(self._return_to_tile, index)
        else:
            camera["tile_checks"] = 0

    def _watch_main_cameras(self) -> None:
        """While a tile shows the fallback camera, check whether its own camera is sending video again."""
        while True:
            time.sleep(MAIN_CHECK_SECONDS)
            for index, camera in list(self.cameras.items()):
                self._check_tile_return(index, camera)
                if not camera.get("fallback_location"):
                    continue
                published = _stream_available(_stream_base(camera["main_location"]))
                camera["main_published"] = published
                if not camera.get("on_fallback"):
                    continue
                if published:
                    camera["main_checks"] = camera.get("main_checks", 0) + 1
                    if camera["main_checks"] == MAIN_CHECKS_TO_RETURN:
                        self.GLib.idle_add(self._return_to_main, index)
                else:
                    camera["main_checks"] = 0

    def _find_elements(self, factory: str) -> list:
        elements = []
        iterator = self.pipeline.iterate_recurse()
        while True:
            result, element = iterator.next()
            if result == self.Gst.IteratorResult.DONE:
                break
            if result == self.Gst.IteratorResult.OK and element.get_factory():
                if element.get_factory().get_name() == factory:
                    elements.append(element)
            elif result == self.Gst.IteratorResult.RESYNC:
                iterator.resync()
        return elements

    def _read_request_id(self) -> str:
        try:
            data = json.loads(self.control_file.read_text())
            return str(data.get("request_id", ""))[:100]
        except (OSError, ValueError, TypeError):
            return ""

    def _on_rtp_pad(self, _source, pad, index=None) -> None:
        caps = pad.get_current_caps() or pad.query_caps(None)
        if not caps or caps.get_size() == 0:
            return
        structure = caps.get_structure(0)
        if structure.get_name() != "application/x-rtp" or structure.get_string("media") != "video":
            return
        pad.add_probe(self.Gst.PadProbeType.BUFFER, self._on_rtp_buffer)
        camera = self.cameras.get(index) if index is not None else None
        if camera is not None and _source is not None:
            # Shows how long a camera takes from connecting to its first picture.
            print(f"Camera {camera['heading']} connected to {_source.get_property('location')}", flush=True)
            # A stream that has only just connected (an on-demand 2x2 tile stream
            # can take seconds to start) gets the full wait for its first picture
            # instead of being restarted for time spent before it connected.
            connected_at = time.monotonic()
            for tile in self._tiles_sharing(index):
                self.cameras[tile]["last_retry_at"] = max(self.cameras[tile].get("last_retry_at", 0.0), connected_at)
        # gst-launch links an RTSP source's video pad only the first time it
        # appears. After a camera reboot the reconnected source adds a new pad,
        # so link it here instead of restarting the player (which blanks the
        # screen while a new player starts).
        camera = self.cameras.get(index) if index is not None else None
        depay = camera.get("depay") if camera else None
        if depay is None or pad.is_linked():
            return
        sink = depay.get_static_pad("sink")
        if sink is None or sink.is_linked():
            return
        if pad.link(sink) == self.Gst.PadLinkReturn.OK:
            print(f"Camera {camera['heading']} stream reattached", flush=True)
        else:
            print(f"Camera {camera['heading']} stream could not be reattached", flush=True)

    def _on_camera_event(self, _pad, info, index):
        # A camera that restarts its stream (for example after a settings
        # change) ends it cleanly. Left alone, that end-of-stream reaches the
        # display and the whole player exits, blanking the screen. Treat it as
        # a dropout instead: keep the slate up and reconnect this camera.
        event = info.get_event()
        if event is None or event.type != self.Gst.EventType.EOS:
            return self.Gst.PadProbeReturn.OK
        self.GLib.idle_add(self._on_camera_ended, index)
        return self.Gst.PadProbeReturn.DROP

    def _on_tile_event(self, _pad, info, name):
        event = info.get_event()
        if event is None or event.type != self.Gst.EventType.EOS:
            return self.Gst.PadProbeReturn.OK
        self._log_once(f"tile-eos:{name}", f"2x2 tile {name} sent end of stream; ignoring it")
        return self.Gst.PadProbeReturn.DROP

    def _trace_end_of_stream(self) -> None:
        """Log the first elements to send end of stream in the player's first minute."""
        traced = {"count": 0}

        def probe(pad, info, element_name):
            event = info.get_event()
            if (event is not None and event.type == self.Gst.EventType.EOS and traced["count"] < 12
                    and time.monotonic() - self.started_at < 60):
                traced["count"] += 1
                self._log_once(f"eos:{element_name}", f"End of stream from {element_name}")
            return self.Gst.PadProbeReturn.OK

        iterator = self.pipeline.iterate_recurse()
        while True:
            result, element = iterator.next()
            if result == self.Gst.IteratorResult.RESYNC:
                iterator.resync()
                continue
            if result != self.Gst.IteratorResult.OK:
                break
            factory = element.get_factory().get_name() if element.get_factory() else ""
            # The logo's decoder ends after its one frame by design (imagefreeze
            # repeats it), so only trace from imagefreeze onward.
            if factory not in TRACED_EOS_FACTORIES:
                continue
            for pad in element.srcpads:
                pad.add_probe(self.Gst.PadProbeType.EVENT_DOWNSTREAM, probe, element.get_name())

    def _on_camera_ended(self, index: int) -> bool:
        camera = self.cameras.get(index)
        if camera is None:
            return False
        try:
            print(f"Camera {camera['heading']} stream ended; waiting for it to return", flush=True)
            with self.lock:
                for tile in self._tiles_sharing(index):
                    self.cameras[tile]["last_frame"] = None
            if not camera["restarting"]:
                self._restart_source(index)
        except Exception as error:  # noqa: BLE001 - an idle callback must not stop the player
            self._log_once(f"ended:{index}", f"Could not reconnect {camera['heading']} after stream end: {error}")
        return False

    def _on_rtp_buffer(self, _pad, info):
        buffer = info.get_buffer()
        if buffer:
            with self.lock:
                self.bytes_in_window += buffer.get_size()
        return self.Gst.PadProbeReturn.OK

    def _on_video_buffer(self, pad, info):
        buffer = info.get_buffer()
        if not buffer:
            return self.Gst.PadProbeReturn.OK
        with self.lock:
            self.frames_in_window += 1
            self.last_video_buffer_at = time.monotonic()
            caps = pad.get_current_caps()
            if caps and caps.get_size():
                structure = caps.get_structure(0)
                width_ok, width = structure.get_int("width")
                height_ok, height = structure.get_int("height")
                if width_ok and height_ok:
                    self.width, self.height = width, height
            if buffer.pts != self.Gst.CLOCK_TIME_NONE:
                clock = self.pipeline.get_clock()
                base_time = self.pipeline.get_base_time()
                if clock and base_time != self.Gst.CLOCK_TIME_NONE:
                    running_time = clock.get_time() - base_time
                    age = (running_time - buffer.pts) / self.Gst.SECOND
                    self.age_seconds = age if 0 <= age <= 10 else None
        return self.Gst.PadProbeReturn.OK

    def _on_bus_message(self, _bus, message) -> None:
        if message.type == self.Gst.MessageType.STATE_CHANGED and message.src == self.pipeline:
            _old, new, _pending = message.parse_state_changed()
            if new == self.Gst.State.PLAYING:
                # Cameras start only once the display is playing: an error from
                # a camera during the display's own start would cancel it.
                self._start_cameras()
            return
        if message.type == self.Gst.MessageType.ERROR:
            error, debug = message.parse_error()
            print(f"Monitor media error: {error}; {debug or ''}", flush=True)
            element = message.src
            while element is not None:
                for index, camera in self.cameras.items():
                    if element == camera["source"]:
                        if "not-linked" in (debug or ""):
                            # Normally the new pad is reattached above; retry the
                            # source a few times before falling back to a rebuild.
                            if camera.get("depay") is not None and camera.get("not_linked_errors", 0) < 3:
                                camera["not_linked_errors"] = camera.get("not_linked_errors", 0) + 1
                                if not camera["restarting"]:
                                    self._restart_source(index)
                                return
                            if not self.rebuild_scheduled:
                                self.rebuild_scheduled = True
                                print("Camera stream link failed; rebuilding monitor player", flush=True)
                                self.GLib.timeout_add(self.reconnect_seconds * 1000, self._rebuild_player)
                            return
                        if not camera["restarting"]:
                            self._restart_source(index)
                        return
                element = element.get_parent()
            self.loop.quit()
        elif message.type == self.Gst.MessageType.EOS:
            # Otherwise the player would stop without a word in the log.
            source = message.src.get_name() if message.src is not None else "unknown"
            print(f"Monitor pipeline reached end of stream (from {source}); restarting the player", flush=True)
            self.loop.quit()

    def _rebuild_player(self) -> bool:
        self.loop.quit()
        return False

    def _read_control(self) -> bool:
        request_id = self._read_request_id()
        if request_id and request_id != self.request_id:
            self.request_id = request_id
            self.visible_until = time.monotonic() + OVERLAY_SECONDS
            print("Monitor stats overlay enabled for 60 seconds", flush=True)
        return True

    def _update_overlay(self) -> bool:
        now = time.monotonic()
        with self.lock:
            elapsed = max(0.001, now - self.window_started)
            self.bitrate = self.bytes_in_window * 8 / elapsed
            self.bytes_in_window = 0
            self.window_started = now
            fps_elapsed = max(0.001, now - self.last_fps_update)
            self.fps = self.frames_in_window / fps_elapsed
            self.frames_in_window = 0
            self.last_fps_update = now
            width, height, age, bitrate, fps = self.width, self.height, self.age_seconds, self.bitrate, self.fps
            if age is None and self.last_video_buffer_at is not None:
                # Some live sources expose PTS values in a different clock domain
                # than the pipeline clock. Use the most recent buffer arrival as a
                # safe low-latency fallback instead of leaving the overlay stuck.
                age = max(0.0, min(10.0, now - self.last_video_buffer_at))
        visible = now < self.visible_until
        self.overlay.set_property("silent", not visible)
        if visible:
            resolution = f"{width}×{height}" if width and height else "measuring"
            age_text = f"{age * 1000:.0f} ms" if age is not None else "unavailable"
            uptime = int(now - self.started_at)
            stats = (
                f"STATS FOR NERDS  ·  {resolution} @ {fps:.1f} fps\n"
                f"Incoming bitrate  {_format_rate(bitrate)}\n"
                f"Monitor pipeline  {age_text}  ·  Stream uptime  {uptime}s\n"
                f"Camera to screen  {self._camera_delay_text()}"
            )
            self.overlay.set_property("text", stats)
        return True

    def _camera_delay_text(self) -> str:
        """Each camera's delay from its relay to this monitor, from synced clocks."""
        parts = []
        with self.lock:
            for index, camera in sorted(self.cameras.items()):
                delay = camera.get("camera_delay")
                if delay is not None and camera.get("showing_live"):
                    parts.append(f"{display_name(camera['heading'])} {delay * 1000:.0f} ms")
        return "  ·  ".join(parts) if parts else "unavailable"

    def run(self) -> int:
        result = self.pipeline.set_state(self.Gst.State.PLAYING)
        if result == self.Gst.StateChangeReturn.FAILURE:
            raise RuntimeError("GStreamer could not start the monitor pipeline")
        self.alive_at = time.monotonic()
        self.GLib.timeout_add(1000, self._mark_alive)
        threading.Thread(target=self._watch_main_loop, daemon=True).start()
        try:
            self.loop.run()
        finally:
            for camera in self._camera_owners():
                camera["source"].set_state(self.Gst.State.NULL)
            self.pipeline.set_state(self.Gst.State.NULL)
        return 0

    def _camera_owners(self) -> list[dict]:
        return [camera for index, camera in self.cameras.items() if camera.get("owner", index) == index]

    def _start_cameras(self) -> None:
        if self.__dict__.get("cameras_started"):
            return
        self.cameras_started = True
        for camera in self._camera_owners():
            if not camera["restarting"]:
                self._start_source(camera)

    def _mark_alive(self) -> bool:
        self.alive_at = time.monotonic()
        return True

    def _check_output(self, now: float) -> None:
        """Restart the player if its display output never reaches playing."""
        result, state, pending = self.pipeline.get_state(0)
        if state == self.Gst.State.PLAYING:
            self.not_playing_since = None
            self._start_cameras()
            return
        if self.__dict__.get("not_playing_since") is None:
            self.not_playing_since = now
            return
        stalled = now - self.not_playing_since
        if result == self.Gst.StateChangeReturn.FAILURE or pending == self.Gst.State.VOID_PENDING:
            # An error during the start (or a stray one later) cancels the
            # pipeline's move to playing and leaves the screen on a still
            # frame. Asking again is safe: the cameras are not part of it.
            if now - self.__dict__.get("replay_at", 0.0) >= 2:
                self.replay_at = now
                print("Monitor output paused; starting it again", flush=True)
                self.pipeline.set_state(self.Gst.State.PLAYING)
        if stalled > OUTPUT_STALL_SECONDS:
            print("Monitor output is not playing; restarting the player", flush=True)
            self.loop.quit()

    def _watch_main_loop(self) -> None:
        """Exit if the main loop stops running, so the agent starts a new player.

        Every camera switch, slate and reconnect runs on the main loop; if a
        GStreamer call ever blocks it, the screen would freeze indefinitely.
        """
        while True:
            time.sleep(2)
            if time.monotonic() - self.alive_at > MAIN_LOOP_STALL_SECONDS:
                print("Monitor player stopped responding; restarting it", flush=True)
                os._exit(3)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pipeline", required=True, help="GStreamer launch description without gst-launch-1.0")
    parser.add_argument("--control-file", required=True, help="Agent-written file used to request the timed overlay")
    parser.add_argument("--reconnect-seconds", type=int, default=5)
    parser.add_argument("--fallback-url", default="", help="camera shown in a tile whose own camera has no video")
    args = parser.parse_args()
    try:
        player = MonitorPlayer(args.pipeline, args.control_file, args.reconnect_seconds, args.fallback_url)
    except (ImportError, ValueError):
        return _fallback_to_gst_launch(args.pipeline)
    return player.run()


if __name__ == "__main__":
    raise SystemExit(main())
