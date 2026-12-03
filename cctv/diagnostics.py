"""Turn a Pi's raw health details into a short, readable diagnostic report."""

from __future__ import annotations

import re
import subprocess
import time
from datetime import datetime
from typing import Callable

# Lines that are normal on every start and push useful history out of the report.
NOISE = [re.compile(pattern) for pattern in (
    r"\bS[RGB]{4}\d+(?:_CSI2P)?,\d+x\d+/[\d.]+ - Score:",  # libcamera sensor mode candidates
    r"Mode selection for \d+:\d+",
    r"\]\s+INFO\s",                                          # libcamera INFO chatter
    r"Redistribute latency",
    r"Progress: \(",
    r"New clock: GstSystemClock",
    r"Setting pipeline to (?:PAUSED|PLAYING)",
    r"Pipeline is (?:live|PREROLLED|PREROLLING)",
    r"Timestamps are unset in a packet",
    r"Non-monotonic DTS",
)]
ERROR = re.compile(r"\b(?:error|failed|unable|cannot|could not|not found)\b", re.IGNORECASE)
TIMESTAMP = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})")
# (key, pattern) pairs counted over the last hour of the agent's log.
EVENTS = (
    ("video_starts", re.compile(r"Starting media pipeline")),
    ("publisher_restarts", re.compile(r"restarting publisher")),
    ("camera_reconnects", re.compile(r"Reconnecting camera")),
    ("camera_feed_lost", re.compile(r"offline; showing local slate")),
    ("player_rebuilds", re.compile(r"rebuilding monitor player|restarting without splash")),
)
EVENT_WINDOW_MINUTES = 60
# Errors this soon after the video starts are usually parts still coming up.
STARTUP_SECONDS = 30


def is_noise(line: str) -> bool:
    return any(pattern.search(line) for pattern in NOISE)


