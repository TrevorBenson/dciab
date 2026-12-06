---
id: "0015"
title: "Spike: a Proxmox VM whose Secure Boot vars already trust Ventoy (no MokManager)"
status: open
runner: workstation
depends: []
report: handoff/reports/0015-secure-boot-vars-spike.md
may_change: []
---

## Goal

Issue #247 replaces handoff tasks 0005, 0009 and 0014 with one lab workflow. That workflow installs the appliance on a pve1 VM from the DCiaB stick, with Secure Boot on. One risk blocks it: Ventoy's loader needs its key enrolled in MokManager at the console (ADR 0002, decision 4), and CI has no console.

This spike finds out whether a VM can start with Secure Boot vars that already trust Ventoy's key. It also checks that those vars can be given to the VM **through the Proxmox API**, as CI would.

**Timebox: one hour of work.** At the limit, stop and report what you have as `partial`.

**Out of scope:** the DCiaB USB image, the appliance installer and its unattended install (that is #247 itself), real server firmware.

Read first: `docs/adr/0002-bootstrap-appliance-on-ventoy.md` (decision 4) and the partial report `handoff/reports/0005-bootstrap-appliance-ventoy.md` (MokManager on the earlier run).

## Needs

- **On the workstation:**
  - sudo, `virt-firmware` (`virt-fw-vars`; `dnf install python3-virt-firmware` or `pip install --user virt-firmware`), `openssl`, `jq`.
  - Ventoy 1.1.17 for Linux, from the URL in `bundle.lock` (`bootstrapAppliance.ventoy`). Check it against the sha256 there.
  - A Rocky Linux 10 x86_64 boot ISO, checked against Rocky's published sha256.
  - Scratch in `~/.dciab/0015/`.
- **The Proxmox API:** the hand-work token (`claude@pam!claude-dciab`, "Your workstation" in `handoff/RUNNER.md`).
- **One free VMID** from `LAB_NETWORK`'s `vmid.test` range. Use the same one throughout.
- **A way to see the VM's screen.** Use whichever of these works, and record which:
  - the web console (noVNC) on pve1;
  - over SSH as root on pve1, `echo 'screendump /tmp/dciab-sbspike-<n>.ppm' | qm monitor <vmid>`, then copy the file back. This writes only those files, which step 6 removes.

  If neither works, stop and ask Trevor.

**Run settings.** `<storage>` below is `LAB_NETWORK`'s `proxmox.storage`. Name every VM `dciab-sbspike-<n>`. The disks attach with `<storage>:0,import-from=…`, the only form the API accepts with `import-from` (as `hack/lab/template.sh` does). This spike attaches the Ventoy image as a SCSI disk; #247's job will attach it as a USB disk. Say so in the report.

**Pre-approved:** creating and deleting VMs at that one VMID, and uploading and deleting files named `dciab-sbspike-*` on `local`. Everything else counts as creating infrastructure: ask first.

## Steps

1. **A Ventoy disk image with Secure Boot support.**
   - Make a 2 GiB file and attach it with `sudo losetup --find --show --partscan`. Install Ventoy the way `images/usb/build.sh` does, non-interactively: `printf 'y\ny\n' | sudo ./Ventoy2Disk.sh -I -g <loop>` (GPT; Secure Boot support is Ventoy's default). Then `partprobe` and `udevadm settle`.
   - Copy the Rocky ISO onto partition 1.
   - From the VTOYEFI partition, copy out `ENROLL_THIS_KEY_IN_MOKMANAGER.cer` and convert it to PEM.
   - Record the certificate's subject and its sha256.

   Pass: the image and the certificate exist. Upload the image to `local` as content type `import` (`dciab-sbspike-ventoy.raw`).
2. **Baseline: the gate exists.** Through the API, create a VM:
   - `bios: ovmf`, `machine: q35`, `scsihw: virtio-scsi-single`, `efidisk0: <storage>:1,efitype=4m,pre-enrolled-keys=1`
   - the Ventoy image as `scsi1: <storage>:0,import-from=local:import/dciab-sbspike-ventoy.raw`, `boot: order=scsi1`
   - no network

      Record the efidisk's `ms-cert` value from the VM's config. Start it. Pass: the screen shows shim's verification failure or MokManager instead of Ventoy's menu. That proves Secure Boot is enforced with only Microsoft's keys. A "no bootable device" screen is not a pass: check the disk and boot order before you conclude anything.

   Before deleting it, keep a copy of this VM's efidisk if you can read it (read-only over SSH: `qm config` names its volume). Step 3 starts from it, so that steps 2 and 4 differ only by Ventoy's certificate. Then delete the VM.
3. **Vars that trust Ventoy, built offline.**
   - Start from step 2's efidisk copy. Without one, use pve1's template (`/usr/share/pve-edk2-firmware/OVMF_VARS_4M.ms.fd`, read over SSH or from the `pve-edk2-firmware` package), and compare its `--print` with step 2's `ms-cert` value. Record which one you used. The input must be raw (`qemu-img convert -O raw` a qcow2 copy).
   - Check it with `virt-fw-vars --input <file> --print`: Secure Boot is on, and PK, KEK and db are present.
   - Try these methods in order, and stop at the first that works:
     - **a.** Add Ventoy's certificate to `db`: `virt-fw-vars --input <template> --output dciab-sbspike-vars.raw --add-db $(uuidgen) ventoy.pem` (the GUID is the certificate's owner, any new one). Shim also trusts `db`.
     - **b.** Write it as shim's `MokList`: `virt-fw-vars --input <template> --output dciab-sbspike-vars.raw --add-mok $(uuidgen) ventoy.pem`. This writes it under shim's GUID with the attributes MokManager itself would use. Don't build the variable by hand.

   Pass: a vars file that `--print` shows with Secure Boot still on and the certificate in place.
4. **Give it to a VM through the API only.**
   - Upload the vars file to `local` as content type `import` (`dciab-sbspike-vars.raw`).
   - Create the VM as in step 2, but with `efidisk0: <storage>:0,efitype=4m,pre-enrolled-keys=0,import-from=local:import/dciab-sbspike-vars.raw`.
   - If the API refuses `import-from` on `efidisk0` in that form, record the exact error and stop and ask.

   Start the VM. Pass, all of these:
   - Ventoy's menu appears with no MokManager screen.
   - Choosing the Rocky ISO reaches Rocky's own boot menu, or its kernel. Try Ventoy's normal mode first, then its grub2 mode (report 0005 booted Rocky only in grub2 mode), and record both.
   - After a reset, the menu still appears with no prompt: the vars persisted.

   If method a fails, record step 5 for it first, then rebuild with method b and repeat this step. If both fail, do step 5 and step 6 and report `fail`.
5. **Secure Boot is still enforced on that VM.** Read the VM's efidisk back if you can: `virt-fw-vars --print` on an API download, or read-only over SSH. Otherwise, reason from step 2's baseline and say so. Record whether Secure Boot is on and the certificate is in `db` or `MokList`.
6. **Clean up.** Delete the VM, both `dciab-sbspike-*` uploads and any `/tmp/dciab-sbspike-*` files on pve1. Keep the scratch files in `~/.dciab/0015/` until the planner has read the report.

## Stop and ask

- Before anything that needs root on pve1 beyond reading files and taking screenshots, or any change to pve1's configuration.
- If step 2 doesn't show the gate: something else is going on, so don't go on to step 3.
- At the one-hour limit.

## Report

The format is in `handoff/RUNNER.md`. Include:
- Which method worked (a, b, or neither). The exact `virt-fw-vars` commands and version, and which vars template you started from.
- The exact API parameters that created the working VM, and every refusal, word for word.
- The certificate's subject and sha256.
- What each screen showed, in words (no images).
- Anything left behind.
