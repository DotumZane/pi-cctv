"""Scheduled automatic updates and email notifications for the management server."""

from __future__ import annotations

import json
import os
import re
import secrets
import smtplib
import ssl
import tempfile
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .store import Store


AUTO_UPDATE_KEY = "auto_update_schedule"
AUTO_UPDATE_RUN_KEY = "auto_update_last_run"
EMAIL_KEY = "email_notifications"
NOTIFY_STATE_KEY = "notification_state"

# Run order: Pi agents first (Pi OS updates need a current agent), then the
# server's Ubuntu packages, and the server software last because it restarts
# this process.
UPDATE_TASKS = ("agent", "pi_os", "ubuntu", "server")
UPDATE_TASK_LABELS = {
    "agent": "Pi CCTV software",
    "pi_os": "Pi OS packages",
    "ubuntu": "Ubuntu server packages",
    "server": "Server software",
}
EMAIL_EVENTS = ("device_offline", "recording", "updates", "daily_summary")
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

DEFAULT_SCHEDULE: dict[str, Any] = {
    "enabled": False,
    "days": [6],
    "time": "03:00",
    "timezone": "UTC",
    "tasks": {"agent": True, "pi_os": True, "ubuntu": False, "server": False},
}
DEFAULT_EMAIL: dict[str, Any] = {
    "enabled": False,
    "smtp_host": "",
    "smtp_port": 587,
    "security": "starttls",
    "username": "",
    "password": "",
    "sender": "",
    "recipients": [],
    "events": {"device_offline": True, "recording": True, "updates": True, "daily_summary": False},
    "offline_minutes": 5,
    "summary_time": "07:00",
    "timezone": "UTC",
}

STEP_TIMEOUT_SECONDS = 3 * 3600
SERVER_FOLLOWUP_SECONDS = 2 * 3600
SCHEDULE_WINDOW = timedelta(hours=1)
EMAIL_PATTERN = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+")
TIME_PATTERN = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None = None) -> str:
    return (value or _now()).isoformat(timespec="seconds")


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


def _valid_zone(name: Any) -> bool:
    if not isinstance(name, str) or not name:
        return False
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


# ---------------------------------------------------------------- settings


def schedule_settings(store: Store) -> dict[str, Any]:
    saved = store.system_setting(AUTO_UPDATE_KEY)
    merged = json.loads(json.dumps(DEFAULT_SCHEDULE))
    if isinstance(saved, dict):
        merged.update({key: value for key, value in saved.items() if key in merged and key != "tasks"})
        if isinstance(saved.get("tasks"), dict):
            merged["tasks"].update({key: bool(value) for key, value in saved["tasks"].items() if key in UPDATE_TASKS})
    return merged