def journal_lines(minutes: int = EVENT_WINDOW_MINUTES, limit: int = 3000) -> list[str]:
    try:
        result = subprocess.run(
            ["journalctl", "-u", "pi-cctv-agent", "--since", f"{minutes}min ago", "-n", str(limit),
             "--no-pager", "-o", "short-iso"],
            capture_output=True, text=True, timeout=8, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return result.stdout[-400_000:].splitlines()


def log_events(lines: list[str]) -> dict:
    """Count restarts, reconnects and errors in the agent's recent log."""
    events: dict = {"window_minutes": EVENT_WINDOW_MINUTES}
    for key, pattern in EVENTS:
        events[key] = sum(1 for line in lines if pattern.search(line))
    starts = [line for line in lines if EVENTS[0][1].search(line)]
    match = TIMESTAMP.match(starts[-1]) if starts else None
    if match:
        events["last_video_start"] = match.group(1)
    errors = [line for line in lines if ERROR.search(line) and not is_noise(line)]
    events["error_lines"] = len(errors)
    start_times = [stamp for stamp in (_time(line) for line in starts) if stamp]
    events["startup_error_lines"] = sum(
        1 for line in errors
        if (stamp := _time(line)) and any(0 <= (stamp - start).total_seconds() <= STARTUP_SECONDS for start in start_times)
    )
    distinct: list[str] = []
    for line in reversed(errors):
        message = line.split(": ", 1)[-1].strip()[:300]
        if message not in distinct:
            distinct.append(message)
        if len(distinct) == 5:
            break
    events["latest_errors"] = distinct
    return events


def _time(line: str) -> datetime | None:
    match = TIMESTAMP.match(line)
    try:
        return datetime.fromisoformat(match.group(1)) if match else None
    except ValueError:
        return None


def interface_bytes(read: Callable[[], str]) -> dict[str, tuple[int, int]]:
    counters = {}
    for line in read().splitlines()[2:]:
        name, _, data = line.partition(":")
        fields = data.split()
        name = name.strip()
        if name == "lo" or len(fields) < 9:
            continue
        try:
            counters[name] = (int(fields[0]), int(fields[8]))
        except ValueError:
            continue
    return counters


def network_traffic(seconds: float = 2.0, read: Callable[[], str] | None = None,
                    sleep: Callable[[float], None] = time.sleep) -> dict:
    """Measure the busiest interface's upload and download rate over a short window."""
    read = read or (lambda: open("/proc/net/dev").read())
    try:
        before = interface_bytes(read)
        sleep(seconds)
        after = interface_bytes(read)
    except OSError:
        return {}
    rates = []
    for name, (received, sent) in after.items():
        if name in before:
            down = max(0, received - before[name][0]) * 8 / seconds / 1_000_000
            up = max(0, sent - before[name][1]) * 8 / seconds / 1_000_000
            rates.append((up + down, name, up, down))
    if not rates:
        return {}
    _total, name, up, down = max(rates)
    return {"interface": name, "upload_mbps": round(up, 2), "download_mbps": round(down, 2),
            "sample_seconds": seconds}


def _duration(seconds: int) -> str:
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min"


def summarize(report: dict) -> dict:
    """Return a verdict with plain-language findings, worst first."""
    problems: list[str] = []
    notes: list[str] = []
    role = report.get("role")
    metrics = report.get("metrics") or {}
    events = report.get("events") or {}
    traffic = report.get("traffic") or {}

    for service in report.get("services") or []:
        if not service.get("active"):
            problems.append(f"Service {service.get('service')} is {service.get('state') or 'not running'}")
    processes = report.get("media_processes") or []
    if processes and not all(process.get("running") for process in processes):
        problems.append("The video pipeline is not running")
    elif not processes:
        problems.append("No video pipeline is running")
    network = report.get("network") or {}
    if network.get("rtsp_port_8554_reachable") is False:
        problems.append(f"Cannot reach the video server at {network.get('media_server')}:8554")
    if role == "camera" and metrics.get("camera_module_detected") is False:
        problems.append("The camera module is not detected")
    if role == "monitor" and metrics.get("display_detected") is False:
        problems.append("No display is detected")

    problems.extend(report.get("system_warnings") or [])

    temperature = metrics.get("cpu_temperature_c")
    if isinstance(temperature, (int, float)):
        if temperature >= 80:
            problems.append(f"CPU is very hot ({temperature} °C); it will slow down to cool off")
        elif temperature >= 70:
            notes.append(f"CPU is warm ({temperature} °C)")
    memory = metrics.get("memory_used_percent")
    if isinstance(memory, (int, float)) and memory >= 90:
        problems.append(f"Memory is nearly full ({memory}%)")
    for disk in report.get("storage") or []:
        if disk.get("used_percent", 0) >= 90:
            problems.append(f"Storage {disk.get('path')} is {disk.get('used_percent')}% full")

    window = events.get("window_minutes", EVENT_WINDOW_MINUTES)
    if events.get("publisher_restarts"):
        problems.append(f"Camera stream restarted {events['publisher_restarts']} time(s) in the last {window} min")
    if events.get("camera_feed_lost"):
        problems.append(f"Lost the camera feed {events['camera_feed_lost']} time(s) in the last {window} min")
    if events.get("player_rebuilds"):
        problems.append(f"Monitor player rebuilt {events['player_rebuilds']} time(s) in the last {window} min")
    if events.get("video_starts", 0) > 1:
        problems.append(f"Video pipeline started {events['video_starts']} times in the last {window} min")
    elif events.get("video_starts") == 1 and events.get("last_video_start"):
        notes.append(f"Video started at {events['last_video_start'].replace('T', ' ')} (boot, update or settings change)")
    startup = events.get("startup_error_lines", 0)
    later = events.get("error_lines", 0) - startup
    if later > 0:
        notes.append(f"{later} error message(s) in the last {window} min")
    if startup:
        notes.append(f"{startup} error message(s) while the video was starting (usually harmless)")

    if role == "camera" and "upload_mbps" in traffic and not problems:
        if traffic["upload_mbps"] < 0.2:
            problems.append(f"Almost no video is leaving the Pi ({traffic['upload_mbps']} Mbit/s upload)")
        else:
            notes.append(f"Sending about {traffic['upload_mbps']} Mbit/s of video")
    elif role == "monitor" and "download_mbps" in traffic:
        notes.append(f"Receiving about {traffic['download_mbps']} Mbit/s")
    if isinstance(metrics.get("uptime_seconds"), int):
        notes.append(f"Up {_duration(metrics['uptime_seconds'])}")

    return {"status": "attention" if problems else "healthy",
            "headline": problems[0] if problems else "Healthy · no problems found",
            "problems": problems, "notes": notes}
