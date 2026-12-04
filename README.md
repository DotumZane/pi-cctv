# Raspberry Pi Industrial CCTV System

A low-latency, centrally managed industrial CCTV system for Raspberry Pi-based cameras and monitor decoders.

## Install a fresh Pi (quick reminder)

1. Flash **Raspberry Pi OS Lite (64-bit)** with Raspberry Pi Imager. Give it a unique hostname, such as `cctv-cam-03`.
2. Plug the Pi into the CCTV network switch by Ethernet and power it on.
3. Sign in to the Pi and run this, replacing the address with the dashboard server's:

   ```bash
   curl -fsSL http://192.168.10.10:8080/install | sudo bash
   ```

4. On the dashboard, open **Devices → Pending devices**, choose **Camera** or **Monitor**, set its name and location, and click **Adopt**.

The Pi needs no internet access: its clock, OS packages, CCTV software and camera relay all come from the dashboard server. If step 3 stops with an error, its last line says what the Pi could not get from the dashboard. The [Pi install guide](docs/pi-install-guide.md) has the full steps and troubleshooting.

## Project goals

- Reliable 24/7 operation
- Extremely low camera-to-monitor latency
- Central camera and monitor management
- Flexible camera-to-monitor routing and 2×2 layouts
- Centralized recording without adding latency to live viewing
- Secure, repeatable one-command device installation
- Automatic recovery after network, software, or power interruptions

