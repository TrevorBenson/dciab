#!/usr/bin/env bash
# Publish a node image as a Proxmox template, and test a clone of it. Through the API only.
#
#   hack/lab/template.sh dciab DISK.qcow2           the product's step: lay DISK out as an archive payload
#                                                   (build/archive.py nodes --local-disk), write a lab site
#                                                   config, run `dciab templates` twice (the second must keep it)
#   hack/lab/template.sh dciab --pinned             the same from the disk bundle.lock pins, pulled and checked
#                                                   as the archive build does (build/archive.py nodes --require-built)
#   hack/lab/template.sh publish DISK.qcow2 NAME    by hand: upload, create the VM, make it a template
#   hack/lab/template.sh test NAME                  clone, grow, boot, check, reboot, delete; on a failure, print
#                                                   the clone's cloud-init state before it is deleted
#   hack/lab/template.sh delete NAME                delete a template (by name)
#   hack/lab/template.sh replace                    #291: dciab templates --replace with the template tokens at
#                                                   vmid.templateReplace's fixture, from TEMPLATE_PAYLOAD (kept by
#                                                   dciab when set): the exact token must stop; with REPLACE_TEST=1
#                                                   the replace token must replace vmid.templateReplaceTest's fixture
#   hack/lab/template.sh replace-cleanup            put right what a cancelled replace run made at those VMIDs
#
# Environment: PVE_* (hack/lab/pve.sh: the publisher token, which `dciab` gets as the site's
# templateImport token), CAPMOX_TOKEN_ID (the site's CAPMOX token ID; dciab templates never
# uses it), LAB_NETWORK (hack/lab/pve.sh lab_get). `publish` needs the storage `import_storage` to allow
# the content type "import" (see hack/lab/README.md); `dciab templates` adds it to `local` itself.
# `dciab` prints the template's name and `publish` its VMID on the last line; `test` fails
# on any check.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck disable=SC1091
. "$HERE/pve.sh"
pve_init
PVE_NODE="$(lab_get proxmox.node)"; export PVE_NODE
STORAGE="$(lab_get proxmox.storage)"; IMPORT="$(lab_get proxmox.import_storage)"; BRIDGE="$(lab_get proxmox.bridge)"
Q="/nodes/$PVE_NODE/qemu"

drop_import() { pve DELETE "/nodes/$PVE_NODE/storage/$IMPORT/content/$IMPORT:import/$IMPORT_FILE" >/dev/null 2>&1 || true; }
# On a failed test, show why before the clone goes: the full cloud-init status, the failing modules
# and their log lines. Over SSH when it answers, else through the guest agent (as CAPMOX reads it).
# Never fails: the diagnosis is best effort, and cleanup must still run.
# The output goes to public Actions logs. That is safe only because this test's user-data holds
# nothing secret (ciuser, a throwaway public key, network): don't reuse this for CAPMOX nodes,
# whose cloud-init output carries kubeadm join tokens.
diagnose_test_vm() {
  echo "::group::diagnosis of test VM $TEST_VM" >&2
  # The commands run on the VM, so nothing expands here.
  # shellcheck disable=SC2016
  if [[ -n "${IP:-}" && -f "${KEY:-/nonexistent}" ]] && vm_ssh true 2>/dev/null; then
    VM_SSH_TIMEOUT=120 vm_ssh 'set +e
      echo "--- cloud-init status --long"; cloud-init status --long
      echo "--- /run/cloud-init/result.json"; sudo cat /run/cloud-init/result.json
      echo "--- /run/cloud-init/status.json"; sudo cat /run/cloud-init/status.json
      echo "--- cloud-init analyze show (tail)"; sudo cloud-init analyze show | tail -40
      echo "--- cloud-init.log: warnings, errors, tracebacks"; sudo grep -n -A12 -E "WARNING|ERROR|Traceback" /var/log/cloud-init.log | tail -150
      echo "--- cloud-init-output.log (tail)"; sudo tail -60 /var/log/cloud-init-output.log
      echo "--- journal: cloud-init units"; sudo journalctl -b --no-pager -u cloud-init-main -u cloud-init-local -u cloud-init -u cloud-init-network -u cloud-config -u cloud-final | tail -80
      echo "--- failed units"; systemctl --failed --no-pager' >&2 || true
  else
    echo "no SSH to the test VM; asking its guest agent" >&2
    if pve POST "$Q/$TEST_VM/agent/ping" >/dev/null 2>&1; then
      (agent_exec "$TEST_VM" cloud-init status --long) >&2 || true
    else
      echo "no guest agent either: the clone likely never booted far enough (see its console)" >&2
    fi
  fi
  echo "::endgroup::" >&2
}

