# DCiaB bootstrap appliance: unattended install onto spec.bootstrap.workDisk.disk.
#
# bootc-image-builder embeds this in the installer ISO and adds the `ostreecontainer`
# line that installs the appliance image. The %pre script reads dciab.yaml from the DCiaB
# USB, picks the one disk matching workDisk.disk (never the stick) and writes the
# partitioning lines; any doubt stops the install with a message on screen.
text
lang en_US.UTF-8
keyboard us
timezone UTC --utc
rootpw --lock
firstboot --disable

%pre --erroronfail --log=/tmp/dciab-pre.log
set -eu
# Booted from the stick by Ventoy, its data partition (DCIAB) backs the installer's ISO through
# device-mapper, so mounting it directly fails "device busy" (lab run 48240426336). Ventoy's
# Linux remount gives the same partition as /dev/mapper/VentoyPart (Ventoy 1.1.18 and later);
# when that isn't there yet, the script on VTOYEFI makes it. A stick written by other means
# (no Ventoy in the way) mounts by label.
say() { echo "DCiaB: $*"; echo "DCiaB: $*" > /dev/console 2>/dev/null || :; }
mount_dciab() {
  local dev
  for dev in /dev/mapper/VentoyPart /dev/disk/by-label/DCIAB; do
    [ -b "$dev" ] || continue
    [ "$(blkid -s LABEL -o value "$dev" 2>/dev/null)" = DCIAB ] || continue
    mount -o ro -t exfat "$dev" /mnt/dciab 2>/dev/null && { say "the stick's data partition is $dev"; return 0; }
  done
  return 1
}
mkdir -p /mnt/dciab /mnt/vtoyefi
if ! mount_dciab; then
  if [ -b /dev/disk/by-label/VTOYEFI ] && mount -o ro /dev/disk/by-label/VTOYEFI /mnt/vtoyefi \
       && [ -f /mnt/vtoyefi/tool/create_ventoy_iso_part_dm.sh ]; then
    sh /mnt/vtoyefi/tool/create_ventoy_iso_part_dm.sh || :
    umount /mnt/vtoyefi || :
  fi
  udevadm settle || :
  mount_dciab || { say "not installing: can't mount the stick's DCIAB partition (by Ventoy's /dev/mapper/VentoyPart or by label). Is this the DCiaB USB, written whole?"; exit 1; }
fi
if ! PYTHONPATH=/mnt/dciab/.dciab/installer python3 -m dciab_bootstrap_host.install \
    /mnt/dciab/dciab.yaml --out /tmp/dciab-disk.ks 2>/tmp/dciab-pre.err; then
  # Anaconda's text mode shows only a traceback for a failed %pre: put the reason on the console.
  say "$(cat /tmp/dciab-pre.err)"
  umount /mnt/dciab || :
  exit 1
fi
umount /mnt/dciab
%end

%include /tmp/dciab-disk.ks

reboot --eject
