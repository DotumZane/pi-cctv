#!/usr/bin/env bash
# Keep CCTV Pis lean: show video sooner after boot, keep background jobs from
# interrupting it, and write as little as possible to the SD card.
#
# The agent starts this once per version in its own transient unit, so the
# live video path never waits on it. Every step checks before it changes
# anything and is safe to repeat. A summary is written for the dashboard's
# diagnostics report.
set -uo pipefail

INSTALL_DIR="${CCTV_INSTALL_DIR:-/opt/pi-cctv}"
STATE_DIR="${CCTV_STATE_DIR:-/var/lib/pi-cctv}"
ETC_DIR="${CCTV_ETC_DIR:-/etc}"
BOOT_CMDLINE="${CCTV_BOOT_CMDLINE:-/boot/firmware/cmdline.txt}"
CLOUD_STATE="${CCTV_CLOUD_STATE:-/var/lib/cloud}"
STAMP="$STATE_DIR/system-tuning.sha256"
SUMMARY="$STATE_DIR/system-tuning.json"
AGENT_UNIT_SOURCE="$INSTALL_DIR/services/pi-cctv-agent.service"
AGENT_UNIT_TARGET="$ETC_DIR/systemd/system/pi-cctv-agent.service"

[[ "$(id -u)" -eq 0 || -n "${CCTV_TUNING_TEST:-}" ]] || { echo "System tuning requires root" >&2; exit 1; }
mkdir -p "$STATE_DIR"
exec 9>"$STATE_DIR/system-tuning.lock"
flock 9

fingerprint="$({ cat "$0"; cat "$AGENT_UNIT_SOURCE" 2>/dev/null; } | sha256sum | cut -d ' ' -f 1)"
if [[ -f "$STAMP" && "$(cat "$STAMP")" == "$fingerprint" ]]; then
  exit 0
fi

applied=()
note() { echo "System tuning: $*"; applied+=("$*"); }
unit_exists() { systemctl list-unit-files --no-legend "$1" 2>/dev/null | grep -q .; }
disable_units() {
  local unit
  for unit in "$@"; do
    if unit_exists "$unit" && systemctl is-enabled --quiet "$unit" 2>/dev/null; then
      systemctl disable --now "$unit" >/dev/null 2>&1 && note "turned off $unit"
    fi
  done
}

# 1. Start the agent without waiting for the network to be "fully online".
#    It shows the standby screen at once and connects as soon as the network
#    is up; enrollment and video already retry on their own.
if [[ -f "$AGENT_UNIT_SOURCE" ]] && ! cmp -s "$AGENT_UNIT_SOURCE" "$AGENT_UNIT_TARGET"; then
  install -m 0644 "$AGENT_UNIT_SOURCE" "$AGENT_UNIT_TARGET"
  systemctl daemon-reload >/dev/null 2>&1 || true
  note "agent starts without waiting for the network (from the next boot)"
fi

# 2. cloud-init only matters for the first boot of a freshly imaged card.
if [[ -d "$ETC_DIR/cloud" && ! -e "$ETC_DIR/cloud/cloud-init.disabled" && -e "$CLOUD_STATE/instance/boot-finished" ]]; then
  touch "$ETC_DIR/cloud/cloud-init.disabled"
  note "turned off cloud-init after first setup (from the next boot)"
fi

# 3. Background jobs that can start installing or scanning mid-shift. Pi OS
#    updates run from the dashboard instead. Avahi stays on so `name.local`
#    SSH keeps working.
disable_units apt-daily.timer apt-daily-upgrade.timer unattended-upgrades.service man-db.timer \
  bluetooth.service hciuart.service ModemManager.service triggerhappy.service triggerhappy.socket \
  rsyslog.service

# 4. Keep the system journal in RAM. Recent logs reach the dashboard with
#    every heartbeat, so they are kept on the server without SD writes.
journald_dropin="$ETC_DIR/systemd/journald.conf.d/90-pi-cctv.conf"
journald_config=$'[Journal]\nStorage=volatile\nRuntimeMaxUse=32M\nForwardToSyslog=no\n'
if [[ "$(cat "$journald_dropin" 2>/dev/null)" != "${journald_config%$'\n'}" ]]; then
  mkdir -p "$(dirname "$journald_dropin")"
  printf '%s' "$journald_config" > "$journald_dropin"
  systemctl restart systemd-journald >/dev/null 2>&1 || true
  note "system logs kept in RAM instead of on the SD card"
fi

# 5. Do not write a timestamp every time a file is read.
fstab="$ETC_DIR/fstab"
if [[ -f "$fstab" ]] && awk '$2 == "/" && $1 !~ /^#/ && $4 !~ /(^|,)noatime(,|$)/ { found = 1 } END { exit !found }' "$fstab"; then
  cp -p "$fstab" "$fstab.before-pi-cctv-noatime"
  awk 'BEGIN { OFS = "\t" } $2 == "/" && $1 !~ /^#/ && $4 !~ /(^|,)noatime(,|$)/ { $4 = $4 ",noatime" } { print }' \
    "$fstab.before-pi-cctv-noatime" > "$fstab.pi-cctv-new" && mv "$fstab.pi-cctv-new" "$fstab"
  mount -o remount,noatime / >/dev/null 2>&1 || true
  note "root file system mounted with noatime"
fi

# 6. Swap in compressed RAM only, never in a file on the SD card.
if [[ -f "$ETC_DIR/rpi/swap.conf" ]]; then
  swap_dropin="$ETC_DIR/rpi/swap.conf.d/90-pi-cctv.conf"
  if [[ "$(cat "$swap_dropin" 2>/dev/null)" != $'[Main]\nMechanism=zram' ]]; then
    mkdir -p "$(dirname "$swap_dropin")"
    printf '[Main]\nMechanism=zram\n' > "$swap_dropin"
    note "swap moved to compressed RAM (from the next boot)"
  fi
fi
if command -v dphys-swapfile >/dev/null 2>&1 && systemctl is-enabled --quiet dphys-swapfile.service 2>/dev/null; then
  dphys-swapfile swapoff >/dev/null 2>&1 || true
  systemctl disable dphys-swapfile.service >/dev/null 2>&1 && note "turned off the SD card swap file"
fi

# 7. Quiet kernel boot messages (they are copied to a slow serial console).
#    Only a single-line command line with a root device is ever edited.
if [[ -f "$BOOT_CMDLINE" && "$(wc -l < "$BOOT_CMDLINE")" -le 1 ]] && grep -q 'root=' "$BOOT_CMDLINE" \
    && ! grep -Eq '(^| )quiet( |$)' "$BOOT_CMDLINE"; then
  [[ -e "$BOOT_CMDLINE.before-pi-cctv-quiet" ]] || cp -p "$BOOT_CMDLINE" "$BOOT_CMDLINE.before-pi-cctv-quiet"
  line="$(tr -d '\r\n' < "$BOOT_CMDLINE")"
  printf '%s quiet\n' "${line% }" > "$BOOT_CMDLINE.pi-cctv-new" && mv "$BOOT_CMDLINE.pi-cctv-new" "$BOOT_CMDLINE"
  note "quiet kernel boot messages (from the next boot)"
fi

{
  printf '{"version":"%s","applied_at":"%s","changes":[' "$fingerprint" "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  first=1
  for item in "${applied[@]}"; do
    [[ $first -eq 1 ]] || printf ','
    first=0
    printf '"%s"' "${item//\"/\'}"
  done
  printf ']}\n'
} > "$SUMMARY"
printf '%s\n' "$fingerprint" > "$STAMP"
echo "System tuning complete (${#applied[@]} change(s))."
