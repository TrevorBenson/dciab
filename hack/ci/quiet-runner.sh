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
# Timers first, then the services they start (stopping a timer doesn't stop a running service).
fail=0
for unit in apt-daily.timer apt-daily-upgrade.timer motd-news.timer ua-timer.timer esm-cache.timer \
            snapd.snap-repair.timer apt-daily.service apt-daily-upgrade.service motd-news.service \
            ua-timer.service esm-cache.service snapd.snap-repair.service snapd.socket snapd.service; do
  load="$(systemctl show -p LoadState --value "$unit" 2>/dev/null || true)"
  if [[ "$load" == not-found || -z "$load" ]]; then
    echo "quiet-runner: $unit isn't on this image"
  elif err="$(sudo systemctl stop "$unit" 2>&1)"; then
    echo "quiet-runner: stopped $unit"
  else
    echo "quiet-runner: can't stop $unit: $err" >&2; fail=1
  fi
done
(( fail == 0 )) || { echo "quiet-runner: a unit that reaches the internet is still running; the offline check would fail on it" >&2; exit 1; }
exit 0
