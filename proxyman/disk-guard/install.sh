#!/usr/bin/env bash
# Installs (or updates) rustrak-disk-guard on the Rustrak server and starts its timer.
#
#   proxyman/disk-guard/install.sh [ssh-host]     # default: sentry-server (~/.ssh/config)
#
# Opens no port: the guard only talks to Rustrak on 127.0.0.1.
set -euo pipefail

host="${1:-sentry-server}"
here="$(cd "$(dirname "$0")" && pwd)"
files=(rustrak_disk_guard.py rustrak-disk-guard.service rustrak-disk-guard.timer)

(cd "$here" && python3 -m unittest -q test_rustrak_disk_guard)

tmp="$(ssh "$host" mktemp -d)"
scp -q "${files[@]/#/$here/}" "$host:$tmp/"
ssh "$host" "set -e
  sudo install -m 0755 $tmp/rustrak_disk_guard.py /usr/local/bin/rustrak-disk-guard
  sudo install -m 0644 $tmp/rustrak-disk-guard.service $tmp/rustrak-disk-guard.timer /etc/systemd/system/
  rm -rf $tmp
  sudo systemctl daemon-reload
  sudo systemctl enable --now rustrak-disk-guard.timer
  systemctl list-timers rustrak-disk-guard.timer --no-pager
  sudo rustrak-disk-guard status"