drop_test_vm() {
  local rc=$?
  [[ -n "${TEST_VM:-}" ]] || return 0
  # Not when cancelled (SIGINT 130, SIGTERM 143): the runner's grace period is for cleanup.
  # Any other failure gets the diagnosis, ssh's 255 and a SIGKILLed child's 137 included.
  (( rc == 0 || rc == 130 || rc == 143 )) || diagnose_test_vm || true
  pve POST "$Q/$TEST_VM/status/stop" >/dev/null 2>&1 || true; sleep 3
  pve DELETE "$Q/$TEST_VM?purge=1&destroy-unreferenced-disks=1" >/dev/null 2>&1 || true
  rm -rf "${WORK:-/nonexistent}"
}

task() { pve_wait "$(tr -d '"' <<<"$1")" "${2:-1800}"; }

publish() {
  local disk="${1:?disk}" name="${2:?name}" vmid
  [[ -f "$disk" ]] || lab_die "no such file: $disk"
  local existing
  existing="$(pve_vmid_by_name "$name" "$PVE_NODE")" || lab_die "can't tell whether $name exists"
  [[ -z "$existing" ]] || lab_die "a VM or template called $name already exists"
  pve GET "/storage/$IMPORT" | jq -e '.content | split(",") | index("import")' >/dev/null \
    || lab_die "storage '$IMPORT' does not allow the content type 'import'. One-time fix, as a Proxmox admin: pvesm set $IMPORT --content <current list>,import"
  vmid="$(pve_free_vmid "$(lab_get vmid.template.first)" "$(lab_get vmid.template.last)" "$(lab_get vmid.templateReplace)" "$(lab_get vmid.templateReplaceTest)")"
  IMPORT_FILE="$name.qcow2"; file="$IMPORT_FILE"
  lab_log "upload $disk as $IMPORT:import/$file"
  # The disk goes up in this one call: give it 30 minutes, not pve's 2.
  task "$(PVE_MAX_TIME=1800 pve POST "/nodes/$PVE_NODE/storage/$IMPORT/upload" -F content=import -F "filename=@$disk;filename=$file")"
  trap drop_import EXIT
  lab_log "create VM $vmid ($name), import the disk into $STORAGE"
  task "$(pve POST "$Q" \
    --data-urlencode "vmid=$vmid" --data-urlencode "name=$name" --data-urlencode "ostype=l26" \
    --data-urlencode "cpu=x86-64-v3" --data-urlencode "cores=2" --data-urlencode "memory=4096" \
    --data-urlencode "bios=seabios" --data-urlencode "scsihw=virtio-scsi-single" \
    --data-urlencode "agent=enabled=1" --data-urlencode "net0=virtio,bridge=$BRIDGE" \
    --data-urlencode "serial0=socket" --data-urlencode "vga=serial0" --data-urlencode "tags=dciab-ci" \
    --data-urlencode "scsi0=$STORAGE:0,import-from=$IMPORT:import/$file,discard=on,ssd=1" \
    --data-urlencode "boot=order=scsi0")" 3600
  # No cloud-init drive: CAPMOX attaches its own, and a second NoCloud source wins over it.
  pve GET "$Q/$vmid/config" | jq -e 'has("ide2") | not' >/dev/null || lab_die "template $vmid has an ide2 drive"
  lab_log "convert $vmid to a template"
  pve POST "$Q/$vmid/template" >/dev/null
  echo "$vmid"
}

# The product's step on the lab: dciab templates from a payload holding DISK, as a site whose
# Proxmox VE already runs (templateImport: the publisher token). Run twice: the second must keep it.
# find_disk_template SHA256: the VMID in CI's template range on $PVE_NODE whose description holds
# this disk's sha256 (what dciab templates writes), lowest first; "VMID template" (1 or 0), or nothing.
# Never vmid.templateReplace or vmid.templateReplaceTest: those are the --replace test's fixtures.
find_disk_template() {
  local sha="$1" id conf
  for id in $(pve GET "/cluster/resources?type=vm" | jq -r --arg node "$PVE_NODE" \
      --argjson first "$(lab_get vmid.template.first)" --argjson last "$(lab_get vmid.template.last)" \
      --argjson kept "[$(lab_get vmid.templateReplace), $(lab_get vmid.templateReplaceTest)]" \
      '[.[] | select(.node == $node and .vmid >= $first and .vmid <= $last and ((.vmid | IN($kept[])) | not)) | .vmid] | sort | .[]'); do
    conf="$(pve GET "$Q/$id/config" 2>/dev/null)" || continue
    if jq -e --arg line "sha256: $sha" '(.description // "") | split("\n") | map(gsub("^\\s+|\\s+$"; "")) | index($line)' \
        >/dev/null <<<"$conf"; then
      echo "$id $(jq -r '.template // 0' <<<"$conf")"; return 0
    fi
  done
}

# Globals, not locals: the EXIT trap below runs after dciab_publish has returned.
PUB_WORK=""; PUB_VMID=""; PUB_REUSED=0; PUB_DONE=0
# On any failure after the VMID is chosen: remove what this run made there (the lab range is CI's
# own), never a template that was already there for this disk.
dciab_publish_cleanup() {
  [[ -n "$PUB_WORK" ]] && sudo rm -rf "$PUB_WORK"
  [[ "$PUB_DONE" == 1 || "$PUB_REUSED" == 1 || -z "$PUB_VMID" ]] && return 0
  pve GET "$Q/$PUB_VMID/config" >/dev/null 2>&1 || return 0
  lab_log "deleting VM $PUB_VMID, left by the failed run" >&2
  ( task "$(pve DELETE "$Q/$PUB_VMID?purge=1&destroy-unreferenced-disks=1")" ) || true
}

dciab_publish() {
  local disk="${1:?disk, or --pinned}" cfg name sha found root payload
  [[ "$disk" == --pinned || -f "$disk" ]] || lab_die "no such file: $disk"
  root="$(cd "$HERE/../.." && pwd)"
  PUB_WORK="$(mktemp -d)"; local work="$PUB_WORK"; mkdir -p "$work/site"
  trap dciab_publish_cleanup EXIT
  # TEMPLATE_PAYLOAD keeps the payload for a later step of the job (replace_test); the job's
  # $RUNNER_TEMP goes with the job. Else it goes with the work folder.
  payload="${TEMPLATE_PAYLOAD:-$work/payload}"
  [[ -z "${TEMPLATE_PAYLOAD:-}" ]] || sudo rm -rf "${TEMPLATE_PAYLOAD:?}"   # root may have written in it
  if [[ "$disk" == --pinned ]]; then
    # The published disk, as the full archive build takes it: pulled by digest and checked against
    # bundle.lock's sha256. The packages are public, so oras pulls anonymously, from an empty
    # config of its own: a saved GHCR login holds an expired token, refused even for a public
    # package (#299).
    mkdir -p "$work/docker"; echo '{}' > "$work/docker/config.json"
    DOCKER_CONFIG="$work/docker" python3 "$root/build/archive.py" nodes --out "$payload" --require-built >&2
  else
    python3 "$root/build/archive.py" nodes --out "$payload" --local-disk "proxmox=$disk" >&2
  fi
  sha="$(payload_sha "$payload")"
  name="dciab-node-${sha:0:12}"
  # The same disk as an earlier run: its template's VMID, so dciab templates keeps it (or finishes
  # it) instead of a second template with the same name at a new VMID.
  found="$(find_disk_template "$sha")"
  if [[ -n "$found" ]]; then
    PUB_VMID="${found% *}"
    [[ "${found#* }" == 1 ]] && PUB_REUSED=1
    lab_log "VM $PUB_VMID already holds this disk ($name): using it" >&2
  else
    PUB_VMID="$(pve_free_vmid "$(lab_get vmid.template.first)" "$(lab_get vmid.template.last)" "$(lab_get vmid.templateReplace)" "$(lab_get vmid.templateReplaceTest)")"
  fi
  local vmid="$PUB_VMID"
  ssh-keygen -q -t ed25519 -N '' -f "$work/admin-key" >/dev/null
  cfg="$work/site/dciab.yaml"
  # The lab's site config (hack/lab/site_config.py, shared with mgmt.sh), with the publisher
  # token as the site's templateImport token.
  lab_site_config templates "$vmid" "$work/admin-key.pub" > "$cfg"
  # The tokens reach root's dciab through the environment, never on a command line.
  export DCIAB_PVE_TOKEN="${CAPMOX_TOKEN_SECRET:-}" DCIAB_TEMPLATE_TOKEN="$PVE_TOKEN_SECRET"
  # shellcheck disable=SC2054  # sudo's --preserve-env takes a comma-separated list
  local run=(sudo --preserve-env=DCIAB_PVE_TOKEN,DCIAB_TEMPLATE_TOKEN "$root/dciab" templates "$cfg"
             --state "$work/state" --payload "$payload")
  # Any failure from here on exits through dciab_publish_cleanup (the EXIT trap).
  "${run[@]}" >&2 || lab_die "dciab templates failed"
  lab_log "dciab templates again: the template must be kept" >&2
  local again
  again="$("${run[@]}" 2>&1)" || { echo "$again" >&2; lab_die "the second dciab templates failed"; }
  echo "$again" >&2
  grep -q "template $vmid on $PVE_NODE: kept" <<<"$again" || lab_die "the second dciab templates didn't keep template $vmid"
  # The node's own config, not /cluster/resources (it lags, and names needn't be unique).
  pve GET "$Q/$vmid/config" | jq -e --arg n "$name" '.name == $n and (.template // 0) == 1' >/dev/null \
    || lab_die "VM $vmid isn't a template called $name"
  PUB_DONE=1
  echo "$name"
}

# payload_sha PAYLOAD: the Proxmox VE node disk's sha256, as the payload's nodes.yaml lists it.
payload_sha() {
  python3 -c 'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["disks"][0]["sha256"])' "$1/nodes/nodes.yaml"
}

# #291: dciab templates --replace against the real /access/permissions, with two tokens made to
# docs/PROXMOX.md's template grants for vmid.templateReplace (one user, dciab-template@pve):
# TEMPLATE_EXACT_TOKEN_* has exactly those grants, TEMPLATE_REPLACE_TOKEN_* has DCiaBTemplateVM on
# /vms, propagated, as well. From the payload the publish step kept (TEMPLATE_PAYLOAD).
#
# Two VMIDs each hold a persistent fixture: a node template named FIXTURE_NAME whose description
# says it is another node disk's (FIXTURE_NOTE), as a new archive's disk finds an old template.
# Proxmox VE drops a VM's own ACLs when it destroys the VM, so the exact token's fixture
# (vmid.templateReplace) is never deleted, and its /vms/<vmid> grant survives every run. The
# replace token's (vmid.templateReplaceTest) is replaced by replace-test runs: that token's
# grant is on /vms, propagated, which no VM's deletion takes. Every run:
#   1. stop unless that VMID is empty or holds the fixture (nothing else there is touched);
#   2. the exact token holds exactly template_grants (token_exact.py --template);
#   3. no fixture yet: publish the template there with the exact token, and make it the fixture;
#   4. --replace with the exact token must stop before deleting anything (can_recreate), the
#      fixture unchanged.
# With REPLACE_TEST=1 (lab-template.yml's replace-test input) also, at vmid.templateReplaceTest:
#   5. stop unless that VMID is empty or holds the fixture; no fixture yet: publish one there with
#      the replace token; then --replace with the replace token deletes it and publishes a new
#      template there, which becomes the fixture again. Nothing to re-grant afterwards.
FIXTURE_NAME=dciab-replace-fixture
FIXTURE_NOTE="the --replace test's fixture (hack/lab/template.sh replace, #291), marked as another node disk's"
replace_test() {
  local vmid payload sha work cfg out before after rc state
  : "${TEMPLATE_EXACT_TOKEN_ID:?}" "${TEMPLATE_EXACT_TOKEN_SECRET:?}"
  [[ "${REPLACE_TEST:-}" != 1 ]] || : "${TEMPLATE_REPLACE_TOKEN_ID:?}" "${TEMPLATE_REPLACE_TOKEN_SECRET:?}"
  if [[ "${GITHUB_ACTIONS:-}" == true ]]; then
    echo "::add-mask::$TEMPLATE_EXACT_TOKEN_SECRET"
    [[ -z "${TEMPLATE_REPLACE_TOKEN_SECRET:-}" ]] || echo "::add-mask::$TEMPLATE_REPLACE_TOKEN_SECRET"
  fi
  vmid="$(lab_get vmid.templateReplace)"
  payload="${TEMPLATE_PAYLOAD:?set TEMPLATE_PAYLOAD to the payload the publish step kept}"
  [[ -s "$payload/nodes/nodes.yaml" ]] || lab_die "no payload at $payload: the publish step makes it"
  sha="$(payload_sha "$payload")"

  lab_log "1. VM $vmid is empty or the --replace test's fixture"
  state="$(replace_vm_state "$vmid" "$sha")" || lab_die "can't tell what VM $vmid is (above)"
  case "$state" in
    absent|fixture) echo "VM $vmid: $state" ;;
    made) make_fixture "$vmid"; state=fixture ;;   # this test's, from a run that stopped before it was marked
    *) lab_die "VM $vmid is $state, not the --replace test's fixture ($FIXTURE_NAME): nothing was touched. vmid.templateReplace is the test's alone; delete that VM by hand if it may go" ;;
  esac
  REPLACE_WORK="$(mktemp -d)"; work="$REPLACE_WORK"
  trap replace_finish EXIT
  ssh-keygen -q -t ed25519 -N '' -f "$work/admin-key" >/dev/null

  lab_log "2. the exact token ($TEMPLATE_EXACT_TOKEN_ID) holds exactly docs/PROXMOX.md's template grants for $vmid"
  cfg="$work/exact.yaml"
  ( PVE_TOKEN_ID="$TEMPLATE_EXACT_TOKEN_ID"; lab_site_config templates "$vmid" "$work/admin-key.pub" ) > "$cfg" \
    || lab_die "can't write the exact token's site config"
  exact_token_tree > "$work/exact-perms.json" \
    || lab_die "can't read $TEMPLATE_EXACT_TOKEN_ID's own permissions (GET /access/permissions)"
  if ! out="$(python3 "$HERE/token_exact.py" "$work/exact-perms.json" "$cfg" "$TEMPLATE_EXACT_TOKEN_ID" --template 2>&1)"; then
    echo "$out" >&2
    if grep -q "missing on /vms/$vmid" <<<"$out"; then
      lab_die "$TEMPLATE_EXACT_TOKEN_ID has nothing on /vms/$vmid: Proxmox VE drops a VM's ACLs when it deletes the VM (this test never deletes it; a person or a replace-test run from before vmid.templateReplaceTest did). Set them again, as root on $PVE_NODE: $(regrant_line "$vmid") (hack/lab/README.md)"
    fi
    lab_die "$TEMPLATE_EXACT_TOKEN_ID doesn't hold exactly docs/PROXMOX.md's template grants (above)"
  fi
  echo "$out"

  if [[ "$state" == absent ]]; then
    lab_log "3. no fixture yet: publish the template at $vmid with the exact token, then make it the fixture"
    out="$(run_templates "$cfg" "$TEMPLATE_EXACT_TOKEN_SECRET")" || { echo "$out" >&2; lab_die "dciab templates with the exact token failed"; }
    echo "$out"
    grep -qx "template $vmid on $PVE_NODE: published" <<<"$out" || lab_die "dciab templates didn't publish template $vmid"
    template_holds "$vmid" "$sha" || lab_die "VM $vmid isn't a template holding this disk (sha256 $sha)"
    make_fixture "$vmid"
  else
    lab_log "3. the fixture is there: nothing to publish"
  fi

  lab_log "4. --replace with the exact token must stop before deleting the fixture"
  before="$(pve GET "$Q/$vmid/config")" || lab_die "can't read VM $vmid's config"
  rc=0; out="$(run_templates "$cfg" "$TEMPLATE_EXACT_TOKEN_SECRET" --replace)" || rc=$?
  echo "$out"
  (( rc != 0 )) || lab_die "--replace with the exact token succeeded: it should have stopped before deleting VM $vmid"
  if ! { grep -q "couldn't create the new template there afterwards" <<<"$out" && grep -q "Nothing was changed" <<<"$out"; }; then
    lab_die "--replace with the exact token failed, but not with can_recreate's refusal (above)"
  fi
  after="$(pve GET "$Q/$vmid/config")" || lab_die "VM $vmid is gone: --replace with the exact token deleted it"
  [[ "$(jq -r .digest <<<"$after")" == "$(jq -r .digest <<<"$before")" ]] \
    || lab_die "VM $vmid changed although --replace with the exact token stopped"
  echo "the exact token stopped before deleting: VM $vmid unchanged (digest $(jq -r .digest <<<"$after"))"

  [[ "${REPLACE_TEST:-}" == 1 ]] || { echo "replace-test is off: the replace token's --replace isn't run"; return 0; }
  replace_with_replace_token "$(lab_get vmid.templateReplaceTest)" "$sha" "$work"
}

