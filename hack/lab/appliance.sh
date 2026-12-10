#!/usr/bin/env bash
# The bootstrap appliance on a Secure Boot VM on the lab's Proxmox VE, from the USB stick to a
# reboot without it (handoff tasks 0005, 0009 and 0014; issue #247). One subcommand per step of
# .github/workflows/lab-appliance-boot.yml:
#
#   hack/lab/appliance.sh archive    a small archive (dciab, the Day 0 images CoreDNS, Caddy and chrony,
#                                    the binaries, charts and providers), unsigned, for the stick
#   hack/lab/appliance.sh site       the stick's dciab.yaml (hack/lab/site_config.py appliance), an SSH
#                                    key for the admin, two age identities (all under LAB_DIR)
#   hack/lab/appliance.sh stick      images/usb/build.sh in a throwaway privileged container
#                                    (bundle.lock labTools.usbBuilder), then the config, its placeholder
#                                    secrets and the archive on DCIAB, Ventoy's CA from VTOYEFI; qcow2
#   hack/lab/appliance.sh vars       Secure Boot vars: Proxmox VE's Microsoft-enrolled OVMF vars
#                                    (labTools.pveOvmf) plus Ventoy's CA in db, with virt-fw-vars
#                                    (labTools.virtFirmware, in a venv, --require-hashes); checked
#   hack/lab/appliance.sh up         upload the vars and the stick, create the VM (API only), choose the
#                                    installer in Ventoy's menu (sendkey), wait for the installed appliance
#   hack/lab/appliance.sh checks     task 0005's first boot checks, dciab media (and #165's storage move on
#                                    a second filesystem), dciab services (full pod), dciab seed --until pki
#   hack/lab/appliance.sh reboot     reboot through the API: tasks 0014 (part B) and 0009, #81's reapply
#   hack/lab/appliance.sh unplug     shut down, detach the stick, boot: the appliance runs from its copy
#   hack/lab/appliance.sh report     LAB_DIR/report.json from every check; fails if any check failed
#   hack/lab/appliance.sh down       delete the VM and the uploads, check nothing is left, remove builds
#
# Each check is recorded (LAB_DIR/checks.jsonl) and a failed one doesn't stop the others in its
# step; the step fails at its end, and report fails the run. Environment: APPLIANCE_TOKEN_ID and
# APPLIANCE_TOKEN_SECRET (the appliance token, hack/lab/README.md), PVE_URL, PVE_TLS_FINGERPRINT,
# LAB_NETWORK (hack/lab/pve.sh). Nothing uses SSH to Proxmox. The VM and the uploads are named
# dciab-appliance-ci-*; the VM is created in the pool dciab-appliance-ci, where the token's VM
# privileges are. Secrets: the stick's placeholder BMC password only; the admin key and the age
# identities stay under LAB_DIR ($RUNNER_TEMP), and the CA key is only ever decrypted in a pipe.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck disable=SC1091
. "$ROOT/hack/lab/pve.sh"
LAB_DIR="${LAB_DIR:-${RUNNER_TEMP:-$HOME}/dciab-appliance}"
mkdir -p "$LAB_DIR/out"; chmod 700 "$LAB_DIR"
VERSION="$(<"$ROOT/VERSION")"
PREFIX=dciab-appliance-ci
POOL=dciab-appliance-ci
WORK_SERIAL=dciab-work
ISO="$ROOT/images/bootstrap-bootc/output/bootiso/install.iso"
STICK="$ROOT/images/usb/output/dciab-usb-$VERSION.img"
CHECKS="$LAB_DIR/checks.jsonl"
W=/var/lib/dciab/work                  # the appliance's work directory (docs/MEDIA.md)
SITE=/var/lib/dciab/site/dciab.yaml    # its copy of the stick's config
STEP="${1:-}"
FAILED=0

