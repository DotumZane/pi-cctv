"""Run pretend camera Pis on a Mac or PC to load-test real monitor Pis.

Each virtual camera:

* publishes a labelled 1080p30 test picture (camera name and a running clock)
  to a camera relay running on this computer, the same relay configuration a
  camera Pi uses, including the on-demand ``<camera>/tile`` stream;
* joins the dashboard the way a new Pi does: it appears under pending devices
  and someone adopts it there, so this tool never needs a dashboard login;
* then checks in every few seconds as a current camera agent, so monitors read
  its video straight from this computer;
* copies its stream to the dashboard's media server like a camera Pi, for
  live views and recording (``--no-nvr`` turns this off).

Needs ``mediamtx`` and GStreamer (``gst-launch-1.0`` with x264enc, textoverlay
and rtspclientsink) on the PATH. State, including each camera's device token,
is kept in ``data/virtual-cameras.json`` (``data/`` is not committed).

    python3 -m cctv.virtual_cameras --count 3

Remove the cameras from the dashboard's Devices page when finished.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import ssl
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from . import __agent_version__
from .agent import _trusted_server, request
from .discovery import discover

ROOT = Path(__file__).resolve().parent.parent
RELAY_CONFIG = ROOT / "services" / "pi-cctv-relay.yml"
TILE_SCRIPT = ROOT / "scripts" / "pi-cctv-tile-stream.sh"
CHECK_IN_SECONDS = 5
# Distinct moving test pictures so each camera is easy to tell apart on a monitor.
PATTERNS = ("smpte", "ball", "pinwheel", "circular", "gradient", "checkers-8", "zone-plate", "spokes")


def relay_config_text(rtsp_port: int = 8554) -> str:
    """The camera Pi relay configuration, pointed at this checkout's tile script."""
    text = RELAY_CONFIG.read_text()
    text = text.replace("/opt/pi-cctv/scripts/pi-cctv-tile-stream.sh", str(TILE_SCRIPT))
    return text.replace("rtspAddress: :8554", f"rtspAddress: :{rtsp_port}")


def publisher_command(camera_id: str, label: str, index: int, rtsp_port: int = 8554,
                      width: int = 1920, height: int = 1080, fps: int = 30, bitrate_kbps: int = 6000) -> list[str]:
    """gst-launch arguments for one camera's labelled test picture, encoded like a camera Pi."""
    pattern = PATTERNS[index % len(PATTERNS)]
    return [
        "gst-launch-1.0", "-e",
        "videotestsrc", "is-live=true", f"pattern={pattern}", "!",
        f"video/x-raw,width={width},height={height},framerate={fps}/1", "!",
        "textoverlay", f"text={label}", "font-desc=Sans 48", "valignment=top", "halignment=left",
        "shaded-background=true", "!",
        "clockoverlay", "time-format=%H:%M:%S", "font-desc=Sans 40", "valignment=bottom", "halignment=right",
        "shaded-background=true", "!",
        "videoconvert", "!", "x264enc", "tune=zerolatency", "speed-preset=ultrafast", f"bitrate={bitrate_kbps}",
        f"key-int-max={fps}", "!", "video/x-h264,profile=main", "!", "h264parse", "config-interval=1", "!",
        "rtspclientsink", f"location=rtsp://127.0.0.1:{rtsp_port}/{camera_id}", "protocols=tcp",
    ]


def forwarder_command(camera_id: str, media_server: str, rtsp_port: int = 8554) -> list[str]:
    """Copy the camera stream to the dashboard's media server (live views and recording), as a camera Pi does."""
    return ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning", "-rtsp_transport", "tcp",
            "-i", f"rtsp://127.0.0.1:{rtsp_port}/{camera_id}", "-map", "0:v:0", "-c:v", "copy", "-an",
            "-f", "rtsp", "-rtsp_transport", "tcp", f"rtsp://{media_server}:8554/{camera_id}"]


def heartbeat_payload() -> dict:
    return {
        "runtime": "v1", "agent_version": __agent_version__, "virtual": True,
        "metrics": {"camera_module_detected": True},
        "direct_rtsp_ready": True, "tile_stream_ready": True,
        "recent_logs": [], "system_warnings": [],
    }