# replace_with_replace_token VMID SHA256 WORK: step 5, at VMID (vmid.templateReplaceTest).
replace_with_replace_token() {
  local vmid="$1" sha="$2" work="$3" cfg out state
  lab_log "5. --replace with the replace token ($TEMPLATE_REPLACE_TOKEN_ID) replaces the fixture at $vmid"
  state="$(replace_vm_state "$vmid" "$sha")" || lab_die "can't tell what VM $vmid is (above)"
  case "$state" in
    absent|fixture) echo "VM $vmid: $state" ;;
    made) make_fixture "$vmid"; state=fixture ;;
    *) lab_die "VM $vmid is $state, not the --replace test's fixture ($FIXTURE_NAME): nothing was touched. vmid.templateReplaceTest is the test's alone; delete that VM by hand if it may go" ;;
  esac
  cfg="$work/replace.yaml"
  ( PVE_TOKEN_ID="$TEMPLATE_REPLACE_TOKEN_ID"; lab_site_config templates "$vmid" "$work/admin-key.pub" ) > "$cfg" \
    || lab_die "can't write the replace token's site config"
  if [[ "$state" == absent ]]; then
    out="$(run_templates "$cfg" "$TEMPLATE_REPLACE_TOKEN_SECRET")" || { echo "$out" >&2; lab_die "dciab templates with the replace token failed"; }
    echo "$out"
    grep -qx "template $vmid on $PVE_NODE: published" <<<"$out" || lab_die "dciab templates didn't publish template $vmid"
    template_holds "$vmid" "$sha" || lab_die "VM $vmid isn't a template holding this disk (sha256 $sha)"
    make_fixture "$vmid"
  fi
  out="$(run_templates "$cfg" "$TEMPLATE_REPLACE_TOKEN_SECRET" --replace)" || { echo "$out" >&2; lab_die "--replace with the replace token failed"; }
  echo "$out"
  if ! { grep -q -- "--replace: deleting VM $vmid" <<<"$out" && grep -qx "template $vmid on $PVE_NODE: published" <<<"$out"; }; then
    lab_die "--replace with the replace token didn't delete and publish template $vmid"
  fi
  template_holds "$vmid" "$sha" || lab_die "VM $vmid isn't a template holding this disk (sha256 $sha) after --replace"
  echo "--replace: VM $vmid is a new template holding sha256 $sha"
  make_fixture "$vmid"
}

