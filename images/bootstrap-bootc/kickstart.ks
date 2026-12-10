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
# device-mapper, so mounting it directly fails "device busy" (lab run 48240426336). In normal
# mode Ventoy's hook also maps the same partition as /dev/mapper/VentoyPart (Ventoy 1.1.18 and
# later); when that isn't there, the script on VTOYEFI makes it. A stick written by other means
# (no Ventoy in the way) mounts by label.
#
# Anaconda runs %pre before it has any screen, so a failed %pre shows only a traceback (and
# the console under it is redrawn): stop() puts the reason on tty6 and waits there.
stop() {
  echo "DCiaB: not installing. $*"
  { printf '\n\nDCiaB: not installing.\n\n%s\n\nFix dciab.yaml or the stick, then restart this server from it.\n' "$*" > /dev/tty6 \
    && chvt 6; } 2>/dev/null || :
  sleep 86400
  exit 1
}
errs=""
mount_dciab() {
  local dev out
  for dev in /dev/mapper/VentoyPart /dev/disk/by-label/DCIAB; do
    [ -b "$dev" ] || continue
    [ "$(blkid -s LABEL -o value "$dev" 2>/dev/null)" = DCIAB ] || continue
    if out="$(mount -o ro -t exfat "$dev" /mnt/dciab 2>&1)"; then
      echo "DCiaB: the stick's data partition is $dev"
      return 0
    fi
    errs="$errs
$dev: $out"
  done
  return 1
}
mkdir -p /mnt/dciab /mnt/vtoyefi
modprobe exfat 2>/dev/null || stop "this installer can't read exFAT (no exfat module), so it can't read the stick."
if ! mount_dciab; then
  if [ -b /dev/disk/by-label/VTOYEFI ] && mount -o ro /dev/disk/by-label/VTOYEFI /mnt/vtoyefi; then
    [ ! -f /mnt/vtoyefi/tool/create_ventoy_iso_part_dm.sh ] || sh /mnt/vtoyefi/tool/create_ventoy_iso_part_dm.sh || :
    umount /mnt/vtoyefi || :
  fi
  udevadm settle || :
  mount_dciab || stop "can't mount the stick's DCIAB partition (Ventoy's /dev/mapper/VentoyPart or by label):${errs:- no such device}
Is this the DCiaB USB, written whole?"
fi
if ! PYTHONPATH=/mnt/dciab/.dciab/installer python3 -m dciab_bootstrap_host.install \
    /mnt/dciab/dciab.yaml --out /tmp/dciab-disk.ks 2>/tmp/dciab-pre.err; then
  umount /mnt/dciab || :
  stop "$(sed 's/^DCiaB: not installing\. //' /tmp/dciab-pre.err)"
fi
umount /mnt/dciab || :
%end

%include /tmp/dciab-disk.ks

reboot --eject