class StateFile:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()
        try:
            self.data = json.loads(path.read_text())
        except (OSError, ValueError):
            self.data = {}
        self.data.setdefault("cameras", {})

    def camera(self, pairing_id: str) -> dict:
        with self.lock:
            camera = self.data["cameras"].setdefault(pairing_id, {})
            camera.setdefault("secret", secrets.token_urlsafe(32))
            self._save()
            return dict(camera)

    def update(self, pairing_id: str, **values) -> None:
        with self.lock:
            self.data["cameras"].setdefault(pairing_id, {}).update(values)
            self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".virtual-cameras-", dir=self.path.parent, text=True)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                json.dump(self.data, stream, indent=2)
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


class VirtualCamera(threading.Thread):
    def __init__(self, index: int, pairing_id: str, server: dict, state: StateFile, ca_dir: Path,
                 rtsp_port: int, stop: threading.Event, forward_to_nvr: bool = True) -> None:
        super().__init__(daemon=True, name=pairing_id)
        self.index, self.pairing_id, self.server, self.state = index, pairing_id, server, state
        self.ca_dir, self.rtsp_port, self.stop = ca_dir, rtsp_port, stop
        self.forward_to_nvr = forward_to_nvr
        self.publisher: subprocess.Popen | None = None
        self.forwarder: subprocess.Popen | None = None
        self.publisher_started = 0.0

    def log(self, message: str) -> None:
        print(f"[{self.pairing_id}] {message}", flush=True)

    def run(self) -> None:
        context = _trusted_server(self.server, self.ca_dir)
        saved = self.state.camera(self.pairing_id)
        while not self.stop.is_set() and not saved.get("device_token"):
            saved = self._try_adoption(saved, context)
            if not saved.get("device_token"):
                self.stop.wait(5)
        if self.stop.is_set():
            return
        device_id, token = saved["device_id"], saved["device_token"]
        self.log(f"adopted as {device_id}; publishing rtsp://<this computer>:{self.rtsp_port}/{device_id}")
        warned = False
        while not self.stop.is_set():
            self._keep_publishing(device_id, saved.get("name") or device_id)
            try:
                request(f"{self.server['url']}/api/devices/{device_id}/heartbeat", "POST",
                        heartbeat_payload(), token, context=context)
                commands = request(f"{self.server['url']}/api/devices/{device_id}/commands", "GET",
                                   token=token, context=context).get("commands", [])
                for command in commands:
                    self.log(f"ignoring dashboard command {command.get('command')!r} (virtual camera)")
                warned = False
            except Exception as error:  # noqa: BLE001 - keep checking in through outages
                if not warned:
                    self.log(f"dashboard check-in failed: {error}; retrying")
                    warned = True
            self.stop.wait(CHECK_IN_SECONDS)
        self._stop_publisher()

    def _try_adoption(self, saved: dict, context) -> dict:
        try:
            request(f"{self.server['url']}/api/enroll/discovered", "POST",
                    {"id": self.pairing_id, "name": self.pairing_id,
                     "metadata": {"hostname": self.pairing_id, "agent_version": __agent_version__, "virtual": True}},
                    pairing=saved["secret"], context=context)
            claim = request(f"{self.server['url']}/api/enroll/discovered/{self.pairing_id}", "GET",
                            pairing=saved["secret"], context=context)
        except Exception as error:  # noqa: BLE001
            self.log(f"dashboard not ready: {error}")
            return saved
        if claim.get("status") != "adopted":
            if not saved.get("announced"):
                self.log("waiting: adopt it as a camera on the dashboard's Devices page")
                self.state.update(self.pairing_id, announced=True)
                saved["announced"] = True
            return saved
        if claim.get("kind") != "camera":
            self.log(f"adopted as a {claim.get('kind')}; only cameras are simulated, so this one stays idle")
            self.stop.wait(3600)
            return saved
        self.state.update(self.pairing_id, device_id=claim["id"], name=claim.get("name", claim["id"]),
                          device_token=claim["device_token"], server=self.server["url"])
        return self.state.camera(self.pairing_id)

    def _keep_publishing(self, device_id: str, label: str) -> None:
        if self.publisher is None or self.publisher.poll() is not None:
            if self.publisher is not None:
                self.log("test picture stopped; restarting it")
            self.publisher = subprocess.Popen(
                publisher_command(device_id, label, self.index, self.rtsp_port),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )
            self.publisher_started = time.monotonic()
        # Give the test picture a moment to reach the relay before copying it on.
        if (self.forward_to_nvr and time.monotonic() - self.publisher_started > 3
                and (self.forwarder is None or self.forwarder.poll() is not None)):
            if self.forwarder is not None:
                self.log("copy to the dashboard media server stopped; restarting it")
            self.forwarder = subprocess.Popen(
                forwarder_command(device_id, self.server["media_server"], self.rtsp_port),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
            )

    def _stop_publisher(self) -> None:
        for process in (self.forwarder, self.publisher):
            if process is not None and process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGINT)
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def choose_server(url: str) -> dict:
    """The dashboard to join: the one named by ``url``, or the only one found on the LAN."""
    if url:
        # Named directly, so nothing is broadcast. The certificate authority the
        # dashboard serves is pinned on first use, as LAN discovery would pin it.
        url = url.rstrip("/")
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            sys.exit("--server must be the dashboard's device address, for example https://192.168.10.10:8443")
        with urllib.request.urlopen(f"{url}/ca.crt", timeout=8, context=ssl._create_unverified_context()) as response:
            ca_sha256 = hashlib.sha256(response.read(16384)).hexdigest()
        return {"url": url, "name": parsed.hostname, "media_server": parsed.hostname, "ca_sha256": ca_sha256}
    servers = discover()
    if not servers:
        sys.exit("No Pi CCTV dashboard answered LAN discovery. Is this computer on the camera network?")
    if len(servers) > 1:
        sys.exit("Several dashboards answered; pick one with --server: "
                 + ", ".join(server["url"] for server in servers))
    return servers[0]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--count", type=int, default=3, help="number of virtual cameras (default 3)")
    parser.add_argument("--prefix", default=f"virtual-{socket.gethostname().split('.')[0].lower()}-cam",
                        help="pending device name prefix")
    parser.add_argument("--server", default="", help="dashboard device address, e.g. https://192.168.10.10:8443 (default: find it on the LAN)")
    parser.add_argument("--rtsp-port", type=int, default=8554)
    parser.add_argument("--no-nvr", action="store_true",
                        help="do not copy the streams to the dashboard (no live views or recording)")
    parser.add_argument("--state", type=Path, default=ROOT / "data" / "virtual-cameras.json")
    args = parser.parse_args()
    for tool in ("mediamtx", "gst-launch-1.0"):
        if not shutil.which(tool):
            sys.exit(f"{tool} is required on the PATH")
    server = choose_server(args.server)
    print(f"Using dashboard {server['name']} at {server['url']}", flush=True)

    relay_dir = Path(tempfile.mkdtemp(prefix="pi-cctv-virtual-relay-"))
    (relay_dir / "relay.yml").write_text(relay_config_text(args.rtsp_port))
    relay = subprocess.Popen(["mediamtx", str(relay_dir / "relay.yml")], start_new_session=True)
    print(f"Camera relay listening on RTSP port {args.rtsp_port}", flush=True)
    time.sleep(1)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    state = StateFile(args.state)
    cameras = [
        VirtualCamera(index, f"{args.prefix}-{index + 1}", server, state, args.state.parent / "virtual-camera-cas",
                      args.rtsp_port, stop, forward_to_nvr=not args.no_nvr)
        for index in range(args.count)
    ]
    for camera in cameras:
        camera.start()
    try:
        while not stop.is_set():
            if relay.poll() is not None:
                print("Camera relay stopped; exiting", flush=True)
                break
            stop.wait(1)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        for camera in cameras:
            camera.join(timeout=8)
        if relay.poll() is None:
            os.killpg(relay.pid, signal.SIGTERM)
            relay.wait(timeout=5)
        shutil.rmtree(relay_dir, ignore_errors=True)
        print("Virtual cameras stopped", flush=True)


if __name__ == "__main__":
    main()