# regrant_line VMID: the pveum line that gives the template tokens their /vms/VMID grant back.
regrant_line() {
  # The cleanup step has no token IDs (no secrets there): the README's names, then.
  local exact="${TEMPLATE_EXACT_TOKEN_ID:-dciab-template@pve!exact}" tokens
  tokens="$exact,${TEMPLATE_REPLACE_TOKEN_ID:-${exact%%!*}!replace}"
  echo "pveum acl modify /vms/$1 --users ${exact%%!*} --tokens '$tokens' --roles DCiaBTemplateVM --propagate 0"
}

# replace_vm_state VMID SHA256: what is at VMID on $PVE_NODE, from the node's own VM list (a list
# that can't be read fails, never reads as "absent"): absent; fixture (FIXTURE_NAME, FIXTURE_NOTE);
# made (a template dciab templates made from this payload's disk: only this test puts one there,
# find_disk_template never uses that VMID); half (such a VM, not a template); or what else it is.
replace_vm_state() {
  local vms conf
  vms="$(pve_vms "$PVE_NODE")" || return 1
  jq -e --argjson id "$1" 'any(.[]; (.vmid | tonumber) == $id)' >/dev/null <<<"$vms" || { echo absent; return 0; }
  conf="$(pve GET "$Q/$1/config")" || { echo "lab: can't read VM $1's config" >&2; return 1; }
  if jq -e --arg n "$FIXTURE_NAME" --arg note "$FIXTURE_NOTE" \
      '.name == $n and (.template // 0) == 1 and ((.description // "") | contains($note))' >/dev/null <<<"$conf"; then
    echo fixture
  elif jq -e --arg line "sha256: $2" '(.description // "") | split("\n") | map(gsub("^\\s+|\\s+$"; "")) | index($line)' >/dev/null <<<"$conf"; then
    if [[ "$(jq -r '.template // 0' <<<"$conf")" == 1 ]]; then echo made; else echo half; fi
  else
    jq -r '"\(.name // "a VM with no name") (template \(.template // 0))"' <<<"$conf"
  fi
}

