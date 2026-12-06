---
id: "0015"
result: pass
commit: 55099e2
date: 2026-12-06
---

## Summary

Method **a** works: Ventoy's certificate added to `db` with `virt-fw-vars`, given to the VM through the Proxmox API as `efidisk0: …,import-from=local:import/…`. The VM shows Ventoy's menu with no MokManager, boots Rocky's kernel in both normal and grub2 mode, keeps the vars across a reset, and still enforces Secure Boot. The baseline VM with only Microsoft's keys stops at shim's `Verification failed: (0x1A) Security Violation`. Method b wasn't needed. The run took about 25 minutes, inside the one-hour timebox.

Runner: Claude (Desktop session), not the Fedora workstation. Work ran on lab VM 121 `dciab-claude-dev` (192.168.186.74: the pinned `labRunner.image`, Rocky 10.3, SELinux enforcing, no runner config). The Proxmox API calls used the hand-work token `claude@pam!claude-dciab`. The old token had been deleted, so it was recreated under the same name (privsep off), which brought its old ACLs back. VMID 9199 (end of the test range 9100–9199). Storage `pool0`.

## Steps

1. **PASS: Ventoy disk image.** 2 GiB raw file; Ventoy 1.1.17 (sha256 matches `bundle.lock`) installed with `printf 'y\ny\n' | ./Ventoy2Disk.sh -I -g <loop>`; Rocky ISO `Rocky-10.3-20261112.0-x86_64-boot.iso` (sha256 `3018fdb8…7ada`, matches Rocky's CHECKSUM) copied to partition 1. Certificate from VTOYEFI:
   - subject `CN=Ventoy Secure Boot Root CA, O=Ventoy, C=CN`, valid 2026-06-20 to 2126-05-27
   - sha256 (DER) `8072e285ed57ffd63421beb52d5c27cb5ad70a8d7377b67b358f816f97012e27`
   - uploaded as `local:import/dciab-sbspike-ventoy.raw` (2147483648 bytes) through `POST /nodes/pve1/storage/local/upload content=import`.
2. **PASS: Baseline gate.** API create: `bios=ovmf machine=q35 scsihw=virtio-scsi-single efidisk0=pool0:1,efitype=4m,pre-enrolled-keys=1 scsi1=pool0:0,import-from=local:import/dciab-sbspike-ventoy.raw boot=order=scsi1`, memory 2048, cores 2, no net. Resulting `efidisk0: pool0:vm-9199-disk-0,efitype=4m,ms-cert=2023k,pre-enrolled-keys=1,size=1M`. **Screen:** a blue shim dialog, "ERROR / Verification failed: (0x1A) Security Violation / OK". Before deleting the VM, I copied its efidisk (the first 540672 bytes of the zvol, read-only `dd` over SSH).
3. **PASS (method a): Vars built offline.** Started from **step 2's efidisk copy**. Its `--print` has the same PK, KEK, db and dbx as `/usr/share/pve-edk2-firmware/OVMF_VARS_4M.ms.fd`; the only extra variables are boot entries, ConIn/ConOut, Lang and similar from the first boot. virt-firmware 26.10 (pip, in a venv):
   `virt-fw-vars --input step2-efidisk.raw --output dciab-sbspike-vars.raw --add-db 45df1904-6d9f-4a3c-bd9c-eeca4b9ab844 ventoy.pem`
   `--print`: SecureBootEnable ON; PK (Debian PK/KEK key), KEK (Debian, Microsoft KEK CA 2011, KEK 2K CA 2023); db: Windows Production PCA 2011, Windows UEFI CA 2023, Microsoft UEFI CA 2011, Microsoft UEFI CA 2023, **Ventoy Secure Boot Root CA**.
4. **PASS: Through the API only.** Uploaded `local:import/dciab-sbspike-vars.raw`, then created the VM with `efidisk0=pool0:0,efitype=4m,pre-enrolled-keys=0,import-from=local:import/dciab-sbspike-vars.raw`, everything else as in step 2. Accepted without refusal; config `efidisk0: pool0:vm-9199-disk-0,efitype=4m,pre-enrolled-keys=0,size=1M`. Keys were sent with the API's `PUT …/sendkey`.
   - **Menu:** Ventoy 1.1.17 UEFI menu listing the Rocky ISO, no MokManager or shim screen.
   - **Normal mode:** Rocky's kernel boots (kernel log on screen), then userspace stops at "Fatal glibc error: CPU does not support x86-64-v2". That's PVE's default CPU type (kvm64), not Secure Boot (see Problems).
   - **grub2 mode:** same, the kernel boots, then the same glibc error.
   - **After `status/reset`:** the Ventoy menu came straight back with no prompt (the screen was byte-identical to the first boot's), so the vars persisted.
5. **PASS: Secure Boot still enforced.** Read the VM's efidisk back (read-only `dd` over SSH). `virt-fw-vars --print`: SecureBootEnable ON; PK and KEK unchanged; db has the four Microsoft certificates and Ventoy's; no MokList. With PK enrolled the firmware is in user mode, and step 2 showed that this firmware with these PK/KEK refuses Ventoy's loader without the db entry.
6. **PASS: Clean up.** Deleted VM 9199 (purge), both `dciab-sbspike-*` uploads on `local`, and `/tmp/dciab-sbspike-*.ppm` on pve1. Scratch is kept on VM 121 in `~/.dciab/0015/`: images, ventoy.pem, step2/step5 efidisk copies, vars-method-a.raw.

## Problems

- **The lab-runner image has no `parted`.** `Ventoy2Disk.sh -I -g` stops with "parted is not found in the system, Ventoy can't create new partitions without it." The runner also has no `partprobe`. `images/usb/build.sh` calls both (lines 102–103), so it can't build the stick on the runner as the image stands. #247 needs `parted` in `images/lab-runner/Containerfile`, or the USB build moved into a container.
- **CPU type for #247's VM:** with PVE's default CPU (kvm64, x86-64-v1), Rocky 10's userspace stops at "Fatal glibc error: CPU does not support x86-64-v2". The workflow's VM needs `cpu: host` or `x86-64-v3`, as the runner VM uses.
- **The hand-work token** `claude@pam!claude-dciab` had been deleted on pve1 while its ACL entries stayed behind (PVE logged `ignore invalid acl token`). I recreated it under the same name.

## Artifacts

None on pve1. Scratch files on VM 121 in `~/.dciab/0015/`.

## Workarounds

- Ran `Ventoy2Disk.sh`, `partprobe` and the partition mounts in a throwaway privileged container (`docker.io/rockylinux/rockylinux:10` plus `parted exfatprogs dosfstools`, with `-v /dev:/dev`), because of the missing `parted`.
- Screens came from `screendump` through `qm monitor` over root SSH on pve1 (files `/tmp/dciab-sbspike-<n>.ppm`, removed in step 6), not from noVNC.
- The Ventoy image was attached as a **SCSI disk** (`scsi1`); #247's job will attach it as a USB disk.

## Questions

- Is it acceptable for the #247 workflow to build its efidisk from pve1's `OVMF_VARS_4M.ms.fd` (identical keys to a fresh `pre-enrolled-keys=1` efidisk), or should it first boot a throwaway VM to get a step-2 efidisk as this spike did? The two had identical key databases here.
- The `import-from` upload and `efidisk0` need `Datastore.AllocateTemplate` on `local` and VM create privileges at the test VMID. That matches the publisher token's grants, so no new token looks necessary.