lock() { python3 -c 'import sys, yaml; d = yaml.safe_load(open(sys.argv[1]))
for k in sys.argv[2].split("/"): d = d[k]
print(d)' "$ROOT/bundle.lock" "$1"; }

# save KEY VALUE / load: what one step leaves for the next (the steps are separate processes).
save() { printf '%s=%q\n' "$1" "$2" >> "$LAB_DIR/env"; }
# shellcheck disable=SC1091  # written by save
load() { if [[ -f "$LAB_DIR/env" ]]; then . "$LAB_DIR/env"; fi; }

# record NAME pass|fail DETAIL: one line of LAB_DIR/checks.jsonl, and the log.
record() {
  jq -cn --arg step "$STEP" --arg n "$1" --arg s "$2" --arg d "${3:-}" --arg t "$(date -u +%FT%TZ)" \
    '{step: $step, name: $n, status: $s, detail: $d, time: $t}' >> "$CHECKS"
  if [[ "$2" == pass ]]; then
    echo "PASS  $1${3:+: $3}"
  else
    echo "::error::FAIL $1${3:+: $3}"
    FAILED=$((FAILED + 1))
  fi
}

# check NAME CMD...: runs CMD (its stdin is check's), keeps its output in LAB_DIR/out, records
# pass (exit 0) or fail. Never fails itself: finish decides at the end of the step.
check() {
  local name="$1" out rc=0
  shift
  out="$("$@" 2>&1)" || rc=$?
  printf '%s\n' "$out" > "$LAB_DIR/out/$STEP-$name.txt"
  echo "::group::$name"; printf '%s\n' "$out" | tail -80; echo "::endgroup::"
  if (( rc == 0 )); then
    record "$name" pass "$(grep . <<<"$out" | tail -1 | cut -c1-200)"
  else
    record "$name" fail "exit $rc: $(grep . <<<"$out" | tail -3 | tr '\n' ' ' | cut -c1-400)"
  fi
  return 0
}
finish() { (( FAILED == 0 )) || lab_die "$FAILED check(s) failed in '$STEP' (above; report.json lists them)"; echo "$STEP: every check passed"; }

# --- the appliance over SSH, as the admin the config names (key under LAB_DIR) -----------------

vm_ssh() {
  timeout --kill-after=10 "${VM_SSH_TIMEOUT:-900}" ssh -i "$LAB_DIR/admin-key" -o StrictHostKeyChecking=no \
    -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=5 -o BatchMode=yes \
    -o ServerAliveInterval=15 "ci@$IP" "$@"
}
# on ARGS... <<'EOF' script EOF: runs the script on the appliance with bash, ARGS as $1...
# shellcheck disable=SC2120  # check passes the arguments: check NAME on ARGS...
on() { vm_ssh bash -s -- "$@"; }
wait_ssh() {
  local limit="${1:?seconds}" start
  start="$(date +%s)"
  until VM_SSH_TIMEOUT=30 vm_ssh true 2>/dev/null; do
    (( $(date +%s) - start < limit )) || return 1
    sleep 10
  done
}
boot_id() { VM_SSH_TIMEOUT=30 vm_ssh cat /proc/sys/kernel/random/boot_id; }

net_init() {
  IP="$(lab_get testVM.ip)"; DOMAIN="$(lab_get site.domain)"
  DNS_IPS="$(lab_get site.dnsServiceIPs | jq -r '.[]' | tr '\n' ' ')"
}
api_init() {
  # The appliance token is this job's only Proxmox credential (pve.sh reads PVE_TOKEN_*).
  export PVE_TOKEN_ID="${APPLIANCE_TOKEN_ID:?the appliance token (lab-write)}" PVE_TOKEN_SECRET="${APPLIANCE_TOKEN_SECRET:?the appliance token (lab-write)}"
  pve_init
  PVE_NODE="$(lab_get proxmox.node)"; export PVE_NODE
  STORAGE="$(lab_get proxmox.storage)"; IMPORT="$(lab_get proxmox.import_storage)"; BRIDGE="$(lab_get proxmox.bridge)"
  Q="/nodes/$PVE_NODE/qemu"
}
task() { pve_wait "$(tr -d '"' <<<"$1")" "${2:-1800}"; }
# The USB build container's name: one per run, so down removes exactly this run's.
stick_container() { echo "dciab-appliance-stick-${GITHUB_RUN_ID:-local}"; }
installed() { [[ "${INSTALLED:-}" == 1 ]] || lab_die "the appliance never came up (step up): nothing to check"; }

# --- archive ------------------------------------------------------------------------------------

# The stick holds the archive dciab media copies (docs/MEDIA.md: the stick's dciab-<VERSION>),
# small: the full payload is ~13G, and the appliance needs only the Day 0 images of the pod and
# the tools seed's preflight looks for. Unsigned (media --checksums-only).
archive() {
  local work="$LAB_DIR/archive-build" crds
  rm -rf "$work" "$LAB_DIR/archive"; mkdir -p "$work" "$LAB_DIR/archive"
  cd "$ROOT"
  crds="$(python3 hack/fetch_crds.py)"
  python3 build/inventory.py --manifests "$crds" --format yaml > "$work/images.yaml"
  python3 build/archive.py binaries --out "$work/payload"
  python3 build/archive.py images --inventory "$work/images.yaml" --out "$work/payload" --oras "$work/payload/bin/oras" \
    --only coredns/coredns --only library/caddy --only dciab-day0-chrony
  python3 build/archive.py charts --out "$work/payload"
  python3 build/archive.py providers --out "$work/payload" --manifests "$crds"
  python3 build/archive.py sums --out "$work/payload"
  python3 build/package.py package --payload "$work/payload" --out "$work/dist"
  tar -xf "$work/dist/dciab-$VERSION.tar" -C "$LAB_DIR/archive"
  # The files the archive marks executable, to compare with what dciab media copies (below).
  python3 - "$work/dist/dciab-$VERSION.tar" "dciab-$VERSION/" > "$LAB_DIR/archive-executables.txt" <<'PY'
import sys, tarfile
with tarfile.open(sys.argv[1]) as tar:
    for m in tar:
        if m.isfile() and m.mode & 0o111:
            print(m.name.removeprefix(sys.argv[2]))
PY
  cp "$work/payload/bin/age" "$work/payload/bin/age-keygen" "$LAB_DIR/"
  du -sh "$LAB_DIR/archive/dciab-$VERSION" "$work/dist/dciab-$VERSION.tar"
  rm -rf "$work"
}

# --- site ---------------------------------------------------------------------------------------

site() {
  local mac
  net_init
  # The MAC is chosen here, before the VMID: the config names the NIC by it. Locally administered.
  mac="$(printf '02:dc:1a:%02x:%02x:%02x' $((RANDOM % 256)) $((RANDOM % 256)) $((RANDOM % 256)))"
  save MAC "$mac"
  rm -f "$LAB_DIR/admin-key" "$LAB_DIR/admin-key.pub" "$LAB_DIR/age1.key" "$LAB_DIR/age2.key"
  ssh-keygen -q -t ed25519 -N '' -C dciab-appliance-ci -f "$LAB_DIR/admin-key"
  "$LAB_DIR/age-keygen" -o "$LAB_DIR/age1.key" 2>/dev/null; "$LAB_DIR/age-keygen" -o "$LAB_DIR/age2.key" 2>/dev/null
  chmod 600 "$LAB_DIR"/age?.key "$LAB_DIR/admin-key"
  rm -rf "$LAB_DIR/site"; mkdir -p "$LAB_DIR/site/secrets/bmc"
  python3 "$ROOT/hack/lab/site_config.py" appliance --address "$IP" --interface "$mac" \
    --admin-key "$(cat "$LAB_DIR/admin-key.pub")" --work-disk-serial "$WORK_SERIAL" \
    --recipient "$("$LAB_DIR/age-keygen" -y "$LAB_DIR/age1.key")" \
    --recipient "$("$LAB_DIR/age-keygen" -y "$LAB_DIR/age2.key")" > "$LAB_DIR/site/dciab.yaml"
  # The BMC is never contacted: its password is a placeholder.
  echo placeholder > "$LAB_DIR/site/secrets/bmc/pve01"; chmod 600 "$LAB_DIR/site/secrets/bmc/pve01"
  "$ROOT/dciab" validate "$LAB_DIR/site/dciab.yaml"
  cat "$LAB_DIR/site/dciab.yaml"
}

# --- stick --------------------------------------------------------------------------------------

stick() {
  local image gib
  image="$(lock labTools/usbBuilder)"
  [[ "$image" =~ @sha256:[0-9a-f]{64}$ ]] || lab_die "bundle.lock labTools.usbBuilder must be pinned by digest"
  [[ -f "$ISO" ]] || lab_die "$ISO not found: build the appliance first (images/bootstrap-bootc/build.sh)"
  [[ -f "$LAB_DIR/site/dciab.yaml" && -d "$LAB_DIR/archive/dciab-$VERSION" ]] || lab_die "run archive and site first"
  # The installer, the archive and 2 GiB to spare: the default (the installer plus 16 GiB) would
  # be a far larger upload for nothing.
  gib=$(( ($(stat -c %s "$ISO") + (1 << 30) - 1) / (1 << 30) + ($(du -sb "$LAB_DIR/archive" | cut -f1) + (1 << 30) - 1) / (1 << 30) + 2 ))
  # Privileged, with the host's /dev and udev: the loop device and its partitions. label=disable:
  # it writes into the checkout, which keeps its own labels.
  sudo podman rm -f "$(stick_container)" >/dev/null 2>&1 || true
  sudo podman run --rm --name "$(stick_container)" --privileged --security-opt label=disable --network host \
    -v /dev:/dev -v /run/udev:/run/udev:ro -v "$ROOT:$ROOT" -v "$LAB_DIR:$LAB_DIR" -w "$ROOT" \
    -e "SUDO_UID=$(id -u)" -e "SUDO_GID=$(id -g)" -e "LAB_DIR=$LAB_DIR" \
    "$image" bash -euo pipefail -c '
      dnf -y -q install parted exfatprogs dosfstools python3-pyyaml util-linux systemd-udev xz which findutils >/dev/null
      images/usb/build.sh --size "$1"
      hack/lab/appliance.sh stick-fill
      chown -R "$SUDO_UID:$SUDO_GID" "$LAB_DIR"' bash "$gib"
  qemu-img convert -p -O qcow2 "$STICK" "$LAB_DIR/stick.qcow2"
  openssl x509 -inform der -in "$LAB_DIR/ventoy-ca.cer" -noout -subject -dates
  sha256sum "$LAB_DIR/ventoy-ca.cer"
  ls -l "$STICK" "$LAB_DIR/stick.qcow2"; du -h "$LAB_DIR/stick.qcow2"
  # Only the qcow2 is uploaded: the raw image and the archive's copy are ~15 GiB of runner disk.
  rm -rf "$STICK" "$LAB_DIR/archive"
}

# Inside the stick container (as root): the config, its secrets and the archive on DCIAB, and
# Ventoy's CA from VTOYEFI.
stick_fill() {
  local loop mnt="$LAB_DIR/mnt" cer
  loop="$(losetup --find --show --partscan "$STICK")"
  # shellcheck disable=SC2064  # the loop device is known now
  trap "umount '$mnt' 2>/dev/null || true; losetup -d '$loop' || true" EXIT
  udevadm settle || true
  mkdir -p "$mnt"
  mount -t exfat "${loop}p1" "$mnt"
  cp "$LAB_DIR/site/dciab.yaml" "$mnt/dciab.yaml"
  cp -r "$LAB_DIR/site/secrets/." "$mnt/secrets/"
  cp -r "$LAB_DIR/archive/dciab-$VERSION" "$mnt/"
  # Ventoy lists every image file it finds on the stick; the archive holds none, but its menu
  # stays the appliance installer alone (the job chooses it blind) if Ventoy never looks there.
  touch "$mnt/dciab-$VERSION/.ventoyignore"
  sync; ls -la "$mnt"; df -h "$mnt" | tail -1
  umount "$mnt"
  mount -t vfat -o ro "${loop}p2" "$mnt"
  cer="$(find "$mnt" -iname ENROLL_THIS_KEY_IN_MOKMANAGER.cer | head -1)"
  [[ -n "$cer" ]] || { umount "$mnt"; lab_die "no ENROLL_THIS_KEY_IN_MOKMANAGER.cer on VTOYEFI"; }
  cp "$cer" "$LAB_DIR/ventoy-ca.cer"
  umount "$mnt"
}

# --- vars ---------------------------------------------------------------------------------------

# Method a of handoff 0015: Proxmox VE's own Microsoft-enrolled vars (what pre-enrolled-keys=1
# gives a VM), with Ventoy's CA added to db, so Ventoy's loader runs with Secure Boot enforced
# and no MokManager. Proxmox VE's package comes from its public repository, pinned; no SSH.
vars() {
  local v sum reqs py url deb_sha member work="$LAB_DIR/vars-build"
  v="$(lock labTools/virtFirmware/version)"; sum="$(lock labTools/virtFirmware/sha256)"
  reqs="$ROOT/$(lock labTools/requirements)"
  if ! grep -q "^virt-firmware==$v " "$reqs" || ! grep -q "sha256:$sum" "$reqs"; then
    lab_die "$reqs doesn't pin virt-firmware $v with the wheel sha256 in bundle.lock"
  fi
  rm -rf "$work"; mkdir -p "$work"
  python3 -m venv "$work/venv"; py="$work/venv/bin/python3"
  "$py" -m pip install -q --require-hashes --only-binary :all: -r "$reqs"
  url="$(lock labTools/pveOvmf/url)"; deb_sha="$(lock labTools/pveOvmf/sha256)"; member="$(lock labTools/pveOvmf/vars)"
  curl -fsSL --retry 3 -o "$work/ovmf.deb" "$url"
  echo "$deb_sha  $work/ovmf.deb" | sha256sum -c --quiet -
  # A .deb is an ar archive; data.tar.* holds the files.
  python3 - "$work/ovmf.deb" "$work" <<'PY'
import sys
d = open(sys.argv[1], "rb").read()
assert d[:8] == b"!<arch>\n", "not a .deb"
i = 8
while i < len(d):
    h = d[i:i + 60]
    name, size = h[:16].decode().strip().rstrip("/"), int(h[48:58])
    if name.startswith("data.tar"):
        open(f"{sys.argv[2]}/{name}", "wb").write(d[i + 60:i + 60 + size])
    i += 60 + size + (size & 1)
PY
  tar -xf "$work"/data.tar.* -C "$work" "./$member"
  "$work/venv/bin/virt-fw-vars" --input "$work/$member" --output "$LAB_DIR/vars.raw" \
    --add-db 45df1904-6d9f-4a3c-bd9c-eeca4b9ab844 "$LAB_DIR/ventoy-ca.cer"
  "$work/venv/bin/virt-fw-vars" --input "$LAB_DIR/vars.raw" --print --verbose 2>/dev/null \
    | grep -E '^name=|subject' > "$LAB_DIR/vars-print.txt"
  cat "$LAB_DIR/vars-print.txt"
  check vars-size test "$(stat -c %s "$LAB_DIR/vars.raw")" -eq 540672
  # The keys a Secure Boot machine needs to boot shim, then Ventoy, with nothing enrolled by hand.
  check vars-pk awk '/^name=PK /{p=1; next} /^name=/{p=0} p && /subject/ {found=1} END {exit !found}' "$LAB_DIR/vars-print.txt"
  check vars-microsoft-kek awk '/^name=KEK /{p=1; next} /^name=/{p=0} p && /Microsoft Corporation KEK/ {found=1} END {exit !found}' "$LAB_DIR/vars-print.txt"
  check vars-microsoft-uefi-ca awk '/^name=db /{p=1; next} /^name=/{p=0} p && /Microsoft (Corporation UEFI CA 2011|UEFI CA 2023)/ {found=1} END {exit !found}' "$LAB_DIR/vars-print.txt"
  check vars-ventoy-ca awk '/^name=db /{p=1; next} /^name=/{p=0} p && /Ventoy Secure Boot Root CA/ {found=1} END {exit !found}' "$LAB_DIR/vars-print.txt"
  rm -rf "$work"
  finish
}

# --- up -----------------------------------------------------------------------------------------

# Deletes what an earlier, cancelled run left: VMs and uploads named dciab-appliance-ci-*.
sweep() {
  local id vol ids vols
  ids="$(lab_retry_once pve_vms_named "$PREFIX-" "$PVE_NODE")" || lab_die "can't list the VMs on $PVE_NODE: can't tell what an earlier run left"
  for id in $ids; do
    lab_log "deleting VM $id ($PREFIX-*), left by an earlier run"
    ( task "$(pve POST "$Q/$id/status/stop")" 120 ) >/dev/null 2>&1 || true
    task "$(pve DELETE "$Q/$id?purge=1&destroy-unreferenced-disks=1")" 300
  done
  vols="$(lab_retry_once pve GET "/nodes/$PVE_NODE/storage/$IMPORT/content?content=import")" || lab_die "can't list the uploads on $IMPORT"
  for vol in $(jq -r --arg p "$IMPORT:import/$PREFIX-" '.[].volid | select(startswith($p))' <<<"$vols"); do
    lab_log "deleting $vol, left by an earlier run"
    pve DELETE "/nodes/$PVE_NODE/storage/$IMPORT/content/$vol" >/dev/null
  done
}

# free_vmid FIRST LAST: the first VMID in the range that no VM or template has, cluster-wide.
# GET /cluster/nextid?vmid=N answers N when it's free and refuses it (HTTP 400, "VM N already
# exists") when it isn't, from the cluster's whole VM list, and any user may call it: the token
# needs no VM.Audit on /vms to see the VMs that aren't its own (pve_free_vmid reads
# /cluster/resources, which lists only those it may audit).
free_vmid() {
  local id out code body
  for ((id = $1; id <= $2; id++)); do
    out="$(nextid "$id")" || lab_die "GET /cluster/nextid?vmid=$id failed: $out"
    code="${out##*$'\n'}"; body="${out%$'\n'*}"
    if [[ "$code" == 200 && "$(jq -r '.data' <<<"$body" 2>/dev/null)" == "$id" ]]; then echo "$id"; return 0; fi
    # Taken: try the next one. Anything else (a refusal, a server error) says what it was.
    # pve-manager 9.2.31 changed the message from "VM N already exists" to "guest ID N is already
    # in use": both mean taken.
    [[ "$code" == 400 ]] && grep -qE "already exists|already in use" <<<"$body" && continue
    lab_die "GET /cluster/nextid?vmid=$id answered HTTP $code: $body"
  done
  lab_die "no free VMID between $1 and $2"
}

# nextid N: GET /cluster/nextid?vmid=N, the body and then the HTTP status on its own line, whatever
# the status (pve() keeps only a successful call's data). The token goes in a header file.
nextid() {
  curl -sS -k --pinnedpubkey "$PVE_PIN" --connect-timeout "${PVE_CONNECT_TIMEOUT:-10}" --max-time "${PVE_MAX_TIME:-120}" \
    -H @<(printf 'Authorization: PVEAPIToken=%s=%s\n' "$PVE_TOKEN_ID" "$PVE_TOKEN_SECRET") \
    -w '\n%{http_code}' "$PVE_URL/api2/json/cluster/nextid?vmid=$1" 2>&1
}

upload() {
  local file="$1" name="$2"
  lab_log "upload $(basename "$file") ($(du -h "$file" | cut -f1)) as $IMPORT:import/$name"
  task "$(PVE_MAX_TIME=1800 pve POST "/nodes/$PVE_NODE/storage/$IMPORT/upload" -F content=import -F "filename=@$file;filename=$name")"
}

# Ventoy's menu has no default and no timeout, and the job can't see the screen: Enter, blind,
# every 10 seconds (the menu's only entry, then Ventoy's normal mode, then the installer's own
# default) until the VM has read 400 MiB, which is the installer's kernel, initrd and image
# loading: from then on no more keys.
choose_installer() {
  # Ventoy's menu lists the installer only (.ventoyignore); Enter opens its second menu, whose
  # first entry (normal mode) boots Anaconda (run 48240426336's screens). An Enter every 10
  # seconds takes both menus and the installer's own; the install then reads well past
  # 400 MiB. Each poll logs what the VM has read. (The earlier stop at about 320 MiB was the
  # kickstart's %pre failing to mount the stick, not Ventoy.)
  local start read i keys=(ret ret ret)
  start="$(lab_retry_once pve GET "$Q/$VMID/status/current" | jq '.diskread // 0')"
  for i in $(seq 1 30); do
    sleep 10
    read="$(lab_retry_once pve GET "$Q/$VMID/status/current" | jq '.diskread // 0')"
    echo "poll $i: $(( (read - start) >> 20 )) MiB read"
    if (( read - start > 400 * 1024 * 1024 )); then
      echo "the installer is loading ($(( (read - start) >> 20 )) MiB read) after $((i - 1)) key(s)"
      save MENU_KEYS "$((i - 1))"
      return 0
    fi
    if (( i <= ${#keys[@]} )); then
      pve PUT "$Q/$VMID/sendkey" --data-urlencode "key=${keys[i-1]}" >/dev/null
    else
      pve PUT "$Q/$VMID/sendkey" --data-urlencode key=ret >/dev/null
    fi
  done
  lab_die "the VM read only $(( (read - start) >> 20 )) MiB after Ventoy's menus and the installer's: the install didn't start (about 320 MiB: Anaconda stopped in the kickstart's %pre; much less: MokManager? is Ventoy's CA in db?)"
}

up() {
  local t0 cfg
  load; net_init; api_init
  pve GET "/storage/$IMPORT" | jq -e '.content | split(",") | index("import")' >/dev/null \
    || lab_die "storage '$IMPORT' does not allow the content type 'import' (hack/lab/README.md, prerequisites)"
  pve GET "/pools?poolid=$POOL" | jq -e --arg p "$POOL" 'any(.[]; .poolid == $p)' >/dev/null \
    || lab_die "no pool $POOL, or the token can't see it (hack/lab/README.md, the appliance token)"
  sweep
  VMID="$(free_vmid "$(lab_get vmid.test.first)" "$(lab_get vmid.test.last)")"; save VMID "$VMID"
  upload "$LAB_DIR/vars.raw" "$PREFIX-vars.raw"
  upload "$LAB_DIR/stick.qcow2" "$PREFIX-stick.qcow2"
  lab_log "create VM $VMID ($PREFIX-$VMID) in pool $POOL: UEFI, Secure Boot vars from the upload, the stick, a blank work disk"
  # scsi0 is the work disk (serial: spec.bootstrap.workDisk.disk), first in the boot order: blank,
  # it boots nothing, so the firmware goes on to the stick; once installed, it boots the appliance.
  task "$(pve POST "$Q" \
    --data-urlencode "vmid=$VMID" --data-urlencode "name=$PREFIX-$VMID" --data-urlencode "pool=$POOL" \
    --data-urlencode "ostype=l26" --data-urlencode "machine=q35" --data-urlencode "bios=ovmf" \
    --data-urlencode "cpu=x86-64-v3" --data-urlencode "cores=4" --data-urlencode "memory=8192" \
    --data-urlencode "scsihw=virtio-scsi-single" \
    --data-urlencode "efidisk0=$STORAGE:0,efitype=4m,pre-enrolled-keys=0,import-from=$IMPORT:import/$PREFIX-vars.raw" \
    --data-urlencode "scsi0=$STORAGE:40,serial=$WORK_SERIAL,discard=on,ssd=1" \
    --data-urlencode "scsi1=$STORAGE:0,import-from=$IMPORT:import/$PREFIX-stick.qcow2" \
    --data-urlencode "boot=order=scsi0;scsi1" \
    --data-urlencode "net0=virtio=$MAC,bridge=$BRIDGE")" 1800
  # The tag afterwards: at create, Proxmox VE checks tags on /vms/<vmid> without the pool
  # (assert_tag_permissions runs before the VM joins it), unlike every other option, which the
  # pool's grant covers (lab run 47898534831: "Permission check failed (/vms/9100,
  # VM.Config.Options)"). Once the VM is a member, /vms/<vmid> inherits the pool's grant.
  pve PUT "$Q/$VMID/config" --data-urlencode "tags=dciab-ci" >/dev/null
  cfg="$(pve GET "$Q/$VMID/config")"
  jq -r 'to_entries[] | "\(.key): \(.value)"' <<<"$cfg" | grep -E '^(efidisk0|scsi0|scsi1|net0|cpu|bios|machine|boot):'
  # The vars are ours: Proxmox VE neither enrolled keys of its own nor marked them as its own.
  check vm-efidisk-is-the-upload jq -e '.efidisk0 | test("pre-enrolled-keys=0") and (test("ms-cert") | not)' <<<"$cfg"
  # The uploads have served: the VM has its own copies.
  pve DELETE "/nodes/$PVE_NODE/storage/$IMPORT/content/$IMPORT:import/$PREFIX-vars.raw" >/dev/null
  pve DELETE "/nodes/$PVE_NODE/storage/$IMPORT/content/$IMPORT:import/$PREFIX-stick.qcow2" >/dev/null
  t0="$(date +%s)"
  task "$(pve POST "$Q/$VMID/status/start")" 120
  choose_installer
  lab_log "waiting for the unattended install, its reboot onto the work disk and the first boot (SSH to $IP)"
  if wait_ssh 3600; then
    record install pass "SSH to $IP after $(( $(date +%s) - t0 ))s"
    save INSTALL_SECONDS "$(( $(date +%s) - t0 ))"; save INSTALLED 1
  else
    record install fail "no SSH to $IP after an hour"
  fi
  finish
}

# --- checks -------------------------------------------------------------------------------------

secure_boot() {
  on <<'EOF'
set -euo pipefail
v=/sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c
[[ -r "$v" ]] || { echo "no $v: not booted with UEFI"; exit 1; }
state="$(od -An -t u1 "$v" | awk '{print $NF}')"
echo "SecureBoot efivar: $state"
if command -v mokutil >/dev/null; then mokutil --sb-state; mokutil --sb-state | grep -q "SecureBoot enabled"; fi
sudo dmesg | grep -i "secure boot" | head -3 || true
[[ "$state" == 1 ]]
EOF
}

# services_checks TAG: the full pod's checks (task 0014 part B): units, mounts, labels, ports on
# the appliance; DNS both ways, NTP and HTTP from the runner, a client on the node network. After
# a boot the pod may still be starting: the units may be activating, or inactive while their start
# job waits in the queue, and the probes fail for a while, so each check waits up to READY_SECONDS (default 180) for its answer.
services_checks() {
  local tag="$1" ready="${READY_SECONDS:-180}"
  check "$tag-units" on "$ready" <<'EOF'
set -uo pipefail
deadline=$(( $(date +%s) + $1 ))
while :; do
  states="$(systemctl is-active dciab-services.service dciab-services-addresses.service | tr '\n' ' ')"
  [[ "$states" == "active active " ]] && { echo "$states"; exit 0; }
  # Only failed is final: inactive is also a start job still queued (After=network-online.target).
  if (( $(date +%s) >= deadline )) || grep -qw failed <<<"$states"; then
    echo "after waiting: $states"; systemctl status --no-pager dciab-services.service | tail -20; exit 1
  fi
  sleep 5
done
EOF
  check "$tag-requires-mounts" on "$W" <<'EOF'
set -euo pipefail
line="$(grep RequiresMountsFor /etc/containers/systemd/dciab-services.kube)"; echo "$line"
for p in "$1/state" "$1/isos" "$1/state/host-isos" /var/lib/containers/storage; do grep -q -- "$p" <<<"$line" || { echo "missing $p"; exit 1; }; done
EOF
  check "$tag-iso-labels" on "$W" <<'EOF'
set -euo pipefail
out="$(sudo ls -Zd "$1/isos" "$1/state/host-isos")"; echo "$out"
[[ "$(grep -c container_file_t <<<"$out")" == 2 ]]
EOF
  check "$tag-firewall-ports" on <<'EOF'
set -euo pipefail
rt="$(sudo firewall-cmd --list-ports)"; perm="$(sudo firewall-cmd --permanent --list-ports)"
echo "runtime: $rt"; echo "permanent: $perm"
for p in 53/udp 53/tcp 80/tcp 123/udp; do
  grep -qw -- "$p" <<<"$rt" || { echo "$p not open at runtime"; exit 1; }
  grep -qw -- "$p" <<<"$perm" || { echo "$p not open permanently"; exit 1; }
done
EOF
  # shellcheck disable=SC2086  # DNS_IPS is a list
  check "$tag-dns-ntp-http" env PYTHONPATH="$ROOT/lib" python3 - "$ready" "$IP" "$DOMAIN" $DNS_IPS <<'PY'
import sys, time
from dciab_services import probe
ready, boot, domain, ips = float(sys.argv[1]), sys.argv[2], sys.argv[3].rstrip("."), sys.argv[4:]

def probes():
    out, bad = [], []
    for ip in ips:
        for name in (f"registry.{domain}", f"bootstrap.{domain}"):
            got = probe.dns(ip, name, "A")
            out.append(f"{ip}: {name} A -> {got}")
            if got != [boot]:
                bad.append(f"{ip} {name}")
        got = probe.dns(ip, probe.reverse_name(boot), "PTR")
        out.append(f"{ip}: {boot} PTR -> {got}")
        if not got or not any(g.rstrip(".") == f"bootstrap.{domain}" for g in got):
            bad.append(f"{ip} PTR {boot}")
        stratum = probe.ntp(ip)
        out.append(f"{ip}: NTP stratum {stratum}")
        if stratum is None or not 1 <= stratum <= 15:
            bad.append(f"{ip} NTP")
    ok = probe.http(f"http://{boot}/healthz")
    out.append(f"http://{boot}/healthz -> {'200' if ok else 'no answer'}")
    if not ok:
        bad.append("HTTP")
    return out, bad

start = time.monotonic()
while True:
    out, bad = probes()
    if not bad or time.monotonic() - start > ready:
        break
    time.sleep(5)
print("\n".join(out))
if bad:
    sys.exit(f"after {time.monotonic() - start:.0f}s, failed: " + ", ".join(bad))
print(f"DNS (forward, reverse), NTP and HTTP answer from the node network ({time.monotonic() - start:.0f}s)")
PY
  check "$tag-iso-served" on "$W" "$IP" "$ready" <<'EOF'
set -euo pipefail
printf x | sudo tee "$1/isos/probe.iso" >/dev/null
deadline=$(( $(date +%s) + $3 ))
until code="$(curl -s --connect-timeout 5 --max-time 10 -o /dev/null -w '%{http_code}' "http://$2/isos/probe.iso")"; [[ "$code" == 200 ]] || (( $(date +%s) >= deadline )); do sleep 5; done
echo "http://$2/isos/probe.iso -> $code"
sudo rm -f "$1/isos/probe.iso"
[[ "$code" == 200 ]]
EOF
  check "$tag-no-avc-denials" no_denials
}

# No SELinux denial since boot, for anything (the appliance runs nothing but DCiaB).
no_denials() {
  on <<'EOF'
set -uo pipefail
# auditd must be running and logging, or "no matches" proves nothing.
systemctl is-active --quiet auditd || { echo "auditd is not active"; systemctl status auditd --no-pager | tail -20; exit 1; }
sudo test -s /var/log/audit/audit.log || { echo "/var/log/audit/audit.log is missing or empty"; exit 1; }
# This script arrives on stdin, and ausearch reads records from a piped stdin instead of the logs:
# it swallowed the rest of the script (lab run 48456633371). --input-logs and /dev/null stop that.
rc=0
out="$(sudo ausearch --input-logs -m avc,user_avc,selinux_err -ts boot </dev/null 2>&1)" || rc=$?
echo "ausearch exit $rc"
echo "$out" | tail -40
if grep -qE 'type=(AVC|USER_AVC|SELINUX_ERR)' <<<"$out"; then echo "SELinux denials since boot"; exit 1; fi
# Nothing found is exit 1 with "<no matches>" and nothing else; anything else is an error.
[[ "$rc" == 1 && "$(grep -v '^[[:space:]]*$' <<<"$out")" == '<no matches>' ]] || { echo "ausearch didn't report <no matches>"; exit 1; }
journal="$(sudo journalctl -b -u dciab-services.service --no-pager 2>/dev/null | grep -iE 'avc:|denied' || true)"
[[ -z "$journal" ]] || { echo "$journal"; exit 1; }
echo "no SELinux denials since boot"
EOF
}

checks() {
  load; installed; net_init
  # Task 0005, first boot: Secure Boot, the install, the config, the logins and the network.
  check secure-boot secure_boot
  check bootc-status on <<'EOF'
sudo bootc status
EOF
  check first-boot-setup on <<'EOF'
set -euo pipefail
j="$(sudo journalctl -b -u dciab-bootstrap-setup --no-pager)"; echo "$j" | tail -30
grep -q "copied dciab.yaml and secrets/" <<<"$j"
grep -q "admin logins: ci" <<<"$j"
systemctl is-active dciab-bootstrap-setup
EOF
  check address on "$MAC" "$IP" <<'EOF'
set -euo pipefail
nic="$(ip -o link | awk -F': ' -v m="${1,,}" 'tolower($0) ~ m {print $2; exit}')"
[[ -n "$nic" ]] || { echo "no NIC with MAC $1"; ip -br link; exit 1; }
ip -br addr show dev "$nic"
ip -4 -o addr show dev "$nic" | grep -q " $2/"
EOF
  check site-copy on "$SITE" <<'EOF'
set -euo pipefail
sudo ls -laR "$(dirname "$1")/"
bad="$(sudo find -L "$(dirname "$1")" -type f ! -perm 0600)"
[[ -z "$bad" ]] || { echo "not 0600: $bad"; exit 1; }
EOF
  check validate on "$SITE" <<'EOF'
sudo dciab validate "$1"
EOF
  check work-disk on "$WORK_SERIAL" <<'EOF'
set -euo pipefail
lsblk -o NAME,SIZE,SERIAL,LABEL,FSTYPE,MOUNTPOINTS
src="$(findmnt -no SOURCE /sysroot | sed 's/\[.*//')"
disk="$(lsblk -no PKNAME "$src" | head -1)"
serial="$(lsblk -ndo SERIAL "/dev/$disk")"
echo "root filesystem $src on /dev/$disk, serial $serial"
[[ "$serial" == "$1" ]]
EOF
  check stick-partitions-on-another-disk on "$WORK_SERIAL" <<'EOF'
set -euo pipefail
data="$(sudo blkid -L DCIAB)"; efi="$(sudo blkid -L VTOYEFI)"
echo "DCIAB: $data, VTOYEFI: $efi"
disk="$(lsblk -no PKNAME "$data" | head -1)"
[[ "$(lsblk -no PKNAME "$efi" | head -1)" == "$disk" ]]
[[ "$(lsblk -ndo SERIAL "/dev/$disk")" != "$1" ]]
findmnt /var/mnt/dciab
EOF
  check selinux-enforcing on <<'EOF'
getenforce; [[ "$(getenforce)" == Enforcing ]]
EOF
  check default-graphroot on <<'EOF'
set -euo pipefail
g="$(sudo podman info --format '{{.Store.GraphRoot}}')"; echo "graphroot: $g"
[[ "$g" == /var/lib/containers/storage ]]
sudo ls -Zd /var/lib/containers/storage | tee /dev/stderr | grep -q container_var_lib_t
[[ ! -e /etc/containers/storage.conf.d/50-dciab-media.conf ]]
[[ -z "$(sudo podman images -q)" ]] || { echo "the appliance carries images:"; sudo podman images; exit 1; }
EOF
  check media-plan on "$SITE" <<'EOF'
set -euo pipefail
out="$(sudo dciab media "$1" --checksums-only --print)"; echo "$out"
grep -q 'storage: unchanged' <<<"$out"
EOF
  check no-avc-denials-first-boot no_denials

  # #165: dciab media's storage move, with its semanage/restorecon path, on a second filesystem
  # (the appliance's own storage never moves), then undone (task 0005 step 7.4). The undo is an
  # EXIT trap, so it runs whatever fails before it, and it checks itself: a drop-in or an
  # equivalence rule left behind would point every later check at the loop mount.
  check storage-move-165 on "$VERSION" "$(lock day0/images/chrony)" <<'EOF'
set -euo pipefail
alt=/var/lib/dciab-alt-work; img=/var/tmp/dciab-alt.img; site=/var/lib/dciab/alt-site
dropin=/etc/containers/storage.conf.d/50-dciab-media.conf
undo() {
  local rc=$? ok=1 g
  set +e
  echo "== undo"
  sudo rm -f "$dropin"; [[ ! -e "$dropin" ]] || { echo "undo: $dropin is still there"; ok=0; }
  if sudo semanage fcontext -l -C | grep -qF "$alt/containers"; then sudo semanage fcontext -d "$alt/containers"; fi
  if sudo semanage fcontext -l -C | grep -qF "$alt/containers"; then echo "undo: the fcontext rule for $alt/containers is still there"; ok=0; fi
  if mountpoint -q "$alt"; then sudo umount "$alt" || { echo "undo: can't unmount $alt"; ok=0; }; fi
  sudo rm -f "$img"; sudo rm -rf "$site"; sudo rmdir "$alt" 2>/dev/null
  g="$(sudo podman info --format '{{.Store.GraphRoot}}')"; echo "graphroot after the undo: $g"
  [[ "$g" == /var/lib/containers/storage ]] || { echo "undo: root's storage isn't the default"; ok=0; }
  (( ok )) || exit 1
  exit "$rc"
}
trap undo EXIT
sudo rm -rf "$site"; sudo mkdir -p "$site"; sudo cp -rL /var/lib/dciab/site/. "$site/"
sudo python3 -c 'import sys, yaml; p = sys.argv[1]; d = yaml.safe_load(open(p))
d["spec"]["bootstrap"]["workDisk"] = {"path": "/var/lib/dciab-alt-work"}
yaml.safe_dump(d, open(p, "w"), sort_keys=False)' "$site/dciab.yaml"
# dciab media's own space check decides: the archive's copy, the Day 0 images it preloads into
# the moved storage (at most the archive's size again) and its margin (2 GiB or more). Twice the
# archive plus 6 GiB covers that and XFS's own overhead; the file is sparse.
arch=$(sudo du -sb "/var/mnt/dciab/dciab-$1" | cut -f1)
size=$(( 2 * arch + (6 << 30) ))
echo "loop filesystem: $(( size >> 20 )) MiB for a $(( arch >> 20 )) MiB archive"
sudo truncate -s "$size" "$img"; sudo mkfs.xfs -q "$img"
sudo mkdir -p "$alt"; sudo mount -o loop "$img" "$alt"
sudo dciab media "$site/dciab.yaml" --checksums-only --until preload
sudo ls -Zd "$alt/containers"; sudo ls -Zd "$alt/containers" | grep -q container_var_lib_t
g="$(sudo podman info --format '{{.Store.GraphRoot}}')"; echo "graphroot: $g"
[[ "$(realpath "$g")" == "$(realpath "$alt/containers")" ]]
sudo semanage fcontext -l -C | grep -E "^$alt/containers = /var/lib/containers/storage\$"
sudo podman run --rm --network none --pull never --entrypoint /usr/bin/true "$2"
rc=0; out="$(sudo ausearch --input-logs -m avc,user_avc -ts recent </dev/null 2>&1)" || rc=$?; echo "$out" | tail -20
! grep -q 'type=' <<<"$out" && [[ "$rc" == 1 ]] && grep -q '<no matches>' <<<"$out"
EOF

  # dciab media for real: the archive from the stick to the work disk, the Day 0 images preloaded.
  check media on "$SITE" "$VERSION" <<'EOF'
set -euo pipefail
sudo dciab media "$1" --checksums-only
sudo test -f "/var/lib/dciab/work/dciab-$2/MANIFEST"
[[ ! -e /etc/containers/storage.conf.d/50-dciab-media.conf ]]
sudo podman images
EOF
  # The copy keeps the archive's executables executable (#442): the stick's exFAT is mounted
  # fmask=0177, so modes come from content, not the source. Compared with the archive's tar.
  VM_SSH_TIMEOUT=60 vm_ssh 'cat > /var/tmp/dciab-executables.txt' < "$LAB_DIR/archive-executables.txt"
  check media-copy-executables on "$VERSION" <<'EOF'
set -uo pipefail
cd "/var/lib/dciab/work/dciab-$1" || exit 1
bad=0
while IFS= read -r f; do sudo test -x "$f" || { echo "not executable in the copy: $f"; bad=1; }; done < /var/tmp/dciab-executables.txt
(( bad )) || echo "the archive's $(wc -l < /var/tmp/dciab-executables.txt) executables are executable in the copy"
exit "$bad"
EOF

  # dciab services from the copy, as dciab media prints it: the full pod.
  check services on "$W/dciab-$VERSION/dciab" "$SITE" "$W" <<'EOF'
set -euo pipefail
out="$(sudo "$1" services "$2" --state "$3/state" --isos "$3/isos" 2>&1)"; echo "$out"
grep -q "ready: DNS (forward, reverse, registry), HTTP, NTP" <<<"$out"
EOF
  services_checks services

  # Task 0009's first seed, without --state: the appliance's default state folder.
  check seed-pki on "$W/dciab-$VERSION/dciab" "$SITE" <<'EOF'
set -euo pipefail
# `|| rc=$?`: under set -e a failed assignment would exit before seed's message is shown.
rc=0; out="$(sudo "$1" seed "$2" --until pki 2>&1)" || rc=$?; echo "$out"
(( rc == 0 )) || { echo "dciab seed exited $rc"; exit 1; }
grep -q "stopped after 'pki'" <<<"$out"
for f in ca.crt ca.key.age trust-bundle.pem; do sudo test -s "/var/lib/dciab/work/state/pki/$f" || { echo "no $f"; exit 1; }; done
[[ ! -e /var/lib/dciab/site/.dciab ]] || { echo "state under the site copy"; exit 1; }
EOF
  check state-recorded-before state_record before
  check ca-key-sealed-to-the-recipients ca_key_opens
  finish
}

# state_record TAG: the CA's fingerprint, every state file's sha256 (but the services pod's own
# folder: 0014 checks that), and where the site link points, into LAB_DIR/state-TAG.*.
# check runs it in a command substitution, where set -e doesn't hold: each step that can fail
# says so and returns, and a failed read leaves no file behind for a later comparison.
state_record() {
  local state="$LAB_DIR/state-$1.txt" link="$LAB_DIR/site-link-$1.txt"
  rm -f "$state" "$link"
  on > "$state" <<'EOF' || { rm -f "$state"; echo "can't read the state on the appliance"; return 1; }
set -euo pipefail
s=/var/lib/dciab/work/state
ca="$(sudo openssl x509 -in "$s/pki/ca.crt" -noout -fingerprint -sha256)"
echo "ca: $ca"
sudo find "$s" -path "$s/services" -prune -o -type f -print0 | sudo xargs -0 sha256sum | sort -k2
EOF
  grep -q '^ca: ' "$state" || { rm -f "$state"; echo "the state record has no CA fingerprint"; return 1; }
  VM_SSH_TIMEOUT=30 vm_ssh readlink /var/lib/dciab/site > "$link" || { rm -f "$link"; echo "can't read the site link"; return 1; }
  [[ -s "$link" ]] || { rm -f "$link"; echo "the site link reads empty"; return 1; }
  cat "$state" "$link"
}

# same_state A B: both state records exist and are identical.
same_state() {
  local a="$LAB_DIR/state-$1.txt" b="$LAB_DIR/state-$2.txt"
  [[ -s "$a" && -s "$b" ]] || { echo "the state wasn't recorded both $1 and $2"; return 1; }
  diff "$a" "$b" && echo "the state and the CA are unchanged ($1 -> $2)"
}

# The site link names another versioned copy than before the reboot; both reads must exist.
site_link_moved() {
  local before="$LAB_DIR/site-link-before.txt" after="$LAB_DIR/site-link-after.txt"
  [[ -s "$before" && -s "$after" ]] || { echo "the site link wasn't read before and after the reboot"; return 1; }
  echo "$(cat "$before") -> $(cat "$after")"
  [[ "$(cat "$before")" != "$(cat "$after")" ]]
}

# The CA key opens with a recipient's identity, which never left the runner, and is the key of
# ca.crt. It exists only in this pipe.
ca_key_opens() {
  local key cert
  VM_SSH_TIMEOUT=60 vm_ssh sudo test -s /var/lib/dciab/work/state/pki/ca.key.age \
    || { echo "no ca.key.age on the appliance: seed-pki didn't make one (its output is above)"; return 1; }
  key="$(VM_SSH_TIMEOUT=60 vm_ssh sudo cat /var/lib/dciab/work/state/pki/ca.key.age | "$LAB_DIR/age" -d -i "$LAB_DIR/age2.key" | openssl pkey -pubout)" \
    || { echo "can't open ca.key.age with the second recipient's identity"; return 1; }
  cert="$(VM_SSH_TIMEOUT=60 vm_ssh sudo openssl x509 -in /var/lib/dciab/work/state/pki/ca.crt -noout -pubkey)" \
    || { echo "can't read ca.crt's public key"; return 1; }
  [[ -n "$key" && "$key" == "$cert" ]] && echo "ca.key.age opens with the second recipient's identity and matches ca.crt"
}

# #81: the config didn't change, so dciab-bootstrap-setup left the node connection up as it was.
# Activating it again would drop the DNS service IPs dciab services added beside NetworkManager.
network_left_alone() {
  on <<'EOF'
set -euo pipefail
j="$(sudo journalctl -b -u dciab-bootstrap-setup --no-pager)"
grep 'dciab-bootstrap-setup: .* on ' <<<"$j"
grep -q "unchanged, connection dciab-node left up" <<<"$j"
if grep -q "dciab-node-new" <<<"$j"; then
  echo "setup staged dciab-node-new: it activated the connection again"; exit 1
fi
EOF
}

# --- reboot -------------------------------------------------------------------------------------

api_reboot() {
  local before after
  before="$(boot_id)" || { echo "can't read the boot ID before the reboot"; return 1; }
  [[ -n "$before" ]] || { echo "the boot ID before the reboot reads empty"; return 1; }
  task "$(pve POST "$Q/$VMID/status/reboot" --data-urlencode timeout=300)" 600
  wait_ssh 900 || return 1
  after="$(boot_id)"
  [[ -n "$after" && "$after" != "$before" ]] || { echo "the boot ID didn't change"; return 1; }
  echo "rebooted: boot $before -> $after"
}

reboot_vm() {
  load; installed; net_init; api_init
  check reboot-through-the-api api_reboot
  check secure-boot-after-reboot secure_boot
  # Task 0009: the stick was in, so the site was copied again; the state didn't change.
  check site-copied-again on <<'EOF'
set -euo pipefail
# The whole unit's journal for this boot: validate's report comes after the copy's line.
j="$(sudo journalctl -b -u dciab-bootstrap-setup --no-pager)"; echo "$j" | grep 'dciab-bootstrap-setup:'
grep -q "copied dciab.yaml and secrets/" <<<"$j"
EOF
  check network-left-alone-after-reboot network_left_alone
  check state-recorded-after state_record after
  check site-link-moved site_link_moved
  check state-unchanged same_state before after
  check seed-pki-unchanged on "$W/dciab-$VERSION/dciab" "$SITE" <<'EOF'
set -euo pipefail
rc=0; out="$(sudo "$1" seed "$2" --until pki 2>&1)" || rc=$?; echo "$out"
(( rc == 0 )) || { echo "dciab seed exited $rc"; exit 1; }
grep -q "pki: unchanged" <<<"$out"
EOF
  check seed-guard on "$W/dciab-$VERSION/dciab" "$SITE" <<'EOF'
set -uo pipefail
s=/var/lib/dciab/work/state/pki
before="$(sudo sha256sum "$s/ca.crt")"
sudo mv "$s/ca.key.age" /var/tmp/dciab-ca.key.age
out="$(sudo "$1" seed "$2" --until pki 2>&1)"; rc=$?; echo "$out"
sudo mv /var/tmp/dciab-ca.key.age "$s/ca.key.age"
after="$(sudo sha256sum "$s/ca.crt")"
(( rc != 0 )) && grep -q -- "--force-new-ca" <<<"$out" && [[ "$before" == "$after" ]] || exit 1
out="$(sudo "$1" seed "$2" --until pki 2>&1)"; echo "$out"
grep -q "pki: unchanged" <<<"$out"
EOF
  check state-recorded-after-seed state_record after-seed
  check state-unchanged-after-seed same_state before after-seed
  # Task 0014 part B: the pod, its addresses and ports came back by themselves.
  services_checks after-reboot
  # #81: NetworkManager drops the addresses it didn't configure; a pod restart puts them back.
  # shellcheck disable=SC2086  # DNS_IPS is a list
  check nm-reapply-then-restart on "$MAC" $DNS_IPS <<'EOF'
set -euo pipefail
mac="$1"; shift
nic="$(ip -o link | awk -F': ' -v m="${mac,,}" 'tolower($0) ~ m {print $2; exit}')"
sudo nmcli device reapply "$nic"; sleep 3
echo "after reapply:"; ip -br addr show dev "$nic"
sudo systemctl restart dciab-services.service
for i in $(seq 1 30); do
  all=1; for a in "$@"; do ip -4 -o addr show dev "$nic" | grep -q " $a/" || all=0; done
  (( all )) && break; sleep 2
done
echo "after the restart:"; ip -br addr show dev "$nic"
(( all ))
EOF
  # shellcheck disable=SC2086  # DNS_IPS is a list
  check after-restart-dns env PYTHONPATH="$ROOT/lib" python3 -c '
import sys, time
from dciab_services import probe
boot, domain, ips = sys.argv[1], sys.argv[2].rstrip("."), sys.argv[3:]
deadline = time.monotonic() + 60
while True:
    got = {ip: probe.dns(ip, f"registry.{domain}", "A") for ip in ips}
    if all(g == [boot] for g in got.values()) or time.monotonic() > deadline:
        break
    time.sleep(3)
print(got)
sys.exit(0 if all(g == [boot] for g in got.values()) else 1)' "$IP" "$DOMAIN" $DNS_IPS
  finish
}

# --- unplug -------------------------------------------------------------------------------------

unplug() {
  load; installed; net_init; api_init
  lab_log "shut down VM $VMID, detach the stick (scsi1), boot"
  if ! ( task "$(pve POST "$Q/$VMID/status/shutdown" --data-urlencode timeout=300)" 600 ); then
    record shutdown fail "VM $VMID didn't shut down through the API"; finish
  fi
  pve PUT "$Q/$VMID/config" --data-urlencode delete=scsi1 >/dev/null
  task "$(pve POST "$Q/$VMID/status/start")" 120
  if wait_ssh 900; then record boot-without-the-stick pass "SSH to $IP"; else record boot-without-the-stick fail "no SSH to $IP"; finish; fi
  check no-stick on <<'EOF'
set -euo pipefail
lsblk -o NAME,SIZE,SERIAL,LABEL
! sudo blkid -L DCIAB
EOF
  check setup-used-the-copy on <<'EOF'
set -euo pipefail
j="$(sudo journalctl -b -u dciab-bootstrap-setup --no-pager)"; echo "$j" | grep 'dciab-bootstrap-setup:'
grep -q "using the copy in /var/lib/dciab/site" <<<"$j"
EOF
  check network-left-alone-without-stick network_left_alone
  check address-without-the-stick on "$MAC" "$IP" <<'EOF'
set -euo pipefail
nic="$(ip -o link | awk -F': ' -v m="${1,,}" 'tolower($0) ~ m {print $2; exit}')"
ip -br addr show dev "$nic"; ip -4 -o addr show dev "$nic" | grep -q " $2/"
EOF
  check secure-boot-without-the-stick secure_boot
  services_checks without-stick
  # Task 0014 step 11: --down takes away what the services added, and nothing else.
  # shellcheck disable=SC2086  # DNS_IPS is a list
  check services-down on "$W/dciab-$VERSION/dciab" "$SITE" "$W" "$MAC" $DNS_IPS <<'EOF'
set -euo pipefail
dciab="$1" site="$2" w="$3" mac="$4"; shift 4
sudo "$dciab" services "$site" --down --state "$w/state"
# Units left anywhere, enablement links in *.wants/ included.
left="$(sudo find /etc/containers/systemd /etc/systemd/system -name 'dciab-services*' 2>/dev/null)"
[[ -z "$left" ]] || { echo "units left: $left"; exit 1; }
for u in dciab-services.service dciab-services-addresses.service; do
  ! systemctl is-active --quiet "$u" || { echo "$u still runs"; exit 1; }
done
nic="$(ip -o link | awk -F': ' -v m="${mac,,}" 'tolower($0) ~ m {print $2; exit}')"
ip -br addr show dev "$nic"
for a in "$@"; do ! ip -4 -o addr show dev "$nic" | grep -q " $a/" || { echo "$a still on $nic"; exit 1; }; done
rt="$(sudo firewall-cmd --list-ports)"; perm="$(sudo firewall-cmd --permanent --list-ports)"
echo "runtime: $rt"; echo "permanent: $perm"
for p in 53/udp 53/tcp 80/tcp 123/udp; do
  ! grep -qw -- "$p" <<<"$rt $perm" || { echo "$p still open"; exit 1; }
done
echo "the services' units, addresses and ports are gone"
EOF
  finish
}

# --- report -------------------------------------------------------------------------------------

report() {
  load
  [[ -s "$CHECKS" ]] || { echo '[]' > "$LAB_DIR/report.json"; lab_die "no checks were recorded"; }
  python3 - "$CHECKS" "$LAB_DIR" "$VERSION" <<'PY'
import json, os, sys
checks = [json.loads(l) for l in open(sys.argv[1]) if l.strip()]
lab = sys.argv[2]
def text(name):
    p = os.path.join(lab, name)
    return open(p).read() if os.path.exists(p) else None
env = {}
if os.path.exists(os.path.join(lab, "env")):
    for line in open(os.path.join(lab, "env")):
        k, _, v = line.strip().partition("=")
        env[k] = v
failed = [c for c in checks if c["status"] != "pass"]
# A run that stopped early (a failed phase records no check of its own) isn't a pass: the last
# check of the last phase must be there.
if not any(c["name"] == "services-down" for c in checks):
    failed.append({"name": "run-incomplete", "step": "-", "status": "fail"})
report = {
    "workflow": "lab-appliance-boot",
    "run": f"{os.environ.get('GITHUB_SERVER_URL', '')}/{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}",
    "commit": os.environ.get("GITHUB_SHA", ""),
    "version": sys.argv[3],
    "vmid": env.get("VMID"), "installSeconds": env.get("INSTALL_SECONDS"), "menuKeys": env.get("MENU_KEYS"),
    "secureBootVars": (text("vars-print.txt") or "").splitlines(),
    "result": "pass" if not failed else "fail",
    "failed": [c["name"] for c in failed],
    "checks": checks,
}
json.dump(report, open(os.path.join(lab, "report.json"), "w"), indent=2)
summary = os.environ.get("GITHUB_STEP_SUMMARY")
lines = [f"## Appliance on a Secure Boot VM: {report['result']}", "", "| Step | Check | Result |", "| --- | --- | --- |"]
lines += [f"| {c['step']} | {c['name']} | {c['status']} |" for c in checks]
if summary:
    open(summary, "a").write("\n".join(lines) + "\n")
print("\n".join(lines))
sys.exit(1 if failed else 0)
PY
}

# --- down ---------------------------------------------------------------------------------------

down() {
  local rc=0 left vols
  load
  if [[ -z "${APPLIANCE_TOKEN_ID:-}" ]]; then
    # No token: the run stopped before anything (up needs it), so nothing of it is on Proxmox and
    # there's nothing to sweep with. The credentials check has already said what's missing.
    echo "::notice::down: no appliance token, so nothing was made on Proxmox; cleaning the runner only"
  elif ( api_init && sweep ); then :; else echo "down: couldn't delete every VM or upload (above)" >&2; rc=1; fi
  # Nothing of this run's left on Proxmox, from the node's own lists.
  if [[ -z "${APPLIANCE_TOKEN_ID:-}" ]]; then :
  elif ( api_init
       left="$(lab_retry_once pve_vms_named "$PREFIX-" "$PVE_NODE")" || lab_die "can't list the VMs on $PVE_NODE"
       [[ -z "$left" ]] || lab_die "VMs left: $left"
       vols="$(lab_retry_once pve GET "/nodes/$PVE_NODE/storage/$IMPORT/content?content=import")" || lab_die "can't list $IMPORT"
       left="$(jq -r --arg p "$IMPORT:import/$PREFIX-" '.[].volid | select(startswith($p))' <<<"$vols")"
       [[ -z "$left" ]] || lab_die "uploads left: $left"
       echo "no $PREFIX-* VM or upload left on $PVE_NODE" ); then :; else rc=1; fi
  # The runner: the USB build container and any loop device on a stick image (a cancelled stick
  # step; the image may be deleted already), the builds, the image.
  sudo podman rm -f "$(stick_container)" >/dev/null 2>&1 || true
  for l in $(sudo losetup -l -n -O NAME,BACK-FILE | awk -v f="$ROOT/images/usb/output/dciab-usb-" 'index($0, f) {print $1}'); do
    sudo losetup -d "$l" || rc=1
  done
  sudo podman rmi -f "localhost/dciab-bootstrap:$VERSION" >/dev/null 2>&1 || true
  sudo podman image prune -f >/dev/null 2>&1 || true
  sudo rm -rf "$ROOT/images/bootstrap-bootc/build" "$ROOT/images/bootstrap-bootc/output" \
    "$ROOT/images/usb/build" "$ROOT/images/usb/output"
  # The identities and the admin key, but the report (uploaded before this step).
  sudo find "$LAB_DIR" -mindepth 1 -maxdepth 1 ! -name report.json -exec rm -rf {} + || rc=1
  return "$rc"
}

case "$STEP" in
  archive) archive ;; site) site ;; stick) stick ;; stick-fill) stick_fill ;; vars) vars ;;
  up) up ;; checks) checks ;; reboot) reboot_vm ;; unplug) unplug ;; report) report ;; down) down ;;
  *) sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2; exit 2 ;;
esac
