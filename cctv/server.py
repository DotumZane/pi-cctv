"""Dependency-free V1 management API and browser dashboard."""

from __future__ import annotations

import argparse
from collections import OrderedDict
import hashlib
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import signal
import ssl
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.parse import parse_qs, quote, unquote, urlparse
from urllib import request as urllib_request

from . import __agent_version__, __min_server_version__, __version__, pi_bootstrap
from . import automation as automation_module
from .fleet import FleetAgentUpdateCoordinator, FleetOsUpdateCoordinator, agent_needs_update
from .recording import RecorderSupervisor, is_fragmented_mp4, mp4_duration, recording_schedule_active
from .store import METRIC_COLUMNS, Store
from .server_logs import capture_server_output, read_server_logs
from .preview_track import PREVIEW_ROOT, coarse_sheet, hour_manifest, preview_ready


ROOT = Path(__file__).parent
DEFAULT_NVR_SETTINGS = {
    "recording_enabled": True,
    "retention_hours": 24,
    "segment_seconds": 30,
    "storage_limit_gb": 500,
    "min_free_gb": 5,
    "recording_schedule": {"mode": "always", "start": "08:00", "end": "17:00", "timezone": "UTC"},
    "camera_recording": {},
    "camera_schedules": {},
}
PLAYBACK_CACHE_LOCK = threading.Lock()
# Longest a device's change wait is held open; under the 30 s TLS socket timeout.
CHANGE_WAIT_SECONDS = 20.0
RECORDING_DURATION_LOCK = threading.Lock()
RECORDING_DURATION_CACHE: OrderedDict[tuple[str, int, int], float | None] = OrderedDict()
def pi_software_package(host_update_dir: Path | str) -> tuple[dict | None, Path | None, str]:
    """Return the Pi software package this server offers, its bundle path, or why there is none.

    The package is either the server's own commit, or a newer "Pi only" commit
    packaged for this exact server version without updating the server itself.
    """
    software_dir = Path(host_update_dir) / "software"
    try:
        manifest = json.loads((software_dir / "pi-cctv.json").read_text())
    except (OSError, json.JSONDecodeError):
        return None, None, "this dashboard has not packaged Pi software yet; run a server software update"
    if not isinstance(manifest, dict):
        return None, None, "this dashboard's Pi software package is invalid"
    bundle = manifest.get("bundle")
    if (not isinstance(bundle, str) or not re.fullmatch(r"pi-cctv-[a-f0-9]{40}\.bundle", bundle)
            or not re.fullmatch(r"[a-f0-9]{40}", str(manifest.get("commit", "")))
            or not re.fullmatch(r"[a-f0-9]{64}", str(manifest.get("sha256", "")))):
        return None, None, "this dashboard's Pi software package is invalid"
    pi_only = manifest.get("pi_only") is True and manifest.get("server_version") == __version__
    if manifest.get("version") != __version__ and not pi_only:
        return None, None, "this dashboard's Pi software package is out of date; run a server software update"
    path = software_dir / bundle
    if not path.is_file():
        return None, None, "this dashboard's Pi software package is missing; run a server software update"
    public = {key: manifest.get(key) for key in ("commit", "version", "agent_version", "sha256", "size", "created_at")}
    public["pi_only"] = pi_only
    return public, path, ""


def without_log_history(device: dict) -> dict:
    """A copy of a device record without its saved log history (kept for the dashboard's log views)."""
    try:
        metadata = json.loads(device.get("metadata") or "{}")
    except (TypeError, ValueError):
        return device
    if not isinstance(metadata, dict) or "server_log_history" not in metadata:
        return device
    metadata.pop("server_log_history", None)
    return {**device, "metadata": json.dumps(metadata)}


def fleet_agent_version(host_update_dir: Path | str) -> str:
    """The agent version Pis update to: the server's own, or a newer Pi-only package's."""
    manifest, _path, _problem = pi_software_package(host_update_dir)
    packaged = str((manifest or {}).get("agent_version") or "")
    if manifest and manifest.get("pi_only") and agent_needs_update(__agent_version__, packaged):
        return packaged
    return __agent_version__


def agent_at_least(device: dict | None, minimum: tuple[int, ...]) -> bool:
    try:
        version = json.loads((device or {}).get("metadata") or "{}").get("agent_version", "")
        return tuple(int(part) for part in version.split(".")) >= minimum
    except (ValueError, TypeError, AttributeError, json.JSONDecodeError):
        return False


def monitor_keeps_empty_tiles(monitor: dict | None) -> bool:
    """True when the monitor's Pi agent can show a 2×2 camera in a later tile with earlier tiles empty."""
    return agent_at_least(monitor, (0, 1, 84))


def queue_monitor_refresh(store: Store, monitor: dict | None, monitor_id: str) -> None:
    """Ask an older monitor Pi to restart its display after a dashboard change.

    From agent 0.1.83 the Pi is woken at once and rebuilds its display only
    when the picture actually changes; a forced restart on top of that blanked
    the screen a second time a few seconds later.
    """
    if not agent_at_least(monitor, (0, 1, 83)):
        store.queue_command(monitor_id, "restart_media")


