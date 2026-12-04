"""Unattended device runtime for camera and monitor Raspberry Pis."""

from __future__ import annotations

import json
import glob
import re
import fcntl
import subprocess
from . import __agent_version__
import time
import urllib.error
import urllib.request
import urllib.parse
import os
import signal
import shutil
import socket
import platform
import datetime
import sys
import tempfile
import secrets
import ipaddress
import threading
from shlex import quote
from pathlib import Path
from dataclasses import dataclass
from typing import Callable

from .media import CameraMedia, MonitorMedia, idle_monitor_pipeline, quad_pipeline
from . import apt_cache, diagnostics, journal_keep, time_sync


LOCAL_DISCOVERY_PORT = 37981
LOCAL_DISCOVERY_REQUEST = "PI-CCTV-DISCOVER-1"
CAMERA_PROBE_INTERVAL = 30.0
# The dashboard holds a change wait open for up to 20 s; allow for a slow reply.
# A monitor player that exits this soon after starting counts as a quick exit.
QUICK_EXIT_SECONDS = 30
CHANGE_WAIT_SECONDS = 20
# Size of the camera relay's on-demand <camera>/tile stream (pi-cctv-tile-stream.sh).
TILE_STREAM_WIDTH = 960
TILE_STREAM_HEIGHT = 540
CHANGE_WAIT_TIMEOUT = CHANGE_WAIT_SECONDS + 10
_camera_probe_at = 0.0
_camera_probe_result: bool | None = None


def discover_camera_source(camera_id: str, timeout: float = 0.6) -> str | None:
    """Find an assigned camera on the local broadcast domain without the server."""
    request = f"{LOCAL_DISCOVERY_REQUEST} {camera_id}".encode("utf-8")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", 0))
            sock.settimeout(timeout)
            sock.sendto(request, ("255.255.255.255", LOCAL_DISCOVERY_PORT))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                try:
                    response, address = sock.recvfrom(512)
                except socket.timeout:
                    break
                fields = response.decode("utf-8", "replace").split()
                if len(fields) == 3 and fields[:2] == ["PI-CCTV-CAMERA-1", camera_id]:
                    try:
                        return str(ipaddress.ip_address(address[0]))
                    except ValueError:
                        return None
    except OSError as exc:
        print(f"Local camera discovery unavailable: {exc}", flush=True)
    return None


def camera_relay_reachable(address: str, timeout: float = 0.25) -> bool:
    """Check only the local relay port; this does not depend on the dashboard."""
    try:
        with socket.create_connection((address, 8554), timeout=timeout):
            return True
    except OSError:
        return False


class LocalCameraDiscoveryResponder:
    """Answer monitor discovery broadcasts using the camera Pi's local address."""

    def __init__(self, device_id: str) -> None:
        self.device_id = device_id
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name="cctv-local-discovery", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.bind(("", LOCAL_DISCOVERY_PORT))
                sock.settimeout(0.5)
                while not self.stop.is_set():
                    try:
                        request, address = sock.recvfrom(512)
                    except socket.timeout:
                        continue
                    if request.decode("utf-8", "replace") != f"{LOCAL_DISCOVERY_REQUEST} {self.device_id}":
                        continue
                    sock.sendto(f"PI-CCTV-CAMERA-1 {self.device_id} 8554".encode("utf-8"), address)
        except OSError as exc:
            print(f"Local camera discovery responder unavailable: {exc}", flush=True)

    def close(self) -> None:
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=1)


def _command_output(result: subprocess.CompletedProcess, limit: int = 700) -> str:
    """Return a short diagnostic tail from a fixed local helper command."""
    output = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part and part.strip())
    return output[-limit:]


def start_monitor_splash_setup(role: str, install_dir: Path = Path("/opt/pi-cctv"),
                               boot_cmdline: Path = Path("/boot/firmware/cmdline.txt")) -> None:
    """Configure the boot image independently of the live monitor pipeline."""
    script = install_dir / "scripts/install-monitor-splash.sh"
    if role != "monitor" or not boot_cmdline.is_file() or not script.is_file() or os.geteuid() != 0:
        return
    result = subprocess.run([
        "systemd-run", "--quiet", "--no-block", "--collect",
        f"--unit=pi-cctv-monitor-splash-{os.getpid()}",
        f"--setenv=CCTV_INSTALL_DIR={install_dir}",
        "/bin/bash", str(script),
    ], capture_output=True, text=True, timeout=10, check=False)
    if result.returncode:
        print(f"Unable to start monitor splash setup: {_command_output(result)}", flush=True)


def start_system_tuning(install_dir: Path = Path("/opt/pi-cctv")) -> None:
    """Apply the boot-speed and SD-card-wear settings once per version, off the video path."""
    script = install_dir / "scripts/tune-pi-system.sh"
    if not script.is_file() or os.geteuid() != 0:
        return
    result = subprocess.run([
        "systemd-run", "--quiet", "--no-block", "--collect",
        f"--unit=pi-cctv-system-tuning-{os.getpid()}",
        f"--setenv=CCTV_INSTALL_DIR={install_dir}",
        "/bin/bash", str(script),
    ], capture_output=True, text=True, timeout=10, check=False)
    if result.returncode:
        print(f"Unable to start system tuning: {_command_output(result)}", flush=True)


# Boot settings that are only meant for troubleshooting. Left on, they slow
# every boot and write far more to the SD card.
DEBUG_BOOT_OPTIONS = ("debug", "loglevel=7", "loglevel=8", "systemd.log_level=debug", "udev.log_level=debug",
                      "rd.udev.log_level=debug", "systemd.log_target=console", "systemd.show_status=1",
                      "systemd.default_standard_output=journal+console",
                      "systemd.default_standard_error=journal+console")


def system_warnings(cmdline_path: Path = Path("/proc/cmdline")) -> list[str]:
    """Return plain-language warnings about settings that hurt boot time or the SD card."""
    try:
        options = cmdline_path.read_text().split()
    except OSError:
        return []
    found = [option for option in options if option in DEBUG_BOOT_OPTIONS]
    if not found:
        return []
    return [f"Troubleshooting boot logging is on ({', '.join(found)}); it slows boot and wears the SD card"]


def system_tuning_summary(path: Path = Path("/var/lib/pi-cctv/system-tuning.json")) -> dict:
    try:
        summary = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return summary if isinstance(summary, dict) else {}