# make_fixture VMID: the template there becomes the fixture: FIXTURE_NAME, and a description that
# dciab templates reads as another node disk's template (its sha256 line), as a new archive's disk
# finds an old one. The publisher token (VM.Config.Options on /vms).
make_fixture() {
  pve PUT "$Q/$1/config" --data-urlencode "name=$FIXTURE_NAME" \
    --data-urlencode "description=$(printf 'DCiaB node template (dciab templates). Do not edit.\nsha256: %064d\nfrom: %s' 0 "$FIXTURE_NOTE")" >/dev/null \
    || lab_die "can't make VM $1 the --replace test's fixture"
  echo "VM $1 is the --replace test's fixture ($FIXTURE_NAME)"
}

# run_templates CONFIG SECRET [--replace]: dciab templates as root with CONFIG (its templateImport
# token's secret through the environment, never a command line); its output on stdout.
run_templates() {
  local cfg="$1" secret="$2" root; shift 2
  root="$(cd "$HERE/../.." && pwd)"
  # shellcheck disable=SC2054  # sudo's --preserve-env takes a comma-separated list
  DCIAB_PVE_TOKEN="${CAPMOX_TOKEN_SECRET:-}" DCIAB_TEMPLATE_TOKEN="$secret" \
    sudo --preserve-env=DCIAB_PVE_TOKEN,DCIAB_TEMPLATE_TOKEN "$root/dciab" templates "$cfg" \
    --state "$REPLACE_WORK/state" --payload "$TEMPLATE_PAYLOAD" "$@" 2>&1
}

