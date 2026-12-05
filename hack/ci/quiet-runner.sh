#!/usr/bin/env bash
# Before the offline cut on a GitHub-hosted runner (hack/lab/offline.sh cut --local): stop the
# Ubuntu image's own root jobs that reach the internet on their own schedule, so the check names
# DCiaB's traffic only. They are stopped, not exempt: an exemption would let their destinations
# (archive.ubuntu.com, the snap store, Canonical's ESM) through for everything else too.
#
#   hack/ci/quiet-runner.sh
#
# Logs every timer first (a refusal from one that isn't listed here shows up in the log). A unit
# an image doesn't have (some have no snapd, or no Ubuntu Pro client) is skipped: nothing to stop.
set -uo pipefail
echo "quiet-runner: the runner's timers before the cut"
systemctl list-timers --all --no-pager || true
# snapd is socket-activated: it may start only after the cut, so the socket goes too. No step
# uses snap.
for unit in apt-daily.timer apt-daily-upgrade.timer motd-news.timer ua-timer.timer esm-cache.timer \
            snapd.snap-repair.timer snapd.socket snapd.service; do
  if sudo systemctl stop "$unit" 2>/dev/null; then
    echo "quiet-runner: stopped $unit"
  else
    echo "quiet-runner: $unit not stopped (not on this image)"
  fi
done
exit 0