def validate_schedule(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Send the schedule as a JSON object")
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    days = payload.get("days")
    if not isinstance(days, list) or any(isinstance(day, bool) or not isinstance(day, int) or day not in range(7) for day in days):
        raise ValueError("Choose days as numbers from 0 (Monday) to 6 (Sunday)")
    days = sorted(set(days))
    if enabled and not days:
        raise ValueError("Choose at least one day for automatic updates")
    run_time = payload.get("time")
    if not isinstance(run_time, str) or not TIME_PATTERN.fullmatch(run_time):
        raise ValueError("Time must use 24-hour HH:MM format")
    zone = payload.get("timezone")
    if not _valid_zone(zone):
        raise ValueError("Choose a valid time zone")
    tasks = payload.get("tasks")
    if not isinstance(tasks, dict) or any(key not in UPDATE_TASKS or not isinstance(value, bool) for key, value in tasks.items()):
        raise ValueError("Choose which updates to run")
    tasks = {key: bool(tasks.get(key, False)) for key in UPDATE_TASKS}
    if enabled and not any(tasks.values()):
        raise ValueError("Choose at least one update to run")
    return {"enabled": enabled, "days": days, "time": run_time, "timezone": zone, "tasks": tasks}


def email_settings(store: Store) -> dict[str, Any]:
    saved = store.system_setting(EMAIL_KEY)
    merged = json.loads(json.dumps(DEFAULT_EMAIL))
    if isinstance(saved, dict):
        merged.update({key: value for key, value in saved.items() if key in merged and key != "events"})
        if isinstance(saved.get("events"), dict):
            merged["events"].update({key: bool(value) for key, value in saved["events"].items() if key in EMAIL_EVENTS})
    return merged


def public_email_settings(settings: dict[str, Any]) -> dict[str, Any]:
    public = {key: value for key, value in settings.items() if key != "password"}
    public["password_configured"] = bool(settings.get("password"))
    return public


def parse_recipients(value: Any) -> list[str]:
    if isinstance(value, str):
        value = re.split(r"[\s,;]+", value)
    if not isinstance(value, list):
        raise ValueError("Recipients must be a list of email addresses")
    recipients = []
    for item in value:
        if not isinstance(item, str):
            raise ValueError("Recipients must be email addresses")
        item = item.strip()
        if not item:
            continue
        if not EMAIL_PATTERN.fullmatch(item):
            raise ValueError(f"“{item}” is not a valid email address")
        if item.lower() not in {existing.lower() for existing in recipients}:
            recipients.append(item)
    if len(recipients) > 20:
        raise ValueError("Use at most 20 recipients")
    return recipients


def validate_email_settings(payload: Any, existing: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Send the email settings as a JSON object")
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    host = payload.get("smtp_host", "")
    if not isinstance(host, str) or len(host.strip()) > 253 or not re.fullmatch(r"[A-Za-z0-9.\-:\[\]]*", host.strip()):
        raise ValueError("Enter a valid SMTP server name")
    host = host.strip()
    port = payload.get("smtp_port")
    if isinstance(port, bool) or not isinstance(port, int) or port not in range(1, 65536):
        raise ValueError("SMTP port must be 1–65535")
    security = payload.get("security")
    if security not in {"starttls", "ssl", "none"}:
        raise ValueError("Security must be STARTTLS, SSL/TLS, or none")
    username = payload.get("username", "")
    if not isinstance(username, str) or len(username) > 254 or any(ord(char) < 32 for char in username):
        raise ValueError("Enter a valid SMTP username")
    password = payload.get("password", "")
    if not isinstance(password, str) or len(password) > 512 or any(char in password for char in "\r\n"):
        raise ValueError("Enter a valid SMTP password")
    if password == "" and not payload.get("clear_password"):
        password = existing.get("password", "")
    sender = payload.get("sender", "")
    if not isinstance(sender, str) or (sender.strip() and not EMAIL_PATTERN.fullmatch(sender.strip())):
        raise ValueError("The From address must be a valid email address")
    sender = sender.strip()
    recipients = parse_recipients(payload.get("recipients", []))
    events = payload.get("events")
    if not isinstance(events, dict) or any(key not in EMAIL_EVENTS or not isinstance(value, bool) for key, value in events.items()):
        raise ValueError("Choose which events send email")
    events = {key: bool(events.get(key, False)) for key in EMAIL_EVENTS}
    offline_minutes = payload.get("offline_minutes")
    if isinstance(offline_minutes, bool) or not isinstance(offline_minutes, int) or offline_minutes not in range(1, 1441):
        raise ValueError("Offline delay must be 1–1440 minutes")
    summary_time = payload.get("summary_time")
    if not isinstance(summary_time, str) or not TIME_PATTERN.fullmatch(summary_time):
        raise ValueError("Summary time must use 24-hour HH:MM format")
    zone = payload.get("timezone")
    if not _valid_zone(zone):
        raise ValueError("Choose a valid time zone")
    if enabled:
        if not host:
            raise ValueError("Enter the SMTP server before turning on email notifications")
        if not sender:
            raise ValueError("Enter the From address before turning on email notifications")
        if not recipients:
            raise ValueError("Add at least one recipient before turning on email notifications")
        if username and not password:
            raise ValueError("Enter the SMTP password for this username")
    return {
        "enabled": enabled, "smtp_host": host, "smtp_port": port, "security": security,
        "username": username, "password": password, "sender": sender, "recipients": recipients,
        "events": events, "offline_minutes": offline_minutes, "summary_time": summary_time, "timezone": zone,
    }


# ------------------------------------------------------------------- email


def send_email(settings: dict[str, Any], subject: str, body: str, timeout: float = 20.0) -> None:
    """Send one plain-text email with the saved SMTP settings. Raises on failure."""
    if not settings.get("smtp_host") or not settings.get("sender") or not settings.get("recipients"):
        raise ValueError("Email is not configured: set the SMTP server, From address, and recipients")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings["sender"]
    message["To"] = ", ".join(settings["recipients"])
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid(domain=settings["sender"].rpartition("@")[2] or None)
    message.set_content(body)
    host, port, security = settings["smtp_host"], int(settings["smtp_port"]), settings.get("security", "starttls")
    context = ssl.create_default_context()
    if security == "ssl":
        client: smtplib.SMTP = smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
    else:
        client = smtplib.SMTP(host, port, timeout=timeout)
    try:
        client.ehlo()
        if security == "starttls":
            client.starttls(context=context)
            client.ehlo()
        if settings.get("username"):
            client.login(settings["username"], settings.get("password", ""))
        client.send_message(message)
    finally:
        try:
            client.quit()
        except (smtplib.SMTPException, OSError):
            client.close()


# -------------------------------------------------------------- host helper


HOST_REQUESTS = (("status.json", "request.json"), ("os-status.json", "os-request.json"), ("reboot-status.json", "reboot-request.json"))


def host_maintenance_busy(host_update_dir: Path) -> str | None:
    for status_name, request_name in HOST_REQUESTS:
        try:
            current = json.loads((host_update_dir / status_name).read_text())
        except (OSError, json.JSONDecodeError):
            current = {}
        if current.get("state") in {"queued", "running", "rebooting"} or (host_update_dir / request_name).exists():
            return str(current.get("state", "queued"))
    return None


def queue_host_request(host_update_dir: Path, kind: str, action: str = "") -> tuple[int, dict[str, Any]]:
    """Queue a server software ("server") or Ubuntu ("ubuntu") update for the host helper."""
    if kind == "server":
        installed, request_name, status_name, prefix = "installed", "request.json", "status.json", ".update-request-"
        action = action or "update"
        missing, failed = "The host update helper is not installed", "The host update request could not be written"
    else:
        installed, request_name, status_name, prefix = "os-installed", "os-request.json", "os-status.json", ".os-update-request-"
        action = "os_update"
        missing, failed = "The host OS update helper is not installed", "The host OS update request could not be written"
    if not (host_update_dir / installed).is_file():
        return HTTPStatus.SERVICE_UNAVAILABLE, {"error": missing}
    busy = host_maintenance_busy(host_update_dir)
    if busy:
        return HTTPStatus.CONFLICT, {"error": "Another server maintenance action is already in progress", "state": busy}
    host_update_dir.mkdir(parents=True, exist_ok=True)
    request_path = host_update_dir / request_name
    if request_path.exists():
        return HTTPStatus.CONFLICT, {"error": "A server update request is already queued"}
    request_id = secrets.token_hex(16)
    descriptor, temporary = tempfile.mkstemp(prefix=prefix, dir=host_update_dir, text=True)
    try:
        os.fchown(descriptor, -1, host_update_dir.stat().st_gid)
        os.fchmod(descriptor, 0o640)
        with os.fdopen(descriptor, "w") as stream:
            json.dump({"id": request_id, "action": action}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        status = {"request_id": request_id, "state": "queued", "requested_at": _iso()}
        (host_update_dir / status_name).write_text(json.dumps(status) + "\n")
        os.replace(temporary, request_path)
    except OSError:
        if kind == "server":
            try:
                (host_update_dir / status_name).write_text(json.dumps({"state": "idle"}) + "\n")
            except OSError:
                pass
        return HTTPStatus.SERVICE_UNAVAILABLE, {"error": failed}
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return HTTPStatus.ACCEPTED, {"ok": True, **status}


def host_request_result(host_update_dir: Path, kind: str, request_id: str) -> dict[str, Any] | None:
    """Return the helper's finished status for request_id, or None while it is pending."""
    status_name = "status.json" if kind == "server" else "os-status.json"
    try:
        status = json.loads((host_update_dir / status_name).read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if status.get("request_id") != request_id or status.get("state") in {"queued", "running", "rebooting", None}:
        return None
    return status


PI_PACKAGE_TIMEOUT_SECONDS = 15 * 60


def package_pi_software(host_update_dir: Path, stop: threading.Event, poll_seconds: float = 2.0,
                        timeout: float = PI_PACKAGE_TIMEOUT_SECONDS) -> dict[str, Any]:
    """Ask the host helper to package the release branch's Pi software, without updating the server."""
    status, payload = queue_host_request(host_update_dir, "server", "package_pis")
    if status != HTTPStatus.ACCEPTED:
        raise RuntimeError(payload.get("error", "The Pi software could not be requested"))
    request_id = payload["request_id"]
    deadline = time.monotonic() + timeout
    while not stop.is_set():
        result = host_request_result(host_update_dir, "server", request_id)
        if result is not None:
            if result.get("state") != "succeeded":
                raise RuntimeError(result.get("error") or "The server could not package the Pi software")
            return result
        if time.monotonic() > deadline:
            raise RuntimeError("The server did not finish packaging the Pi software within 15 minutes")
        stop.wait(poll_seconds)
    raise RuntimeError("Stopped before the Pi software was ready")


# ------------------------------------------------------------- scheduling


def schedule_slot(schedule: dict[str, Any], now: datetime) -> str | None:
    """Return the run slot (local date) when now falls in the schedule's one-hour start window."""
    if not schedule.get("enabled"):
        return None
    local = now.astimezone(_zone(schedule.get("timezone", "UTC")))
    hour, minute = (int(part) for part in schedule.get("time", "03:00").split(":"))
    start = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if not start <= local < start + SCHEDULE_WINDOW:
        return None
    if local.weekday() not in schedule.get("days", []):
        return None
    return start.date().isoformat()


def next_scheduled_run(schedule: dict[str, Any], now: datetime | None = None) -> str | None:
    if not schedule.get("enabled") or not schedule.get("days"):
        return None
    zone = _zone(schedule.get("timezone", "UTC"))
    local = (now or _now()).astimezone(zone)
    hour, minute = (int(part) for part in schedule.get("time", "03:00").split(":"))
    for offset in range(8):
        day = (local + timedelta(days=offset)).date()
        candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
        if candidate.weekday() in schedule["days"] and candidate > local:
            return candidate.isoformat(timespec="minutes")
    return None


def nvr_alerts(store: Store, supervisor: Any, root: Path, storage: dict | None, cameras: dict[str, bool] | None = None) -> list[str]:
    """The recording problems shown on the NVR page."""
    from .recording import recording_schedule_active

    running = bool(supervisor and supervisor._thread and supervisor._thread.is_alive())
    settings = supervisor._settings() if supervisor else {}
    if cameras is None:
        processes = dict(supervisor._processes) if supervisor else {}
        cameras = {camera["id"]: bool((entry := processes.get(camera["id"])) and entry[0].poll() is None)
                   for camera in store.devices("camera")}
    alerts = []
    if storage is None:
        alerts.append("Recording storage is unavailable")
    elif storage["free_bytes"] <= int(settings.get("min_free_gb", 5)) * 1024**3:
        alerts.append("Recording paused: minimum free-space reserve reached")
    if settings.get("recording_enabled", True) and not running:
        alerts.append("Recorder service is unavailable")
    if settings.get("recording_enabled", True) and running:
        for camera in store.devices("camera"):
            if not settings.get("camera_recording", {}).get(camera["id"], True):
                continue
            schedule = settings.get("camera_schedules", {}).get(camera["id"], settings.get("recording_schedule", {}))
            if recording_schedule_active(schedule) and not cameras.get(camera["id"]):
                alerts.append(f"{camera.get('name', camera['id'])}: recorder is not running")
    return alerts


class AutomationService:
    """Background loop for scheduled updates and email notifications."""

    def __init__(
        self,
        store: Store,
        fleet_agent_updater: Any,
        fleet_os_updater: Any,
        host_update_dir: Path,
        recordings_dir: Path,
        supervisor: Any = None,
        poll_seconds: float = 30.0,
        step_poll_seconds: float = 10.0,
        sender: Callable[[dict[str, Any], str, str], None] = send_email,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self.store = store
        self.fleet_agent_updater = fleet_agent_updater
        self.fleet_os_updater = fleet_os_updater
        self.host_update_dir = Path(host_update_dir)
        self.recordings_dir = Path(recordings_dir)
        self.supervisor = supervisor
        self.poll_seconds = poll_seconds
        self.step_poll_seconds = step_poll_seconds
        self.sender = sender
        self.clock = clock
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._run_thread: threading.Thread | None = None
        self._pending_alerts: set[str] = set()

    # lifecycle -----------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="automation", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        for thread in (self._thread, self._run_thread):
            if thread and thread.is_alive():
                thread.join(timeout=2)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # keep the loop alive; report in the server log
                print(f"Automation check failed: {exc}", flush=True)
            self._stop.wait(self.poll_seconds)

    def tick(self) -> None:
        now = self.clock()
        self._check_schedule(now)
        self._check_server_followup(now)
        self._check_notifications(now)

    # scheduled updates ---------------------------------------------------

    def last_run(self) -> dict[str, Any] | None:
        run = self.store.system_setting(AUTO_UPDATE_RUN_KEY)
        return run if isinstance(run, dict) else None

    def running(self) -> bool:
        run = self.last_run()
        return bool(run and run.get("state") in {"running", "waiting_server"})

    def _check_schedule(self, now: datetime) -> None:
        schedule = schedule_settings(self.store)
        slot = schedule_slot(schedule, now)
        if not slot:
            return
        last = self.last_run()
        if last and (last.get("slot") == slot or last.get("state") in {"running", "waiting_server"}):
            return
        self.start_run(schedule, trigger="schedule", slot=slot)

    def start_run(self, schedule: dict[str, Any] | None = None, trigger: str = "manual", slot: str | None = None) -> dict[str, Any]:
        with self._lock:
            if self.running() or (self._run_thread and self._run_thread.is_alive()):
                raise ValueError("An automatic update run is already in progress")
            schedule = schedule or schedule_settings(self.store)
            tasks = [task for task in UPDATE_TASKS if schedule.get("tasks", {}).get(task)]
            if not tasks:
                raise ValueError("Choose at least one update to run")
            run = {
                "id": uuid.uuid4().hex,
                "trigger": trigger,
                "slot": slot or "",
                "state": "running",
                "started_at": _iso(self.clock()),
                "finished_at": None,
                "steps": [{"task": task, "label": UPDATE_TASK_LABELS[task], "state": "waiting", "message": ""} for task in tasks],
            }
            self._save_run(run)
            self.store.audit("automation.update.start", run["id"], "automation", {"trigger": trigger, "tasks": tasks})
            self._run_thread = threading.Thread(target=self._execute_run, args=(run,), name="automatic-update", daemon=True)
            self._run_thread.start()
            return run

    def _save_run(self, run: dict[str, Any]) -> None:
        self.store.set_system_setting(AUTO_UPDATE_RUN_KEY, run)

    def _wait(self, check: Callable[[], dict[str, Any] | None], timeout: float) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        while not self._stop.is_set() and time.monotonic() < deadline:
            result = check()
            if result is not None:
                return result
            self._stop.wait(self.step_poll_seconds)
        return None

    def _execute_run(self, run: dict[str, Any]) -> None:
        try:
            for step in run["steps"]:
                if self._stop.is_set():
                    return
                step["state"] = "running"
                step["started_at"] = _iso(self.clock())
                self._save_run(run)
                if step["task"] in {"agent", "pi_os"}:
                    self._run_fleet_step(step)
                elif step["task"] == "ubuntu":
                    self._run_host_step(step)
                elif step["task"] == "server":
                    status, payload = queue_host_request(self.host_update_dir, "server")
                    if status == HTTPStatus.ACCEPTED:
                        step.update(state="requested", request_id=payload["request_id"],
                                    message="Server update requested; the dashboard restarts while it installs.")
                        run["state"] = "waiting_server"
                        self._save_run(run)
                        return  # finished by _check_server_followup, usually after a restart
                    step.update(state="failed", message=payload.get("error", "Server update could not be requested"))
                step["finished_at"] = _iso(self.clock())
                self._save_run(run)
            self._finish_run(run)
        except Exception as exc:
            run["state"] = "failed"
            run["error"] = str(exc)
            run["finished_at"] = _iso(self.clock())
            self._save_run(run)
            self._notify_update_result(run)

    def _run_fleet_step(self, step: dict[str, Any]) -> None:
        coordinator = self.fleet_agent_updater if step["task"] == "agent" else self.fleet_os_updater
        try:
            job, _started = coordinator.start()
        except ValueError as exc:
            step.update(state="skipped", message=str(exc))
            return
        step["job_id"] = job["id"]

        def finished() -> dict[str, Any] | None:
            current = coordinator.status() or {}
            if current.get("id") != job["id"]:
                return {"state": "failed", "error": "The update job was replaced by another request"}
            return current if current.get("state") not in {"queued", "running"} else None

        result = self._wait(finished, STEP_TIMEOUT_SECONDS)
        if result is None:
            step.update(state="failed", message="Did not finish within 3 hours")
            return
        targets = result.get("targets", [])
        done = sum(target.get("state") == "succeeded" for target in targets)
        skipped = sum(target.get("state") == "skipped" for target in targets)
        summary = f"{done} of {len(targets)} Pis updated" + (f", {skipped} skipped" if skipped else "")
        step.update(state="succeeded" if result.get("state") == "succeeded" else "failed",
                    message=result.get("error") or summary)

    def _run_host_step(self, step: dict[str, Any]) -> None:
        status, payload = queue_host_request(self.host_update_dir, "ubuntu")
        if status != HTTPStatus.ACCEPTED:
            step.update(state="skipped" if status == HTTPStatus.SERVICE_UNAVAILABLE else "failed",
                        message=payload.get("error", "Ubuntu update could not be requested"))
            return
        request_id = payload["request_id"]
        result = self._wait(lambda: host_request_result(self.host_update_dir, "ubuntu", request_id), STEP_TIMEOUT_SECONDS)
        if result is None:
            step.update(state="failed", message="Did not finish within 3 hours")
            return
        succeeded = result.get("state") == "succeeded"
        step.update(state="succeeded" if succeeded else "failed",
                    message="Ubuntu packages updated" if succeeded else result.get("error", "Ubuntu update failed"))

    def _check_server_followup(self, now: datetime) -> None:
        run = self.last_run()
        if not run or run.get("state") != "waiting_server":
            return
        step = next((item for item in run.get("steps", []) if item.get("task") == "server"), None)
        if not step or not step.get("request_id"):
            self._finish_run(run)
            return
        result = host_request_result(self.host_update_dir, "server", step["request_id"])
        if result is None:
            try:
                started = datetime.fromisoformat(step.get("started_at") or run["started_at"])
            except (TypeError, ValueError, KeyError):
                started = now
            if now - started < timedelta(seconds=SERVER_FOLLOWUP_SECONDS):
                return
            step.update(state="failed", message="No server update result within 2 hours")
        elif result.get("state") == "failed":
            step.update(state="failed", message=result.get("error", "Server update failed"))
        else:
            step.update(state="succeeded", message="Server software is up to date")
        step["finished_at"] = _iso(now)
        self._finish_run(run)

    def _finish_run(self, run: dict[str, Any]) -> None:
        steps = run.get("steps", [])
        run["state"] = "failed" if any(step.get("state") == "failed" for step in steps) else "succeeded"
        run["finished_at"] = _iso(self.clock())
        self._save_run(run)
        self.store.audit("automation.update.finish", run["id"], "automation", {"state": run["state"]})
        self._notify_update_result(run)

    def _notify_update_result(self, run: dict[str, Any]) -> None:
        lines = [f"Automatic update run {'finished' if run['state'] == 'succeeded' else 'had problems'}.", ""]
        for step in run.get("steps", []):
            lines.append(f"- {step['label']}: {step['state']}" + (f" — {step['message']}" if step.get("message") else ""))
        if run.get("error"):
            lines += ["", f"Error: {run['error']}"]
        lines += ["", f"Started {run.get('started_at')} · finished {run.get('finished_at')}"]
        subject = "Automatic updates succeeded" if run["state"] == "succeeded" else "Automatic updates need attention"
        self.notify("updates", subject, "\n".join(lines))

    # notifications -------------------------------------------------------

    def notification_state(self) -> dict[str, Any]:
        state = self.store.system_setting(NOTIFY_STATE_KEY)
        return state if isinstance(state, dict) else {}

    def _save_state(self, state: dict[str, Any]) -> None:
        self.store.set_system_setting(NOTIFY_STATE_KEY, state)

    def notify(self, event: str, subject: str, body: str) -> bool:
        settings = email_settings(self.store)
        if not settings["enabled"] or not settings["events"].get(event):
            return False
        return self._deliver(settings, subject, body)

    def _deliver(self, settings: dict[str, Any], subject: str, body: str) -> bool:
        state = self.notification_state()
        try:
            self.sender(settings, f"[Pi CCTV] {subject}", body + "\n\n— Pi CCTV management server\n")
        except Exception as exc:
            state.update(last_error=str(exc) or exc.__class__.__name__, last_error_at=_iso(self.clock()))
            self._save_state(state)
            print(f"Email notification failed: {exc}", flush=True)
            return False
        state.update(last_sent_at=_iso(self.clock()), last_subject=subject, last_error="")
        self._save_state(state)
        return True

    def send_test(self, settings: dict[str, Any]) -> None:
        self.sender(settings, "[Pi CCTV] Test email", "Email notifications from your Pi CCTV server are working.\n")

    def _storage(self) -> dict | None:
        try:
            import shutil
            disk = shutil.disk_usage(self.recordings_dir)
            return {"total_bytes": disk.total, "free_bytes": disk.free, "used_bytes": disk.used}
        except OSError:
            return None

    def _check_notifications(self, now: datetime) -> None:
        settings = email_settings(self.store)
        if not settings["enabled"]:
            return
        state = self.notification_state()
        devices = self.store.devices()
        alerts = set(nvr_alerts(self.store, self.supervisor, self.recordings_dir, self._storage())) if self.supervisor else set()
        # An alert must show on two checks in a row, so recorder start-up does not send email.
        confirmed = alerts & self._pending_alerts
        self._pending_alerts = alerts
        if not state.get("baseline"):
            # Turning notifications on starts from the current state instead of
            # emailing about every Pi that was already offline.
            state.update(
                baseline=_iso(now),
                offline=sorted(device["id"] for device in devices if device["status"] == "offline"),
                recording_alerts=sorted(alerts),
            )
            self._save_state(state)
            return
        if settings["events"].get("device_offline"):
            self._check_devices(settings, state, devices, now)
        if settings["events"].get("recording") and self.supervisor:
            previous = set(state.get("recording_alerts", []))
            current = (previous & alerts) | confirmed
            new, cleared = sorted(current - previous), sorted(previous - alerts)
            state = self.notification_state()
            state["recording_alerts"] = sorted(current)
            self._save_state(state)
            if new:
                self._deliver(settings, "Recording problem", "Recording needs attention:\n\n" + "\n".join(f"- {item}" for item in new))
            if cleared:
                self._deliver(settings, "Recording recovered", "These recording problems have cleared:\n\n" + "\n".join(f"- {item}" for item in cleared))
        if settings["events"].get("daily_summary"):
            self._check_summary(settings, devices, alerts, now)

    def _check_devices(self, settings: dict[str, Any], state: dict[str, Any], devices: list[dict], now: datetime) -> None:
        notified = set(state.get("offline", []))
        known = {device["id"] for device in devices}
        delay = timedelta(minutes=int(settings["offline_minutes"]))
        went_offline, recovered = [], []
        for device in devices:
            if device["status"] == "offline" and device["id"] not in notified:
                try:
                    last_seen = datetime.fromisoformat(device.get("last_seen") or "")
                except ValueError:
                    continue
                if now - last_seen >= delay:
                    went_offline.append(device)
            elif device["status"] == "online" and device["id"] in notified:
                recovered.append(device)
        if not went_offline and not recovered and notified <= known:
            return
        notified = (notified & known) | {device["id"] for device in went_offline}
        notified -= {device["id"] for device in recovered}
        state = self.notification_state()
        state["offline"] = sorted(notified)
        self._save_state(state)
        zone = _zone(settings["timezone"])

        def describe(device: dict) -> str:
            try:
                seen = datetime.fromisoformat(device["last_seen"]).astimezone(zone).strftime("%b %-d, %-I:%M %p")
            except (TypeError, ValueError, KeyError):
                seen = "never"
            place = f" · {device['location']}" if device.get("location") else ""
            return f"- {device['name']} ({device['kind']}{place}) — last seen {seen}"

        if went_offline:
            names = ", ".join(device["name"] for device in went_offline)
            subject = f"{names} offline" if len(went_offline) == 1 else f"{len(went_offline)} Pis offline"
            self._deliver(settings, subject, f"No heartbeat for at least {settings['offline_minutes']} minutes:\n\n" + "\n".join(describe(device) for device in went_offline))
        if recovered:
            names = ", ".join(device["name"] for device in recovered)
            subject = f"{names} back online" if len(recovered) == 1 else f"{len(recovered)} Pis back online"
            self._deliver(settings, subject, "Heartbeats resumed:\n\n" + "\n".join(f"- {device['name']} ({device['kind']})" for device in recovered))

    def _check_summary(self, settings: dict[str, Any], devices: list[dict], alerts: set[str], now: datetime) -> None:
        local = now.astimezone(_zone(settings["timezone"]))
        hour, minute = (int(part) for part in settings["summary_time"].split(":"))
        start = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if not start <= local < start + SCHEDULE_WINDOW:
            return
        day = start.date().isoformat()
        state = self.notification_state()
        if state.get("summary_date") == day:
            return
        state["summary_date"] = day
        self._save_state(state)
        online = [device for device in devices if device["status"] == "online"]
        offline = [device for device in devices if device["status"] != "online"]
        lines = [
            f"Daily status for {local.strftime('%A, %B %-d')}",
            "",
            f"Pis online: {len(online)} of {len(devices)}",
        ]
        if offline:
            lines += ["", "Offline:"] + [f"- {device['name']} ({device['kind']})" for device in offline]
        lines += ["", "Recording: " + ("no problems" if not alerts else "needs attention")]
        lines += [f"- {item}" for item in sorted(alerts)]
        run = self.last_run()
        if run:
            lines += ["", f"Last automatic update: {run.get('state')} (started {run.get('started_at')})"]
        schedule = schedule_settings(self.store)
        upcoming = next_scheduled_run(schedule, now)
        if upcoming:
            lines.append(f"Next automatic update: {upcoming}")
        self._deliver(settings, "Daily status summary", "\n".join(lines))