# template_holds VMID SHA256: VMID on $PVE_NODE is a template whose description holds SHA256.
template_holds() {
  pve GET "$Q/$1/config" | jq -e --arg line "sha256: $2" \
    '(.template // 0) == 1 and ((.description // "") | split("\n") | map(gsub("^\\s+|\\s+$"; "")) | index($line))' >/dev/null
}

# exact_token_tree: the exact template token's own effective permissions, the whole tree, read
# with that token (a subshell: pve_init's lab_die and the token stay in it; its ::add-mask:: line
# goes to stderr, outside the tree).
exact_token_tree() (
  # shellcheck disable=SC2034  # read by pve_init and pve (hack/lab/pve.sh)
  local PVE_TOKEN_ID="$TEMPLATE_EXACT_TOKEN_ID" PVE_TOKEN_SECRET="$TEMPLATE_EXACT_TOKEN_SECRET"
  pve_init >&2
  lab_retry_once pve GET /access/permissions
)

# What a run of this test made at either fixture's VMID, put right (the EXIT trap, and the job's
# "if: always()" step for a cancelled run): a template made from this payload's disk becomes the
# fixture; such a VM that isn't a template (dciab templates stopped part-way) is deleted. The
# fixture and an empty VMID are left as they are, and so is anything else, with a warning. Only
# VMs made from this payload's disk are touched: only this test puts one at those VMIDs. A VM
# list or config that can't be read fails, never reads as "nothing there"; the other VMID is
# still put right first.
REPLACE_WORK=""
replace_finish() {
  local rc=$? vmid sha state upid failed=0
  [[ -z "$REPLACE_WORK" ]] || sudo rm -rf "$REPLACE_WORK"
  REPLACE_WORK=""
  sha="$(payload_sha "${TEMPLATE_PAYLOAD:?}")" || { echo "lab: no payload: can't tell what this test made" >&2; exit 1; }
  for vmid in "$(lab_get vmid.templateReplace)" "$(lab_get vmid.templateReplaceTest)"; do
    state="$(replace_vm_state "$vmid" "$sha")" || { echo "lab: can't tell what VM $vmid is" >&2; failed=1; continue; }
    case "$state" in
      absent|fixture) echo "VM $vmid: $state" ;;
      made) ( make_fixture "$vmid" ) || failed=1 ;;
      half) lab_log "deleting VM $vmid (made part-way by this test)"
            if ! upid="$(pve DELETE "$Q/$vmid?purge=1&destroy-unreferenced-disks=1")" || ! ( task "$upid" 600 ); then
              echo "lab: couldn't delete VM $vmid" >&2; failed=1; continue
            fi
            # Only the exact token's grant is on the VM itself; the replace token's is on /vms.
            [[ "$vmid" != "$(lab_get vmid.templateReplace)" ]] \
              || echo "::warning::deleting VM $vmid dropped its ACLs: before the next lab run, as root on $PVE_NODE: $(regrant_line "$vmid")" ;;
      *) echo "::warning::VM $vmid is $state, not the --replace test's: left alone" ;;
    esac
  done
  (( failed == 0 )) || exit 1
  return "$rc"
}