class Handler(BaseHTTPRequestHandler):
    server_version = "PiCCTV/0.1"

    @property
    def store(self) -> Store:
        return self.server.store  # type: ignore[attr-defined]

    def send_json(self, value: object, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(value, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def pi_software_manifest(self) -> tuple[dict | None, Path | None, str]:
        """Return the Pi software package published for this server."""
        return pi_software_package(getattr(self.server, "host_update_dir", "/host-update"))  # type: ignore[attr-defined]

    def body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(length) or b"{}")

    def session_token(self) -> str:
        cookies = self.headers.get("Cookie", "").split(";")
        for cookie in cookies:
            name, _, value = cookie.strip().partition("=")
            if name == "cctv_session":
                return value
        return ""

    def session_user(self) -> dict | None:
        token = self.session_token()
        if not token:
            supplied = self.headers.get("Authorization", "")
            if supplied.startswith("Bearer "):
                token = supplied[7:]
        return self.store.session_user(token) if token else None

    def authorized(self, admin_only: bool = False) -> bool:
        user = self.session_user()
        if user:
            return user["role"] == "admin" or (not admin_only and user["role"] in {"operator", "viewer"})
        admin_token = getattr(self.server, "admin_token", "")  # type: ignore[attr-defined]
        read_token = getattr(self.server, "read_token", "")  # type: ignore[attr-defined]
        supplied = self.headers.get("Authorization", "")
        if admin_token and secrets.compare_digest(supplied, f"Bearer {admin_token}"):
            return True
        if not admin_only and read_token and secrets.compare_digest(supplied, f"Bearer {read_token}"):
            return True
        if self.store.user_count():
            return False
        return not admin_token and not read_token

    def require_auth(self) -> bool:
        if self.authorized(admin_only=True):
            return True
        self.send_json({"error": "authentication required"}, HTTPStatus.UNAUTHORIZED)
        return False

    def require_read_auth(self) -> bool:
        if self.authorized():
            return True
        self.send_json({"error": "authentication required"}, HTTPStatus.UNAUTHORIZED)
        return False

    def send_cached_file(self, path: Path, content_type: str, etag: str, immutable: bool) -> None:
        """Send a small static file with ETag revalidation."""
        cache = "private, max-age=31536000, immutable" if immutable else "private, no-cache"
        if self.headers.get("If-None-Match") == etag:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.end_headers()
            return
        body = path.read_bytes()
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # The browser dropped a preview it no longer needs (scrolled past).
            self.close_connection = True

    def viewer_restricted_path(self, path: str) -> bool:
        """Keep viewer sessions limited to camera viewing and recordings."""
        user = self.session_user()
        if not user or user.get("role") != "viewer":
            return False
        return (
            path == "/api/assignments"
            or path == "/api/pending"
            or path == "/api/audit"
            or path.startswith("/api/users")
            or path.startswith("/api/server/")
            or path.startswith("/api/devices/")
        )

    def bootstrap_authorized(self) -> bool:
        expected = getattr(self.server, "bootstrap_token", "")  # type: ignore[attr-defined]
        supplied = self.headers.get("X-Bootstrap-Token", "")
        return bool(expected) and secrets.compare_digest(supplied, expected)

    def require_bootstrap(self) -> bool:
        if self.bootstrap_authorized():
            return True
        self.send_json({"error": "bootstrap authentication required"}, HTTPStatus.UNAUTHORIZED)
        return False

    def device_authorized(self, device_id: str) -> bool:
        if self.authorized():
            return True
        supplied = self.headers.get("Authorization", "")
        return supplied.startswith("Bearer ") and self.store.device_token_valid(device_id, supplied[7:])

    def require_device_auth(self, device_id: str) -> bool:
        if self.device_authorized(device_id):
            return True
        self.send_json({"error": "device authentication required"}, HTTPStatus.UNAUTHORIZED)
        return False

    def automation(self) -> "automation_module.AutomationService":
        service = getattr(self.server, "automation", None)
        if service is None:
            service = automation_module.AutomationService(
                self.store,
                getattr(self.server, "fleet_agent_updater", None),
                getattr(self.server, "fleet_os_updater", None),
                Path(getattr(self.server, "host_update_dir", "/host-update")),
                Path(getattr(self.server, "recordings_dir", "recordings")),
                getattr(self.server, "recorder_supervisor", None),
            )
            self.server.automation = service  # type: ignore[attr-defined]
        return service

    def automation_update_status(self) -> dict:
        service = self.automation()
        schedule = automation_module.schedule_settings(self.store)
        host_update_dir = Path(getattr(self.server, "host_update_dir", "/host-update"))
        return {
            "schedule": schedule,
            "next_run": automation_module.next_scheduled_run(schedule),
            "last_run": service.last_run(),
            "running": service.running(),
            "available": {
                "agent": True,
                "pi_os": True,
                "ubuntu": (host_update_dir / "os-installed").is_file(),
                "server": (host_update_dir / "installed").is_file(),
            },
        }

    def email_status(self) -> dict:
        state = self.automation().notification_state()
        return {
            "settings": automation_module.public_email_settings(automation_module.email_settings(self.store)),
            "last_sent_at": state.get("last_sent_at"),
            "last_subject": state.get("last_subject"),
            "last_error": state.get("last_error") or "",
            "last_error_at": state.get("last_error_at"),
        }

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if self.viewer_restricted_path(parsed.path):
            self.send_json({"error": "viewer access is limited to live camera views and recordings"}, HTTPStatus.FORBIDDEN)
            return
        if isinstance(self.connection, ssl.SSLSocket) and parsed.path in {
            "/", "/timeline-enhancements.js", "/settings-enhancements.js", "/automation-settings.js", "/metric-history.js", "/playback-engine.js", "/vendor/hls.light.min.js"
        }:
            self.send_json({"error": "dashboard is available over HTTP"}, HTTPStatus.NOT_FOUND)
            return
        if parsed.path == "/ca.crt":
            if not isinstance(self.connection, ssl.SSLSocket):
                self.send_json({"error": "download the local CA certificate over HTTPS"}, HTTPStatus.UPGRADE_REQUIRED)
                return
            ca_path = Path(getattr(self.server, "tls_ca_cert", ""))  # type: ignore[attr-defined]
            try:
                content = ca_path.read_bytes()
            except OSError:
                self.send_json({"error": "local CA certificate is not configured"}, HTTPStatus.NOT_FOUND)
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/x-pem-file")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)
            return
        if parsed.path == "/install":
            # Public installer for a new Pi; it only points the Pi at this
            # dashboard and installs the same public software it serves below.
            origin = pi_bootstrap.dashboard_origin(self.headers.get("Host", ""),
                                                   isinstance(self.connection, ssl.SSLSocket))
            if origin is None:
                self.send_json({"error": "open /install using the dashboard's IP address or host name"},
                               HTTPStatus.BAD_REQUEST)
                return
            content = pi_bootstrap.script(*origin).encode()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/x-shellscript; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)
            return
        if parsed.path.startswith("/software/mediamtx/"):
            # Mirror of the pinned camera relay release; Pis verify its checksum.
            archive = parsed.path.rsplit("/", 1)[-1]
            software_dir = Path(getattr(self.server, "host_update_dir", "/host-update")) / "software"  # type: ignore[attr-defined]
            try:
                if not re.fullmatch(r"mediamtx_v[0-9][0-9.]*_linux_(?:arm64|armv7|armv6)\.tar\.gz", archive):
                    raise FileNotFoundError(archive)
                relay_file = (software_dir / "mediamtx" / archive).open("rb")
            except OSError:
                self.send_json({"error": "this dashboard does not have that camera relay download"}, HTTPStatus.NOT_FOUND)
                return
            with relay_file:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/gzip")
                self.send_header("Content-Length", str(os.fstat(relay_file.fileno()).st_size))
                self.end_headers()
                shutil.copyfileobj(relay_file, self.wfile, 64 * 1024)
            return
        if parsed.path in {"/software/pi-cctv.json", "/software/pi-cctv.bundle"}:
            # The project source is public; this only lets offline Pis fetch the
            # exact version their dashboard runs instead of reaching GitHub.
            manifest, bundle_path, problem = self.pi_software_manifest()
            if manifest is None or bundle_path is None:
                self.send_json({"error": problem}, HTTPStatus.NOT_FOUND)
                return
            if parsed.path.endswith(".json"):
                self.send_json(manifest)
                return
            try:
                bundle_file = bundle_path.open("rb")
            except OSError:
                self.send_json({"error": "this dashboard's Pi software package is missing"}, HTTPStatus.NOT_FOUND)
                return
            with bundle_file:
                size = os.fstat(bundle_file.fileno()).st_size
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                shutil.copyfileobj(bundle_file, self.wfile, 64 * 1024)
            return
        if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/setup-ap"):
            device_id = unquote(parsed.path.split("/")[3])
            supplied = self.headers.get("Authorization", "")
            if not (supplied.startswith("Bearer ") and self.store.device_token_valid(device_id, supplied[7:])):
                self.send_json({"error": "device authentication required"}, HTTPStatus.UNAUTHORIZED)
                return
            if not isinstance(self.connection, ssl.SSLSocket):
                self.send_json({"error": "setup Wi-Fi settings require HTTPS"}, HTTPStatus.UPGRADE_REQUIRED)
                return
            device = self.store.device(device_id)
            if not device:
                self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                return
            saved_profile = self.store.system_setting("setup_ap_profile") or {}
            enabled = bool(saved_profile.get("enabled", False))
            profile = {"enabled": enabled, "revision": saved_profile.get("revision", "disabled")}
            if enabled:
                profile.update({
                    "ssid": saved_profile.get("ssid", "PiCCTV-Setup"),
                    "password": saved_profile.get("password", ""),
                    "country": saved_profile.get("country", "US"),
                    "channel": saved_profile.get("channel", 6),
                })
            self.send_json(profile)
            return
        if parsed.path == "/api/server/network":
            if not self.store.user_count():
                self.send_json({"error": "create an administrator account before changing server settings"}, HTTPStatus.UNAUTHORIZED)
                return
            if not self.require_auth():
                return
            saved = self.store.system_setting("public_stream_endpoints") or {}
            self.send_json({
                "media_url": saved.get("media_url", getattr(self.server, "public_media_url", "http://127.0.0.1:8888")),  # type: ignore[attr-defined]
                "webrtc_url": saved.get("webrtc_url", getattr(self.server, "public_webrtc_url", "http://127.0.0.1:8889")),  # type: ignore[attr-defined]
            })
            return
        if parsed.path == "/api/server/setup-ap":
            if not self.store.user_count():
                self.send_json({"error": "create an administrator account before changing server settings"}, HTTPStatus.UNAUTHORIZED)
                return
            if not self.require_auth():
                return
            profile = self.store.system_setting("setup_ap_profile") or {}
            self.send_json({
                "enabled": bool(profile.get("enabled", False)),
                "ssid": profile.get("ssid", "PiCCTV-Setup"),
                "country": profile.get("country", "US"),
                "channel": profile.get("channel", 6),
                "password_configured": bool(profile.get("password")),
                "revision": profile.get("revision", "disabled"),
            })
            return
        if parsed.path == "/api/server/logs":
            if not self.store.user_count():
                self.send_json({"error": "create an administrator account before downloading logs"}, HTTPStatus.UNAUTHORIZED)
                return
            if not self.require_auth():
                return
            log_path = Path(getattr(self.server, "server_log_path", "data/server.log"))
            host_dir = Path(getattr(self.server, "host_update_dir", "/host-update"))
            content = read_server_logs(log_path, host_dir).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="pi-cctv-server-logs.txt"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        if parsed.path == "/api/server/update":
            if not self.store.user_count():
                self.send_json({"error": "create an administrator account before using server updates"}, HTTPStatus.UNAUTHORIZED)
                return
            if not self.require_auth():
                return
            host_update_dir = Path(getattr(self.server, "host_update_dir", "/host-update"))  # type: ignore[attr-defined]
            if not (host_update_dir / "installed").is_file():
                self.send_json({"installed": False, "state": "not_installed", "running_version": __version__})
                return
            try:
                status = json.loads((host_update_dir / "status.json").read_text())
            except (OSError, json.JSONDecodeError):
                status = {"state": "idle"}
            if status.get("state") == "queued" and (host_update_dir / "request.json").exists():
                try:
                    requested = datetime.fromisoformat(status.get("requested_at", "").replace("Z", "+00:00"))
                    if requested.tzinfo is not None and (datetime.now(timezone.utc) - requested).total_seconds() > 120:
                        status["message"] = "Still waiting for the host update service to pick up the request. Check the server update service."
                except (TypeError, ValueError):
                    pass
            self.send_json({"installed": True, "running_version": __version__, **status})
            return
        if parsed.path == "/api/server/os-update":
            if not self.store.user_count():
                self.send_json({"error": "create an administrator account before using server updates"}, HTTPStatus.UNAUTHORIZED)
                return
            if not self.require_auth():
                return
            host_update_dir = Path(getattr(self.server, "host_update_dir", "/host-update"))  # type: ignore[attr-defined]
            if not (host_update_dir / "os-installed").is_file():
                self.send_json({"installed": False, "state": "not_installed"})
                return
            try:
                status = json.loads((host_update_dir / "os-status.json").read_text())
            except (OSError, json.JSONDecodeError):
                status = {"state": "idle"}
            self.send_json({"installed": True, **status})
            return
        if parsed.path == "/api/server/reboot":
            if not self.store.user_count():
                self.send_json({"error": "create an administrator account before rebooting the server"}, HTTPStatus.UNAUTHORIZED)
                return
            if not self.require_auth():
                return
            host_update_dir = Path(getattr(self.server, "host_update_dir", "/host-update"))  # type: ignore[attr-defined]
            if not (host_update_dir / "reboot-installed").is_file():
                self.send_json({"installed": False, "state": "not_installed"})
                return
            try:
                status = json.loads((host_update_dir / "reboot-status.json").read_text())
            except (OSError, json.JSONDecodeError):
                status = {"state": "idle"}
            self.send_json({"installed": True, **status})
            return
        if parsed.path == "/api/auth/status":
            user = self.session_user()
            self.send_json({"authenticated": bool(user), "setup_required": self.store.user_count() == 0, "user": user})
            return
        if parsed.path == "/api/users":
            if not self.require_auth():
                return
            self.send_json({"users": self.store.users()})
            return
        if parsed.path == "/vendor/hls.light.min.js":
            content = (ROOT / "vendor" / "hls.light.min.js").read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        if parsed.path == "/timeline-enhancements.js":
            content = (ROOT / "timeline-enhancements.js").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        if parsed.path in {"/settings-enhancements.js", "/automation-settings.js", "/metric-history.js"}:
            content = (ROOT / parsed.path.lstrip("/")).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        if parsed.path == "/playback-engine.js":
            content = (ROOT / "playback-engine.js").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        if parsed.path == "/":
            content = (ROOT / "dashboard.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return
        if parsed.path == "/api/health":
            self.send_json({
                "ok": True, "version": __version__,
                "latest_agent_version": fleet_agent_version(getattr(self.server, "host_update_dir", "/host-update")),  # type: ignore[attr-defined]
                "server_agent_version": __agent_version__, "min_server_version": __min_server_version__,
                "devices": self.store.health_summary(),
            })
            return
        if parsed.path == "/api/fleet/os-update":
            if not self.require_auth():
                return
            self.send_json({"job": self.server.fleet_os_updater.status()})  # type: ignore[attr-defined]
            return
        if parsed.path == "/api/fleet/agent-update":
            if not self.require_auth():
                return
            self.send_json({"job": self.server.fleet_agent_updater.status()})  # type: ignore[attr-defined]
            return
        if parsed.path == "/api/automation/updates":
            if not self.require_auth():
                return
            self.send_json(self.automation_update_status())
            return
        if parsed.path == "/api/notifications/email":
            if not self.require_auth():
                return
            self.send_json(self.email_status())
            return
        if parsed.path == "/api/server/health":
            if not self.require_read_auth():
                return
            memory = {}
            try:
                for line in Path("/proc/meminfo").read_text().splitlines():
                    key, _, value = line.partition(":")
                    if key in {"MemTotal", "MemAvailable"}:
                        memory[key.lower()] = int(value.strip().split()[0]) * 1024
            except (OSError, ValueError, IndexError):
                pass
            try:
                load_1m = os.getloadavg()[0]
            except (AttributeError, OSError):
                load_1m = None
            recordings_dir = Path(getattr(self.server, "recordings_dir", "recordings"))  # type: ignore[attr-defined]
            try:
                disk = shutil.disk_usage(recordings_dir)
                recordings_storage = {"total_bytes": disk.total, "used_bytes": disk.used, "free_bytes": disk.free}
            except OSError:
                recordings_storage = None
            db_path = Path(self.store.path)
            try:
                database_bytes = sum(Path(str(db_path) + suffix).stat().st_size for suffix in ("", "-wal"))
            except OSError:
                database_bytes = 0
            started = getattr(self.server, "started_monotonic", time.monotonic())  # type: ignore[attr-defined]
            self.send_json({
                "version": __version__,
                "process_uptime_seconds": max(0, int(time.monotonic() - started)),
                "load_1m": load_1m,
                "memory_total_bytes": memory.get("memtotal"),
                "memory_available_bytes": memory.get("memavailable"),
                "recordings_storage": recordings_storage,
                "database_bytes": database_bytes,
            })
            return
        if parsed.path == "/api/nvr/status":
            if not self.require_read_auth(): return
            root = Path(getattr(self.server, "recordings_dir", "recordings"))
            supervisor = getattr(self.server, "recorder_supervisor", None)
            try:
                disk = shutil.disk_usage(root)
                storage = {"total_bytes": disk.total, "free_bytes": disk.free, "used_bytes": disk.used}
            except OSError:
                storage = None
            processes = dict(supervisor._processes) if supervisor else {}
            devices = self.store.devices("camera")
            cameras = {camera["id"]: bool((entry := processes.get(camera["id"])) and entry[0].poll() is None) for camera in devices}
            running = bool(supervisor and supervisor._thread and supervisor._thread.is_alive())
            alerts = automation_module.nvr_alerts(self.store, supervisor, root, storage, cameras)
            self.send_json({"storage": storage, "recordings_path": str(root), "recorder_running": running, "camera_processes": cameras, "alerts": alerts})
            return
        if parsed.path == "/api/nvr/settings":
            if not self.require_read_auth(): return
            path = Path(getattr(self.server, "recordings_dir", "recordings")) / "nvr-settings.json"  # type: ignore[attr-defined]
            try:
                settings = {**DEFAULT_NVR_SETTINGS, **json.loads(path.read_text())}
                if settings.get("segment_seconds") == 900:
                    settings["segment_seconds"] = DEFAULT_NVR_SETTINGS["segment_seconds"]
                    path.write_text(json.dumps(settings, indent=2) + "\n")
            except (OSError, ValueError, TypeError): settings = dict(DEFAULT_NVR_SETTINGS)
            self.send_json({"settings": settings})
            return
        if parsed.path == "/api/devices":
            if not self.require_read_auth():
                return
            params = parse_qs(parsed.query)
            kind = params.get("kind", [None])[0]
            if self.session_user() and self.session_user().get("role") == "viewer":
                kind = "camera"
            devices = self.store.devices(kind)
            if params.get("summary") == ["1"]:
                for device in devices:
                    try:
                        metadata = json.loads(device.get("metadata") or "{}")
                        if isinstance(metadata, dict):
                            metadata.pop("server_log_history", None)
                            device["metadata"] = json.dumps(metadata)
                    except (TypeError, ValueError):
                        pass
            self.send_json({"devices": devices})
            return
        if parsed.path == "/api/pending":
            if not self.require_auth():
                return
            self.send_json({"devices": self.store.pending_devices()})
            return
        if parsed.path.startswith("/api/enroll/") and not parsed.path.startswith("/api/enroll/discovered/"):
            if not isinstance(self.connection, ssl.SSLSocket):
                self.send_json({"error": "device enrollment requires HTTPS"}, HTTPStatus.UPGRADE_REQUIRED)
                return
            if not self.require_bootstrap():
                return
            pending_id = parsed.path.split("/")[3]
            claim = self.store.claim_adoption(pending_id)
            if claim:
                claim["device_token"] = claim.pop("issued_token")
                claim.pop("token_hash", None)
                claim["status"] = "adopted"
            self.send_json(claim or {"status": "pending"})
            return
        if parsed.path.startswith("/api/enroll/discovered/"):
            if not isinstance(self.connection, ssl.SSLSocket):
                self.send_json({"error": "device enrollment requires HTTPS"}, HTTPStatus.UPGRADE_REQUIRED)
                return
            device_id = unquote(parsed.path.rsplit("/", 1)[-1])
            secret = self.headers.get("X-Device-Pairing", "")
            if not secret or not self.store.pending_secret_valid(device_id, secret):
                self.send_json({"error": "pairing identity invalid"}, HTTPStatus.UNAUTHORIZED)
                return
            claim = self.store.discovered_adoption_claim(device_id, secret)
            if claim:
                claim["device_token"] = claim.pop("issued_token")
                claim.pop("token_hash", None)
                claim.pop("enrollment_secret_hash", None)
                claim.pop("metadata", None)
                claim["status"] = "adopted"
                self.send_json(claim)
            else:
                self.send_json({"status": "pending", "id": device_id})
            return
        if parsed.path.startswith("/api/cameras/") and parsed.path.endswith("/live"):
            camera_id = parsed.path.split("/")[3]
            if not self.require_read_auth():
                return
            camera = self.store.device(camera_id)
            if not camera or camera["kind"] != "camera":
                self.send_json({"error": "camera not found"}, HTTPStatus.NOT_FOUND)
                return
            media_url = getattr(self.server, "public_media_url", "http://127.0.0.1:8888").rstrip("/")  # type: ignore[attr-defined]
            webrtc_url = getattr(self.server, "public_webrtc_url", "http://127.0.0.1:8889").rstrip("/")  # type: ignore[attr-defined]
            configured_endpoints = self.store.system_setting("public_stream_endpoints") or {}
            media_url = str(configured_endpoints.get("media_url", media_url)).rstrip("/")
            webrtc_url = str(configured_endpoints.get("webrtc_url", webrtc_url)).rstrip("/")
            self.send_json({"camera_id": camera_id, "hls_url": f"{media_url}/{camera_id}/index.m3u8", "webrtc_url": f"{webrtc_url}/{camera_id}/whep"})
            return
        hls_match = re.fullmatch(r"/api/cameras/([^/]+)/hls/(.+)", parsed.path)
        if hls_match:
            # Same-origin video requests carry the HttpOnly dashboard session cookie.
            if not self.store.user_count():
                self.send_json({"error": "sign in to view live video"}, HTTPStatus.UNAUTHORIZED)
                return
            if not self.require_read_auth():
                return
            camera_id = unquote(hls_match.group(1))
            resource = unquote(hls_match.group(2))
            camera = self.store.device(camera_id)
            if not camera or camera.get("kind") != "camera" or not resource or resource.startswith("/") or ".." in resource.split("/"):
                self.send_json({"error": "camera stream resource not found"}, HTTPStatus.NOT_FOUND)
                return
            media_url = getattr(self.server, "public_media_url", "http://127.0.0.1:8888").rstrip("/")  # type: ignore[attr-defined]
            configured_endpoints = self.store.system_setting("public_stream_endpoints") or {}
            media_url = str(configured_endpoints.get("media_url", media_url)).rstrip("/")
            remote_path = f"/{quote(camera_id, safe='')}/{quote(resource, safe='/')}"
            if parsed.query:
                remote_path += f"?{parsed.query}"
            parsed_media = urlparse(media_url)
            schemes = [parsed_media.scheme]
            if parsed_media.scheme == "http":
                schemes.insert(0, "https")
            elif parsed_media.scheme == "https":
                schemes.append("http")
            last_error: Exception | None = None
            for scheme in dict.fromkeys(schemes):
                remote_url = parsed_media._replace(scheme=scheme).geturl().rstrip("/") + remote_path
                try:
                    context = ssl._create_unverified_context() if scheme == "https" else None
                    with urllib_request.urlopen(remote_url, timeout=10, context=context) as response:
                        content_type = response.headers.get("Content-Type", "application/octet-stream")
                        body = response.read(8_000_001)
                    if len(body) > 8_000_000:
                        self.send_json({"error": "stream segment is too large"}, HTTPStatus.BAD_GATEWAY)
                        return
                    break
                except (OSError, urllib_request.URLError, TimeoutError) as exc:
                    last_error = exc
            else:
                self.send_json({"error": f"unable to proxy live stream: {last_error}"}, HTTPStatus.BAD_GATEWAY)
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/commands"):
            device_id = parsed.path.split("/")[3]
            if not self.require_device_auth(device_id):
                return
            if not self.store.device(device_id):
                self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                return
            self.send_json({"commands": self.store.consume_commands(device_id)})
            return
        if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/command-history"):
            if not self.require_auth():
                return
            device_id = parsed.path.split("/")[3]
            if not self.store.device(device_id):
                self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                return
            self.send_json({"commands": self.store.command_history(device_id)})
            return
        if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/metrics"):
            if not self.require_auth():
                return
            device_id = unquote(parsed.path[len("/api/devices/"):-len("/metrics")].strip("/"))
            if not self.store.device(device_id):
                self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                return
            try:
                hours = int(parse_qs(parsed.query).get("hours", ["24"])[0])
            except ValueError:
                hours = 24
            hours = min(24, max(1, hours))
            self.send_json({"device_id": device_id, "hours": hours, "fields": ["time", *METRIC_COLUMNS],
                            "points": self.store.metric_points(device_id, hours)})
            return
        if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/diagnostics"):
            if not self.require_auth(): return
            device_id = parsed.path.split("/")[3]
            device = self.store.device(device_id)
            if not device:
                self.send_json({"error":"device not found"}, HTTPStatus.NOT_FOUND); return
            try: report = json.loads(device.get("metadata", "{}")).get("diagnostics")
            except (ValueError, TypeError): report = None
            self.send_json({"diagnostics":report})
            return
        if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/logs"):
            if not self.require_read_auth(): return
            device_id = parsed.path.split("/")[3]
            device = self.store.device(device_id)
            if not device:
                self.send_json({"error":"device not found"}, HTTPStatus.NOT_FOUND); return
            query = parse_qs(parsed.query)
            request_id = query.get("request_id", [""])[0]
            try:
                metadata = json.loads(device.get("metadata", "{}"))
                export = metadata.get("log_export") if isinstance(metadata, dict) else None
                if query.get("hours") and isinstance(export, dict) and export.get("request_id") == request_id:
                    self.send_json({"logs": export.get("logs", []), "state": export.get("state", "pending"),
                                    "since_hours": export.get("since_hours", 48), "collected_at": export.get("collected_at")})
                    return
                logs = metadata.get("recent_logs", []) if isinstance(metadata, dict) else []
                if query.get("history") == ["7d"]:
                    history = metadata.get("server_log_history", []) if isinstance(metadata, dict) else []
                    self.send_json({"logs": [entry.get("line", "") for entry in history if isinstance(entry, dict)], "retention": "7d"})
                    return
            except (ValueError, TypeError):
                logs = []
            self.send_json({"logs": logs[-200:]})
            return
        if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/maintenance/os-update"):
            if not self.require_auth():
                return
            device_id = unquote(parsed.path.split("/")[3])
            if not self.store.device(device_id):
                self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                return
            self.send_json({"maintenance": self.store.maintenance_run(device_id, "os_update")})
            return
        if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/maintenance/setup-ap-sync"):
            if not self.require_auth():
                return
            device_id = unquote(parsed.path.split("/")[3])
            if not self.store.device(device_id):
                self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                return
            self.send_json({"maintenance": self.store.maintenance_run(device_id, "setup_ap_sync")})
            return
        if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/maintenance/server-address"):
            if not self.require_auth():
                return
            device_id = unquote(parsed.path.split("/")[3])
            if not self.store.device(device_id):
                self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                return
            self.send_json({"maintenance": self.store.maintenance_run(device_id, "server_address")})
            return
        if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/maintenance/agent-update"):
            if not self.require_auth():
                return
            device_id = unquote(parsed.path.split("/")[3])
            if not self.store.device(device_id):
                self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                return
            self.send_json({"maintenance": self.store.maintenance_run(device_id, "agent_update")})
            return
        if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/maintenance/reboot"):
            device_id = unquote(parsed.path.split("/")[3])
            if not self.require_device_auth(device_id):
                return
            if not self.store.device(device_id):
                self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                return
            self.send_json({"maintenance": self.store.maintenance_run(device_id, "reboot")})
            return
        if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/preview"):
            if not self.require_read_auth():
                return
            device_id = unquote(parsed.path.split("/")[3])
            device = self.store.device(device_id)
            if not device or device.get("kind") != "monitor":
                self.send_json({"error": "monitor not found"}, HTTPStatus.NOT_FOUND)
                return
            filename = re.sub(r"[^A-Za-z0-9_.-]", "_", device_id) + ".jpg"
            image_path = Path(getattr(self.server, "previews_dir", "monitor-previews")) / filename  # type: ignore[attr-defined]
            try:
                # A cached JPEG is only a preview while the monitor is still sending frames.
                if time.time() - image_path.stat().st_mtime > 25:
                    self.send_json({"error": "monitor preview is stale"}, HTTPStatus.NOT_FOUND)
                    return
                image = image_path.read_bytes()
            except OSError:
                self.send_json({"error": "monitor preview is not available yet"}, HTTPStatus.NOT_FOUND)
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.send_header("Content-Length", str(len(image)))
            self.end_headers()
            self.wfile.write(image)
            return
        changes_match = re.fullmatch(r"/api/devices/([^/]+)/changes", parsed.path)
        if changes_match:
            # Long poll: a device holds this open and is answered as soon as a
            # dashboard change concerns it, instead of on its next periodic check.
            device_id = changes_match.group(1)
            if not self.require_device_auth(device_id):
                return
            params = parse_qs(parsed.query)
            since = params.get("since", [""])[0][:64]
            try:
                wait = min(CHANGE_WAIT_SECONDS, max(0.0, float(params.get("wait", [CHANGE_WAIT_SECONDS])[0])))
            except ValueError:
                wait = CHANGE_WAIT_SECONDS
            self.send_json({"version": self.store.wait_for_device_change(device_id, since, wait)})
            return
        if parsed.path.startswith("/api/devices/"):
            device_id = parsed.path.split("/")[3]
            if not self.require_device_auth(device_id):
                return
            device = self.store.device(device_id)
            if device and not self.session_user():
                # A Pi reads this for its settings every few seconds; it never
                # needs the saved log history, which can be over 1 MB.
                device = without_log_history(device)
            self.send_json(device or {"error": "device not found"}, HTTPStatus.OK if device else HTTPStatus.NOT_FOUND)
            return
        if parsed.path == "/api/assignments":
            if not self.require_read_auth():
                return
            self.send_json({"assignments": self.store.all_assignments()})
            return
        if parsed.path == "/api/audit":
            if not self.require_auth():
                return
            try:
                limit = int(parse_qs(parsed.query).get("limit", [100])[0])
            except ValueError:
                limit = 100
            self.send_json({"entries": self.store.audit_entries(limit)})
            return
        if parsed.path == "/api/recordings":
            if not self.require_read_auth():
                return
            root = Path(getattr(self.server, "recordings_dir", "recordings"))  # type: ignore[attr-defined]
            params = parse_qs(parsed.query)
            camera_id = params.get("camera_id", [None])[0]
            if camera_id and (camera_id.startswith(".") or "/" in camera_id or "\\" in camera_id):
                self.send_json({"error": "invalid camera id"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                bounds = []
                for key in ("start", "end"):
                    value = params.get(key, [None])[0]
                    stamp = datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None
                    if stamp and stamp.utcoffset() is None:
                        raise ValueError("timestamp requires a timezone")
                    bounds.append(stamp)
                start_bound, end_bound = bounds
                if start_bound and end_bound and start_bound >= end_bound:
                    raise ValueError("invalid time range")
            except ValueError:
                self.send_json({"error": "invalid recording time range"}, HTTPStatus.BAD_REQUEST)
                return
            entries = []
            scan_root = root / camera_id if camera_id else root
            recordings = []
            # Never descend into preview, snapshot or playback caches.
            # Filter dated camera directories before walking their contents.
            for directory, dirs, files in os.walk(scan_root):
                relative_dir = Path(directory).relative_to(root)
                dirs[:] = [name for name in dirs if not name.startswith(".")]
                if len(relative_dir.parts) == 1 and (start_bound or end_bound):
                    first_day = start_bound.astimezone().date() if start_bound else None
                    last_day = (end_bound - timedelta(microseconds=1)).astimezone().date() if end_bound else None
                    def in_range(name: str) -> bool:
                        try:
                            day = datetime.strptime(name, "%Y-%m-%d").date()
                        except ValueError:
                            return True
                        return (first_day is None or day >= first_day) and (last_day is None or day <= last_day)
                    dirs[:] = [name for name in dirs if in_range(name)]
                recordings.extend(Path(directory) / name for name in files if name.endswith((".mkv", ".mp4")) and not name.startswith("."))
            for recording in recordings:
                relative = recording.relative_to(root)
                try:
                    stat = recording.stat()
                except OSError:
                    continue  # Retention can remove a file while the index is built.
                modified_at = datetime.fromtimestamp(stat.st_mtime, timezone.utc)
                if datetime.now(timezone.utc) - modified_at < timedelta(seconds=10):
                    continue
                # A just-closed segment is still fragmented until the indexer
                # rewrites it (within seconds); listing it earlier would let a
                # browser start reading a file that is about to be replaced.
                if (recording.suffix == ".mp4" and datetime.now(timezone.utc) - modified_at < timedelta(minutes=10)
                        and is_fragmented_mp4(recording)):
                    continue
                start = None
                try:
                    # FFmpeg's strftime names use the recorder host's local clock.
                    # Interpret that wall time in the same timezone before sending
                    # an absolute timestamp to browser clients.
                    start = datetime.strptime(f"{relative.parts[-2]} {recording.stem}", "%Y-%m-%d %H-%M-%S").astimezone(timezone.utc)
                except (IndexError, ValueError):
                    pass
                if (start_bound or end_bound) and (start is None or (start_bound and start < start_bound) or (end_bound and start >= end_bound)):
                    continue
                duration = None
                if recording.suffix == '.mp4':
                    duration_key = (str(recording), stat.st_mtime_ns, stat.st_size)
                    with RECORDING_DURATION_LOCK:
                        cached = duration_key in RECORDING_DURATION_CACHE
                        if cached:
                            duration = RECORDING_DURATION_CACHE[duration_key]
                            RECORDING_DURATION_CACHE.move_to_end(duration_key)
                    if not cached:
                        duration = mp4_duration(recording)
                        with RECORDING_DURATION_LOCK:
                            RECORDING_DURATION_CACHE[duration_key] = duration
                            while len(RECORDING_DURATION_CACHE) > 10000:
                                RECORDING_DURATION_CACHE.popitem(last=False)
                entries.append({"path": str(relative), "camera_id": relative.parts[0] if relative.parts else "", "bytes": stat.st_size, "modified": modified_at.isoformat(), "start": start.isoformat() if start else None, "duration": duration, "url": "/recordings/" + str(relative)})
            entries.sort(key=lambda entry: entry["modified"], reverse=True)
            self.send_json({"recordings": entries})
            return
        if parsed.path in {"/api/recordings/preview-track", "/api/recordings/preview-coarse"}:
            if not self.require_read_auth():
                return
            params = parse_qs(parsed.query)
            camera = params.get("camera_id", [""])[0]
            try:
                hour = int(params.get("hour", [""])[0])
                if not camera or camera.startswith(".") or "/" in camera or "\\" in camera or not 0 <= hour <= 4102444800 or hour % 3600:
                    raise ValueError("invalid preview request")
            except ValueError:
                self.send_json({"error": "invalid preview request"}, HTTPStatus.BAD_REQUEST)
                return
            root = Path(getattr(self.server, "recordings_dir", "recordings")).resolve()
            if (root / camera).resolve().parent != root:
                self.send_json({"error": "invalid camera"}, HTTPStatus.BAD_REQUEST)
                return
            if parsed.path.endswith("/preview-track"):
                manifest = hour_manifest(root, camera, hour)
                manifest.pop("_coarse_files", None)
                body = json.dumps(manifest, separators=(",", ":")).encode()
                etag = '"' + hashlib.sha1(body).hexdigest()[:20] + '"'
                # The manifest grows while an hour is recorded: revalidate on
                # each use, and answer unchanged manifests with 304.
                if self.headers.get("If-None-Match") == etag:
                    self.send_response(HTTPStatus.NOT_MODIFIED)
                    self.send_header("ETag", etag)
                    self.send_header("Cache-Control", "private, no-cache")
                    self.end_headers()
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "private, no-cache")
                self.end_headers()
                self.wfile.write(body)
                return
            built = coarse_sheet(root, camera, hour)
            if not built:
                self.send_json({"error": "preview not available"}, HTTPStatus.NOT_FOUND)
                return
            sheet, version = built
            self.send_cached_file(sheet, "image/jpeg", f'"{version}"',
                                  immutable=params.get("v", [""])[0] == version)
            return
        if parsed.path == "/api/recordings/snapshot":
            if not self.require_read_auth():
                return
            root = Path(getattr(self.server, "recordings_dir", "recordings")).resolve()
            relative_text = unquote(parse_qs(parsed.query).get("path", [""])[0])
            try:
                requested = (root / relative_text).resolve()
                seconds = float(parse_qs(parsed.query).get("at", [0])[0])
                if not math.isfinite(seconds):
                    raise ValueError("non-finite snapshot time")
                seconds = max(0.0, min(3600.0, seconds))
            except (TypeError, ValueError):
                self.send_json({"error": "invalid snapshot request"}, HTTPStatus.BAD_REQUEST)
                return
            if root not in requested.parents or not requested.is_file() or requested.suffix not in {".mkv", ".mp4"}:
                self.send_json({"error": "recording not found"}, HTTPStatus.NOT_FOUND)
                return
            cache = root / ".snapshot-cache" / requested.relative_to(root).parent / f"{requested.stem}-{int(seconds):04d}.jpg"
            cache.parent.mkdir(parents=True, exist_ok=True)
            if not cache.is_file() or cache.stat().st_mtime < requested.stat().st_mtime:
                temporary = cache.with_name(f"{cache.stem}.{os.getpid()}.tmp.jpg")
                try:
                    result = subprocess.run(
                        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{seconds:.3f}", "-i", str(requested), "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "5", "-y", str(temporary)],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    temporary.unlink(missing_ok=True)
                    self.send_json({"error": "Unable to generate recording snapshot"}, HTTPStatus.UNPROCESSABLE_ENTITY)
                    return
                if result.returncode != 0 or not temporary.is_file():
                    temporary.unlink(missing_ok=True)
                    self.send_json({"error": "Unable to generate recording snapshot"}, HTTPStatus.UNPROCESSABLE_ENTITY)
                    return
                temporary.replace(cache)
            image = cache.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Content-Length", str(len(image)))
            self.end_headers()
            self.wfile.write(image)
            return
        if parsed.path.startswith("/recordings/"):
            if not self.require_read_auth():
                return
            root = Path(getattr(self.server, "recordings_dir", "recordings")).resolve()
            requested = (root / unquote(parsed.path.removeprefix("/recordings/"))).resolve()
            is_preview = requested.suffix == ".jpg" and (root / PREVIEW_ROOT) in requested.parents
            if root not in requested.parents or not requested.is_file() or (not is_preview and requested.suffix not in {".mkv", ".mp4"}):
                self.send_json({"error": "recording not found"}, HTTPStatus.NOT_FOUND)
                return
            if is_preview:
                # Sheet URLs carry the segment manifest version, so a rebuilt
                # preview gets a new URL and cached sheets never go stale.
                segment = requested.parent if requested.parent.name != "coarse" else requested.parent.parent
                try:
                    relative = segment.relative_to(root / PREVIEW_ROOT)
                except ValueError:
                    relative = None
                source = root / relative.with_suffix(".mp4") if relative and len(relative.parts) == 3 else None
                if source is not None and not source.is_file():
                    source = source.with_suffix(".mkv")
                if source is None or not source.is_file() or not preview_ready(source, segment):
                    self.send_json({"error": "recording not found"}, HTTPStatus.NOT_FOUND)
                    return
                stamp = (segment / "manifest.json").stat().st_mtime_ns
                self.send_cached_file(requested, "image/jpeg", f'"{stamp}-{requested.stat().st_size}"',
                                      immutable=parse_qs(parsed.query).get("v", [""])[0] == str(stamp))
                return
            if parse_qs(parsed.query).get("format", [""])[0] == "mp4":
                if not shutil.which("ffmpeg"):
                    self.send_json({"error": "MP4 playback conversion is unavailable"}, HTTPStatus.NOT_IMPLEMENTED)
                    return
                relative = requested.relative_to(root)
                cache = root / ".playback-cache" / relative.parent / f"{relative.stem}.mp4"
                cache.parent.mkdir(parents=True, exist_ok=True)
                with PLAYBACK_CACHE_LOCK:
                    if not cache.is_file() or cache.stat().st_mtime < requested.stat().st_mtime:
                        temporary = cache.with_name(f"{cache.stem}.{os.getpid()}.tmp.mp4")
                        try:
                            result = subprocess.run(
                                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(requested), "-map", "0:v:0", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-an", "-movflags", "+faststart", str(temporary)],
                                capture_output=True,
                                text=True,
                                timeout=180,
                            )
                        except (OSError, subprocess.TimeoutExpired):
                            temporary.unlink(missing_ok=True)
                            self.send_json({"error": "Unable to prepare this recording for browser playback"}, HTTPStatus.UNPROCESSABLE_ENTITY)
                            return
                        if result.returncode != 0 or not temporary.is_file():
                            temporary.unlink(missing_ok=True)
                            self.send_json({"error": "Unable to prepare this recording for browser playback"}, HTTPStatus.UNPROCESSABLE_ENTITY)
                            return
                        temporary.replace(cache)
                requested = cache
            file_size = requested.stat().st_size
            byte_range = self.headers.get("Range", "")
            start, end = 0, file_size - 1
            status = HTTPStatus.OK
            if byte_range.startswith("bytes="):
                try:
                    first, last = byte_range[6:].split("-", 1)
                    if first:
                        start = int(first)
                        end = min(int(last), file_size - 1) if last else file_size - 1
                    else:
                        length = int(last)
                        start = max(0, file_size - length)
                    if start > end or start >= file_size:
                        raise ValueError("range outside file")
                    status = HTTPStatus.PARTIAL_CONTENT
                except ValueError:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.end_headers()
                    return
            length = end - start + 1
            self.send_response(status)
            if status == HTTPStatus.PARTIAL_CONTENT:
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.send_header("Content-Type", "video/mp4" if requested.suffix == ".mp4" else "video/x-matroska")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            self.end_headers()
            with requested.open("rb") as recording_file:
                recording_file.seek(start)
                remaining = length
                while remaining:
                    chunk = recording_file.read(min(64 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            return
        if parsed.path.startswith("/api/monitors/") and parsed.path.endswith("/assignment"):
            monitor_id = parsed.path.split("/")[3]
            if not self.require_device_auth(monitor_id):
                return
            assignment = self.store.assignment(monitor_id) or {"monitor_id": monitor_id, "layout": "single", "cameras": "[]", "outputs": "[]"}
            monitor = self.store.device(monitor_id)
            if not monitor_keeps_empty_tiles(monitor):
                # Pi agents before 0.1.84 cannot leave a 2×2 tile empty in place.
                try:
                    assignment["cameras"] = json.dumps([camera for camera in json.loads(assignment.get("cameras") or "[]") if camera])
                except (TypeError, json.JSONDecodeError):
                    pass
            try:
                monitor_settings = json.loads(monitor.get("metadata", "{}")).get("settings", {}) if monitor else {}
            except (TypeError, json.JSONDecodeError):
                monitor_settings = {}
            cameras = {device["id"]: device for device in self.store.devices("camera")}
            fallback_id = monitor_settings.get("fallback_camera", "")
            fallback = cameras.get(fallback_id)
            assignment["offline_cameras"] = sorted(
                camera_id for camera_id, camera in cameras.items()
                if camera.get("status") != "online"
            )
            assignment["fallback_camera"] = fallback_id if fallback and fallback.get("status") == "online" else ""
            # Monitors read the camera Pi directly. Keep this map with the
            # assignment so a monitor can cache the route for server outages.
            assignment["camera_sources"] = {}
            # Cameras whose relay can send a small <camera>/tile stream; monitors
            # use it for small 2x2 tiles so they decode far less video.
            assignment["tile_sources"] = []
            assignment["camera_names"] = {
                camera_id: camera.get("name", camera_id)
                for camera_id, camera in cameras.items()
            }
            for camera_id, camera in cameras.items():
                try:
                    metadata = json.loads(camera.get("metadata") or "{}")
                    version = metadata.get("agent_version", "")
                    version_parts = tuple(int(part) for part in version.split("."))
                except (ValueError, TypeError, AttributeError, json.JSONDecodeError):
                    continue
                # Keep the last known direct address even while a camera is
                # offline.  Monitors must be able to cache the route before
                # a camera or the router goes down, then retry that same
                # camera after either one comes back.
                if version_parts >= (0, 1, 29) and camera.get("ip_address"):
                    assignment["camera_sources"][camera_id] = camera["ip_address"]
                if metadata.get("tile_stream_ready") is True:
                    assignment["tile_sources"].append(camera_id)
            self.send_json(assignment)
            return
        self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/api/automation/updates/run":
                if not self.require_auth():
                    return
                try:
                    run = self.automation().start_run(trigger="manual")
                except ValueError as exc:
                    self.send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
                    return
                self.send_json({"run": run}, HTTPStatus.ACCEPTED)
                return
            if parsed.path == "/api/notifications/email/test":
                if not self.require_auth():
                    return
                payload = self.body()
                try:
                    settings = automation_module.validate_email_settings(
                        {**payload, "enabled": True}, automation_module.email_settings(self.store))
                except ValueError as exc:
                    self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return
                try:
                    self.automation().send_test(settings)
                except Exception as exc:  # report SMTP failures to the administrator
                    self.send_json({"error": f"Test email failed: {exc or exc.__class__.__name__}"}, HTTPStatus.BAD_GATEWAY)
                    return
                self.store.audit("notifications.email.test", "email", self.client_address[0], {"recipients": settings["recipients"]})
                self.send_json({"ok": True, "recipients": settings["recipients"]})
                return
            if parsed.path == "/api/fleet/os-update":
                if not self.require_auth():
                    return
                try:
                    job, started = self.server.fleet_os_updater.start()  # type: ignore[attr-defined]
                except ValueError as exc:
                    self.send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
                    return
                self.store.audit("fleet.os_update.request", job["id"], self.client_address[0], {
                    "targets": [target["device_id"] for target in job["targets"]],
                })
                self.send_json({"job": job, "started": started}, HTTPStatus.ACCEPTED)
                return
            if parsed.path == "/api/fleet/agent-update":
                if not self.require_auth():
                    return
                try:
                    payload = self.body()
                except (ValueError, json.JSONDecodeError):
                    payload = {}
                package = isinstance(payload, dict) and payload.get("package") is True
                try:
                    job, started = self.server.fleet_agent_updater.start(package=package)  # type: ignore[attr-defined]
                except ValueError as exc:
                    self.send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
                    return
                self.store.audit("fleet.agent_update.request", job["id"], self.client_address[0], {
                    "targets": [target["device_id"] for target in job["targets"]], "pi_only_package": package,
                })
                self.send_json({"job": job, "started": started}, HTTPStatus.ACCEPTED)
                return
            if parsed.path in {"/api/server/update", "/api/server/update/check"}:
                if not self.store.user_count():
                    self.send_json({"error": "create an administrator account before using server updates"}, HTTPStatus.UNAUTHORIZED)
                    return
                if not self.require_auth():
                    return
                host_update_dir = Path(getattr(self.server, "host_update_dir", "/host-update"))  # type: ignore[attr-defined]
                status_code, status = automation_module.queue_host_request(host_update_dir, "server", "check" if parsed.path.endswith("/check") else "update")
                if status_code != HTTPStatus.ACCEPTED:
                    self.send_json(status, status_code)
                    return
                request_id = status["request_id"]
                self.store.audit("server.update.check" if parsed.path.endswith("/check") else "server.update.request", "server", self.client_address[0], {"request_id": request_id})
                self.send_json(status, HTTPStatus.ACCEPTED)
                return
            if parsed.path == "/api/server/os-update":
                if not self.store.user_count():
                    self.send_json({"error": "create an administrator account before using server updates"}, HTTPStatus.UNAUTHORIZED)
                    return
                if not self.require_auth():
                    return
                host_update_dir = Path(getattr(self.server, "host_update_dir", "/host-update"))  # type: ignore[attr-defined]
                status_code, status = automation_module.queue_host_request(host_update_dir, "ubuntu")
                if status_code != HTTPStatus.ACCEPTED:
                    self.send_json(status, status_code)
                    return
                request_id = status["request_id"]
                self.store.audit("server.os_update.request", "server", self.client_address[0], {"request_id": request_id})
                self.send_json(status, HTTPStatus.ACCEPTED)
                return
            if parsed.path == "/api/server/reboot":
                if not self.store.user_count():
                    self.send_json({"error": "create an administrator account before rebooting the server"}, HTTPStatus.UNAUTHORIZED)
                    return
                if not self.require_auth():
                    return
                host_update_dir = Path(getattr(self.server, "host_update_dir", "/host-update"))  # type: ignore[attr-defined]
                if not (host_update_dir / "reboot-installed").is_file():
                    self.send_json({"error": "The host reboot helper is not installed"}, HTTPStatus.SERVICE_UNAVAILABLE)
                    return
                for status_name, request_name in (("status.json", "request.json"), ("os-status.json", "os-request.json"), ("reboot-status.json", "reboot-request.json")):
                    try:
                        current = json.loads((host_update_dir / status_name).read_text())
                    except (OSError, json.JSONDecodeError):
                        current = {}
                    if current.get("state") in {"queued", "running", "rebooting"} or (host_update_dir / request_name).exists():
                        self.send_json({"error": "Another server maintenance action is already in progress", "state": current.get("state", "queued")}, HTTPStatus.CONFLICT)
                        return
                request_id = secrets.token_hex(16)
                request_path = host_update_dir / "reboot-request.json"
                descriptor, temporary = tempfile.mkstemp(prefix=".reboot-request-", dir=host_update_dir, text=True)
                try:
                    os.fchown(descriptor, -1, host_update_dir.stat().st_gid)
                    os.fchmod(descriptor, 0o640)
                    with os.fdopen(descriptor, "w") as stream:
                        json.dump({"id": request_id, "action": "reboot"}, stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                    status = {"request_id": request_id, "state": "queued", "requested_at": datetime.now(timezone.utc).isoformat()}
                    (host_update_dir / "reboot-status.json").write_text(json.dumps(status) + "\n")
                    os.replace(temporary, request_path)
                except OSError:
                    self.send_json({"error": "The host reboot request could not be written"}, HTTPStatus.SERVICE_UNAVAILABLE)
                    return
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
                self.store.audit("server.reboot.request", "server", self.client_address[0], {"request_id": request_id})
                self.send_json({"ok": True, **status}, HTTPStatus.ACCEPTED)
                return
            if parsed.path == "/api/enroll" and not isinstance(self.connection, ssl.SSLSocket):
                self.send_json({"error": "device enrollment requires HTTPS"}, HTTPStatus.UPGRADE_REQUIRED)
                return
            if parsed.path.startswith("/api/enroll/discovered/") and parsed.path.endswith("/cancel"):
                if not isinstance(self.connection, ssl.SSLSocket):
                    self.send_json({"error": "device enrollment requires HTTPS"}, HTTPStatus.UPGRADE_REQUIRED)
                    return
                device_id = unquote(parsed.path.split("/")[4])
                pairing_secret = self.headers.get("X-Device-Pairing", "")
                if len(pairing_secret) < 32:
                    self.send_json({"error": "pairing identity invalid"}, HTTPStatus.UNAUTHORIZED)
                    return
                removed = self.store.discard_unadopted_pending(device_id, pairing_secret)
                self.send_json({"ok": removed})
                return
            if parsed.path == "/api/enroll/discovered":
                if not isinstance(self.connection, ssl.SSLSocket):
                    self.send_json({"error": "device enrollment requires HTTPS"}, HTTPStatus.UPGRADE_REQUIRED)
                    return
                payload = self.body()
                device_id = str(payload.get("id", "")).strip()
                pairing_secret = self.headers.get("X-Device-Pairing", "")
                if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", device_id) or len(pairing_secret) < 32:
                    self.send_json({"error": "valid device identity and pairing secret are required"}, HTTPStatus.BAD_REQUEST)
                    return
                name = str(payload.get("name", device_id))[:128]
                metadata = payload.get("metadata", {})
                if not isinstance(metadata, dict):
                    self.send_json({"error": "metadata must be an object"}, HTTPStatus.BAD_REQUEST)
                    return
                pending = self.store.pending_register_discovered(device_id, name, self.client_address[0], metadata, pairing_secret)
                if not pending:
                    self.send_json({"error": "device ID is already registered with a different pairing identity"}, HTTPStatus.CONFLICT)
                    return
                self.send_json({"status": "pending", "id": pending["id"]}, HTTPStatus.ACCEPTED)
                return
            if parsed.path == "/api/auth/setup":
                if self.store.user_count():
                    self.send_json({"error": "setup already completed"}, HTTPStatus.CONFLICT)
                    return
                payload = self.body()
                user = self.store.create_user(str(payload.get("username", "")), str(payload.get("password", "")), "admin")
                token = self.store.create_session(user["username"])
                self.send_response(HTTPStatus.CREATED)
                self.send_header("Set-Cookie", f"cctv_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200")
                self.send_header("Content-Type", "application/json")
                body = json.dumps({"user": user, "session_token": token}).encode()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/auth/login":
                payload = self.body()
                user = self.store.authenticate_user(str(payload.get("username", "")), str(payload.get("password", "")))
                if not user:
                    self.send_json({"error": "invalid username or password"}, HTTPStatus.UNAUTHORIZED)
                    return
                token = self.store.create_session(user["username"])
                self.send_response(HTTPStatus.OK)
                self.send_header("Set-Cookie", f"cctv_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=43200")
                self.send_header("Content-Type", "application/json")
                body = json.dumps({"user": user, "session_token": token}).encode()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/auth/logout":
                token = self.session_token()
                if not token:
                    supplied = self.headers.get("Authorization", "")
                    token = supplied[7:] if supplied.startswith("Bearer ") else ""
                if token:
                    self.store.revoke_session(token)
                self.send_response(HTTPStatus.OK)
                self.send_header("Set-Cookie", "cctv_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0")
                self.send_header("Content-Type", "application/json")
                body = b'{"ok":true}'
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/users":
                if not self.require_auth():
                    return
                payload = self.body()
                user = self.store.create_user(str(payload.get("username", "")), str(payload.get("password", "")), str(payload.get("role", "viewer")))
                self.store.audit("user.create", user["username"], self.client_address[0], {"role": user["role"]})
                self.send_json({"user": user}, HTTPStatus.CREATED)
                return
            if parsed.path == "/api/devices":
                if not self.require_auth():
                    return
                payload = self.body()
                missing = [field for field in ("id", "kind", "name") if not payload.get(field)]
                if missing or payload.get("kind") not in ("camera", "monitor"):
                    self.send_json({"error": "id, name, and kind (camera or monitor) are required"}, HTTPStatus.BAD_REQUEST)
                    return
                device = self.store.register(payload)
                self.store.audit("device.register", payload["id"], self.client_address[0], {"kind": payload["kind"], "name": payload["name"]})
                self.send_json(device, HTTPStatus.CREATED)
                return
            if parsed.path == "/api/enroll":
                if not self.require_bootstrap():
                    return
                payload = self.body()
                device_id = str(payload.get("id", "")).strip()
                if not device_id:
                    self.send_json({"error": "id is required"}, HTTPStatus.BAD_REQUEST)
                    return
                pending = self.store.pending_register(device_id, payload.get("name", device_id), self.client_address[0], payload.get("metadata", {}))
                self.send_json({"status": "pending", "id": pending["id"]}, HTTPStatus.ACCEPTED)
                return
            if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/heartbeat"):
                device_id = parsed.path.split("/")[3]
                if not self.require_device_auth(device_id):
                    return
                device = self.store.heartbeat(device_id, self.client_address[0], json.dumps(self.body()))
                # Agents ignore this reply; sending the full record (with up to
                # 48 h of saved log lines, over 1 MB) cost every Pi megabits a second.
                self.send_json(without_log_history(device) if device else {"error": "device not found"},
                               HTTPStatus.OK if device else HTTPStatus.NOT_FOUND)
                return
            if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/preview"):
                device_id = unquote(parsed.path.split("/")[3])
                if not self.require_device_auth(device_id):
                    return
                device = self.store.device(device_id)
                if not device or device.get("kind") != "monitor":
                    self.send_json({"error": "monitor not found"}, HTTPStatus.NOT_FOUND)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = 0
                if self.headers.get_content_type() != "image/jpeg" or not 4 <= length <= 1_500_000:
                    self.send_json({"error": "a JPEG preview up to 1.5 MB is required"}, HTTPStatus.BAD_REQUEST)
                    return
                image = self.rfile.read(length)
                if len(image) != length or not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9"):
                    self.send_json({"error": "preview is not a complete JPEG image"}, HTTPStatus.BAD_REQUEST)
                    return
                filename = re.sub(r"[^A-Za-z0-9_.-]", "_", device_id) + ".jpg"
                root = Path(getattr(self.server, "previews_dir", "monitor-previews"))  # type: ignore[attr-defined]
                root.mkdir(parents=True, exist_ok=True)
                target = root / filename
                temporary = root / (filename + ".tmp")
                temporary.write_bytes(image)
                os.replace(temporary, target)
                self.send_json({"ok": True})
                return
            if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/diagnostics"):
                device_id = parsed.path.split("/")[3]
                if not self.require_device_auth(device_id): return
                device = self.store.device(device_id)
                if not device:
                    self.send_json({"error":"device not found"}, HTTPStatus.NOT_FOUND); return
                payload=self.body().get("diagnostics")
                if not isinstance(payload,dict):
                    self.send_json({"error":"diagnostics object is required"}, HTTPStatus.BAD_REQUEST); return
                self.store.heartbeat(device_id, self.client_address[0], json.dumps({"diagnostics":payload}))
                self.send_json({"ok":True})
                return
            if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/maintenance/os-update"):
                device_id = unquote(parsed.path.split("/")[3])
                if not self.require_device_auth(device_id):
                    return
                if not self.store.device(device_id):
                    self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                    return
                payload = self.body()
                state = payload.get("state")
                details = payload.get("details", {})
                if state not in {"running", "succeeded", "failed"} or not isinstance(details, dict):
                    self.send_json({"error": "valid state and details are required"}, HTTPStatus.BAD_REQUEST)
                    return
                safe_details = {
                    "output": str(details.get("output", ""))[-12000:],
                    "reboot_required": bool(details.get("reboot_required", False)),
                }
                reasons = details.get("reboot_reasons")
                if isinstance(reasons, list):
                    safe_details["reboot_reasons"] = [str(reason)[:60] for reason in reasons[:10]]
                result = self.store.set_maintenance_run(device_id, "os_update", state, safe_details)
                self.send_json({"ok": True, "maintenance": result})
                return
            if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/maintenance/setup-ap-sync"):
                device_id = unquote(parsed.path.split("/")[3])
                if not self.require_device_auth(device_id):
                    return
                if not self.store.device(device_id):
                    self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                    return
                payload = self.body()
                state = payload.get("state")
                details = payload.get("details", {})
                if state not in {"running", "succeeded", "failed"} or not isinstance(details, dict):
                    self.send_json({"error": "valid state and details are required"}, HTTPStatus.BAD_REQUEST)
                    return
                safe_details = {"message": str(details.get("message", ""))[-1000:]}
                result = self.store.set_maintenance_run(device_id, "setup_ap_sync", state, safe_details)
                self.send_json({"ok": True, "maintenance": result})
                return
            if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/maintenance/server-address"):
                device_id = unquote(parsed.path.split("/")[3])
                if not self.require_device_auth(device_id):
                    return
                if not self.store.device(device_id):
                    self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                    return
                payload = self.body()
                state = payload.get("state")
                details = payload.get("details", {})
                if state not in {"running", "succeeded", "failed"} or not isinstance(details, dict):
                    self.send_json({"error": "valid state and details are required"}, HTTPStatus.BAD_REQUEST)
                    return
                safe_details = {"message": str(details.get("message", ""))[-1000:]}
                result = self.store.set_maintenance_run(device_id, "server_address", state, safe_details)
                self.send_json({"ok": True, "maintenance": result})
                return
            if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/maintenance/agent-update"):
                device_id = unquote(parsed.path.split("/")[3])
                if not self.require_device_auth(device_id):
                    return
                if not self.store.device(device_id):
                    self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                    return
                payload = self.body()
                state = payload.get("state")
                details = payload.get("details", {})
                if state not in {"queued", "running", "succeeded", "failed"} or not isinstance(details, dict):
                    self.send_json({"error": "valid state and details are required"}, HTTPStatus.BAD_REQUEST)
                    return
                safe_details = {"message": str(details.get("message", ""))[-1000:]}
                result = self.store.set_maintenance_run(device_id, "agent_update", state, safe_details)
                self.send_json({"ok": True, "maintenance": result})
                return
            if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/maintenance/reboot"):
                device_id = unquote(parsed.path.split("/")[3])
                if not self.require_device_auth(device_id):
                    return
                if not self.store.device(device_id):
                    self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                    return
                payload = self.body()
                state = payload.get("state")
                details = payload.get("details", {})
                if state not in {"running", "succeeded", "failed"} or not isinstance(details, dict):
                    self.send_json({"error": "valid state and details are required"}, HTTPStatus.BAD_REQUEST)
                    return
                safe_details = {"message": str(details.get("message", ""))[-1000:]}
                if details.get("boot_id"):
                    safe_details["boot_id"] = str(details["boot_id"])[:64]
                result = self.store.set_maintenance_run(device_id, "reboot", state, safe_details)
                self.send_json({"ok": True, "maintenance": result})
                return
            if parsed.path.startswith("/api/pending/") and parsed.path.endswith("/adopt"):
                if not self.require_auth():
                    return
                pending_id = parsed.path.split("/")[3]
                payload = self.body()
                if payload.get("kind") not in ("camera", "monitor") or not payload.get("name"):
                    self.send_json({"error": "kind and name are required"}, HTTPStatus.BAD_REQUEST)
                    return
                replace_device_id = str(payload.get("replace_device_id", "")).strip()
                result = self.store.adopt_pending(
                    pending_id, payload["kind"], payload["name"], payload.get("location", ""), replace_device_id,
                )
                if not result:
                    self.send_json({
                        "error": "Device could not be adopted. A replacement must be an offline device of the same type, and the pending device must be unclaimed."
                    }, HTTPStatus.CONFLICT)
                    return
                device, _token = result
                self.store.audit("device.adopt", pending_id, self.client_address[0], {
                    "kind": payload["kind"], "name": device["name"], "replaced_device_id": replace_device_id,
                })
                self.send_json(device, HTTPStatus.CREATED)
                return
            if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/commands"):
                if not self.require_auth():
                    return
                device_id = parsed.path.split("/")[3]
                if not self.store.device(device_id):
                    self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                    return
                payload = self.body()
                allowed_commands = {"restart_media", "diagnostics", "restart_agent", "reboot", "update", "update_os", "sync_setup_ap", "change_server_address", "set_hostname", "show_stats", "collect_logs", "configure_network"}
                command_name = str(payload.get("command", ""))
                if command_name not in allowed_commands:
                    self.send_json({"error": "unsupported diagnostic command"}, HTTPStatus.BAD_REQUEST)
                    return
                if command_name == "show_stats" and self.store.device(device_id).get("kind") != "monitor":
                    self.send_json({"error": "the stats overlay is only available on monitor Pis"}, HTTPStatus.BAD_REQUEST)
                    return
                if command_name == "update_os":
                    try:
                        current_agent_version = json.loads(self.store.device(device_id).get("metadata", "{}" )).get("agent_version", "")
                    except (ValueError, TypeError, AttributeError):
                        current_agent_version = ""
                    if current_agent_version != __agent_version__:
                        self.send_json({"error": f"Update CCTV software to {__agent_version__} first, then retry the Pi OS update."}, HTTPStatus.CONFLICT)
                        return
                    maintenance = self.store.maintenance_run(device_id, "os_update")
                    if maintenance and maintenance["state"] in {"queued", "running"}:
                        self.send_json({"error": "a Pi OS update is already queued or running"}, HTTPStatus.CONFLICT)
                        return
                    self.store.set_maintenance_run(device_id, "os_update", "queued", {})
                if command_name == "reboot":
                    maintenance = self.store.maintenance_run(device_id, "reboot")
                    if maintenance and maintenance["state"] == "running":
                        self.send_json({"error": "a Pi reboot is already queued or awaiting device reconnection"}, HTTPStatus.CONFLICT)
                        return
                    if maintenance and maintenance["state"] == "queued" and self.store.pending_command(device_id, "reboot"):
                        self.send_json({"error": "a Pi reboot is already queued or awaiting device reconnection"}, HTTPStatus.CONFLICT)
                        return
                    self.store.set_maintenance_run(device_id, "reboot", "queued", {"message": "Reboot queued; waiting for the Pi to acknowledge it."})
                if command_name == "sync_setup_ap":
                    maintenance = self.store.maintenance_run(device_id, "setup_ap_sync")
                    if maintenance and maintenance["state"] in {"queued", "running"}:
                        self.send_json({"error": "setup Wi-Fi synchronization is already queued or running"}, HTTPStatus.CONFLICT)
                        return
                    self.store.set_maintenance_run(device_id, "setup_ap_sync", "queued", {})
                command_payload = {}
                if command_name == "update":
                    maintenance = self.store.maintenance_run(device_id, "agent_update")
                    if maintenance and maintenance["state"] in {"queued", "running"}:
                        self.send_json({"error": "a CCTV software update is already queued or running"}, HTTPStatus.CONFLICT)
                        return
                    self.store.set_maintenance_run(device_id, "agent_update", "queued", {})
                if command_name == "change_server_address":
                    if not self.authorized(admin_only=True):
                        self.send_json({"error": "administrator access is required to change Pi server addresses"}, HTTPStatus.FORBIDDEN)
                        return
                    server_url = payload.get("server")
                    if not isinstance(server_url, str):
                        self.send_json({"error": "an HTTPS management server address is required"}, HTTPStatus.BAD_REQUEST)
                        return
                    parsed_server = urlparse(server_url)
                    if (parsed_server.scheme != "https" or not parsed_server.hostname
                            or parsed_server.username or parsed_server.password
                            or parsed_server.path not in ("", "/") or parsed_server.query or parsed_server.fragment
                            or len(server_url) > 255):
                        self.send_json({"error": "enter an HTTPS origin, for example https://cctv.example:8443"}, HTTPStatus.BAD_REQUEST)
                        return
                    try:
                        parsed_server.port
                    except ValueError:
                        self.send_json({"error": "the dashboard address has an invalid port"}, HTTPStatus.BAD_REQUEST)
                        return
                    media_server = payload.get("media_server")
                    if (not isinstance(media_server, str) or not media_server
                            or len(media_server) > 255
                            or not re.fullmatch(r"[A-Za-z0-9.-]+", media_server)
                            or media_server.startswith(".") or media_server.endswith(".")
                            or ".." in media_server):
                        self.send_json({"error": "enter a media server hostname or IPv4 address without a scheme or path"}, HTTPStatus.BAD_REQUEST)
                        return
                    maintenance = self.store.maintenance_run(device_id, "server_address")
                    if maintenance and maintenance["state"] in {"queued", "running"}:
                        self.send_json({"error": "a server address change is already queued or running"}, HTTPStatus.CONFLICT)
                        return
                    command_payload = {"server": server_url.rstrip("/"), "media_server": media_server}
                    self.store.set_maintenance_run(device_id, "server_address", "queued", command_payload)
                if command_name == "collect_logs":
                    log_request = payload.get("payload", {})
                    if not isinstance(log_request, dict):
                        self.send_json({"error": "a log export request is required"}, HTTPStatus.BAD_REQUEST)
                        return
                    request_id = log_request.get("request_id")
                    if not isinstance(request_id, str) or not request_id or len(request_id) > 100:
                        self.send_json({"error": "a valid log export request ID is required"}, HTTPStatus.BAD_REQUEST)
                        return
                    try:
                        hours = int(log_request.get("since_hours", 48))
                    except (TypeError, ValueError):
                        self.send_json({"error": "log export hours must be an integer"}, HTTPStatus.BAD_REQUEST)
                        return
                    command_payload = {
                        "since_hours": max(1, min(hours, 168)),
                        "request_id": request_id,
                    }
                if command_name == "set_hostname":
                    if not self.authorized(admin_only=True):
                        self.send_json({"error": "administrator access is required to change Pi hostnames"}, HTTPStatus.FORBIDDEN)
                        return
                    hostname = payload.get("hostname")
                    if not isinstance(hostname, str):
                        self.send_json({"error": "a hostname is required"}, HTTPStatus.BAD_REQUEST)
                        return
                    hostname = hostname.strip().lower()
                    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", hostname):
                        self.send_json({"error": "hostname must be 1–63 characters using lowercase letters, numbers, and hyphens"}, HTTPStatus.BAD_REQUEST)
                        return
                    command_payload = {"hostname": hostname}
                if command_name == "configure_network":
                    if not self.authorized(admin_only=True):
                        self.send_json({"error": "administrator access is required to change Pi network settings"}, HTTPStatus.FORBIDDEN)
                        return
                    command_payload = payload.get("network")
                    if not isinstance(command_payload, dict) or command_payload.get("mode") not in {"static", "dhcp"}:
                        self.send_json({"error": "a valid network configuration is required"}, HTTPStatus.BAD_REQUEST)
                        return
                command = self.store.queue_command(device_id, command_name, command_payload)
                self.store.audit("device.command", device_id, self.client_address[0], {"command": command_name})
                self.send_json(command, HTTPStatus.ACCEPTED)
                return
        except (json.JSONDecodeError, KeyError, ValueError) as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def do_PUT(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/api/automation/updates":
            if not self.require_auth():
                return
            try:
                schedule = automation_module.validate_schedule(self.body())
            except ValueError as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self.store.set_system_setting(automation_module.AUTO_UPDATE_KEY, schedule)
            self.store.audit("automation.updates.settings", "updates", self.client_address[0], schedule)
            self.send_json(self.automation_update_status())
            return
        if parsed.path == "/api/notifications/email":
            if not self.require_auth():
                return
            existing = automation_module.email_settings(self.store)
            payload = self.body()
            try:
                settings = automation_module.validate_email_settings(payload, existing)
            except ValueError as exc:
                self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            self.store.set_system_setting(automation_module.EMAIL_KEY, settings)
            if settings["enabled"] and not existing.get("enabled"):
                state = self.automation().notification_state()
                state.pop("baseline", None)
                self.store.set_system_setting(automation_module.NOTIFY_STATE_KEY, state)
            self.store.audit("notifications.email.settings", "email", self.client_address[0], {
                **automation_module.public_email_settings(settings),
                "password_changed": payload.get("password", "") != "" or bool(payload.get("clear_password")),
            })
            self.send_json(self.email_status())
            return
        if parsed.path == "/api/auth/password":
            current = self.session_user()
            if not current:
                self.send_json({"error": "sign in with a dashboard account to change its password"}, HTTPStatus.UNAUTHORIZED)
                return
            payload = self.body()
            current_password = payload.get("current_password", "")
            new_password = payload.get("new_password", "")
            if not isinstance(current_password, str) or not isinstance(new_password, str) or not 8 <= len(new_password) <= 128:
                self.send_json({"error": "new password must be 8–128 characters"}, HTTPStatus.BAD_REQUEST)
                return
            if not self.store.authenticate_user(current["username"], current_password):
                self.send_json({"error": "current password is incorrect"}, HTTPStatus.UNAUTHORIZED)
                return
            token = self.session_token()
            if not token:
                supplied = self.headers.get("Authorization", "")
                token = supplied[7:] if supplied.startswith("Bearer ") else ""
            try:
                self.store.set_password(current["username"], new_password, preserve_session_token=token)
            except ValueError as error:
                self.send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
                return
            self.store.audit("user.password_change", current["username"], self.client_address[0])
            self.send_json({"ok": True, "username": current["username"]})
            return
        if parsed.path.startswith("/api/users/") and parsed.path.endswith("/password"):
            if not self.require_auth():
                return
            username = unquote(parsed.path[len("/api/users/"):-len("/password")].strip("/"))
            current = self.session_user()
            if current and current["username"] == username:
                self.send_json({"error": "use Change my password to update your own account"}, HTTPStatus.BAD_REQUEST)
                return
            payload = self.body()
            password = payload.get("new_password", "")
            if not isinstance(password, str) or not 8 <= len(password) <= 128:
                self.send_json({"error": "new password must be 8–128 characters"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                self.store.set_password(username, password)
            except ValueError as error:
                status = HTTPStatus.NOT_FOUND if str(error) == "user not found" else HTTPStatus.BAD_REQUEST
                self.send_json({"error": str(error)}, status)
                return
            self.store.audit("user.password_reset", username, self.client_address[0], {"sessions_revoked": True})
            self.send_json({"ok": True, "username": username, "sessions_revoked": True})
            return
        if parsed.path == "/api/server/network":
            if not self.store.user_count():
                self.send_json({"error": "create an administrator account before changing server settings"}, HTTPStatus.UNAUTHORIZED)
                return
            if not self.require_auth():
                return
            payload = self.body()
            normalized = {}
            for key in ("media_url", "webrtc_url"):
                value = payload.get(key)
                if not isinstance(value, str) or not value.strip() or len(value) > 255:
                    self.send_json({"error": "enter both media and WebRTC base URLs"}, HTTPStatus.BAD_REQUEST)
                    return
                value = value.strip().rstrip("/")
                try:
                    endpoint = urlparse(value)
                    valid = (endpoint.scheme in {"http", "https"} and bool(endpoint.hostname)
                             and endpoint.username is None and endpoint.password is None
                             and not endpoint.query and not endpoint.fragment)
                    endpoint.port  # validate any explicit port
                except ValueError:
                    valid = False
                if not valid:
                    self.send_json({"error": f"{key} must be a valid HTTP or HTTPS URL without credentials, query, or fragment"}, HTTPStatus.BAD_REQUEST)
                    return
                normalized[key] = value
            self.store.set_system_setting("public_stream_endpoints", normalized)
            self.store.audit("server.stream_endpoints.update", "stream-endpoints", self.client_address[0], normalized)
            self.send_json(normalized)
            return
        if parsed.path == "/api/server/setup-ap":
            if not self.store.user_count():
                self.send_json({"error": "create an administrator account before changing server settings"}, HTTPStatus.UNAUTHORIZED)
                return
            if not self.require_auth():
                return
            payload = self.body()
            old_profile = self.store.system_setting("setup_ap_profile") or {}
            enabled = payload.get("enabled")
            ssid = str(payload.get("ssid", "")).strip()
            password = payload.get("password", "")
            country = payload.get("country", "")
            channel = payload.get("channel")
            if not isinstance(enabled, bool):
                self.send_json({"error": "enabled must be true or false"}, HTTPStatus.BAD_REQUEST); return
            if not re.fullmatch(r"[\x20-\x7e]{1,32}", ssid):
                self.send_json({"error": "SSID must be 1–32 printable ASCII characters"}, HTTPStatus.BAD_REQUEST); return
            if password == "":
                password = old_profile.get("password", "")
            if not isinstance(password, str) or (enabled and not re.fullmatch(r"[\x20-\x7e]{8,63}", password)):
                self.send_json({"error": "Wi-Fi password must be 8–63 printable ASCII characters"}, HTTPStatus.BAD_REQUEST); return
            if not isinstance(country, str) or not re.fullmatch(r"[A-Z]{2}", country):
                self.send_json({"error": "Country must be a two-letter uppercase code"}, HTTPStatus.BAD_REQUEST); return
            if isinstance(channel, bool) or not isinstance(channel, int) or channel not in range(1, 12):
                self.send_json({"error": "Wi-Fi channel must be 1–11"}, HTTPStatus.BAD_REQUEST); return
            if enabled and (not password or not getattr(self.server, "tls_enabled", False)):
                self.send_json({"error": "Enable server HTTPS and set a Wi-Fi password before enabling the setup AP"}, HTTPStatus.BAD_REQUEST); return
            try:
                next_revision = int(old_profile.get("revision", "0")) + 1
            except (TypeError, ValueError):
                next_revision = 1
            next_profile = {
                "enabled": enabled, "ssid": ssid, "password": password,
                "country": country, "channel": channel,
                "revision": str(next_revision),
            }
            self.store.set_system_setting("setup_ap_profile", next_profile)
            self.store.audit("server.setup_ap.update", "setup-ap", self.client_address[0], {
                "enabled": enabled, "ssid": ssid, "country": country, "channel": channel,
                "password_changed": payload.get("password", "") != "",
                "revision": next_profile["revision"],
            })
            self.send_json({
                "enabled": enabled, "ssid": ssid, "country": country, "channel": channel,
                "password_configured": bool(password), "revision": next_profile["revision"],
            })
            return
        if parsed.path == "/api/nvr/settings":
            if not self.require_auth(): return
            payload = self.body()
            try:
                enabled = payload.get("recording_enabled", True)
                retention = int(payload.get("retention_hours", 24))
                segment = int(payload.get("segment_seconds", 30))
                storage_limit = int(payload.get("storage_limit_gb", 500))
                min_free = int(payload.get("min_free_gb", 5))
                camera_recording = payload.get("camera_recording", {})
                schedule = payload.get("recording_schedule", DEFAULT_NVR_SETTINGS["recording_schedule"])
                camera_schedules = payload.get("camera_schedules", {})
            except (TypeError, ValueError):
                self.send_json({"error": "NVR settings contain invalid values"}, HTTPStatus.BAD_REQUEST)
                return
            if not isinstance(enabled, bool) or not (1 <= retention <= 8760 and 10 <= segment <= 3600 and 1 <= storage_limit <= 100000 and 0 <= min_free <= 100000 and isinstance(camera_recording, dict)) or any(not isinstance(value, bool) for value in camera_recording.values()):
                self.send_json({"error": "Retention, segment length, storage cap, or camera selections are invalid"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                if not isinstance(schedule, dict) or schedule.get("mode") not in {"always", "daily"}:
                    raise ValueError("invalid mode")
                start, end, zone = schedule["start"], schedule["end"], schedule["timezone"]
                if not isinstance(start, str) or not isinstance(end, str) or not all(re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) for value in (start, end)) or start == end:
                    raise ValueError("invalid time")
                if not isinstance(zone, str) or len(zone) > 100:
                    raise ValueError("invalid timezone")
                ZoneInfo(zone)
                schedule = {"mode": schedule["mode"], "start": start, "end": end, "timezone": zone}
            except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
                self.send_json({"error": "Invalid recording schedule or time zone"}, HTTPStatus.BAD_REQUEST)
                return
            if not isinstance(camera_schedules, dict):
                self.send_json({"error": "Invalid camera schedules"}, HTTPStatus.BAD_REQUEST)
                return
            validated_schedules = {}
            for camera_id, item in camera_schedules.items():
                try:
                    if not isinstance(item, dict) or item.get("mode") not in {"always", "daily"}:
                        raise ValueError()
                    start, end, zone = item["start"], item["end"], item["timezone"]
                    if not all(isinstance(v, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", v) for v in (start, end)) or start == end:
                        raise ValueError()
                    if not isinstance(zone, str) or len(zone) > 100:
                        raise ValueError()
                    ZoneInfo(zone)
                    if self.store.device(str(camera_id)) and self.store.device(str(camera_id)).get("kind") == "camera":
                        validated_schedules[str(camera_id)] = {"mode": item["mode"], "start": start, "end": end, "timezone": zone}
                except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
                    self.send_json({"error": "Invalid camera schedule or time zone"}, HTTPStatus.BAD_REQUEST)
                    return
            camera_recording = {str(key): value for key, value in camera_recording.items() if self.store.device(str(key)) and self.store.device(str(key)).get("kind") == "camera"}
            saved = {"recording_enabled": enabled, "retention_hours": retention, "segment_seconds": segment, "storage_limit_gb": storage_limit, "min_free_gb": min_free, "recording_schedule": schedule, "camera_recording": camera_recording, "camera_schedules": validated_schedules}
            path = Path(getattr(self.server, "recordings_dir", "recordings")) / "nvr-settings.json"  # type: ignore[attr-defined]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(saved, indent=2) + "\n")
            self.store.audit("nvr.settings.update", "nvr", self.client_address[0], saved)
            self.send_json({"settings": saved})
            return
        if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/profile"):
            if not self.require_auth():
                return
            device_id = unquote(parsed.path[len("/api/devices/"):-len("/profile")].strip("/"))
            device = self.store.device(device_id)
            if not device:
                self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                return
            payload = self.body()
            name = payload.get("name")
            location = payload.get("location", "")
            name = name.strip() if isinstance(name, str) else ""
            location = location.strip() if isinstance(location, str) else None
            valid_name = 1 <= len(name) <= 80
            valid_location = isinstance(location, str) and len(location) <= 120
            if (not valid_name or not valid_location
                    or any(ord(char) < 32 or ord(char) == 127 for char in name)
                    or any(ord(char) < 32 or ord(char) == 127 for char in location or "")):
                self.send_json({"error": "device name must be 1–80 characters and location must be 0–120 characters without control characters"}, HTTPStatus.BAD_REQUEST)
                return
            updated = self.store.update_profile(device_id, name, location)
            if not updated:
                self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                return
            self.store.audit("device.profile.update", device_id, self.client_address[0], {"name": name, "location": location})
            self.send_json(updated)
            return
        if parsed.path.startswith("/api/devices/") and parsed.path.endswith("/network"):
            if not self.authorized(admin_only=True):
                return
            device_id = unquote(parsed.path[len("/api/devices/"):-len("/network")].strip("/"))
            device = self.store.device(device_id)
            if not device:
                self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                return
            payload = self.body()
            mode = payload.get("mode", "static")
            if mode == "dhcp":
                network = {"mode": "dhcp"}
            else:
                address, prefix, gateway, dns = payload.get("address"), payload.get("prefix", 24), payload.get("gateway", ""), payload.get("dns", [])
                try:
                    interface = ipaddress.ip_interface(f"{address}/{int(prefix)}")
                    if interface.version != 4 or not 8 <= int(prefix) <= 30:
                        raise ValueError
                    gateway = str(ipaddress.ip_address(gateway)) if gateway else ""
                    if gateway and ipaddress.ip_address(gateway) not in interface.network:
                        raise ValueError
                    if not isinstance(dns, list) or len(dns) > 3:
                        raise ValueError
                    dns = [str(ipaddress.ip_address(item)) for item in dns]
                except (TypeError, ValueError):
                    self.send_json({"error": "enter a valid IPv4 address, prefix, gateway, and DNS list"}, HTTPStatus.BAD_REQUEST)
                    return
                network = {"mode": "static", "address": str(interface.ip), "prefix": int(prefix), "gateway": gateway, "dns": dns}
            saved = self.store.update_network_config(device_id, network)
            self.store.queue_command(device_id, "configure_network", network)
            self.store.audit("device.network.update", device_id, self.client_address[0], network)
            self.send_json(saved)
            return
        if parsed.path.startswith("/api/cameras/") and parsed.path.endswith("/settings"):
            if not self.require_auth():
                return
            camera_id = parsed.path.split("/")[3]
            camera = self.store.device(camera_id)
            settings = self.body()
            allowed = {
                "width", "height", "fps", "bitrate", "exposure_mode", "shutter_us", "gain", "exposure_profile",
                "white_balance", "brightness", "contrast", "saturation", "sharpness",
                "flip_horizontal", "flip_vertical", "keyframe_interval", "live_profile", "burn_timestamp",
            }
            if not camera or camera["kind"] != "camera":
                self.send_json({"error": "camera not found"}, HTTPStatus.NOT_FOUND)
            else:
                invalid = any(key not in allowed for key in settings)
                integer_ranges = {"width": (320, 7680), "height": (240, 4320), "fps": (1, 120), "bitrate": (100_000, 100_000_000), "shutter_us": (100, 2_000_000), "keyframe_interval": (1, 300)}
                for key, (minimum, maximum) in integer_ranges.items():
                    if key in settings and (isinstance(settings[key], bool) or not isinstance(settings[key], int) or not minimum <= settings[key] <= maximum):
                        invalid = True
                for key in ("brightness", "contrast", "saturation", "sharpness"):
                    if key in settings and (isinstance(settings[key], bool) or not isinstance(settings[key], (int, float)) or not -1.0 <= float(settings[key]) <= 2.0):
                        invalid = True
                if "gain" in settings and (
                    isinstance(settings["gain"], bool) or not isinstance(settings["gain"], (int, float))
                    or not 1.0 <= float(settings["gain"]) <= 16.0
                ):
                    invalid = True
                for key, values in {
                    "exposure_mode": {"auto", "manual"}, "white_balance": {"auto", "daylight", "cloudy", "tungsten", "fluorescent"},
                    "exposure_profile": {"normal", "sport", "long"}, "live_profile": {"baseline", "main", "high"},
                }.items():
                    if key in settings and settings[key] not in values:
                        invalid = True
                for key in ("flip_horizontal", "flip_vertical", "burn_timestamp"):
                    if key in settings and not isinstance(settings[key], bool):
                        invalid = True
                if invalid:
                    self.send_json({"error": "invalid camera settings or value outside supported range"}, HTTPStatus.BAD_REQUEST)
                else:
                    device = self.store.update_settings(camera_id, settings)
                    self.store.queue_command(camera_id, "restart_media")
                    self.store.audit("camera.settings", camera_id, self.client_address[0], settings)
                    self.send_json(device)
            return
        if parsed.path.startswith("/api/monitors/") and parsed.path.endswith("/settings"):
            if not self.require_auth():
                return
            monitor_id = parsed.path.split("/")[3]
            monitor = self.store.device(monitor_id)
            settings = self.body()
            allowed = {
                "scale_mode", "orientation", "width", "height", "refresh_hz", "auto_resolution", "kiosk",
                "prevent_blanking", "show_camera_name", "show_timestamp", "reconnect_seconds",
                "fallback_camera", "schedule_enabled", "schedules",
            }
            camera_ids = {device["id"] for device in self.store.devices("camera")}
            valid_enums = (
                settings.get("scale_mode", "fit") in ("fit", "fill")
                and settings.get("orientation", 0) in (0, 90, 180, 270)
                and (not settings.get("fallback_camera") or settings.get("fallback_camera") in camera_ids)
            )
            valid_types = all(
                (key in {"width", "height", "refresh_hz", "reconnect_seconds"}
                 and isinstance(value, int) and not isinstance(value, bool) and value > 0)
                or (key == "orientation" and isinstance(value, int) and not isinstance(value, bool) and value in (0, 90, 180, 270))
                or (key in {"kiosk", "prevent_blanking", "show_camera_name", "show_timestamp", "schedule_enabled"} and isinstance(value, bool))
                or (key == "auto_resolution" and isinstance(value, bool))
                or (key in {"scale_mode", "fallback_camera"} and isinstance(value, str))
                or (key == "schedules" and isinstance(value, list))
                for key, value in settings.items()
            )
            reconnect_seconds = settings.get("reconnect_seconds", 5)
            valid_ranges = (
                isinstance(reconnect_seconds, int) and not isinstance(reconnect_seconds, bool) and 1 <= reconnect_seconds <= 120
            )
            schedules = settings.get("schedules", [])
            valid_schedules = (
                isinstance(schedules, list) and len(schedules) <= 42
                and all(
                    isinstance(row, dict)
                    and set(row) == {"day", "start", "end", "layout", "cameras"}
                    and isinstance(row["day"], int) and not isinstance(row["day"], bool) and 0 <= row["day"] <= 6
                    and isinstance(row["start"], str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", row["start"])
                    and isinstance(row["end"], str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", row["end"])
                    and row["start"] != row["end"]
                    and row["layout"] in ("single", "2x2")
                    and isinstance(row["cameras"], list)
                    and len(row["cameras"]) <= (1 if row["layout"] == "single" else 4)
                    and (row["layout"] != "2x2" or len(row["cameras"]) == 4)
                    and all(isinstance(camera, str) and camera in camera_ids for camera in row["cameras"])
                    and len(set(row["cameras"])) == len(row["cameras"])
                    for row in schedules
                )
                and (not settings.get("schedule_enabled") or bool(schedules))
            )
            if not monitor or monitor["kind"] != "monitor":
                self.send_json({"error": "monitor not found"}, HTTPStatus.NOT_FOUND)
            elif not settings or any(key not in allowed for key in settings) or not valid_types or not valid_enums or not valid_ranges or not valid_schedules:
                self.send_json({"error": "invalid monitor settings"}, HTTPStatus.BAD_REQUEST)
            else:
                device = self.store.update_settings(monitor_id, settings)
                queue_monitor_refresh(self.store, monitor, monitor_id)
                self.store.audit("monitor.settings", monitor_id, self.client_address[0], settings)
                self.send_json(device)
            return
        if parsed.path.startswith("/api/monitors/") and parsed.path.endswith("/assignment"):
            if not self.require_auth():
                return
            monitor_id = parsed.path.split("/")[3]
            payload = self.body()
            monitor = self.store.device(monitor_id)
            cameras = payload.get("cameras", [])
            outputs = payload.get("outputs", [])
            camera_ids = {device["id"] for device in self.store.devices("camera")}
            try:
                metadata = json.loads(monitor["metadata"] or "{}") if monitor else {}
            except json.JSONDecodeError:
                metadata = {}
            displays = metadata.get("displays", [])
            display_count = len(displays) if isinstance(displays, list) and displays else int(metadata.get("display_count", 1) or 1)
            valid_outputs = (
                isinstance(outputs, list) and len(outputs) == display_count == 2
                and all(isinstance(output, dict) and output.get("layout") == "single" and isinstance(output.get("cameras", []), list)
                        and len(output.get("cameras", [])) <= 1 and all(camera in camera_ids for camera in output.get("cameras", []))
                        for output in outputs)
            )
            if not monitor or monitor["kind"] != "monitor":
                self.send_json({"error": "monitor not found"}, HTTPStatus.NOT_FOUND)
            elif payload.get("layout") not in ("single", "2x2") or not isinstance(cameras, list):
                self.send_json({"error": "layout must be single or 2x2 and cameras must be a list"}, HTTPStatus.BAD_REQUEST)
            elif display_count == 2 and not valid_outputs:
                self.send_json({"error": "a two-display monitor requires two single-camera outputs"}, HTTPStatus.BAD_REQUEST)
            elif display_count != 2 and outputs:
                self.send_json({"error": "outputs are only used for two-display monitors"}, HTTPStatus.BAD_REQUEST)
            elif (len(cameras) > (2 if valid_outputs else (1 if payload["layout"] == "single" else 4))
                  or not all(isinstance(camera, str) for camera in cameras)
                  # A 2×2 tile left empty is saved as "" so later cameras keep their tile.
                  or any(camera not in camera_ids for camera in cameras if camera or payload["layout"] != "2x2" or valid_outputs)
                  or (cameras and not cameras[-1])):
                self.send_json({"error": "invalid camera assignment"}, HTTPStatus.BAD_REQUEST)
            else:
                assignment = self.store.set_assignment(monitor_id, payload["layout"], cameras, outputs)
                queue_monitor_refresh(self.store, monitor, monitor_id)
                self.store.audit("monitor.assignment", monitor_id, self.client_address[0], {"layout": payload["layout"], "cameras": cameras, "outputs": outputs})
                self.send_json(assignment)
            return
        self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/users/"):
            if not self.require_auth():
                return
            username = unquote(parsed.path.split("/", 3)[3])
            current = self.session_user()
            if current and current["username"] == username:
                self.send_json({"error": "cannot delete the current user"}, HTTPStatus.BAD_REQUEST)
                return
            if not any(user["username"] == username for user in self.store.users()):
                self.send_json({"error": "user not found"}, HTTPStatus.NOT_FOUND)
                return
            self.store.delete_user(username)
            self.store.audit("user.delete", username, self.client_address[0])
            self.send_json({"deleted": username})
            return
        if parsed.path.startswith("/api/devices/"):
            if not self.require_auth():
                return
            device_id = parsed.path.split("/")[3]
            if not self.store.device(device_id):
                self.send_json({"error": "device not found"}, HTTPStatus.NOT_FOUND)
                return
            self.store.delete_device(device_id)
            self.store.audit("device.delete", device_id, self.client_address[0])
            self.send_json({"deleted": device_id})
            return
        self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)


class TLSThreadingHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server that wraps each accepted connection with TLS."""

    def __init__(self, server_address, handler_class, ssl_context):
        self.ssl_context = ssl_context
        super().__init__(server_address, handler_class)

    def get_request(self):
        request, client_address = super().get_request()
        try:
            # A client can connect and never send a TLS ClientHello (or send
            # plain HTTP to the HTTPS port).  Bound the handshake so one bad
            # connection cannot stall accept() for every other dashboard user.
            request.settimeout(5.0)
            request = self.ssl_context.wrap_socket(request, server_side=True)
            request.settimeout(30.0)
        except Exception:
            request.close()
            raise
        return request, client_address


def main() -> None:
    parser = argparse.ArgumentParser(description="Pi CCTV V1 management server")
    parser.add_argument("--host", default=os.getenv("CCTV_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("CCTV_PORT", "8080")))
    parser.add_argument("--db", default=os.getenv("CCTV_DB", "data/cctv.db"))
    parser.add_argument("--admin-token", default=os.getenv("CCTV_ADMIN_TOKEN", ""))
    parser.add_argument("--read-token", default=os.getenv("CCTV_READ_TOKEN", ""))
    parser.add_argument("--recordings-dir", default=os.getenv("CCTV_RECORDINGS_DIR", "recordings"))
    parser.add_argument("--previews-dir", default=os.getenv("CCTV_PREVIEWS_DIR", ""))
    parser.add_argument("--bootstrap-token", default=os.getenv("CCTV_BOOTSTRAP_TOKEN", ""))
    parser.add_argument("--public-media-url", default=os.getenv("CCTV_PUBLIC_MEDIA_URL", "http://127.0.0.1:8888"))
    parser.add_argument("--public-webrtc-url", default=os.getenv("CCTV_PUBLIC_WEBRTC_URL", "http://127.0.0.1:8889"))
    args = parser.parse_args()
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.started_monotonic = time.monotonic()  # type: ignore[attr-defined]
    httpd.store = Store(args.db)  # type: ignore[attr-defined]
    httpd.server_log_path = Path(args.db).parent / "server.log"  # type: ignore[attr-defined]
    capture_server_output(httpd.server_log_path)  # type: ignore[attr-defined]
    fleet_update_lock = threading.Lock()
    host_update_dir = Path(os.getenv("CCTV_HOST_UPDATE_DIR", "/host-update"))
    httpd.fleet_agent_updater = FleetAgentUpdateCoordinator(  # type: ignore[attr-defined]
        httpd.store, lambda: fleet_agent_version(host_update_dir), execution_lock=fleet_update_lock,
        prepare=lambda stop: automation_module.package_pi_software(host_update_dir, stop))
    httpd.fleet_os_updater = FleetOsUpdateCoordinator(  # type: ignore[attr-defined]
        httpd.store, lambda: fleet_agent_version(host_update_dir), execution_lock=fleet_update_lock)
    httpd.admin_token = args.admin_token  # type: ignore[attr-defined]
    httpd.read_token = args.read_token  # type: ignore[attr-defined]
    httpd.recordings_dir = args.recordings_dir  # type: ignore[attr-defined]
    httpd.previews_dir = args.previews_dir or str(Path(args.db).parent / "monitor-previews")  # type: ignore[attr-defined]
    httpd.bootstrap_token = args.bootstrap_token  # type: ignore[attr-defined]
    httpd.public_media_url = args.public_media_url  # type: ignore[attr-defined]
    httpd.public_webrtc_url = args.public_webrtc_url  # type: ignore[attr-defined]
    httpd.tls_enabled = bool(os.getenv("CCTV_TLS_CERT") and os.getenv("CCTV_TLS_KEY"))  # type: ignore[attr-defined]
    httpd.host_update_dir = os.getenv("CCTV_HOST_UPDATE_DIR", "/host-update")  # type: ignore[attr-defined]
    ap_profile = httpd.store.system_setting("setup_ap_profile")  # type: ignore[attr-defined]
    if ap_profile is None:
        initial_ap_profile = {
            "enabled": os.getenv("CCTV_SETUP_AP_ENABLED", "false").lower() in {"1", "true", "yes", "on"},
            "ssid": os.getenv("CCTV_SETUP_AP_SSID", "PiCCTV-Setup"),
            "password": os.getenv("CCTV_SETUP_AP_PASSWORD", ""),
            "country": os.getenv("CCTV_SETUP_AP_COUNTRY", "US"),
            "channel": int(os.getenv("CCTV_SETUP_AP_CHANNEL", "6")),
            "revision": os.getenv("CCTV_SETUP_AP_REVISION", "1"),
        }
        httpd.store.set_system_setting("setup_ap_profile", initial_ap_profile, only_if_missing=True)  # type: ignore[attr-defined]
        ap_profile = httpd.store.system_setting("setup_ap_profile")  # type: ignore[attr-defined]
    if not isinstance(ap_profile, dict):
        raise SystemExit("Saved setup AP settings are invalid")
    if ap_profile.get("enabled") and not re.fullmatch(r"[\x20-\x7e]{8,63}", str(ap_profile.get("password", ""))):
        raise SystemExit("Saved setup AP password must be 8–63 printable ASCII characters")
    if not re.fullmatch(r"[\x20-\x7e]{1,32}", str(ap_profile.get("ssid", ""))):
        raise SystemExit("Saved setup AP SSID must be 1–32 printable ASCII characters")
    if not re.fullmatch(r"[A-Z]{2}", str(ap_profile.get("country", ""))):
        raise SystemExit("Saved setup AP country must be a two-letter uppercase code")
    if isinstance(ap_profile.get("channel"), bool) or ap_profile.get("channel") not in range(1, 12):
        raise SystemExit("Saved setup AP channel must be a 2.4 GHz channel from 1 to 11")
    if ap_profile.get("enabled") and not httpd.tls_enabled:  # type: ignore[attr-defined]
        raise SystemExit("HTTPS must be configured before enabling the server-managed setup Wi-Fi profile")
    setup_ap_enabled = bool(ap_profile.get("enabled"))
    httpd.recorder_supervisor = RecorderSupervisor(httpd.store, Path(args.recordings_dir))  # type: ignore[attr-defined]
    httpd.recorder_supervisor.start()  # type: ignore[attr-defined]
    httpd.automation = automation_module.AutomationService(  # type: ignore[attr-defined]
        httpd.store, httpd.fleet_agent_updater, httpd.fleet_os_updater,  # type: ignore[attr-defined]
        Path(httpd.host_update_dir), Path(args.recordings_dir), httpd.recorder_supervisor,  # type: ignore[attr-defined]
    )
    httpd.automation.start()  # type: ignore[attr-defined]
    print(f"Pi CCTV server listening on http://{args.host}:{args.port}", flush=True)
    tls_httpd = None
    tls_thread = None
    tls_cert = os.getenv("CCTV_TLS_CERT", "")
    tls_key = os.getenv("CCTV_TLS_KEY", "")
    httpd.tls_ca_cert = os.getenv("CCTV_TLS_CA_CERT", "")  # type: ignore[attr-defined]
    if tls_cert or tls_key:
        if not tls_cert or not tls_key:
            raise SystemExit("Set both CCTV_TLS_CERT and CCTV_TLS_KEY to enable HTTPS")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(tls_cert, tls_key)
        tls_port = int(os.getenv("CCTV_TLS_PORT", "8443"))
        tls_httpd = TLSThreadingHTTPServer((args.host, tls_port), Handler, context)
        for key in (
            "store", "admin_token", "read_token", "recordings_dir", "previews_dir",
            "bootstrap_token", "public_media_url", "public_webrtc_url", "recorder_supervisor",
            "tls_enabled",
            "tls_ca_cert", "host_update_dir", "started_monotonic", "server_log_path",
            "fleet_os_updater",
            "fleet_agent_updater",
            "automation",
        ):
            setattr(tls_httpd, key, getattr(httpd, key))
        tls_thread = threading.Thread(target=tls_httpd.serve_forever, name="https-api", daemon=True)
        tls_thread.start()
        print(f"Pi CCTV device API listening on https://{args.host}:{tls_port}", flush=True)
    elif setup_ap_enabled:
        raise SystemExit("HTTPS must be configured before enabling the server-managed setup Wi-Fi profile")
    # Docker stops the container with SIGTERM. As PID 1 the server would
    # otherwise ignore it until Docker kills everything, cutting off each
    # recorder's open segment. Shut down the same way as Ctrl+C instead.
    def request_shutdown(signum, frame) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, request_shutdown)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        # Recorders first: they need the container's stop grace period.
        httpd.recorder_supervisor.stop()  # type: ignore[attr-defined]
        httpd.automation.stop()  # type: ignore[attr-defined]
        print("NVR recorders stopped", flush=True)
        httpd.fleet_agent_updater.stop()  # type: ignore[attr-defined]
        httpd.fleet_os_updater.stop()  # type: ignore[attr-defined]
        if tls_httpd is not None:
            tls_httpd.shutdown()
            tls_httpd.server_close()
        httpd.store.close()  # type: ignore[attr-defined]
        httpd.server_close()


if __name__ == "__main__":
    main()
