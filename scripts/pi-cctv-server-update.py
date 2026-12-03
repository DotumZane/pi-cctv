#!/usr/bin/python3
"""Apply one fixed, dashboard-requested Pi CCTV server update."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


STATE_DIR = Path("/var/lib/pi-cctv-host-update")
CONFIG = Path("/etc/pi-cctv-server-update.json")
REQUEST = STATE_DIR / "request.json"
STATUS = STATE_DIR / "status.json"
LOCK = STATE_DIR / "host-maintenance.lock"
SOFTWARE_DIR = STATE_DIR / "software"
SOFTWARE_MANIFEST = "pi-cctv.json"
PACKAGE_WORKTREE = STATE_DIR / "pi-package-worktree"
ACTIONS = {"update", "check", "package_pis"}
DEFAULT_BRANCH = "main"
BRANCH_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}")
RELAY_DIR = "mediamtx"
RELAY_SCRIPT = Path("scripts/install-camera-relay.sh")
RELAY_URL = "https://github.com/bluenviron/mediamtx/releases/download/v{version}/{archive}"
MAX_RELAY_BYTES = 256 * 1024 * 1024


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_status(value: dict) -> None:
    STATE_DIR.mkdir(mode=0o770, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".status-", dir=STATE_DIR, text=True)
    try:
        os.fchmod(fd, 0o660)
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, STATUS)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def consume_request() -> dict | None:
    try:
        fd = os.open(REQUEST, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    try:
        with os.fdopen(fd, "r") as stream:
            file_info = os.fstat(stream.fileno())
            if not stat.S_ISREG(file_info.st_mode) or file_info.st_size > 4096:
                raise ValueError("request file is not a small regular file")
            payload = json.load(stream)
    finally:
        REQUEST.unlink(missing_ok=True)
    if not isinstance(payload, dict) or payload.get("action") not in ACTIONS:
        return {"id": "invalid", "action": "invalid"}
    request_id = payload.get("id", "")
    if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
        return {"id": "invalid", "action": "invalid"}
    return payload


def run(command: list[str], cwd: Path | None = None, timeout: int = 1800, on_line=None) -> tuple[int, str]:
    if on_line is None:
        result = subprocess.run(command, cwd=cwd, text=True, capture_output=True, timeout=timeout, check=False)
        output = (result.stdout + result.stderr).strip()
        return result.returncode, output[-12000:]
    # Stream the output so a long build can report progress as it goes.
    process = subprocess.Popen(command, cwd=cwd, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=1)
    timer = threading.Timer(timeout, process.kill)
    timer.start()
    lines: list[str] = []
    try:
        for line in process.stdout:
            lines.append(line)
            if len(lines) > 4000:
                del lines[:2000]
            try:
                on_line(line.rstrip("\n"))
            except Exception:
                pass
        code = process.wait()
    finally:
        timer.cancel()
    return code, "".join(lines).strip()[-12000:]


# Update progress shown by the dashboard: (percent, stage) per step.
STAGES = {
    "checking": (3, "Checking the server checkout"),
    "downloading": (8, "Downloading the update"),
    "applying": (15, "Applying the update"),
    "building": (20, "Building server services"),
    "starting": (82, "Restarting server services"),
    "packaging": (92, "Preparing software for the Pis"),
}
BUILD_STEP = re.compile(r"^#\d+ \[(?P<service>[\w.-]+) +(?P<step>\d+)/(?P<steps>\d+)\]")
CONTAINER_LINE = re.compile(r"\bContainer \S+ +(Recreate|Recreated|Starting|Started|Running|Healthy|Waiting)")


class ComposeProgress:
    """Turn `docker compose up --build` output into a percentage.

    Plain BuildKit output names each build step as "[service 3/8]"; the
    share of steps reached across services moves the bar from 20 % to 80 %.
    Container start lines move it to the restart stage.
    """

    def __init__(self, status: dict) -> None:
        self.status = status
        self.services: dict[str, tuple[int, int]] = {}
        self.written = float("-inf")

    def __call__(self, line: str) -> None:
        match = BUILD_STEP.match(line)
        if match:
            service, step, steps = match["service"], int(match["step"]), int(match["steps"])
            seen, _ = self.services.get(service, (0, steps))
            self.services[service] = (max(seen, step), steps)
            done = sum(step for step, _ in self.services.values())
            total = sum(steps for _, steps in self.services.values()) or 1
            set_stage(self.status, "building", 20 + 60 * done / total)
        elif CONTAINER_LINE.search(line):
            set_stage(self.status, "starting", max(self.status.get("progress", 0), 82))
        else:
            return
        # Throttle status writes to about once a second.
        moment = time.monotonic()
        if moment - self.written >= 1:
            self.written = moment
            write_status(self.status)


def set_stage(status: dict, stage: str, percent: float | None = None) -> None:
    start, label = STAGES[stage]
    value = start if percent is None else percent
    # The bar never moves backwards within one update.
    status["progress"] = int(max(status.get("progress", 0), min(99, value)))
    status["stage"] = label


def version_at(repo: Path, ref: str, name: str = "__version__") -> str | None:
    code, source = run(["git", "show", f"{ref}:cctv/__init__.py"], repo, timeout=30)
    if code:
        return None
    match = re.search(rf"^{name}\s*=\s*['\"]([^'\"]+)['\"]", source, re.MULTILINE)
    return match.group(1) if match else None


def version_tuple(value: str | None) -> tuple[int, ...] | None:
    if not value or not re.fullmatch(r"\d+(?:\.\d+)*", value):
        return None
    return tuple(int(part) for part in value.split("."))


def bundle_commit(repo: Path, commit: str, destination: Path) -> tuple[int, str]:
    """Write a bundle whose HEAD is commit, as Pis fetch HEAD from the package."""
    code, head = run(["git", "rev-parse", "HEAD"], repo, timeout=30)
    if not code and head == commit:
        return run(["git", "bundle", "create", str(destination), "HEAD"], repo, timeout=300)
    # A detached worktree gives the bundle a HEAD at the newer commit without
    # touching the server's own checkout.
    run(["git", "worktree", "remove", "--force", str(PACKAGE_WORKTREE)], repo, timeout=60)
    shutil.rmtree(PACKAGE_WORKTREE, ignore_errors=True)
    run(["git", "worktree", "prune"], repo, timeout=60)
    try:
        code, log = run(["git", "worktree", "add", "--detach", "--no-checkout", str(PACKAGE_WORKTREE), commit], repo, timeout=120)
        if code:
            return code, log
        return run(["git", "bundle", "create", str(destination), "HEAD"], PACKAGE_WORKTREE, timeout=300)
    finally:
        run(["git", "worktree", "remove", "--force", str(PACKAGE_WORKTREE)], repo, timeout=60)
        shutil.rmtree(PACKAGE_WORKTREE, ignore_errors=True)
        run(["git", "worktree", "prune"], repo, timeout=60)


def configured_branch(config: dict) -> str:
    """Return the release branch this server follows; older configs follow main."""
    branch = config.get("branch", DEFAULT_BRANCH)
    if not isinstance(branch, str) or not BRANCH_PATTERN.fullmatch(branch) or ".." in branch:
        raise ValueError("Configured update branch is not a valid Git branch name")
    return branch


def load_repo(config: dict) -> Path:
    repo = Path(config["project_dir"]).resolve(strict=True)
    if not (repo / "docker-compose.yml").is_file() or not (repo / ".git").exists():
        raise ValueError("Configured server checkout is not a Pi CCTV Git repository")
    return repo


def publish_software(repo: Path, ref: str = "HEAD", extra: dict | None = None) -> dict:
    """Package a commit (the server's installed one by default) so its Pis can update without internet access."""
    commit_code, commit = run(["git", "rev-parse", f"{ref}^{{commit}}"], repo, timeout=30)
    if commit_code or not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise RuntimeError("Could not resolve the commit to package for the Pis")
    version = version_at(repo, commit)
    agent_version = version_at(repo, commit, "__agent_version__")
    if not version or not agent_version:
        raise RuntimeError("Could not read the installed software version")
    SOFTWARE_DIR.mkdir(mode=0o2770, parents=True, exist_ok=True)
    bundle_name = f"pi-cctv-{commit}.bundle"
    temporary = SOFTWARE_DIR / f".{bundle_name}.tmp"
    temporary.unlink(missing_ok=True)
    try:
        bundle_code, bundle_log = bundle_commit(repo, commit, temporary)
        if bundle_code:
            raise RuntimeError(f"Could not package Pi software: {bundle_log[-1000:]}")
        digest = hashlib.sha256()
        with temporary.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        size = temporary.stat().st_size
        os.replace(temporary, SOFTWARE_DIR / bundle_name)
    finally:
        temporary.unlink(missing_ok=True)
    manifest = {
        "commit": commit,
        "version": version,
        "agent_version": agent_version,
        "bundle": bundle_name,
        "sha256": digest.hexdigest(),
        "size": size,
        "created_at": now(),
        **(extra or {}),
    }
    fd, manifest_temporary = tempfile.mkstemp(prefix=".manifest-", dir=SOFTWARE_DIR, text=True)
    try:
        os.fchmod(fd, 0o660)
        with os.fdopen(fd, "w") as stream:
            json.dump(manifest, stream)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(manifest_temporary, SOFTWARE_DIR / SOFTWARE_MANIFEST)
    finally:
        if os.path.exists(manifest_temporary):
            os.unlink(manifest_temporary)
    # A Pi already downloading the previous bundle keeps its open file; only
    # unreferenced packages are removed.
    for old in SOFTWARE_DIR.glob("pi-cctv-*.bundle"):
        if old.name != bundle_name:
            old.unlink(missing_ok=True)
    return manifest


def relay_releases(repo: Path) -> tuple[str, dict[str, str]]:
    """Read the pinned camera relay version and checksums the Pis install."""
    text = (repo / RELAY_SCRIPT).read_text()
    version = re.search(r"^version=([0-9][0-9.]*)$", text, re.MULTILINE)
    checksums = dict(re.findall(r"arch=(arm64|armv7|armv6); checksum=([a-f0-9]{64})", text))
    if not version or not checksums:
        raise RuntimeError("Could not read the pinned camera relay release")
    return version.group(1), {f"mediamtx_v{version.group(1)}_linux_{arch}.tar.gz": checksum
                              for arch, checksum in checksums.items()}


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def mirror_relay(repo: Path, opener=urllib.request.urlopen) -> list[str]:
    """Keep the pinned camera relay downloads here so new Pis need no internet."""
    version, wanted = relay_releases(repo)
    target = SOFTWARE_DIR / RELAY_DIR
    target.mkdir(mode=0o2770, parents=True, exist_ok=True)
    for archive, checksum in wanted.items():
        path = target / archive
        if path.is_file() and file_sha256(path) == checksum:
            continue
        temporary = target / f".{archive}.tmp"
        try:
            with opener(RELAY_URL.format(version=version, archive=archive), timeout=120) as response, \
                    temporary.open("wb") as output:
                total = 0
                while chunk := response.read(1024 * 1024):
                    total += len(chunk)
                    if total > MAX_RELAY_BYTES:
                        raise RuntimeError(f"{archive} is larger than expected")
                    output.write(chunk)
            if file_sha256(temporary) != checksum:
                raise RuntimeError(f"{archive} failed its checksum")
            os.chmod(temporary, 0o644)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    for old in target.glob("mediamtx_*"):
        if old.name not in wanted:
            old.unlink(missing_ok=True)
    return sorted(wanted)


def publish_only() -> int:
    """Publish the current checkout for Pis; used once by the updater installer."""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            manifest = publish_software(load_repo(json.loads(CONFIG.read_text())))
        except Exception as exc:
            print(f"Could not publish Pi software: {exc}", file=sys.stderr)
            return 1
        print(f"Published Pi software {manifest['version']} ({manifest['commit'][:12]}) for this dashboard's Pis.")
        try:
            mirror_relay(load_repo(json.loads(CONFIG.read_text())))
            print("Mirrored the camera relay download for new Pis.")
        except Exception as exc:
            print(f"Warning: could not mirror the camera relay download; new Pis will use GitHub: {exc}", file=sys.stderr)
    return 0


def package_pis(repo: Path, status: dict, before: str, target: str) -> int:
    """Offer the release branch's Pi software to the Pis while the server keeps running its own version."""
    set_stage(status, "packaging")
    status["message"] = "Packaging the newest Pi software; the server software is not changed"
    write_status(status)
    server_version = status.get("current_version")
    agent_version = version_at(repo, target, "__agent_version__")
    required = version_at(repo, target, "__min_server_version__")
    if before != target and run(["git", "merge-base", "--is-ancestor", before, target], repo, timeout=30)[0]:
        raise RuntimeError("The release branch is not a direct upgrade of this server; update the server software")
    if version_tuple(required) is None or version_tuple(server_version) is None \
            or version_tuple(server_version) < version_tuple(required):
        raise RuntimeError(f"Pi agent {agent_version or 'update'} needs server software {required or 'newer'} or later; "
                           "update the server software first")
    extra = {"pi_only": True, "server_version": server_version, "min_server_version": required} if before != target else None
    published = publish_software(repo, target, extra)
    status.update(
        state="succeeded",
        progress=100,
        stage="Pi software ready",
        finished_at=now(),
        pi_software_commit=published["commit"][:12],
        pi_software_agent_version=published["agent_version"],
        message=f"Pi agent {published['agent_version']} is ready for this dashboard's Pis; server software unchanged",
    )
    write_status(status)
    return 0


def main() -> int:
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            request = consume_request()
        except Exception as exc:
            write_status({"state": "failed", "finished_at": now(), "error": f"Invalid update request: {exc}"})
            return 1
        if not request:
            return 0
        request_id = request["id"]
        status = {"request_id": request_id, "state": "running", "started_at": now(), "log": "", "progress": 0}
        if request.get("action") not in ACTIONS:
            status.update(state="failed", finished_at=now(), error="Invalid update request")
            write_status(status)
            return 1
        if request.get("action") in {"update", "package_pis"}:
            set_stage(status, "checking")
        write_status(status)
        try:
            config = json.loads(CONFIG.read_text())
            repo = load_repo(config)
            release = configured_branch(config)
            status["branch"] = release
            clean, details = run(["git", "status", "--porcelain"], repo, timeout=30)
            if clean != 0 or details:
                raise RuntimeError("Server checkout has local changes; refusing to overwrite them")
            branch_code, branch = run(["git", "branch", "--show-current"], repo, timeout=30)
            if branch_code or branch != release:
                raise RuntimeError(f"Server checkout must be on the {release} branch")
            if request.get("action") in {"update", "package_pis"}:
                set_stage(status, "downloading")
                write_status(status)
            fetch_code, fetch_log = run(["git", "fetch", "--prune", "origin", release], repo, timeout=180)
            status["log"] = fetch_log
            if fetch_code:
                raise RuntimeError(f"Could not fetch origin/{release}")
            before_code, before = run(["git", "rev-parse", "HEAD"], repo, timeout=30)
            target_code, target = run(["git", "rev-parse", f"origin/{release}"], repo, timeout=30)
            if before_code or target_code:
                raise RuntimeError("Could not resolve local or remote Git commit")
            status["current_commit"] = before[:12]
            status["available_commit"] = target[:12]
            status["current_version"] = version_at(repo, "HEAD")
            status["available_version"] = version_at(repo, f"origin/{release}")
            if request.get("action") == "check":
                status.pop("progress", None)
                status.update(state="idle", checked_at=now(), finished_at=now())
                write_status(status)
                return 0
            if request.get("action") == "package_pis":
                return package_pis(repo, status, before, target)
            set_stage(status, "applying")
            write_status(status)
            if before != target:
                merge_code, merge_log = run(["git", "merge", "--ff-only", f"origin/{release}"], repo, timeout=60)
                status["log"] = (status["log"] + "\n" + merge_log).strip()[-12000:]
                if merge_code:
                    raise RuntimeError("Update is not a fast-forward; manual recovery is required")
            status["message"] = "Building and starting server services"
            set_stage(status, "building")
            write_status(status)
            # Start every service in the updated docker-compose.yml. This script
            # is the copy loaded before the merge, so a hard-coded service list
            # would miss services that the new code adds.
            compose_code, compose_log = run(["docker", "compose", "up", "-d", "--build"], repo, timeout=1800,
                                            on_line=ComposeProgress(status))
            status["log"] = (status["log"] + "\n" + compose_log).strip()[-12000:]
            if compose_code:
                raise RuntimeError("Docker Compose could not build and start the management service")
            final_code, final = run(["git", "rev-parse", "--short=12", "HEAD"], repo, timeout=30)
            final_commit = final if not final_code else target[:12]
            status["message"] = "Packaging software for this dashboard's Pis"
            set_stage(status, "packaging")
            write_status(status)
            try:
                published = publish_software(repo)
                status["pi_software_commit"] = published["commit"][:12]
                status["message"] = "Server updated; its Pis can now update from this dashboard"
                try:
                    mirror_relay(repo)
                except Exception as exc:
                    status["message"] += f" (camera relay download not mirrored: {exc})"
            except Exception as exc:
                # The server itself is updated; Pis fall back to GitHub until
                # the next successful package.
                status["message"] = f"Server updated, but Pi software could not be packaged: {exc}"
            status.update(
                state="succeeded",
                progress=100,
                stage="Update complete",
                finished_at=now(),
                updated_commit=final_commit,
                current_commit=final_commit,
                available_commit=final_commit,
                current_version=status.get("available_version") or status.get("current_version"),
            )
            write_status(status)
            return 0
        except Exception as exc:  # status is the dashboard's recovery detail
            status.update(state="failed", finished_at=now(), error=str(exc))
            write_status(status)
            return 1


if __name__ == "__main__":
    if sys.argv[1:] == ["--publish-software"]:
        raise SystemExit(publish_only())
    raise SystemExit(main())
