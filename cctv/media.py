"""Low-latency media command builders.

The builders keep hardware-specific video work outside the management server.
They are pure functions so they can be inspected and tested on a development
machine before being run on a Raspberry Pi.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from shlex import quote
from urllib.parse import unquote, urlsplit


MONITOR_JITTER_MS = 50


def gst_string(value: str) -> str:
    """Quote a property value for Gst.parse_launch.

    GStreamer's parser understands double quotes with backslash escapes, not
    shell single quotes: a shell-quoted name kept its quote marks on screen.
    """
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _camera_label(stream_url: str) -> str:
    path = urlsplit(stream_url).path
    if path.endswith("/tile"):  # a camera's small 2x2 tile stream
        path = path[:-len("/tile")]
    return unquote(path.rsplit("/", 1)[-1]) or "Camera"


SPLASH_IMAGE = "/opt/pi-cctv/assets/rsg-monitor-splash.png"
# The RSG logo fills the upper-middle of a white image; the reconnect message is
# centred in the empty white band underneath it, in dark text so it reads on white.
OFFLINE_TEXT_YPOS = 0.8
# The startup logo and the standby screen behind it share one video format.
# kmssink resets the display plane (a black flash) whenever the format, size or
# frame rate it receives changes, so the hand-over from the logo must not change them.
STANDBY_CAPS = "video/x-raw,format=I420,width={width},height={height},pixel-aspect-ratio=1/1,framerate=5/1"


def _offline_branch(index: int, label: str, width: int, height: int, fps: int = 5) -> str:
    # The standby source keeps the display and its dashboard preview alive even
    # when the RTSP source has not connected or has stopped delivering frames.
    # It shows the RSG logo with the camera status underneath, so startup moves
    # from the plain logo to the same logo with "reconnecting" text below it.
    # After a long outage the player switches cctv_saver_N to a black frame and
    # drifts the text, so a weekend offline cannot leave a ghost on the panel.
    # Both inputs share STANDBY_CAPS, so that switch never resets the display.
    heading = gst_string(f"{label} — Camera offline")
    caps = STANDBY_CAPS.format(width=width, height=height)
    if fps != 5:
        # In a 2x2 the compositor waits for every visible tile, so a 5 fps
        # slate made the camera tiles beside it arrive in bursts. Here the
        # logo is scaled once, before imagefreeze repeats it at the 2x2 rate.
        still = caps.replace(",framerate=5/1", "")
        caps = f"{still},framerate={fps}/1"
        logo = (f"filesrc location={quote(SPLASH_IMAGE)} ! pngdec ! videoconvert ! videoscale add-borders=true ! "
                f"videoconvert ! {still} ! imagefreeze is-live=true ! {caps} ! ")
    else:
        logo = (f"filesrc location={quote(SPLASH_IMAGE)} ! pngdec ! videoconvert ! imagefreeze is-live=true ! "
                f"videoscale add-borders=true ! videoconvert ! {caps} ! ")
    return (
        f"input-selector name=cctv_saver_{index} sync-streams=false ! "
        f"textoverlay name=cctv_offline_{index} text={heading} font-desc=\"Sans 20\" "
        "color=0xff1f2a24 draw-outline=false draw-shadow=false shaded-background=false "
        f"halignment=position valignment=position xpos=0.5 ypos={OFFLINE_TEXT_YPOS} line-alignment=center ! "
        "queue max-size-buffers=2 leaky=downstream ! "
        f"cctv_selector_{index}.sink_0 "
        f"{logo}cctv_saver_{index}.sink_0 "
        f"videotestsrc is-live=true pattern=black ! {caps} ! cctv_saver_{index}.sink_1"
    )


@dataclass(frozen=True)
class CameraMedia:
    publish_url: str
    width: int = 1920
    height: int = 1080
    fps: int = 30
    bitrate: int = 6_000_000
    flip_horizontal: bool = False
    flip_vertical: bool = False
    brightness: float = 0.0
    contrast: float = 1.0
    saturation: float = 1.0
    sharpness: float = 1.0
    exposure_mode: str = "auto"
    shutter_us: int = 10_000
    gain: float = 1.0
    exposure_profile: str = "normal"
    white_balance: str = "auto"
    keyframe_interval: int = 30
    h264_profile: str = "main"
    burn_timestamp: bool = False

    def pipeline(self) -> str:
        camera_args = [
            "rpicam-vid", "-n", "-t", "0", "--inline", "--codec", "h264", "-o", "-",
            "--width", str(self.width), "--height", str(self.height),
            "--framerate", str(self.fps), "--bitrate", str(self.bitrate),
        ]
        if self.burn_timestamp:
            camera_args[camera_args.index("h264")] = "yuv420"
        if self.flip_horizontal:
            camera_args.append("--hflip")
        if self.flip_vertical:
            camera_args.append("--vflip")
        if self.brightness:
            camera_args.extend(["--brightness", str(self.brightness)])
        if self.contrast != 1.0:
            camera_args.extend(["--contrast", str(self.contrast)])
        if self.saturation != 1.0:
            camera_args.extend(["--saturation", str(self.saturation)])
        if self.sharpness != 1.0:
            camera_args.extend(["--sharpness", str(self.sharpness)])
        if self.exposure_mode == "manual":
            camera_args.extend(["--shutter", str(self.shutter_us), "--gain", str(self.gain)])
        if self.exposure_profile != "normal":
            camera_args.extend(["--exposure", self.exposure_profile])
        if self.white_balance != "auto":
            camera_args.extend(["--awb", self.white_balance])
        if self.keyframe_interval:
            camera_args.extend(["--intra", str(self.keyframe_interval)])
        if self.h264_profile != "main":
            camera_args.extend(["--profile", self.h264_profile])
        camera_command = " ".join(quote(arg) for arg in camera_args)
        overlay = ""
        if self.burn_timestamp:
            font = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
            draw = f"drawtext=fontfile={font}:text='%{{localtime\\:%T}}':fontcolor=white:fontsize={max(12, self.height // 45)}:box=1:boxcolor=black@0.55:boxborderw=4:x=12:y=12"
            overlay_args = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-f", "rawvideo", "-pixel_format", "yuv420p",
                            "-video_size", f"{self.width}x{self.height}", "-framerate", str(self.fps), "-i", "pipe:0",
                            "-vf", draw, "-an", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                            "-profile:v", self.h264_profile, "-b:v", str(self.bitrate), "-g", str(self.keyframe_interval),
                            "-f", "h264", "pipe:1"]
            overlay = " | " + " ".join(quote(arg) for arg in overlay_args)
        return (
            f"{camera_command}{overlay} | gst-launch-1.0 -e "
            "fdsrc fd=0 do-timestamp=true ! h264parse config-interval=1 ! "
            f"rtspclientsink location={quote(self.publish_url)} protocols=tcp latency=0"
        )


@dataclass(frozen=True)
class MonitorMedia:
    stream_url: str
    fullscreen: bool = True
    connector_id: str | None = None
    width: int | None = None
    height: int | None = None
    scale_mode: str = "fit"
    orientation: int = 0
    show_camera_name: bool = False
    show_timestamp: bool = False
    camera_name: str = ""
    preview_id: str = "default"

    def pipeline(self) -> str:
        sink = "kmssink" + (f" connector-id={self.connector_id}" if self.connector_id else "") + " sync=false" if self.fullscreen else "autovideosink sync=false"
        filters = []
        if self.orientation in (90, 180, 270):
            filters.append(f"videoflip method=rotate-{self.orientation}")
        if self.width and self.height:
            if self.scale_mode == "fill":
                filters.append(f"aspectratiocrop aspect-ratio={self.width}/{self.height}")
            filters.extend([
                f"videoscale add-borders={'false' if self.scale_mode == 'fill' else 'true'}",
                f"video/x-raw,width={self.width},height={self.height}",
            ])
        if self.show_timestamp:
            filters.append('clockoverlay time-format="%Y-%m-%d %H:%M:%S" halignment=left valignment=top')
        if self.show_camera_name and self.camera_name:
            filters.append(f'textoverlay text={gst_string(self.camera_name)} halignment=right valignment=top')
        filters.append(
            'textoverlay name=cctv_stats text="" silent=true font-desc="Sans 12" '
            'halignment=left valignment=top xpad=18 ypad=18 shaded-background=true'
        )
        filter_chain = (" ! " + " ! ".join(filters)) if filters else ""
        preview_width, preview_height = _preview_size(self.width or 1920, self.height or 1080)
        preview = _preview_branch(self.preview_id, preview_width, preview_height)
        offline = _offline_branch(0, self.camera_name or _camera_label(self.stream_url), self.width or 1920, self.height or 1080)
        return (
            "gst-launch-1.0 -e "
            "input-selector name=cctv_splash_selector sync-streams=false ! tee name=monitor_out "
            f"monitor_out. ! queue max-size-buffers=2 leaky=downstream ! {sink} "
            f"monitor_out. ! {preview} "
            "input-selector name=cctv_selector_0 sync-streams=false ! "
            f"videoconvert{filter_chain} ! cctv_splash_selector.sink_0 "
            f"{offline} "
            f"rtspsrc name=cctv_source_0 location={quote(self.stream_url)} protocols=tcp latency={MONITOR_JITTER_MS} drop-on-latency=true ! "
            "rtph264depay name=cctv_depay_0 ! h264parse ! v4l2h264dec ! identity name=cctv_live_0 ! "
            "queue max-size-buffers=2 leaky=downstream ! cctv_selector_0.sink_1 "
            f"{_splash_branch(self.width or 1920, self.height or 1080)}"
        )


def _preview_size(width: int, height: int, max_width: int = 640, max_height: int = 360) -> tuple[int, int]:
    scale = min(max_width / width, max_height / height, 1.0)
    out_width = max(2, int(width * scale) // 2 * 2)
    out_height = max(2, int(height * scale) // 2 * 2)
    return out_width, out_height


def _preview_branch(preview_id: str, width: int, height: int) -> str:
    key = re.sub(r"[^A-Za-z0-9_-]", "_", preview_id)[:48] or "default"
    # A new preview frame every five seconds goes to RAM, not the SD card.
    path = quote(f"/dev/shm/pi-cctv-monitor-preview-{key}-%05d.jpg")
    return (
        "queue max-size-buffers=2 leaky=downstream ! videorate drop-only=true ! "
        "video/x-raw,framerate=1/5 ! videoscale add-borders=true ! "
        f"video/x-raw,width={width},height={height} ! jpegenc quality=55 ! "
        f"multifilesink location={path} max-files=1"
    )


def _splash_branch(width: int, height: int, fps: int = 5) -> str:
    """Decode the bundled PNG logo in user space and fit it to the active display.

    The logo is scaled once, before imagefreeze repeats it, so a higher frame
    rate (matching the 2x2 output) costs only buffer pushes.
    """
    splash = quote(SPLASH_IMAGE)
    still = STANDBY_CAPS.format(width=width, height=height).replace(",framerate=5/1", "")
    return (
        f"filesrc location={splash} ! pngdec ! videoconvert ! videoscale add-borders=true ! videoconvert ! "
        f"{still} ! imagefreeze is-live=true ! {still},framerate={fps}/1 ! "
        "queue max-size-buffers=2 leaky=downstream ! cctv_splash_selector.sink_1"
    )


def idle_monitor_pipeline(preview_id: str = "default", connector_id: str | None = None,
                          width: int = 1280, height: int = 720) -> str:
    """Show a neutral local display when a monitor has no assigned camera."""
    sink = "kmssink sync=false" + (f" connector-id={connector_id}" if connector_id else "")
    return (
        "gst-launch-1.0 -e input-selector name=cctv_splash_selector sync-streams=false ! tee name=monitor_out "
        f"monitor_out. ! queue max-size-buffers=2 leaky=downstream ! {sink} "
        f"monitor_out. ! {_preview_branch(preview_id, *_preview_size(width, height))} "
        "videotestsrc is-live=true pattern=black ! "
        f"{STANDBY_CAPS.format(width=width, height=height)} ! "
        'textoverlay text="No camera assigned" font-desc="Sans 20" '
        'halignment=center valignment=center ! '
        'textoverlay name=cctv_stats text="" silent=true font-desc="Sans 12" '
        'halignment=left valignment=top xpad=18 ypad=18 shaded-background=true ! '
        "cctv_splash_selector.sink_0 "
        f"{_splash_branch(width, height)}"
    )


# The 2x2 output rate. Without it the compositor takes its rate from the first
# input to negotiate, the 5 fps offline slates, and camera tiles then update
# only every few seconds.
QUAD_FPS = 30
QUAD_TILE_WAIT_NS = 100_000_000


def quad_pipeline(stream_urls: list[str | None], width: int = 1920, height: int = 1080, preview_id: str = "default",
                  scale_mode: str = "fit", show_camera_name: bool = False, camera_name: str = "",
                  camera_names: list[str] | None = None, basic: bool = False) -> str:
    """Build a 2×2 decoder pipeline for one to four RTSP streams.

    ``basic`` builds the 0.1.95 pipeline, which the agent falls back to if
    this one keeps stopping on a monitor (5 fps slates, decoder format left
    to negotiation).

    Tiles fill left to right, top to bottom. A ``None`` entry leaves that
    tile empty, so a camera chosen for tile 4 stays in tile 4.
    """
    if len(stream_urls) > 4 or not any(stream_urls):
        raise ValueError("a 2x2 layout requires between one and four streams")
    cell_width, cell_height = max(1, width // 2), max(1, height // 2)
    # Ask the decoder for I420, the 2x2 output's format, so the compositor does
    # not convert every camera frame; NV12 stays allowed if it cannot.
    decoded = "" if basic else "video/x-raw,format=(string){I420,NV12} ! "
    # How long the compositor waits for tiles before drawing without one. On
    # the Pi's GStreamer, a wait that ends with no tile holding a frame is
    # taken as end of stream and stops the player; with 30 fps slates and only
    # their 33 ms latency at startup (cameras not yet connected) that happened
    # every time. 100 ms covers them; when every tile has a frame the
    # compositor does not wait at all, so this adds no delay.
    wait_for_tiles = "" if basic else f"min-upstream-latency={QUAD_TILE_WAIT_NS} "
    scaling = (f"aspectratiocrop aspect-ratio={cell_width}/{cell_height} ! videoscale add-borders=false"
               if scale_mode == "fill" else "videoscale add-borders=true")
    empty_tile = (
        # At the 2x2's rate: the compositor waits for every tile, so a 5 fps
        # empty tile made the camera tiles beside it arrive in bursts of about
        # six frames every 200 ms (3 cameras in a 2x2 looked choppier than 4).
        "videotestsrc is-live=true pattern=black ! "
        f"video/x-raw,width={cell_width},height={cell_height},pixel-aspect-ratio=1/1,framerate={QUAD_FPS}/1 ! "
        'textoverlay text="No camera assigned" font-desc="Sans 16" halignment=center valignment=center ! '
        "queue max-size-buffers=2 leaky=downstream ! compositor.sink_{index}"
    )
    branches = []
    # A camera shown in several tiles is opened and decoded once, then copied
    # to each tile: a Pi 4 cannot decode the same 1080p camera three times.
    # The first tile showing a camera owns its source (cctv_source_N); the
    # other tiles' queues are named cctv_tile_<tile>_from_<owner>.
    owners: dict[str, int] = {}
    for index, url in enumerate(stream_urls):
        if url and url not in owners:
            owners[url] = index
    for index, url in enumerate(stream_urls):
        if not url:
            branches.append(empty_tile.format(index=index))
            continue
        label = (camera_names or [])[index] if camera_names and index < len(camera_names) and camera_names[index] else _camera_label(url)
        branches.append(
            f"input-selector name=cctv_selector_{index} sync-streams=false ! compositor.sink_{index} "
            f"{_offline_branch(index, label, cell_width, cell_height, 5 if basic else QUAD_FPS)}"
        )
        owner = owners[url]
        branches.append(
            f"cctv_fan_{owner}. ! queue name=cctv_tile_{index}_from_{owner} max-size-buffers=2 leaky=downstream ! "
            f"identity name=cctv_live_{index} ! cctv_selector_{index}.sink_1"
        )
    for url, owner in owners.items():
        branches.append(
            f"rtspsrc name=cctv_source_{owner} location={quote(url)} protocols=tcp latency={MONITOR_JITTER_MS} drop-on-latency=true ! "
            f"rtph264depay name=cctv_depay_{owner} ! h264parse ! v4l2h264dec ! {decoded}videoconvert ! {scaling} ! "
            f"video/x-raw,width={cell_width},height={cell_height},pixel-aspect-ratio=1/1 ! tee name=cctv_fan_{owner}"
        )
    for index in range(len(stream_urls), 4):
        branches.append(empty_tile.format(index=index))
    positions = " ".join(
        f"sink_{i}::xpos={(i % 2) * cell_width} sink_{i}::ypos={(i // 2) * cell_height}"
        for i in range(4)
    )
    preview_width, preview_height = _preview_size(width, height)
    camera_overlay = (
        f'textoverlay text={gst_string(camera_name)} halignment=right valignment=top ! '
        if show_camera_name and camera_name else ""
    )
    return (
        "gst-launch-1.0 -e "
        + f"input-selector name=cctv_splash_selector sync-streams=false ! tee name=monitor_out "
        + "monitor_out. ! queue max-size-buffers=2 leaky=downstream ! kmssink sync=false "
        + f"monitor_out. ! {_preview_branch(preview_id, preview_width, preview_height)} "
        + " ".join(branches)
        + f" compositor name=compositor ignore-inactive-pads=true {wait_for_tiles}background=black {positions} ! video/x-raw,format=I420,width={width},height={height},pixel-aspect-ratio=1/1,framerate={QUAD_FPS}/1 ! "
        + camera_overlay
        + 'textoverlay name=cctv_stats text="" silent=true font-desc="Sans 12" '
        + "halignment=left valignment=top xpad=18 ypad=18 shaded-background=true ! cctv_splash_selector.sink_0 "
        + f"{_splash_branch(width, height, QUAD_FPS)}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Print a Pi CCTV media pipeline")
    subparsers = parser.add_subparsers(dest="role", required=True)
    camera = subparsers.add_parser("camera")
    camera.add_argument("publish_url")
    camera.add_argument("--width", type=int, default=1920)
    camera.add_argument("--height", type=int, default=1080)
    camera.add_argument("--fps", type=int, default=30)
    camera.add_argument("--bitrate", type=int, default=6_000_000)
    monitor = subparsers.add_parser("monitor")
    monitor.add_argument("stream_url")
    quad = subparsers.add_parser("quad")
    quad.add_argument("stream_urls", nargs="+")
    args = parser.parse_args()
    if args.role == "camera":
        print(CameraMedia(args.publish_url, args.width, args.height, args.fps, args.bitrate).pipeline())
    elif args.role == "monitor":
        print(MonitorMedia(args.stream_url).pipeline())
    else:
        if len(args.stream_urls) > 4:
            parser.error("quad accepts at most four stream URLs")
        print(quad_pipeline(args.stream_urls))


if __name__ == "__main__":
    main()