# SSH to the clone with a throwaway key; the key never leaves the runner.
# VM_SSH_TIMEOUT=SECONDS bounds the whole session (ConnectTimeout covers only the connection).
vm_ssh() { ${VM_SSH_TIMEOUT:+timeout --kill-after=10 "$VM_SSH_TIMEOUT"} ssh -i "$KEY" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR \
  -o ConnectTimeout=5 -o BatchMode=yes "rocky@$IP" "$@"; }
wait_ssh() { for _ in $(seq 1 60); do vm_ssh true 2>/dev/null && return 0; sleep 5; done; lab_die "no SSH on $IP after 5 minutes"; }

# agent_exec VMID CMD...: the guest agent's guest-exec, as CAPMOX uses it; prints out-data.
agent_exec() {
  local vmid="$1" args=() pid st; shift
  for a in "$@"; do args+=(-d "command=$a"); done
  pid="$(pve POST "$Q/$vmid/agent/exec" "${args[@]}" | jq -r .pid)"
  for _ in $(seq 1 30); do
    st="$(pve GET "$Q/$vmid/agent/exec-status?pid=$pid")"
    [[ "$(jq -r .exited <<<"$st")" == 1 ]] && { jq -r '."out-data" // ""' <<<"$st"; return 0; }
    sleep 2
  done
  lab_die "guest-exec did not finish: $*"
}

