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
  - `qm monitor <vmid>` then `screendump`, over SSH as root on pve1, read-only.

  If neither works, stop and ask Trevor.

**Pre-approved:** creating and deleting VMs at that one VMID, and uploading and deleting files named `dciab-sbspike-*` on `local`. Everything else counts as creating infrastructure: ask first.

## Steps

1. **A Ventoy disk image with Secure Boot support.**
   - In a 2 GiB file on a loop device, run `sudo ./Ventoy2Disk.sh -i -s -g /dev/loopN` (GPT, Secure Boot support).
   - Copy the Rocky ISO onto partition 1.
   - From the VTOYEFI partition, copy out `ENROLL_THIS_KEY_IN_MOKMANAGER.cer` and convert it to PEM.
   - Record the certificate's subject and its sha256.

   Pass: the image and the certificate exist. Upload the image to `local` as content type `import` (`dciab-sbspike-ventoy.raw`).
2. **Baseline: the gate exists.** Through the API, create a VM:
   - `bios: ovmf`, `machine: q35`, `efidisk0: <storage>:1,efitype=4m,pre-enrolled-keys=1`
   - the Ventoy image as `scsi1` (`import-from=local:import/dciab-sbspike-ventoy.raw`), boot from `scsi1`
   - no network

   Start it. Pass: the screen shows shim's verification failure or MokManager instead of Ventoy's menu. That proves Secure Boot is enforced with only Microsoft's keys. Delete the VM.
3. **Vars that trust Ventoy, built offline.**
   - Start from the 4 MiB vars template with Microsoft's keys. Prefer pve1's own (`/usr/share/pve-edk2-firmware/OVMF_VARS_4M.ms.fd`, read over SSH or from the `pve-edk2-firmware` package). Otherwise use the workstation's edk2 `OVMF_VARS_4M.secboot.fd`, and record which.
   - Check it with `virt-fw-vars --input <file> --print`: Secure Boot is on, and PK, KEK and db are present.
   - Try these methods in order, and stop at the first that works:
     - **a.** Add Ventoy's certificate to `db` (`virt-fw-vars --add-db <guid> ventoy.pem`). Shim also trusts `db`.
     - **b.** Write it as shim's `MokList`: an X.509 `EFI_SIGNATURE_LIST`, under shim's GUID `605dab50-e046-4300-abb6-3dd810dd8b23`, non-volatile. This is what MokManager itself would store.

   Pass: a vars file that `--print` shows with Secure Boot still on and the certificate in place.
4. **Give it to a VM through the API only.**
   - Upload the vars file to `local` as content type `import` (`dciab-sbspike-vars.raw`).
   - Create the VM as in step 2, but with `efidisk0: <storage>:1,efitype=4m,pre-enrolled-keys=0,import-from=local:import/dciab-sbspike-vars.raw`.
   - If the API refuses `import-from` on `efidisk0`, record the exact error and stop and ask.

   Start the VM. Pass, all of these:
   - Ventoy's menu appears with no MokManager screen.
   - Choosing the Rocky ISO reaches Rocky's own boot menu, or its kernel.
   - After a reset, the menu still appears with no prompt: the vars persisted.

   If method a fails, rebuild with method b and repeat this step.
5. **Secure Boot is still enforced on that VM.** Read the VM's efidisk back if you can: `virt-fw-vars --print` on an API download, or read-only over SSH. Otherwise, reason from step 2's baseline and say so. Record whether Secure Boot is on and the certificate is in `db` or `MokList`.
6. **Clean up.** Delete the VM and both `dciab-sbspike-*` uploads. Keep the scratch files in `~/.dciab/0015/` until the planner has read the report.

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