def camera_module_detected(force: bool = False) -> bool | None:
    """Return whether libcamera currently sees a camera sensor.

    The probe is deliberately cached because it starts a camera utility and
    should not run on every five-second heartbeat. ``None`` means neither
    supported utility was installed, so an older or unusual Pi is not falsely
    reported as missing its camera.
    """
    global _camera_probe_at, _camera_probe_result
    now = time.monotonic()
    if not force and now - _camera_probe_at < CAMERA_PROBE_INTERVAL:
        return _camera_probe_result
    # Do not start a second libcamera client while the live encoder owns the
    # sensor. Besides being unnecessary for health status, --list-cameras can
    # race the encoder immediately after boot and report that the camera is
    # already in use.
    try:
        capture = subprocess.run(
            ["pgrep", "-x", "rpicam-vid"], capture_output=True, text=True,
            timeout=2, check=False,
        )
        if capture.returncode == 0:
            _camera_probe_at = now
            _camera_probe_result = True
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    for utility in ("rpicam-hello", "libcamera-hello"):
        try:
            result = subprocess.run(
                [utility, "--list-cameras"], capture_output=True, text=True,
                timeout=8, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        _camera_probe_at = now
        _camera_probe_result = result.returncode == 0
        return _camera_probe_result
    _camera_probe_at = now
    _camera_probe_result = None
    return None


_network_sample: dict = {}


def network_rate_metrics(clock: Callable[[], float] = time.monotonic,
                         read: Callable[[], str] | None = None) -> dict[str, float]:
    """Upload/download rate of the busiest interface since the previous call (one heartbeat)."""
    try:
        counters = diagnostics.interface_bytes(read or (lambda: open("/proc/net/dev").read()))
    except OSError:
        return {}
    moment = clock()
    previous, previous_at = _network_sample.get("counters"), _network_sample.get("at")
    if previous and previous_at is not None and moment - previous_at < 1:
        return {}  # Too soon after another reading to give a steady rate; keep the older sample.
    _network_sample.update(counters=counters, at=moment)
    if not previous or previous_at is None or moment - previous_at > 120:
        return {}
    elapsed = moment - previous_at
    rates = []
    for name, (received, sent) in counters.items():
        if name in previous:
            down = max(0, received - previous[name][0]) * 8 / elapsed / 1_000_000
            up = max(0, sent - previous[name][1]) * 8 / elapsed / 1_000_000
            rates.append((up + down, up, down))
    if not rates:
        return {}
    _total, up, down = max(rates)
    return {"network_tx_mbps": round(up, 2), "network_rx_mbps": round(down, 2)}


def throttled_flags(run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> int | None:
    """The Pi firmware's throttling flags (vcgencmd get_throttled), or None off a Pi.

    Bits 0-3 are happening now (0 under-voltage, 1 clock capped, 2 throttled,
    3 soft temperature limit); bits 16-19 are the same since boot.
    """
    vcgencmd = shutil.which("vcgencmd")
    if not vcgencmd:
        return None
    try:
        output = run([vcgencmd, "get_throttled"], capture_output=True, text=True, timeout=2, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"throttled=(0x[0-9a-fA-F]+)", output or "")
    return int(match.group(1), 16) if match else None


def system_metrics(include_camera: bool = False, include_display: bool = False) -> dict[str, float | int | bool]:
    metrics: dict[str, float | int | bool] = {}
    flags = throttled_flags()
    if flags is not None:
        metrics["throttled"] = flags
    try:
        metrics["cpu_temperature_c"] = round(int(open("/sys/class/thermal/thermal_zone0/temp").read()) / 1000, 1)
    except (OSError, ValueError):
        pass
    try:
        metrics["load_1m"] = float(open("/proc/loadavg").read().split()[0])
    except (OSError, ValueError, IndexError):
        pass
    try:
        memory = {line.split(":", 1)[0]: int(line.split()[1]) for line in open("/proc/meminfo") if ":" in line}
        if "MemTotal" in memory and "MemAvailable" in memory:
            metrics["memory_used_percent"] = round((1 - memory["MemAvailable"] / memory["MemTotal"]) * 100, 1)
    except (OSError, ValueError, IndexError):
        pass
    try:
        metrics["uptime_seconds"] = int(float(open("/proc/uptime").read().split()[0]))
    except (OSError, ValueError, IndexError):
        pass
    try:
        usage = shutil.disk_usage("/")
        metrics["disk_used_percent"] = round(100 * usage.used / usage.total, 1)
    except (OSError, ZeroDivisionError):
        pass
    metrics.update(network_rate_metrics())
    if include_camera:
        detected = camera_module_detected()
        if detected is not None:
            metrics["camera_module_detected"] = detected
    if include_display:
        metrics["display_detected"] = display_detected()
    return metrics


def connected_displays(fallback: bool = True) -> list[dict[str, str]]:
    """Return connected DRM display outputs, using stable connector names."""
    def add_mode(display: dict[str, str]) -> dict[str, str]:
        connector = display.get("id", "")
        if connector.startswith("card"):
            paths = [f"/sys/class/drm/{connector}/mode", f"/sys/class/drm/{connector}/modes"]
        else:
            paths = sorted(glob.glob(f"/sys/class/drm/card*-{connector}/mode"))
            paths += sorted(glob.glob(f"/sys/class/drm/card*-{connector}/modes"))
        for path in paths:
            try:
                lines = open(path).read().splitlines()
            except OSError:
                continue
            for line in lines:
                match = re.fullmatch(r"\s*(\d+)x(\d+)\s*", line)
                if match:
                    display["width"], display["height"] = match.groups()
                    return display
        return display

    displays = []
    try:
        modetest = subprocess.run(["modetest", "-M", "vc4", "-c"], capture_output=True, text=True, timeout=5, check=False).stdout
        for match in re.finditer(r"^\s*(\d+)\s+\d+\s+connected\s+(\S+)", modetest, re.MULTILINE):
            displays.append(add_mode({"id": match.group(2), "name": match.group(2).replace("-", " "), "connector_id": match.group(1)}))
    except (OSError, subprocess.SubprocessError):
        pass
    if displays:
        return displays
    for status_path in sorted(glob.glob("/sys/class/drm/card*-*/status")):
        try:
            if open(status_path).read().strip() != "connected":
                continue
        except OSError:
            continue
        connector = status_path.rsplit("/", 2)[-2]
        displays.append(add_mode({"id": connector, "name": connector.replace("-", " ")}))
    return displays or ([{"id": "primary", "name": "Display 1"}] if fallback else [])


def display_detected() -> bool:
    """Return whether a physical display is currently reported by DRM."""
    return bool(connected_displays(fallback=False))


def collect_diagnostics(role: str, device_id: str, media_server: str, processes: list | None = None) -> dict:
    """Collect bounded, read-only health details suitable for a dashboard report."""
    # The verdict goes first so a downloaded report opens with the answer.
    result = {"summary": {}, "collected_at": datetime.datetime.now(datetime.timezone.utc).isoformat(), "device_id": device_id,
              "hostname": socket.gethostname(), "role": role, "platform": platform.platform(), "agent_version": __agent_version__,
              "metrics": system_metrics(include_camera=role == "camera", include_display=role == "monitor"),
              "displays": connected_displays() if role == "monitor" else []}
    disks=[]
    for path in ("/", "/data", "/var/lib/mediamtx"):
        if os.path.exists(path):
            try:
                usage=shutil.disk_usage(path); disks.append({"path":path,"total_bytes":usage.total,"free_bytes":usage.free,"used_percent":round(100*usage.used/usage.total,1)})
            except OSError: pass
    result["storage"]=disks
    try:
        with socket.create_connection((media_server,8554),timeout=2): reachable=True
    except OSError: reachable=False
    result["network"]={"media_server":media_server,"rtsp_port_8554_reachable":reachable}
    result["media_processes"]=[{"running":p.poll() is None,"pid":p.pid} for p in (processes or [])]
    checks=[]
    # MediaMTX and recording run on the dashboard host. A Pi report must only
    # check services that are actually expected to be local to the device.
    for service in (("pi-cctv-agent", "pi-cctv-relay") if role == "camera" else ("pi-cctv-agent",)):
        try:
            p=subprocess.run(["systemctl","is-active",service],capture_output=True,text=True,timeout=3,check=False)
            checks.append({"service":service,"active":p.stdout.strip()=="active","state":p.stdout.strip() or "unknown"})
        except (OSError,subprocess.SubprocessError): checks.append({"service":service,"active":False,"state":"unavailable"})
    result["services"]=checks
    result["system_warnings"] = system_warnings()
    result["system_tuning"] = system_tuning_summary()
    result["traffic"] = diagnostics.network_traffic()
    lines = diagnostics.journal_lines()
    result["events"] = diagnostics.log_events(lines)
    # Routine start-up chatter is dropped so the report keeps more real history.
    result["recent_logs"] = [line for line in lines if not diagnostics.is_noise(line)][-80:]
    result["summary"] = diagnostics.summarize(result)
    return result


def recent_logs() -> list[str]:
    try:
        result = subprocess.run(
            ["journalctl", "-u", "pi-cctv-agent", "-n", "80", "--no-pager", "-o", "short-iso"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        return result.stdout[-16000:].splitlines()
    except (OSError, subprocess.SubprocessError):
        return []


def collect_log_export(hours: int, limit: int = 500_000) -> list[str]:
    """Collect a bounded journal window for an on-demand dashboard download."""
    bounded_hours = max(1, min(int(hours), 168))
    try:
        result = subprocess.run(
            # The relay's log includes the camera's on-demand 2x2 tile stream.
            ["journalctl", "-u", "pi-cctv-agent", "-u", "pi-cctv-relay", "--since", f"{bounded_hours} hours ago",
             "--no-pager", "-o", "short-iso"],
            capture_output=True, text=True, timeout=20, check=False,
        )
        output = result.stdout[-limit:]
        if result.returncode:
            detail = _command_output(result)
            return [f"Unable to collect journal logs: {detail or result.returncode}"]
        return output.splitlines()
    except (OSError, subprocess.SubprocessError) as exc:
        return [f"Unable to collect journal logs: {exc}"]


def http_json(url: str, method: str = "GET", payload: dict | None = None, token: str = "", timeout: float = 10) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    if data:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def tile_stream_ready(relay_config: Path = Path("/etc/pi-cctv/relay.yml"),
                      install_dir: Path = Path("/opt/pi-cctv")) -> bool:
    """True when this camera's relay can make the small <camera>/tile stream for 2x2 tiles."""
    try:
        return ("pi-cctv-tile-stream.sh" in relay_config.read_text()
                and (install_dir / "scripts" / "pi-cctv-tile-stream.sh").is_file()
                and shutil.which("gst-launch-1.0") is not None)
    except OSError:
        return False


def camera_stream_published(media_server: str, device_id: str) -> bool:
    """Check RTSP metadata without opening a second camera video stream."""
    path = urllib.parse.quote(device_id, safe="")
    request = f"DESCRIBE rtsp://{media_server}:8554/{path} RTSP/1.0\r\nCSeq: 1\r\nAccept: application/sdp\r\n\r\n"
    try:
        with socket.create_connection((media_server, 8554), timeout=2) as connection:
            connection.settimeout(2)
            connection.sendall(request.encode("ascii"))
            status = connection.recv(128).split(b"\r\n", 1)[0]
    except OSError:
        return False
    return status.startswith(b"RTSP/1.0 200 ")


def _camera_url(camera_id: str, assignment: dict, media_server: str) -> str:
    """Prefer the camera's local relay; older servers can still use the NVR."""
    address = (assignment.get("camera_sources") or {}).get(camera_id, "")
    try:
        address = str(ipaddress.ip_address(address))
        if ":" in address:
            address = f"[{address}]"
    except ValueError:
        address = media_server
    return f"rtsp://{address}:8554/{urllib.parse.quote(camera_id, safe='')}"


def _assignment_camera_name(assignment: dict) -> str:
    """Return the saved display name for the assigned camera(s)."""
    try:
        cameras = json.loads(assignment.get("cameras", "[]")) if isinstance(assignment.get("cameras"), str) else assignment.get("cameras", [])
    except (TypeError, json.JSONDecodeError):
        cameras = []
    names = assignment.get("camera_names") or {}
    return " · ".join(str(names.get(camera_id, camera_id)) for camera_id in cameras if camera_id)


def _assignment_camera_names(assignment: dict) -> list[str]:
    """Return saved display names in the same order as assigned cameras."""
    try:
        cameras = json.loads(assignment.get("cameras", "[]")) if isinstance(assignment.get("cameras"), str) else assignment.get("cameras", [])
    except (TypeError, json.JSONDecodeError):
        cameras = []
    names = assignment.get("camera_names") or {}
    # Empty 2×2 tiles stay in place ("") so each name lines up with its tile.
    return [str(names.get(camera_id, camera_id)) if camera_id else "" for camera_id in cameras]


def command_for_assignment(assignment: dict, media_server: str, settings: dict | None = None) -> str | None:
    settings = settings or {}
    cameras = json.loads(assignment.get("cameras", "[]")) if isinstance(assignment.get("cameras"), str) else assignment.get("cameras", [])
    cameras = [camera if isinstance(camera, str) else "" for camera in cameras] if isinstance(cameras, list) else []
    if not any(cameras):
        width, height = _monitor_output_size(settings)
        return idle_monitor_pipeline(preview_id=settings.get("preview_id", "default"),
                                     width=width or 1280, height=height or 720)
    # An empty 2×2 tile is "" and stays empty, so later cameras keep their tile.
    urls = [_camera_url(camera, assignment, media_server) if camera else None for camera in cameras]
    camera_name = _assignment_camera_name(assignment) or settings.get("camera_name", "")
    width, height = _monitor_output_size(settings)
    if assignment.get("layout", "single") == "2x2":
        width, height = _quad_output_size(settings)
        if width // 2 <= TILE_STREAM_WIDTH and height // 2 <= TILE_STREAM_HEIGHT:
            # A tile this small gains nothing from the full camera stream; the
            # camera's small tile stream is a quarter of the decoding work.
            tile_cameras = set(assignment.get("tile_sources") or [])
            urls = [f"{url}/tile" if url and camera in tile_cameras and (assignment.get("camera_sources") or {}).get(camera)
                    else url for camera, url in zip(cameras, urls)]
        return quad_pipeline(urls, width, height, preview_id=settings.get("preview_id", "default"),
                             scale_mode=settings.get("scale_mode", "fit"),
                             show_camera_name=settings.get("show_camera_name", False), camera_name=camera_name,
                             camera_names=_assignment_camera_names(assignment),
                             basic=bool(settings.get("basic_quad")))
    return MonitorMedia(
        next(url for url in urls if url), fullscreen=settings.get("kiosk", True), width=width, height=height,
        scale_mode=settings.get("scale_mode", "fit"),
        orientation=settings.get("orientation", 0), show_camera_name=settings.get("show_camera_name", False),
        show_timestamp=settings.get("show_timestamp", False), camera_name=camera_name,
        preview_id=settings.get("preview_id", "default"),
    ).pipeline()


def commands_for_assignment(assignment: dict, media_server: str, settings: dict | None = None) -> list[str]:
    """Build one monitor pipeline per physical output when configured."""
    try:
        outputs = json.loads(assignment.get("outputs", "[]")) if isinstance(assignment.get("outputs"), str) else assignment.get("outputs", [])
    except json.JSONDecodeError:
        outputs = []
    if not outputs:
        command = command_for_assignment(assignment, media_server, settings)
        return [command] if command else []
    commands = []
    for output_index, output in enumerate(outputs):
        cameras = output.get("cameras", []) if isinstance(output, dict) else []
        connector_id = output.get("connector_id") if isinstance(output, dict) else None
        if cameras:
            settings = settings or {}
            width, height = _monitor_output_size(settings, connector_id)
            output_assignment = {**assignment, "cameras": json.dumps(cameras)}
            camera_name = _assignment_camera_name(output_assignment) or settings.get("camera_name", "")
            commands.append(MonitorMedia(
                _camera_url(cameras[0], assignment, media_server), connector_id=connector_id,
                fullscreen=settings.get("kiosk", True), width=width, height=height,
                scale_mode=settings.get("scale_mode", "fit"),
                orientation=settings.get("orientation", 0), show_camera_name=settings.get("show_camera_name", False),
                show_timestamp=settings.get("show_timestamp", False), camera_name=camera_name,
                preview_id=f"{settings.get('preview_id', 'monitor')}-{connector_id or output_index}",
            ).pipeline())
        else:
            width, height = _monitor_output_size(settings or {}, connector_id)
            commands.append(idle_monitor_pipeline(
                preview_id=f"{(settings or {}).get('preview_id', 'monitor')}-{connector_id or output_index}",
                connector_id=connector_id,
                width=width or 1280, height=height or 720,
            ))
    return commands


def managed_monitor_commands(commands: list[str], device_id: str, reconnect_seconds: int = 5,
                             fallback_url: str = "") -> list[str]:
    """Run monitor pipelines in the controllable GStreamer player process."""
    safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", device_id)[:80] or "monitor"
    control_file = f"/run/pi-cctv/monitor-stats-{safe_id}.json"
    wrapped = []
    for command in commands:
        prefix = "gst-launch-1.0 -e "
        if not command.startswith(prefix):
            raise ValueError("monitor pipeline must start with gst-launch-1.0 -e")
        pipeline = command[len(prefix):]
        fallback = f" --fallback-url {quote(fallback_url)}" if fallback_url else ""
        wrapped.append(
            "python3 -m cctv.monitor_player --control-file "
            f"{quote(control_file)} --reconnect-seconds {reconnect_seconds}{fallback} --pipeline {quote(pipeline)}"
        )
    return wrapped


def _monitor_output_size(settings: dict | None, connector_id: str | None = None) -> tuple[int | None, int | None]:
    settings = settings or {}
    if settings.get("auto_resolution", True):
        modes = settings.get("display_modes", {})
        mode = modes.get(str(connector_id)) if connector_id is not None else None
        mode = mode or settings.get("display_mode") or next(iter(modes.values()), None)
        if isinstance(mode, dict):
            try:
                width, height = int(mode.get("width")), int(mode.get("height"))
            except (TypeError, ValueError):
                return None, None
            if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
                return width, height
        return None, None
    return settings.get("width"), settings.get("height")


def _quad_output_size(settings: dict | None) -> tuple[int, int]:
    """Choose the current physical display size for the explicit 2×2 canvas."""
    settings = settings or {}
    width, height = _monitor_output_size(settings)
    if width and height:
        return width, height
    if settings.get("auto_resolution", True):
        for display in connected_displays():
            try:
                detected_width, detected_height = int(display.get("width", 0)), int(display.get("height", 0))
            except (TypeError, ValueError):
                continue
            if detected_width > 0 and detected_height > 0:
                return detected_width, detected_height
    return 1280, 720


def apply_monitor_schedule(assignment: dict, settings: dict, now: datetime.datetime | None = None) -> dict:
    """Return the schedule-selected camera layout, if an active weekly row matches."""
    if not settings.get("schedule_enabled"):
        return assignment
    current = now or datetime.datetime.now().astimezone()
    weekday = current.weekday()
    clock = current.strftime("%H:%M")
    for row in settings.get("schedules", []):
        if not isinstance(row, dict):
            continue
        day = row.get("day")
        start = row.get("start", "")
        end = row.get("end", "")
        if day == weekday and start < end and start <= clock < end:
            active = True
        elif start > end and ((day == weekday and clock >= start)
                              or (day == (weekday - 1) % 7 and clock < end)):
            active = True
        else:
            active = False
        if active:
            return {
                **assignment,
                "layout": row["layout"],
                "cameras": json.dumps(row["cameras"]),
                "outputs": "[]",
            }
    return assignment


@dataclass
class DeviceRuntime:
    role: str
    device_id: str
    name: str
    location: str
    server: str
    media_server: str
    heartbeat_interval: int = 5
    token: str = ""
    process_factory: Callable[..., subprocess.Popen] = subprocess.Popen

    def __post_init__(self) -> None:
        self.server = self.server.rstrip("/")
        self.media_server = self.media_server.rstrip("/")
        self.processes: list[subprocess.Popen] = []
        self.last_command: tuple[str, ...] | None = None
        self.last_preview_mtime_ns = 0
        self.media_retry_seconds = 5
        self.next_media_retry = 0.0
        self.last_preview_seen_mtime_ns = 0
        self.preview_started_ns = 0
        self.monitor_blanking_value: bool | None = None
        self.camera_requested_command: tuple[str, ...] | None = None
        self.camera_fallback_active = False
        self.camera_failures = 0
        self.camera_unpublished_checks = 0
        self.media_started_at = 0.0
        self.forwarder: subprocess.Popen | None = None
        # A monitor whose player keeps stopping right after it starts falls
        # back to the basic 2x2 pipeline for the life of this agent.
        self.quick_media_exits = 0
        self.basic_monitor_pipeline = False
        self.next_forward_retry = 0.0
        self.enrollment_pending = False
        self.next_enrollment_retry = 0.0
        self.discovery_responder: LocalCameraDiscoveryResponder | None = None
        self.runtime_cache_path = Path(os.environ.get("CCTV_RUNTIME_CACHE_FILE", "/var/lib/pi-cctv/runtime-cache.json"))
        self.pending_log_export: dict | None = None
        self.network_rollback_path = Path("/var/lib/pi-cctv/network-rollback.json")
        self.network_rollback_timer: threading.Timer | None = None
        # Set when the dashboard reports a change for this device, so the
        # main loop runs now instead of after its normal pause.
        self.wake = threading.Event()

    def _run_nmcli(self, args: list[str], timeout: int = 15) -> subprocess.CompletedProcess:
        return subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=timeout, check=False)

    def _restore_network_config(self, config: dict) -> tuple[bool, str]:
        profile = config.get("profile", "pi-cctv-setup-bridge")
        previous = config.get("previous", {})
        if not isinstance(previous, dict):
            return False, "saved network settings are invalid"
        args = ["connection", "modify", profile,
                "ipv4.method", str(previous.get("method", "auto")),
                "ipv4.addresses", str(previous.get("addresses", "")),
                "ipv4.gateway", str(previous.get("gateway", "")),
                "ipv4.dns", str(previous.get("dns", "")),
                "ipv4.ignore-auto-dns", str(previous.get("ignore-auto-dns", "no"))]
        result = self._run_nmcli(args)
        if result.returncode:
            return False, _command_output(result) or "NetworkManager rejected the rollback."
        result = self._run_nmcli(["connection", "up", profile], timeout=30)
        if result.returncode:
            return False, _command_output(result) or "NetworkManager could not reactivate the rollback profile."
        try:
            self.network_rollback_path.unlink(missing_ok=True)
        except OSError:
            pass
        return True, "previous network settings restored"

    def _network_rollback_expired(self) -> None:
        try:
            config = json.loads(self.network_rollback_path.read_text())
        except (OSError, ValueError):
            return
        if time.time() < float(config.get("expires_at", 0)):
            return
        ok, message = self._restore_network_config(config)
        print(f"Network configuration rollback {'completed' if ok else 'failed'}: {message}", flush=True)

    def _confirm_network_reconnect(self) -> None:
        if not self.network_rollback_path.exists():
            return
        try:
            config = json.loads(self.network_rollback_path.read_text())
            self.network_rollback_path.unlink(missing_ok=True)
            if self.network_rollback_timer:
                self.network_rollback_timer.cancel()
                self.network_rollback_timer = None
            print("Network configuration confirmed by a successful dashboard heartbeat", flush=True)
        except (OSError, ValueError):
            pass

    def apply_network_config(self, config: dict) -> tuple[bool, str]:
        """Safely configure the setup bridge, with an automatic rollback."""
        if not isinstance(config, dict) or config.get("mode") not in {"static", "dhcp"}:
            return False, "unsupported network configuration"
        profile = "pi-cctv-setup-bridge"
        check = self._run_nmcli(["-t", "-f", "NAME", "connection", "show"])
        if check.returncode or profile not in check.stdout.splitlines():
            return False, "the pi-cctv-setup-bridge NetworkManager profile was not found; no changes made"
        previous = {}
        for key in ("ipv4.method", "ipv4.addresses", "ipv4.gateway", "ipv4.dns", "ipv4.ignore-auto-dns"):
            result = self._run_nmcli(["-g", key, "connection", "show", profile])
            if result.returncode:
                return False, f"could not read the existing {key} setting; no changes made"
            previous[key.replace("ipv4.", "")] = result.stdout.strip()
        if config["mode"] == "dhcp":
            args = ["connection", "modify", profile, "ipv4.method", "auto", "ipv4.addresses", "", "ipv4.gateway", "", "ipv4.dns", "", "ipv4.ignore-auto-dns", "no"]
        else:
            address = config.get("address")
            prefix = config.get("prefix")
            gateway = config.get("gateway", "")
            dns = config.get("dns", [])
            try:
                interface = ipaddress.ip_interface(f"{address}/{int(prefix)}")
                if interface.version != 4 or not 8 <= int(prefix) <= 30 or (gateway and ipaddress.ip_address(gateway) not in interface.network):
                    raise ValueError
                if not isinstance(dns, list) or len(dns) > 3:
                    raise ValueError
                dns = [str(ipaddress.ip_address(item)) for item in dns]
            except (TypeError, ValueError):
                return False, "invalid static IPv4 settings; no changes made"
            args = ["connection", "modify", profile, "ipv4.method", "manual", "ipv4.addresses", f"{interface.ip}/{interface.network.prefixlen}", "ipv4.gateway", str(gateway), "ipv4.dns", " ".join(dns), "ipv4.ignore-auto-dns", "yes"]
        rollback = {"profile": profile, "previous": previous, "expires_at": time.time() + 90}
        try:
            self.network_rollback_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.network_rollback_path.write_text(json.dumps(rollback) + "\n")
            self.network_rollback_path.chmod(0o600)
        except OSError as exc:
            return False, f"could not create the rollback guard: {exc}"
        result = self._run_nmcli(args)
        if result.returncode:
            self._restore_network_config(rollback)
            return False, _command_output(result) or "NetworkManager rejected the requested settings"
        result = self._run_nmcli(["connection", "up", profile], timeout=30)
        if result.returncode:
            self._restore_network_config(rollback)
            return False, _command_output(result) or "NetworkManager could not activate the requested settings"
        if self.network_rollback_timer:
            self.network_rollback_timer.cancel()
        self.network_rollback_timer = threading.Timer(90, self._network_rollback_expired)
        self.network_rollback_timer.daemon = True
        self.network_rollback_timer.start()
        return True, "network settings applied; rollback will occur in 90 seconds unless the dashboard heartbeat succeeds"

    def _cached_config(self, settings: dict | None = None, assignment: dict | None = None) -> tuple[dict, dict]:
        """Persist the last authorized routing and settings for offline boots."""
        try:
            cached = json.loads(self.runtime_cache_path.read_text())
            if not isinstance(cached, dict) or cached.get("device_id") != self.device_id or cached.get("role") != self.role:
                cached = {}
        except (OSError, ValueError, AttributeError):
            cached = {}
        if settings is None and assignment is None:
            return cached.get("settings", {}), cached.get("assignment", {})
        previous = {key: cached.get(key) for key in ("device_id", "role", "settings", "assignment")}
        cached.update({"device_id": self.device_id, "role": self.role})
        if settings is not None:
            cached["settings"] = settings
        if assignment is not None:
            cached["assignment"] = assignment
        if previous == {key: cached.get(key) for key in previous}:
            return cached.get("settings", {}), cached.get("assignment", {})
        try:
            self.runtime_cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor, temporary = tempfile.mkstemp(prefix=".runtime-", dir=self.runtime_cache_path.parent, text=True)
            try:
                os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "w") as stream:
                    json.dump(cached, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.runtime_cache_path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        except OSError as exc:
            print(f"Unable to cache offline routing: {exc}", flush=True)
        return cached.get("settings", {}), cached.get("assignment", {})

    def _device_settings(self) -> dict:
        try:
            # Do not hold the monitor's local video startup behind a router
            # timeout when the dashboard is unavailable during boot.
            device = http_json(f"{self.server}/api/devices/{self.device_id}", token=self.token, timeout=2)
            settings = json.loads(device.get("metadata", "{}")).get("settings", {})
            self._cached_config(settings=settings)
            return settings
        except Exception as exc:
            settings, _ = self._cached_config()
            print(f"Dashboard settings unavailable; using saved settings: {exc}", flush=True)
            return settings

    def reconcile_forwarder(self) -> None:
        """Forward one local camera stream to the NVR without restarting capture."""
        if self.role != "camera" or not self.processes or any(p.poll() is not None for p in self.processes):
            return
        if self.forwarder and self.forwarder.poll() is None:
            return
        if time.monotonic() < self.next_forward_retry:
            return
        if not camera_relay_reachable(self.media_server, timeout=0.25):
            self.next_forward_retry = time.monotonic() + 10
            print(
                f"Media server {self.media_server}:8554 is unreachable; keeping the local camera stream available for direct monitors",
                flush=True,
            )
            return
        local = f"rtsp://127.0.0.1:8554/{urllib.parse.quote(self.device_id, safe='')}"
        remote = f"rtsp://{self.media_server}:8554/{urllib.parse.quote(self.device_id, safe='')}"
        args = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning", "-rtsp_transport", "tcp",
                "-i", local, "-map", "0:v:0", "-c:v", "copy", "-an", "-f", "rtsp", "-rtsp_transport", "tcp", remote]
        self.forwarder = self.process_factory(" ".join(quote(arg) for arg in args), shell=True, start_new_session=True)
        self.next_forward_retry = time.monotonic() + 10

    def enroll(self) -> None:
        http_json(f"{self.server}/api/devices", "POST", {
            "id": self.device_id,
            "kind": self.role,
            "name": self.name,
            "location": self.location,
        }, token=self.token)

    def retry_enrollment(self) -> None:
        """Retry dashboard enrollment without blocking local video startup."""
        if not self.enrollment_pending or time.monotonic() < self.next_enrollment_retry:
            return
        try:
            self.enroll()
        except Exception as exc:
            self.next_enrollment_retry = time.monotonic() + 10
            print(f"Enrollment unavailable; local media continues: {exc}", flush=True)
        else:
            self.enrollment_pending = False
            print("Dashboard enrollment restored", flush=True)

    def heartbeat(self) -> None:
        payload = {"runtime": "v1", "agent_version": __agent_version__,
                   "metrics": system_metrics(include_camera=self.role == "camera", include_display=self.role == "monitor"),
                   "recent_logs": recent_logs(), "system_warnings": system_warnings()}
        if self.role == "camera":
            payload["direct_rtsp_ready"] = camera_stream_published("127.0.0.1", self.device_id)
            payload["tile_stream_ready"] = tile_stream_ready()
        if self.role == "monitor":
            payload["displays"] = connected_displays()
        if self.pending_log_export:
            payload["log_export"] = self.pending_log_export
        http_json(f"{self.server}/api/devices/{self.device_id}/heartbeat", "POST", payload, self.token)
        self._confirm_network_reconnect()
        if self.pending_log_export:
            self.pending_log_export = None

    def report_maintenance(self, task: str, state: str, message: str, extra_details: dict | None = None) -> None:
        """Report an allowlisted maintenance task result to the dashboard."""
        try:
            http_json(
                f"{self.server}/api/devices/{urllib.parse.quote(self.device_id, safe='')}/maintenance/{task}",
                "POST", {"state": state, "details": {"message": message[:1000], **(extra_details or {})}}, self.token,
            )
        except Exception as exc:
            print(f"Unable to report {task} status to dashboard: {exc}", flush=True)

    def configure_package_cache(self) -> None:
        """Send OS package downloads through the dashboard's cache when it answers."""
        try:
            if apt_cache.configure(self.server):
                print("Pi OS package downloads will use the dashboard's package cache when it is reachable.", flush=True)
        except OSError as exc:
            print(f"Unable to configure the dashboard package cache: {exc}", flush=True)

    def configure_time_source(self) -> None:
        """Take the clock from the dashboard server, falling back to public time servers."""
        try:
            if time_sync.configure(self.server):
                time_sync.apply()
                print("Pi clock will sync from the dashboard server when it is reachable.", flush=True)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Unable to configure the dashboard time source: {exc}", flush=True)

    def configure_log_storage(self) -> None:
        """Keep the system log on the SD card so a reboot does not erase its history."""
        try:
            if journal_keep.configure():
                journal_keep.apply()
                print("System log will now be kept across reboots.", flush=True)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Unable to keep the system log across reboots: {exc}", flush=True)

    def change_server_address(self, new_server: str, new_media_server: str | None = None) -> tuple[bool, str]:
        """Verify the new dashboard with this device credential, then persist endpoints."""
        try:
            parsed = urllib.parse.urlsplit(new_server)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                    or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
                return False, "The management address must be an HTTPS origin, such as https://cctv.example:8443."
            parsed.port
            if new_media_server is not None:
                media = urllib.parse.urlsplit("//" + new_media_server)
                if (not media.hostname or media.username or media.password or media.path or media.query or media.fragment
                        or not re.fullmatch(r"[A-Za-z0-9.-]+", new_media_server)
                        or new_media_server.startswith(".") or new_media_server.endswith(".")
                        or ".." in new_media_server):
                    return False, "The media server must be a hostname or IP address without a scheme or path."
            target = new_server.rstrip("/")
            target_media = new_media_server or self.media_server
            payload = {
                "runtime": "v1", "agent_version": __agent_version__,
                "metrics": system_metrics(include_camera=self.role == "camera", include_display=self.role == "monitor"),
                "recent_logs": recent_logs(),
            }
            if self.role == "monitor":
                payload["displays"] = connected_displays()
            http_json(
                f"{target}/api/devices/{urllib.parse.quote(self.device_id, safe='')}/heartbeat",
                "POST", payload, self.token,
            )
            state_path = Path(os.environ.get("CCTV_AGENT_STATE_FILE", "/var/lib/pi-cctv/device.json"))
            state = {
                "kind": self.role, "id": self.device_id, "name": self.name,
                "location": self.location, "server": target,
                "media_server": target_media, "device_token": self.token,
            }
            state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(state_path.parent, 0o700)
            descriptor, temporary = tempfile.mkstemp(prefix=".device-", dir=state_path.parent, text=True)
            try:
                os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "w") as stream:
                    json.dump(state, stream)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, state_path)
                os.chmod(state_path, 0o600)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            self.server = target
            self.media_server = target_media
            self.configure_package_cache()
            self.configure_time_source()
            return True, f"Management and media addresses updated; authenticated heartbeat reached {target}."
        except Exception as exc:
            return False, f"The Pi stayed on its current server address: {exc}"

    def sync_setup_ap(self) -> tuple[bool, str]:
        """Fetch and apply the server-managed bridged Wi-Fi profile at startup."""
        if not self.server.startswith("https://"):
            return False, "Setup Wi-Fi profile sync requires an HTTPS server connection."
        try:
            profile = http_json(
                f"{self.server}/api/devices/{urllib.parse.quote(self.device_id, safe='')}/setup-ap",
                token=self.token,
            )
        except Exception as exc:
            print(f"Unable to sync setup Wi-Fi profile: {exc}", flush=True)
            return False, f"Could not download the server profile: {exc}"
        if not isinstance(profile, dict):
            print("Server returned an invalid setup Wi-Fi profile; it was not applied.", flush=True)
            return False, "The server returned an invalid setup Wi-Fi profile."

        state_dir = Path("/var/lib/pi-cctv/setup-ap")
        profile_path = Path("/var/lib/pi-cctv/setup-ap-profile.json")
        state_path = state_dir / "state"
        helper = Path("/opt/pi-cctv/scripts/setup-bridged-ap.sh")
        if not profile.get("enabled"):
            if state_path.exists():
                result = subprocess.run(["bash", str(helper), "--remove"], capture_output=True, text=True, timeout=90)
                if result.returncode:
                    detail = _command_output(result)
                    print(f"Unable to remove disabled setup Wi-Fi profile: {detail or result.returncode}", flush=True)
                    return False, f"Could not remove the setup Wi-Fi bridge (exit {result.returncode}). {detail}".strip()
            profile_path.unlink(missing_ok=True)
            return True, "The server profile is disabled; the Pi setup access point is removed."

        ssid = profile.get("ssid")
        password = profile.get("password")
        country = profile.get("country")
        channel = profile.get("channel")
        if (not isinstance(ssid, str) or not 1 <= len(ssid) <= 32
                or not isinstance(password, str) or not re.fullmatch(r"[\x20-\x7e]{8,63}", password)
                or not isinstance(country, str) or len(country) != 2
                or not isinstance(channel, int) or not 1 <= channel <= 11):
            print("Server returned an invalid setup Wi-Fi profile; it was not applied.", flush=True)
            return False, "The server returned invalid Wi-Fi settings; nothing was applied."

        serialized = json.dumps(profile, sort_keys=True, separators=(",", ":")) + "\n"
        try:
            if profile_path.read_text() == serialized and state_path.exists():
                health = subprocess.run(
                    ["bash", str(helper), "--status"],
                    capture_output=True, text=True, timeout=15,
                )
                if health.returncode == 0:
                    return True, "The saved setup Wi-Fi profile is already active and healthy."
                print("Saved setup Wi-Fi profile is present but its bridge is unhealthy; repairing it.", flush=True)
        except OSError:
            pass

        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(state_dir, 0o700)
        descriptor, temporary = tempfile.mkstemp(prefix=".server-profile-", dir=state_dir, text=True)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                stream.write(serialized)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, profile_path)
            os.chmod(profile_path, 0o600)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

        if state_path.exists():
            result = subprocess.run(["bash", str(helper), "--remove"], capture_output=True, text=True, timeout=90)
            if result.returncode:
                detail = _command_output(result)
                print(f"Unable to replace previous setup Wi-Fi profile: {detail or result.returncode}", flush=True)
                return False, f"Could not remove the previous setup Wi-Fi profile (exit {result.returncode}). {detail}".strip()
        result = subprocess.run(
            ["bash", str(helper), "--apply", "--config-file", str(profile_path), "--noninteractive"],
            capture_output=True, text=True, timeout=180,
        )
        if result.returncode:
            detail = _command_output(result)
            print(f"Setup Wi-Fi profile could not be applied: {detail or result.returncode}", flush=True)
            return False, f"Setup Wi-Fi could not be applied (exit {result.returncode}). {detail}".strip()
        print("Server-managed setup Wi-Fi profile applied.", flush=True)
        return True, "Server-managed setup Wi-Fi profile applied successfully."

    def sync_setup_ap_once_per_boot(self) -> None:
        """Avoid reconfiguring networking when systemd restarts the agent."""
        safe_device_id = re.sub(r"[^A-Za-z0-9_.-]", "_", self.device_id)[:96] or "device"
        marker_dir = Path("/run/pi-cctv")
        marker = marker_dir / f"setup-ap-synced-{safe_device_id}"
        try:
            marker_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
            with marker.open("x", encoding="ascii") as marker_file:
                marker_file.write("checked\n")
        except FileExistsError:
            return
        except OSError as exc:
            print(f"Unable to record setup Wi-Fi boot check; skipping network changes: {exc}", flush=True)
            return
        self.report_maintenance("setup-ap-sync", "running", "Checking the saved server profile.")
        ok, message = self.sync_setup_ap()
        self.report_maintenance("setup-ap-sync", "succeeded" if ok else "failed", message)

    def confirm_reboot_after_boot(self) -> None:
        """Confirm a queued reboot only after the operating system boot ID changes."""
        try:
            current_boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            url = f"{self.server}/api/devices/{urllib.parse.quote(self.device_id, safe='')}/maintenance/reboot"
            run = http_json(url, token=self.token).get("maintenance")
            if not isinstance(run, dict) or run.get("state") != "running":
                return
            previous_boot_id = (run.get("details") or {}).get("boot_id")
            if previous_boot_id and previous_boot_id != current_boot_id:
                self.report_maintenance("reboot", "succeeded", "Pi reboot completed and the agent is back online.", {"boot_id": current_boot_id})
        except Exception as exc:
            print(f"Unable to confirm previous reboot: {exc}", flush=True)

    def poll_commands(self) -> None:
        commands = http_json(f"{self.server}/api/devices/{self.device_id}/commands", token=self.token).get("commands", [])
        for command in commands:
            command_name = command.get("command")
            if command_name == "restart_media":
                self.stop_media()
                self.last_command = None
            elif command_name == "sync_setup_ap":
                print("Dashboard requested setup Wi-Fi synchronization", flush=True)
                self.report_maintenance("setup-ap-sync", "running", "Checking the saved server profile.")
                ok, message = self.sync_setup_ap()
                self.report_maintenance("setup-ap-sync", "succeeded" if ok else "failed", message)
            elif command_name == "show_stats":
                if self.role != "monitor":
                    print("Ignoring monitor stats request on a non-monitor device", flush=True)
                    continue
                safe_id = re.sub(r"[^A-Za-z0-9_.-]", "_", self.device_id)[:80] or "monitor"
                control_dir = Path(os.environ.get("CCTV_MONITOR_STATS_DIR", "/run/pi-cctv"))
                control_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
                control_path = control_dir / f"monitor-stats-{safe_id}.json"
                temporary_path = control_path.with_suffix(f".json.{os.getpid()}.tmp")
                temporary_path.write_text(json.dumps({"request_id": secrets.token_urlsafe(18)}) + "\n")
                temporary_path.chmod(0o600)
                temporary_path.replace(control_path)
                print("Monitor stats overlay requested for 60 seconds", flush=True)
            elif command_name == "collect_logs":
                payload = command.get("payload", {})
                try:
                    hours = max(1, min(int(payload.get("since_hours", 48)), 168))
                except (TypeError, ValueError, AttributeError):
                    hours = 48
                request_id = str(payload.get("request_id", ""))[:100]
                self.pending_log_export = {
                    "request_id": request_id,
                    "since_hours": hours,
                    "state": "succeeded",
                    "logs": collect_log_export(hours),
                    "collected_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                }
                print(f"Collected {hours}-hour system log export", flush=True)
            elif command_name == "change_server_address":
                payload = command.get("payload", {})
                new_server = payload.get("server") if isinstance(payload, dict) else None
                new_media_server = payload.get("media_server") if isinstance(payload, dict) else None
                previous_server = self.server
                self.report_maintenance("server-address", "running", "Checking the new dashboard address.")
                ok, message = self.change_server_address(new_server, new_media_server) if isinstance(new_server, str) else (False, "The command did not include a valid server address.")
                if ok:
                    try:
                        http_json(
                            f"{previous_server}/api/devices/{urllib.parse.quote(self.device_id, safe='')}/maintenance/server-address",
                            "POST", {"state": "succeeded", "details": {"message": message[:1000]}}, self.token,
                        )
                    except Exception as exc:
                        print(f"Unable to report server-address status to previous dashboard: {exc}", flush=True)
                else:
                    self.report_maintenance("server-address", "failed", message)
            elif command_name == "set_hostname":
                payload = command.get("payload", {})
                new_hostname = payload.get("hostname") if isinstance(payload, dict) else None
                if not isinstance(new_hostname, str) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", new_hostname):
                    print("Ignoring hostname change with an invalid hostname", flush=True)
                    continue
                result = subprocess.run(
                    ["hostnamectl", "set-hostname", new_hostname],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if result.returncode:
                    detail = _command_output(result) or str(result.returncode)
                    print(f"Unable to change hostname: {detail}", flush=True)
                else:
                    print(f"Hostname changed to {new_hostname}; the device ID remains {self.device_id}", flush=True)
            elif command_name == "configure_network":
                ok, message = self.apply_network_config(command.get("payload", {}))
                print(f"Network configuration {'applied' if ok else 'not applied'}: {message}", flush=True)
            elif command_name == "diagnostics":
                report = collect_diagnostics(self.role, self.device_id, self.media_server, self.processes)
                try:
                    http_json(f"{self.server}/api/devices/{self.device_id}/diagnostics", "POST", {"diagnostics": report}, self.token)
                except Exception as exc:
                    print(f"Unable to upload diagnostics: {exc}", flush=True)
            elif command_name == "update":
                print("Remote update requested", flush=True)
                self.report_maintenance("agent-update", "running", "Starting the approved CCTV software update.")
                update_unit = f"pi-cctv-agent-update-{os.getpid()}"
                result = subprocess.run([
                    "systemd-run", "--quiet", "--no-block", "--collect",
                    f"--unit={update_unit}", "--working-directory=/opt/pi-cctv",
                    sys.executable, "-m", "cctv.update",
                ], check=False, capture_output=True, text=True, timeout=10)
                if result.returncode:
                    detail = result.stderr.strip() or result.stdout.strip()
                    print(f"Unable to start update service: {detail or result.returncode}", flush=True)
                    self.report_maintenance("agent-update", "failed", f"Unable to start update service: {detail or result.returncode}")
                    continue
                print(f"Update service started as {update_unit}", flush=True)
                raise SystemExit(0)
            elif command_name == "update_os":
                print("Pi OS package update requested", flush=True)
                suffix = re.sub(r"[^A-Za-z0-9_.-]", "_", self.device_id)[:40] or "device"
                update_unit = f"pi-cctv-os-update-{suffix}"
                result = subprocess.run([
                    "systemd-run", "--quiet", "--no-block", "--collect",
                    f"--unit={update_unit}", "--working-directory=/opt/pi-cctv",
                    sys.executable, "-m", "cctv.os_update",
                ], check=False, capture_output=True, text=True, timeout=10)
                if result.returncode:
                    detail = result.stderr.strip() or result.stdout.strip() or str(result.returncode)
                    print(f"Unable to start Pi OS update service: {detail}", flush=True)
                    try:
                        http_json(
                            f"{self.server}/api/devices/{urllib.parse.quote(self.device_id, safe='')}/maintenance/os-update",
                            "POST", {"state": "failed", "details": {"output": f"Unable to start update service: {detail}"}}, self.token,
                        )
                    except Exception as exc:
                        print(f"Unable to report Pi OS update launch failure: {exc}", flush=True)
                    continue
                print(f"Pi OS update service started as {update_unit}", flush=True)
            elif command_name == "restart_agent":
                self.stop_media()
                self.last_command = None
                raise SystemExit("agent restart requested")
            elif command_name == "reboot":
                print("Reboot requested; stopping media and asking systemd to reboot", flush=True)
                self.stop_media()
                boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
                self.report_maintenance("reboot", "running", "Reboot requested; waiting for the Pi to return.", {"boot_id": boot_id})
                try:
                    subprocess.run(["systemctl", "reboot"], check=True, timeout=10)
                except (OSError, subprocess.SubprocessError) as exc:
                    self.report_maintenance("reboot", "failed", f"The Pi could not start rebooting: {exc}")
                    continue
                raise SystemExit("reboot requested")

    def desired_command(self, camera_size_override: tuple[int, int] | None = None) -> list[str]:
        if self.role == "camera":
            settings = self._device_settings()
            legacy_iso = settings.get("iso", 0)
            gain = settings.get("gain")
            if gain is None:
                gain = max(1.0, float(legacy_iso) / 100.0) if legacy_iso else 1.0
            exposure_profile = settings.get("exposure_profile")
            if exposure_profile is None:
                exposure_profile = "long" if settings.get("low_light_mode") == "on" else "normal"
            return [CameraMedia(
                f"rtsp://127.0.0.1:8554/{self.device_id}",
                width=camera_size_override[0] if camera_size_override else settings.get("width", 1920),
                height=camera_size_override[1] if camera_size_override else settings.get("height", 1080),
                fps=settings.get("fps", 30), bitrate=settings.get("bitrate", 6_000_000),
                flip_horizontal=settings.get("flip_horizontal", False), flip_vertical=settings.get("flip_vertical", False),
                brightness=settings.get("brightness", 0.0), contrast=settings.get("contrast", 1.0), saturation=settings.get("saturation", 1.0),
                sharpness=settings.get("sharpness", 1.0), exposure_mode=settings.get("exposure_mode", "auto"),
                shutter_us=settings.get("shutter_us", 10_000), gain=gain, exposure_profile=exposure_profile,
                white_balance=settings.get("white_balance", "auto"),
                keyframe_interval=settings.get("keyframe_interval", settings.get("fps", 30)),
                burn_timestamp=settings.get("burn_timestamp", False),
                h264_profile=settings.get("live_profile", "main"),
            ).pipeline()]
        settings = self._device_settings().copy()
        try:
            self.media_retry_seconds = max(1, min(120, int(settings.get("reconnect_seconds", 5))))
        except (TypeError, ValueError):
            self.media_retry_seconds = 5
        self.apply_monitor_blanking(settings.get("prevent_blanking", True))
        settings["camera_name"] = self.name
        settings["preview_id"] = self.device_id
        settings["basic_quad"] = self.basic_monitor_pipeline
        try:
            # Assignment refresh is best-effort; cached routing and local
            # camera discovery must start promptly during an offline boot.
            assignment = http_json(f"{self.server}/api/monitors/{self.device_id}/assignment", token=self.token, timeout=2)
            self._cached_config(assignment=assignment)
            assignment_online = True
        except Exception as exc:
            _, assignment = self._cached_config()
            assignment_online = False
            print(f"Dashboard assignment unavailable; using saved route: {exc}", flush=True)
        assignment = apply_monitor_schedule(assignment, settings)
        if self.role == "monitor":
            try:
                camera_ids = json.loads(assignment.get("cameras", "[]"))
            except (TypeError, json.JSONDecodeError):
                camera_ids = []
            changed = False
            sources = assignment.setdefault("camera_sources", {})
            for camera_id in camera_ids if isinstance(camera_ids, list) else []:
                if not isinstance(camera_id, str) or not camera_id:
                    continue
                current_source = sources.get(camera_id, "")
                if current_source and (assignment_online or camera_relay_reachable(current_source)):
                    continue
                discovered = discover_camera_source(camera_id)
                if discovered:
                    sources[camera_id] = discovered
                    changed = True
                    print(f"Discovered assigned camera {camera_id} at {discovered}", flush=True)
            if changed:
                self._cached_config(assignment=assignment)
        # The monitor player switches a tile to the fallback camera itself as
        # soon as its camera's video stops, and back when it returns, without
        # rebuilding the display. Waiting for the dashboard to call the camera
        # offline took about 45 s and blanked the screen.
        fallback_camera = assignment.get("fallback_camera")
        fallback_url = _camera_url(fallback_camera, assignment, self.media_server) if fallback_camera else ""
        displays = connected_displays()
        settings["display_modes"] = {
            str(display.get("connector_id", display.get("id"))): {
                "width": display["width"], "height": display["height"],
            }
            for display in displays if display.get("width") and display.get("height")
        }
        settings["display_mode"] = next(iter(settings["display_modes"].values()), None)
        return managed_monitor_commands(
            commands_for_assignment(assignment, self.media_server, settings), self.device_id,
            self.media_retry_seconds, fallback_url,
        )

    def reconcile_media(self) -> None:
        requested = self.desired_command()
        if self.role == "camera":
            requested_signature = tuple(requested)
            if requested_signature != self.camera_requested_command:
                self.camera_requested_command = requested_signature
                self.camera_fallback_active = False
                self.camera_failures = 0
                self.camera_unpublished_checks = 0
            now = time.monotonic()
            expected_command = tuple(self.desired_command((1920, 1080))) if self.camera_fallback_active else requested_signature
            if self.processes and self.last_command == expected_command and all(process.poll() is None for process in self.processes):
                if camera_stream_published("127.0.0.1", self.device_id):
                    self.camera_failures = 0
                    self.camera_unpublished_checks = 0
                    return
                if now - self.media_started_at < 20:
                    return
                self.camera_unpublished_checks += 1
                if self.camera_unpublished_checks < 3:
                    print(f"Camera relay probe failed ({self.camera_unpublished_checks}/3); checking again before restart", flush=True)
                    return
                self.camera_unpublished_checks = 0
                self.camera_failures += 1
                print(f"Camera stream remains unpublished ({self.camera_failures}); restarting publisher", flush=True)
            elif self.processes and now - self.media_started_at >= 5:
                self.camera_failures += 1
            width = re.search(r"--width (\d+)", requested[0])
            height = re.search(r"--height (\d+)", requested[0])
            high_resolution = bool(width and height and (int(width[1]) > 1920 or int(height[1]) > 1080))
            if self.camera_failures >= 2 and not self.camera_fallback_active and high_resolution:
                self.camera_fallback_active = True
                print("High-resolution camera output failed; falling back to 1920x1080", flush=True)
            commands = self.desired_command((1920, 1080)) if self.camera_fallback_active else requested
        else:
            commands = requested
        signature = tuple(commands)
        if self.role != "camera" and signature == self.last_command and self.processes and all(process.poll() is None for process in self.processes):
            # A missing dashboard JPEG is not proof that the monitor's display
            # stream has failed. Restarting here blanks the physical display.
            return
        if signature == self.last_command and time.monotonic() < self.next_media_retry:
            return
        exited = False
        for process in self.processes:
            code = process.poll()
            if code is not None:
                exited = True
                # A negative code is the signal that ended it (-11 a crash, -9 killed).
                print(f"Media pipeline for {self.device_id} exited with code {code}", flush=True)
        if self.role == "monitor" and exited and signature == self.last_command:
            if time.monotonic() - self.media_started_at < QUICK_EXIT_SECONDS:
                self.quick_media_exits += 1
            else:
                self.quick_media_exits = 0
            if self.quick_media_exits >= 2 and not self.basic_monitor_pipeline:
                self.basic_monitor_pipeline = True
                print("Monitor player keeps stopping right after it starts; using the basic 2x2 pipeline", flush=True)
                commands = self.desired_command()
                signature = tuple(commands)
        self.stop_media()
        self.last_command = signature
        self.preview_started_ns = time.time_ns()
        for command in commands:
            print(f"Starting media pipeline for {self.device_id}", flush=True)
            self.processes.append(self.process_factory(command, shell=True, start_new_session=True))
        if commands:
            self.media_started_at = time.monotonic()
            self.next_media_retry = time.monotonic() + self.media_retry_seconds
            self.last_preview_seen_mtime_ns = 0

    def apply_monitor_blanking(self, prevent_blanking: bool) -> None:
        """Apply the saved console blanking policy on the monitor's active VT."""
        if self.role != "monitor":
            return
        prevent_blanking = bool(prevent_blanking)
        if self.monitor_blanking_value is prevent_blanking:
            return
        self.monitor_blanking_value = prevent_blanking
        terminal = None
        try:
            terminal = os.open("/dev/tty0", os.O_WRONLY | os.O_NOCTTY)
            args = ["setterm", "--blank", "0" if prevent_blanking else "10"]
            if prevent_blanking:
                args.extend(["--powerdown", "0", "--powersave", "off"])
            subprocess.run(args, check=True, stdout=terminal, stderr=subprocess.PIPE, timeout=5)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Unable to apply monitor screen blanking setting: {exc}", flush=True)
        finally:
            if terminal is not None:
                os.close(terminal)

    def stop_media(self) -> None:
        for process in [*self.processes, *([self.forwarder] if self.forwarder else [])]:
            if process.poll() is not None:
                continue
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    process.kill()
                process.wait(timeout=5)
        self.processes = []
        self.forwarder = None

    def upload_monitor_preview(self) -> None:
        """Upload a frame from this monitor's current display pipeline only."""
        if self.role != "monitor" or not self.token or not self.last_command:
            return
        candidates = []
        patterns = {
            path.replace("%05d", "*")
            for command in self.last_command
            for path in re.findall(r"/(?:tmp|dev/shm)/pi-cctv-monitor-preview-[A-Za-z0-9_-]+-%05d\.jpg", command)
        }
        for filename in {name for pattern in patterns for name in glob.glob(pattern)}:
            try:
                stat = os.stat(filename)
            except OSError:
                continue
            if (stat.st_mtime_ns >= self.preview_started_ns
                    and stat.st_mtime_ns > self.last_preview_seen_mtime_ns
                    and 0 < time.time() - stat.st_mtime < 10
                    and stat.st_size <= 1_500_000):
                candidates.append((stat.st_mtime_ns, stat.st_mtime, filename))
        if not candidates:
            return
        mtime_ns, mtime, filename = max(candidates)
        # multifilesink writes each JPEG at 0.2 fps; avoid reading a file mid-write.
        if time.time() - mtime < 1:
            return
        try:
            with open(filename, "rb") as preview_file:
                image = preview_file.read(1_500_001)
            if len(image) > 1_500_000 or not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9"):
                return
            request = urllib.request.Request(
                f"{self.server}/api/devices/{urllib.parse.quote(self.device_id, safe='')}/preview",
                data=image, method="POST",
                headers={"Content-Type": "image/jpeg", "Authorization": f"Bearer {self.token}"},
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                response.read()
            self.last_preview_seen_mtime_ns = mtime_ns
            self.last_preview_mtime_ns = mtime_ns
        except (OSError, urllib.error.URLError) as exc:
            print(f"Unable to upload monitor preview: {exc}", flush=True)

    def activate_monitor_display(self) -> None:
        """Move away from the Linux login console before starting the video plane."""
        if self.role != "monitor":
            return
        terminal = None
        try:
            terminal = os.open("/dev/tty0", os.O_RDWR | os.O_NOCTTY)
            fcntl.ioctl(terminal, 0x5606, 7)  # VT_ACTIVATE
            fcntl.ioctl(terminal, 0x5607, 7)  # VT_WAITACTIVE
        except OSError as exc:
            print(f"Unable to switch to the kiosk display VT: {exc}", flush=True)
        finally:
            if terminal is not None:
                os.close(terminal)

    def _monitor_preview_loop(self, stop: threading.Event) -> None:
        """Publish the display frame without waiting for the maintenance loop."""
        while not stop.is_set():
            try:
                self.upload_monitor_preview()
            except Exception as exc:
                print(f"Monitor preview upload failed: {exc}; retrying", flush=True)
            stop.wait(2)

    def watch_changes_once(self, since: str | None) -> tuple[str | None, float]:
        """Wait on the dashboard for a change; return the new version and any pause before the next wait."""
        query = urllib.parse.urlencode({"since": since or "", "wait": CHANGE_WAIT_SECONDS})
        try:
            reply = http_json(f"{self.server}/api/devices/{self.device_id}/changes?{query}",
                              token=self.token, timeout=CHANGE_WAIT_TIMEOUT)
        except urllib.error.HTTPError as exc:
            # A dashboard from before this feature has no change endpoint;
            # the normal periodic check still picks up every change.
            return since, 300.0 if exc.code == 404 else 10.0
        except Exception:
            return since, 5.0
        version = str(reply.get("version", ""))[:64]
        if since is not None and version and version != since:
            self.wake.set()
        return version or since, 0.0

    def _change_watch_loop(self, stop: threading.Event) -> None:
        since: str | None = None
        while not stop.is_set():
            try:
                since, pause = self.watch_changes_once(since)
            except Exception as exc:  # noqa: BLE001 - the periodic check still runs
                print(f"Dashboard change wait failed: {exc}; retrying", flush=True)
                pause = 10.0
            if pause:
                stop.wait(pause)

    def run(self, enroll: bool = True) -> None:
        if self.network_rollback_path.exists():
            try:
                rollback = json.loads(self.network_rollback_path.read_text())
                delay = float(rollback.get("expires_at", 0)) - time.time()
                if delay <= 0:
                    self._network_rollback_expired()
                else:
                    self.network_rollback_timer = threading.Timer(delay, self._network_rollback_expired)
                    self.network_rollback_timer.daemon = True
                    self.network_rollback_timer.start()
            except (OSError, ValueError, TypeError):
                print("Ignoring an invalid network rollback record", flush=True)
        if self.role == "camera":
            self.discovery_responder = LocalCameraDiscoveryResponder(self.device_id)
            self.discovery_responder.start()
        if enroll:
            self.enrollment_pending = True
            self.retry_enrollment()
        self.activate_monitor_display()
        preview_stop = threading.Event()
        preview_thread = None
        try:
            if self.role == "monitor":
                preview_thread = threading.Thread(target=self._monitor_preview_loop, args=(preview_stop,), daemon=True)
                preview_thread.start()
            threading.Thread(target=self._change_watch_loop, args=(preview_stop,), daemon=True).start()
            try:
                start_monitor_splash_setup(self.role)
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"Unable to start monitor splash setup: {exc}", flush=True)
            try:
                start_system_tuning()
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"Unable to start system tuning: {exc}", flush=True)
            if self.role == "camera":
                relay = subprocess.run(["systemctl", "enable", "--now", "pi-cctv-relay.service"],
                                       capture_output=True, text=True, timeout=20, check=False)
                if relay.returncode:
                    print(f"Local camera relay could not start: {_command_output(relay)}", flush=True)
            try:
                self.sync_setup_ap_once_per_boot()
            except Exception as exc:
                print(f"Unable to apply setup Wi-Fi profile at startup: {exc}", flush=True)
            self.configure_package_cache()
            self.configure_time_source()
            self.configure_log_storage()
            self.confirm_reboot_after_boot()
            while True:
                # Keep local media responsive during dashboard/router outages;
                # network maintenance is retried after the display is running.
                for task in (self.reconcile_media, self.reconcile_forwarder, self.retry_enrollment,
                             self.heartbeat, self.poll_commands):
                    try:
                        task()
                    except Exception as exc:
                        print(f"{task.__name__} failed: {exc}; retrying", flush=True)
                # A dashboard change sets wake, so it is applied at once.
                self.wake.wait(self.heartbeat_interval)
                self.wake.clear()
        finally:
            preview_stop.set()
            if preview_thread is not None:
                preview_thread.join(timeout=2)
            self.stop_media()
            if self.discovery_responder is not None:
                self.discovery_responder.close()