test_template() {
  local name="${1:?template name}" tpl vmid pub
  tpl="$(pve_vmid_by_name "$name" "$PVE_NODE")" || lab_die "can't look up $name"
  [[ -n "$tpl" ]] || lab_die "no template called $name on $PVE_NODE"
  vmid="$(pve_free_vmid "$(lab_get vmid.test.first)" "$(lab_get vmid.test.last)")"
  IP="$(lab_get testVM.ip)"
  WORK="$(mktemp -d)"; KEY="$WORK/key"; ssh-keygen -q -t ed25519 -N '' -f "$KEY"
  pub="$(python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(open(sys.argv[1]).read().strip(), safe=""))' "$KEY.pub")"
  TEST_VM="$vmid"; trap drop_test_vm EXIT
  lab_log "clone $tpl to $vmid, 25G, with a cloud-init drive on the clone"
  task "$(pve POST "$Q/$tpl/clone" --data-urlencode "newid=$vmid" --data-urlencode "name=lab-test-$vmid" \
    --data-urlencode "full=1" --data-urlencode "storage=$STORAGE")"
  pve PUT "$Q/$vmid/resize" --data-urlencode "disk=scsi0" --data-urlencode "size=25G" >/dev/null
  pve PUT "$Q/$vmid/config" --data-urlencode "ide2=$STORAGE:cloudinit" \
    --data-urlencode "ipconfig0=ip=$IP/$(lab_get network.prefix),gw=$(lab_get network.gateway)" \
    --data-urlencode "nameserver=$(lab_get network.dns | jq -r '.[0]')" --data-urlencode "ciuser=rocky" \
    --data-urlencode "sshkeys=$pub" --data-urlencode "tags=dciab-ci" >/dev/null
  task "$(pve POST "$Q/$vmid/status/start")"
  wait_ssh; sleep 20   # let cloud-init finish
  lab_log "checks on the first boot"
  # The checks run on the VM, so nothing expands here.
  # shellcheck disable=SC2016
  vm_ssh 'set -e
    systemctl is-active dciab-growroot
    [[ "$(getenforce)" == Enforcing ]]
    df -BG --output=size /sysroot | tail -1 | awk "{ exit !(\$1+0 >= 23) }"   # 25G disk
    cloud-init status --long || true   # non-zero on an error; the guest-exec check below decides
    sudo semodule -l | grep -x dciab-qemu-ga
    systemctl is-active crio
    iscsiadm --version
    systemctl is-enabled iscsid
    grep -q "allow-rpcs=guest-exec,guest-exec-status" /etc/sysconfig/qemu-ga'
  lab_log "guest-exec, as CAPMOX reads cloud-init"
  agent_exec "$vmid" cloud-init status | tee /dev/stderr | grep -q "status: done"
  lab_log "reboot: growroot must find nothing to do"
  pve POST "$Q/$vmid/status/reboot" >/dev/null; sleep 15; wait_ssh
  vm_ssh 'sudo journalctl -u dciab-growroot -b --no-pager | grep "already fills the disk"'
  echo "template $name ($tpl): ok"
}

delete_template() {
  local name="${1:?name}" id
  id="$(pve_vmid_by_name "$name" "$PVE_NODE")" || lab_die "can't look up $name: not deleted"
  [[ -n "$id" ]] || { echo "no template called $name on $PVE_NODE"; return 0; }
  task "$(pve DELETE "$Q/$id?purge=1&destroy-unreferenced-disks=1")"
}

case "${1:-}" in
  dciab) shift; dciab_publish "$@" ;;
  publish) shift; publish "$@" ;;
  test) shift; test_template "$@" ;;
  delete) shift; delete_template "$@" ;;
  replace) replace_test ;;
  replace-cleanup) replace_finish ;;
  *) sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2; exit 2 ;;
esac