The [baseline system goals and architecture](docs/architecture.md#baseline-system-goals) record the original industrial requirements and the planned direct camera-to-monitor outage behavior. Performance targets there require hardware testing.

## Planned components

- Camera software for Raspberry Pi camera devices
- Monitor decoder software for Raspberry Pi 4 and Raspberry Pi 5
- Central management server and web dashboard
- Device enrollment and one-command installation tooling
- Centralized recording and health monitoring
- Architecture, deployment, testing, and operations documentation

For the no-key first-time setup on a fresh Raspberry Pi OS Lite install, see the [Pi install guide](docs/pi-install-guide.md).

Implementation will begin after the architecture and technical design are reviewed and approved.

## V1 quick start

### Central server

With Docker Compose installed, set up local HTTPS and the server-managed setup Wi-Fi profile, then start the management API and RTSP relay:

```bash
cp .env.example .env
# Generate a private local CA and an HTTPS certificate for the server's LAN address.
sudo bash scripts/generate-local-tls.sh --ip SERVER_LAN_IP
# Edit .env: set the real tokens, enable the AP, and set a unique shared Wi-Fi password.
sudo chmod 600 .env
sudo docker compose up -d --build
# Install the fixed, allowlisted host updater once so dashboard updates can rebuild the management container and install Ubuntu package updates.
sudo bash scripts/install-server-updater.sh
```

Media relays accept connections only from private LAN, Docker, loopback, and Tailscale address ranges. The dashboard HLS proxy requires a signed-in session. Direct RTSP and WebRTC feeds are still accessible without a password to devices in those trusted address ranges, so isolate the CCTV LAN and restrict Tailscale access with tailnet policies. Private-address filtering is defense in depth, not proof of internet isolation: router port forwarding, UPnP, proxies or source NAT can defeat address-based restrictions. Disable internet port forwards and UPnP for the CCTV services, and verify from outside the network. Existing camera Pis must receive the agent update for their local relay restrictions to apply.

The dashboard is available at `http://SERVER:8080`, including administrator controls. HTTP does not encrypt dashboard passwords, sessions, or settings, so use it only on a trusted network. Device enrollment and private setup-Wi-Fi delivery use `https://SERVER:8443`; the dashboard pages are served only over HTTP. In `.env`, set `CCTV_TLS_DIR=/etc/pi-cctv/tls`, `CCTV_TLS_CERT=/run/pi-cctv/tls/server.crt`, `CCTV_TLS_KEY=/run/pi-cctv/tls/server.key`, and `CCTV_TLS_CA_CERT=/run/pi-cctv/tls/ca.crt`. Initial `CCTV_SETUP_AP_*` values seed the server's persistent settings on first start; afterward, manage the SSID, password, country, and channel in **System settings** from the HTTP dashboard. Keep `.env` and `/etc/pi-cctv/tls/ca.key` private. On first visit, create the dashboard administrator account. The RTSP port must be reachable by cameras and monitors on the CCTV VLAN.

Run `scripts/install-server-updater.sh` once from the server checkout after Docker Compose is installed. It installs fixed systemd path services for dashboard server software updates, Ubuntu package updates, and an explicit host reboot action with reboot-completion reporting. **System settings → Server software** can then fast-forward the clean checkout's release branch and rebuild the management container; **Ubuntu system updates** runs `apt-get update` and `apt-get -y upgrade` on the server without automatically rebooting it. Use **Reboot dashboard server** when an Ubuntu update reports that a reboot is required. **Download server logs** in the Server tab exports recent management-server output and the latest maintenance output; logs are retained across restarts with bounded storage. The web container does not receive the Docker socket or an unrestricted host shell. On the **Devices** page, **Update outdated online Pis** and **Update online Pis one at a time** run as server-side, persisted jobs; their progress remains available if the browser closes or refreshes. When **Check latest build** finds a newer Pi agent that works with the server's current version, the button becomes **Update Pis to agent …**: the host helper packages that release's Pi software without updating or restarting the server, then the Pis update one at a time. Each release's `__min_server_version__` in `cctv/__init__.py` names the oldest server its Pi agent works with; raise it whenever a Pi change needs a matching server change, and the dashboard then asks for a server update first. Each device page also reports when its individual CCTV software update is queued, running, succeeded, or failed. Pi OS updates may restart services but never reboot a device automatically. Use SSH for first-time bootstrap or recovery if a device cannot reach the dashboard, or if a host helper has not been installed.

#### Release branch and Pi updates without internet

The server follows the branch its checkout is on when the updater is installed, `main` by default. For mill servers, keep a separate `stable` branch, switch the checkout to it, and reinstall the updater:

```bash
git checkout stable
sudo bash scripts/install-server-updater.sh --branch stable
```

After each successful server update, and once when the updater is installed, the server packages its installed commit for its own Pis. Pi CCTV software updates download that package from the dashboard (`/software/pi-cctv.json` and `/software/pi-cctv.bundle`), check its SHA-256 digest, and fast-forward to exactly the dashboard's version, so Pis need no internet access for CCTV software. A Pi already on a newer version is not downgraded. If the dashboard has no current package, for example an older server or one updated manually over SSH, the Pi falls back to GitHub and logs a warning.

The server also runs a package cache (`apt-cache` service, port 3142) for Pi OS updates and the packages CCTV software updates install. Each Pi agent sets apt to use its dashboard's cache whenever port 3142 answers and to connect directly otherwise, so a server without the cache, or a Pi running on a switch alone, behaves as before. Each package downloads once per server instead of once per Pi. If the server also has an internet-facing network port, set `CCTV_LAN_BIND` in `.env` to its CCTV-network address. HTTP package sources are cached; HTTPS Debian and Raspberry Pi sources pass through uncached.

The server also runs a time server (`time-server` service, UDP 123). Each Pi agent sets systemd-timesyncd to use the dashboard first and public pool servers after it, so recordings, Pi logs, and burned-in camera timestamps agree without the Pis needing internet access. The time server follows internet time when the server has it and keeps serving the server's own clock when it does not. It does not adjust the Ubuntu host's clock; the host keeps its usual time sync. If the host already runs its own NTP server on port 123, Docker cannot start this service.

When moving existing Pis to the new update path, update the server first, then update every Pi once while it still has internet access. That update still comes from GitHub; later updates come from the dashboard.

Administrators can use **System settings → Pi connection addresses** from the HTTP dashboard to migrate online Pis when the dashboard or MediaMTX address changes. Each Pi authenticates a heartbeat to the new HTTPS origin before atomically saving the new management and media addresses, so an unreachable server or untrusted certificate leaves its old configuration in place. The new address must lead to the same dashboard database and device credentials; this changes endpoints only and does not migrate device records between servers. Offline Pis must be brought online or recovered separately.

### Upgrade an existing dashboard server

An older server build without **System settings → Server software** cannot update itself from its dashboard. From the existing Git checkout on the Ubuntu server, run this one-time bootstrap:

```bash
cd ~/pi-cctv
git pull --ff-only origin main
sudo docker compose up -d --build management discovery
sudo bash scripts/install-server-updater.sh
```

The checkout must be owned by the normal server user (for example, `cctvops`), and Docker Compose must already work with `sudo`. The update installs the dashboard controls and their fixed host helper; it does not change the Pi enrollment or recording data. After the dashboard comes back, sign in to the HTTP dashboard and use **System settings → Server software** for future dashboard updates. Use **Ubuntu system updates** for server package updates, and the **Devices** page for fleet agent and Pi OS updates. SSH remains the recovery path if the server dashboard or its host updater is unavailable.

Signed-in users can change their password in **Account** on the HTTP dashboard. Administrators can reset another account's password in **Users**; that signs out all of that user's active sessions. If the administrator password is forgotten and nobody can sign in, recover access locally on the dashboard server. The command prompts twice without displaying or storing the password:

```bash
python3 -m cctv.reset_password --username Admin
```

Use `--db /path/to/cctv.db` when the server uses a non-default database path. Resetting a password signs out all existing sessions for that user.

Administrators can rename an adopted Pi and update its location from **Devices → Open → Device identity**. The device name is also used as the Pi hostname, so one name identifies the Pi in the dashboard and on the network. The stable device ID, role, and agent settings remain intact.

To replace an offline camera, adopt a new pending Pi and select the offline camera in **Replace offline camera**. Disconnect the old Pi first so it cannot continue publishing to the same camera stream. The replacement keeps the camera's device ID, dashboard name/location, camera settings, and monitor assignments; the new Pi receives its own credential and changes its hostname to the retained device ID. Queued commands for the retired Pi are discarded.

For lens aiming, **Camera settings → Low-latency focus view** opens MediaMTX's WebRTC player directly in the browser. This avoids the HLS playback buffer and does not interrupt recording or monitor streams. The phone must be able to reach the configured WebRTC address from its network (including when connected through the Pi setup Wi-Fi). Docker publishes WebRTC media on UDP port 8189; `CCTV_WEBRTC_ADDITIONAL_HOSTS` in the server's `.env` must list the LAN and/or Tailscale IPs that clients use to reach the server. The dashboard's server updater recreates MediaMTX when applying server updates, so changes to these container settings take effect with an update.
Administrators can also use **Devices → Open → Remove from dashboard** to remove a retired or test device record and clear its saved monitor routes. This does not wipe the Pi; a still-running Pi must be enrolled again before it can report to the dashboard.

For legacy adoption-based provisioning, `CCTV_BOOTSTRAP_TOKEN` places generic Pis into the pending-device list. New installations can use LAN discovery instead and do not need a shared enrollment token. After adoption, each Pi receives a device-specific credential and the dashboard-selected role. Set `CCTV_PUBLIC_MEDIA_URL` and `CCTV_PUBLIC_WEBRTC_URL` to URLs reachable from the administrator's browser for live previews.

The V1 management API uses Python's standard library and SQLite. Docker installs FFmpeg in the management container for NVR recording:

```bash
./start.sh --host 0.0.0.0 --port 8080
```

Open `http://SERVER:8080` for the dashboard. The first V1 API supports device enrollment, heartbeats, camera inventory, monitor assignments, and single-camera or 2×2 assignment validation.

Run the local quality gate with `make check`. The same test and compile checks run automatically in GitHub Actions for pushes and pull requests.

V1 also includes pure media-pipeline builders for the Raspberry Pi hardware path. They use GStreamer, hardware H.264 encode/decode, RTSP, and low-latency queue settings:

```bash
python3 -m cctv.media camera rtsp://MEDIA_SERVER:8554/cam-1
python3 -m cctv.media monitor rtsp://MEDIA_SERVER:8554/cam-1
python3 -m cctv.media quad rtsp://MEDIA_SERVER:8554/cam-1 rtsp://MEDIA_SERVER:8554/cam-2
```

The low-latency focus player and WebRTC signaling use HTTP on port 8889; WebRTC media remains encrypted. `mediamtx.yml` provides the relay baseline. The management server is deliberately not placed in the live-video path. The exact GStreamer element names and supported decode throughput must be verified on the selected Pi OS image and Pi 4/Pi 5 hardware.

The [direct operator viewing architecture](docs/architecture.md#direct-operator-viewing-through-router-and-nvr-outages) sends one encoded camera feed through a relay on the camera Pi to assigned monitors. A stream-copy forwarder sends a separate copy to server MediaMTX for the NVR and browser viewers. Monitors save their last assignment for server outages. Camera Pis need stable IP addresses, and the switches must provide a working local path when the router is down. Update the camera Pi agents before relying on direct routes; the server advertises a direct route only after a compatible agent reports that its local stream is published. Validate outage behavior on the actual switches and Pis.

For a Raspberry Pi, the initial installer is intentionally dependency-light:

```bash
sudo bash install.sh
python3 -m cctv.agent --role camera --name "Saw 1" --location "Line 1" --server http://SERVER:8080
```

The installer installs the Pi media packages, including FFmpeg, and sets up the local relay for camera, discovery, and enrollment installations. Internet access is required. To repair missing camera dependencies on an installed Pi, run `cd /opt/pi-cctv && sudo python3 -m cctv.update`. When upgrading from an older agent that does not yet include dependency repair, run the command a second time after the upgrade. The repair checks FFmpeg and the local relay even when the software is already current.

On Raspberry Pi OS/Debian, the installer also installs the required GStreamer, libcamera, and plugin packages. Use `--skip-packages` only when those dependencies have already been installed.

For a fresh Pi directly from the repository, the complete one-command form is:

```bash
curl -fsSL https://raw.githubusercontent.com/DotumZane/pi-cctv/main/install.sh | \
  sudo bash -s -- --role camera --name "Saw 1" --location "Line 1" \
  --server http://SERVER:8080 --media-server MEDIA_SERVER --token ADMIN_TOKEN
```

### Automatic updates and email notifications

Open **System settings → Automation**.

- **Automatic updates** run on the days and at the time you choose, in the selected time zone. Pick any of: Pi CCTV software, Pi OS packages, Ubuntu server packages, and server software. They run in that order, one Pi at a time, and nothing reboots automatically. Server software runs last because it restarts the dashboard; the run finishes after the server comes back. Ubuntu and server software need the host update helper (`scripts/install-server-updater.sh`). **Run selected updates now** starts the saved selection immediately.
- **Email notifications** use your SMTP mail server (STARTTLS, SSL/TLS, or a plain local relay). Choose any of: a Pi going offline or coming back (after a delay you set), recording problems, automatic update results, and a daily summary. Use **Send test email** to check the settings. Alerts cover changes after notifications are turned on, and the saved SMTP password is never shown.

### New Pi: discover dashboards and adopt without a shared key

On a fresh Pi OS Lite install, connect Ethernet to the CCTV LAN and install from the dashboard server. The Pi needs no internet access:

```bash
curl -fsSL http://SERVER:8080/install | sudo bash
```

The dashboard's `/install` script sets the Pi to use the server for its clock and package cache, then downloads and checks the dashboard's Pi CCTV software. It then runs the installer below in discovery mode. The camera relay (MediaMTX) also comes from the dashboard: the server updater mirrors the pinned release into its software folder, and Pis check its SHA-256 checksum before installing it. Pis try the dashboard first and GitHub second, both when installing and when updating. To install from GitHub instead, which needs internet on the Pi, run:

```bash
curl -fsSL https://raw.githubusercontent.com/DotumZane/pi-cctv/main/install.sh | \
  sudo bash -s -- --discover
```

The agent discovers Pi CCTV dashboards on the same LAN, checks each dashboard's HTTPS certificate authority against the fingerprint in its LAN discovery response, and requests pending enrollment without a shared bootstrap token. Each reachable dashboard shows the Pi under **Pending devices**; adopt it on the dashboard that should own it and choose Camera or Monitor. That dashboard then issues the Pi's unique device credential. Discovery is local-network trust-on-first-use: use it only on a trusted CCTV LAN. A Pi is not controllable until an administrator adopts it. If dashboards are on different networks or LAN discovery is blocked, use the manual enrollment flow below with the selected dashboard address.

The dashboard server must have local HTTPS configured and run the `discovery` Compose service. After pulling this release, deploy it with `sudo docker compose up -d --build management discovery`; the dashboard's **Server software** updater also refreshes both services. The old bootstrap-token flow remains available for existing setups.

#### Legacy: explicit dashboard address and bootstrap token

To install a generic Pi using a shared bootstrap token and explicit dashboard address:

```bash
curl -fsSL https://raw.githubusercontent.com/DotumZane/pi-cctv/main/install.sh | \
  sudo bash -s -- --enroll --server https://SERVER:8443 \
  --media-server MEDIA_SERVER --server-ca /path/to/pi-cctv-server-ca.crt \
  --bootstrap-token BOOTSTRAP_TOKEN
```

The dashboard will show the Pi under **Pending devices**. Choose Camera or Monitor, set its name/location, and click **Adopt**.

To install and start a boot service in one command, provide the device role and endpoints:

```bash
sudo bash install.sh --role camera --name "Saw 1" --location "Line 1" \
  --server http://SERVER:8080 --media-server MEDIA_SERVER --token ADMIN_TOKEN
```

The installer creates and enables `pi-cctv-agent.service`, which restarts automatically after failures. It starts as soon as local networking is configured rather than waiting for the network to be fully online, so monitors show the standby screen immediately and connect when the network comes up. On every Pi the agent also runs `scripts/tune-pi-system.sh` once per version: it turns off cloud-init after first setup and the automatic apt, Bluetooth and modem services, keeps the system journal in RAM (recent logs still reach the dashboard with each heartbeat), mounts the root file system with `noatime`, moves swap to compressed RAM, and adds `quiet` to the kernel command line. Changes are listed in the diagnostics report, and the Devices page flags a Pi that still has troubleshooting boot logging switched on.

### Server-managed phone setup Wi-Fi

Once an adopted Pi is using the server's HTTPS URL, its agent fetches the AP profile once at boot. An administrator can also save a new profile in **System settings** and explicitly queue an apply to online Pis. The profile is delivered only to an authenticated adopted Pi over HTTPS. The Wi-Fi password is stored server-side in SQLite and in the Pi's root-only NetworkManager/hostapd configuration; it is never returned to the dashboard or written to agent logs. Offline Pis fetch the latest profile at their next boot. Applying a profile uses the reversible bridge helper, which rolls back if the wired LAN address is lost.

Before trusting the local CA on a Pi, download the public certificate and compare its fingerprint to the SHA-256 fingerprint printed by the server certificate setup command:

```bash
curl -kfsS https://SERVER:8443/ca.crt -o /tmp/pi-cctv-server-ca.crt
openssl x509 -in /tmp/pi-cctv-server-ca.crt -noout -fingerprint -sha256
```

After confirming the fingerprint, migrate each already-adopted Pi to HTTPS (the command also installs/trusts the CA and restarts its agent):

```bash
sudo bash /opt/pi-cctv/install.sh --skip-packages --server-ca /tmp/pi-cctv-server-ca.crt \
  --enroll --server https://SERVER:8443 --media-server SERVER
```

For a brand-new Pi, use the discovery-based [Pi install guide](docs/pi-install-guide.md); after adoption, it receives the setup AP profile automatically. The network must provide DHCP and allow the phone's additional MAC address on each Pi's Ethernet switch port. The setup SSID is hidden and WPA2 protected, but hiding the name is not an access-control measure. The AP bridges clients to Ethernet; it does not provide DHCP, NAT, or internet routing. Connect the phone manually to the hidden SSID. Use a 2.4 GHz channel from 1 to 11. The Pi may briefly disconnect as its Ethernet address moves onto the bridge.

To roll back the managed setup AP on a Pi and restore its saved Ethernet profile:

```bash
sudo bash /opt/pi-cctv/scripts/setup-bridged-ap.sh --remove
```

If the site's switch port enforces a single client MAC or the wired network does not provide DHCP to bridged Wi-Fi clients, the phone will not reach the dashboard until network policy is adjusted.

Use `--role monitor` for a monitor Pi. The agent registers the device and retries heartbeats through temporary network outages. Add `--run-media --media-server MEDIA_SERVER` to launch and recover the camera or monitor media process automatically:

```bash
python3 -m cctv.agent --role camera --name "Saw 1" --location "Line 1" \
  --server http://SERVER:8080 --media-server MEDIA_SERVER --run-media
```

The monitor runtime polls its centrally stored assignment and restarts its pipeline when the assignment changes or the process exits. It reports connected DRM/HDMI displays automatically. A one-display Pi can use a single camera or 2×2 layout; a two-display Pi exposes two independent single-camera outputs. The server supports optional bearer-token authentication through `CCTV_ADMIN_TOKEN` or `--admin-token`. V1 still needs hardware validation and further production security hardening before deployment.

### Optional remote SSH with Tailscale

Tailscale works on Raspberry Pi OS Lite and provides private remote access without router port forwarding or exposing SSH to the public internet. Install it on each camera or monitor Pi and on the computer you will use to connect. Keep the Pis in the same Tailscale network (tailnet) as your admin computer, and give each one a clear device name such as `cctv-cam-01` in the Tailscale admin console.

On each Pi, install and sign in to Tailscale, then enable Tailscale SSH:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
sudo tailscale set --ssh
```

Open the sign-in URL printed by `tailscale up` and authorize the Pi. Repeat with a unique device name for each Pi. Install and sign in to Tailscale on your admin computer too. Once the tailnet access policy permits your account to SSH to the Pi, connect using the Pi's Linux username and Tailscale device name:

```bash
ssh <pi-username>@cctv-cam-01
```

Use a non-root Pi username. If the device name does not resolve, use the Pi's Tailscale IP shown in the admin console or by `tailscale status`. Tailscale SSH is available for Linux devices and must be enabled on each Pi. If you later tag the Pis as a group, add an SSH policy permitting your admin account to reach that tag; the default self-device SSH rule does not automatically cover tagged devices. See the [Tailscale SSH guide](https://tailscale.com/docs/features/tailscale-ssh) and [tag guide](https://tailscale.com/docs/features/tags).

Monitor settings are available from the selected monitor editor: scaling, orientation, output size, refresh rate, kiosk mode, screen blanking prevention, camera/timestamp overlays, reconnect delay, fallback camera, and scheduled-layout enablement. The agent restarts a monitor stream if its media process exits or its route changes; a stalled dashboard preview alone will not restart the display pipeline. Hardware-specific display behavior still needs validation on the first Pi board.

The dashboard **System settings → Live stream addresses** section controls the public MediaMTX URLs embedded in camera live-view responses. Set both the Media/HLS and WebRTC base URLs to addresses reachable from the browser. These values are stored in the management database and do not change the management server URL configured on the Pis. If unset, the server uses `CCTV_PUBLIC_MEDIA_URL` and `CCTV_PUBLIC_WEBRTC_URL` from its environment.

If `--id` is omitted, the agent uses the Pi hostname so the identity remains stable across reboot and service restart.

Pi heartbeats include available CPU temperature, one-minute load, memory-use percentage, uptime metrics, and monitor display outputs when applicable. Settings and health metadata are merged so recurring heartbeats cannot erase administrator configuration.

For the IMX477 HQ camera, the camera installer automatically enables `dtoverlay=imx477` in the Pi boot configuration. Set a camera to 2560×1440 in **Camera settings** when 2K/QHD recording is desired. The recorder keeps that source resolution with stream copy, while a 1080p monitor scales the same stream down locally.

The Compose management service automatically starts an FFmpeg stream-copy recorder for each online camera enabled in **NVR settings**. Recordings are stored persistently in the `cctv-data` volume under `/data/recordings`, in 30-second segments by default (configurable in **NVR settings**). The recorder does not transcode live video.

- **Crash-safe segments.** The open segment is written as fragmented MP4, so a crash or power cut keeps the footage up to its last one-second fragment. Once a segment closes, the server rewrites it as an ordinary MP4 (a stream copy taking a fraction of a second) before indexing or serving it; a segment cut off by a crash is recovered the same way. A segment appears in the timeline about 10–15 seconds after it closes.
- **Clean shutdown.** On `docker compose stop`, restarts and server updates, the server stops every recorder together so each open segment is completed. Compose allows the management container 20 seconds for this. A recorder that keeps failing (for example while the media server restarts) is retried after 2, 4, 8 … up to 60 seconds.
- **Preview track.** A background indexer, one closed segment at a time and newest first, extracts each segment's keyframes into small preview images: 256×144 frames about once per second, plus 160×90 frames every 15 seconds collected into one sheet per hour. They take about 15 MB per camera-hour, live under `/data/recordings/.preview-track`, and are deleted with their recordings. After an upgrade or a fresh install, existing footage is indexed in the background (roughly an hour of work per camera-day on a typical server).

**Playback.** The camera workspace's vertical timeline has live at the top and the past below. A slim strip along its right edge marks where footage exists, so gaps are visible. Zoom with the **24h, 6h, 4h, 1h, 15m, 5m, 1m** buttons or with Ctrl+scroll / trackpad pinch; one mouse-wheel notch moves one pixel (24 seconds at the default 4h zoom, 0.1 seconds at 1m). While the cursor moves, the player shows the per-second preview frames at any zoom, switching to the smaller 15-second frames only for very fast flicks (over about 10 minutes of footage per second); at the 5m and 1m zooms it decodes the recording itself for sub-second positions. When scrolling stops, the full-resolution frame appears and playback starts from that point, once per scroll gesture. Playback continues across segment boundaries at the chosen speed (the next segment is loaded in advance), and stopping in a gap holds the last frame, dimmed, and names the next recording while the clock runs through the gap. The 2×2 camera grid has the same zoom buttons, shows each camera's preview frame in its tile while the shared timeline moves (dimmed, with *No recording at this time*, for a camera without footage), marks each camera's recordings in its own lane, and keeps every tile playing across segment boundaries. Add `?debugPlayback` to the dashboard URL and run `cctvScrubMetrics.snapshot()` in the browser console to see preview frame rate, latency and cache figures.

To use the standalone recorder manually (it records and finalizes segments but does not build the preview track):

```bash
python3 -m cctv.recording --camera-id cam-1 \
  --stream-url rtsp://MEDIA_SERVER:8554/cam-1 \
  --output-dir /var/lib/pi-cctv/recordings --retention-hours 24
```

Files are organized by camera and date, and old segments are deleted automatically. Recording throughput and storage capacity must be sized and tested for the final camera bitrate and retention period.

Retained segments can be indexed with `GET /api/recordings?camera_id=cam-01` and downloaded from `/recordings/<relative-path>` using a read-authorized client. The preview track is available per camera and hour (`hour` is a Unix timestamp on an hour boundary) from `GET /api/recordings/preview-track?camera_id=cam-01&hour=…`, which lists each preview frame's time and sheet URL; preview sheets are served with immutable, versioned URLs.

Administrative mutations are written to the SQLite audit log. Authorized clients can inspect the most recent entries with `GET /api/audit?limit=100`.

Device lifecycle is also available through the authenticated API: `POST /api/devices` enrolls or updates a device, and `DELETE /api/devices/{id}` removes it and any saved monitor assignment.

An administrator can request a media restart without exposing arbitrary shell commands:

```bash
curl -X POST -H "Authorization: Bearer ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"command":"restart_media"}' \
  http://SERVER:8080/api/devices/cam-01/commands
```

To exercise the intended control-plane scale without physical Pis:

```bash
python3 -m cctv.simulate --server http://SERVER:8080 --token ADMIN_TOKEN
```

By default this provisions 26 virtual cameras, 23 virtual monitors, and a mix of single and 2×2 assignments.

To load-test real monitor Pis with more cameras than you have, run pretend camera Pis on a Mac or PC on the camera network. Each one sends a labelled 1080p30 test picture with a running clock from a camera relay on that computer, including the small 2×2 tile stream:

```bash
python3 -m cctv.virtual_cameras --count 3 --server https://DASHBOARD:8443
```

They appear under pending devices; adopt each as a camera, then assign them to monitors like any camera. Their streams are also copied to the dashboard for live views and recording; add `--no-nvr` to skip that. Leave out `--server` to find the dashboard on the LAN. Needs `mediamtx` and GStreamer (`brew install mediamtx gstreamer` on a Mac). Stop with Ctrl-C and remove the cameras from Devices when finished.

See [`docs/latency-test.md`](docs/latency-test.md) for the required end-to-end measurement procedure and [`docs/architecture.md`](docs/architecture.md) for the V1 system boundaries.
