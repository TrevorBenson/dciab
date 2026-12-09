# Proxmox VE: the API tokens DCiaB uses

DCiaB and CAPMOX reach Proxmox VE only through its API, with one API token. The Proxmox CSI plugin, when it is the block storage (`spec.storage.block.provider: proxmox-csi`), has a token of its own ([below](#the-proxmox-csi-plugins-token)), and so does `dciab templates` on a Proxmox VE that DCiaB didn't install ([below](#the-node-templates-token)). Nothing DCiaB runs needs SSH to a Proxmox VE host. The token belongs to a dedicated user and is privilege-separated (`privsep=1`): its privileges are what both the user's and the token's ACLs grant, so each ACL is set for both.

This page lists exactly what each token needs on Proxmox VE 9. `dciab validate --live` reads the token's effective privileges (`GET /access/permissions`) and reports anything missing as an error, and anything that could change permissions or the hosts (`Permissions.Modify`, `User.Modify`, `Sys.Modify`, `Sys.PowerMgmt`, `Sys.Console`, `Realm.Allocate`, `Group.Allocate`) as a warning. Both come from `lib/dciab_validate/proxmox_privs.py`, which this page must match (a test checks it).

## Roles and ACLs

One role per path, holding only the privileges that apply there. `<storage>`, `<bridge>` and `<vlanTag>` are `spec.platform.proxmox.storage`, `.bridge` and `.vlanTag` (without a VLAN tag, the network path ends at the bridge). `<sdnZone>` is `spec.platform.proxmox.sdnZone`: `localnetwork`, Proxmox VE's name for plain Linux bridges, unless the bridge is an SDN VNet ([below](#sdn-vnets)).

| Role | Path | Propagate | Privileges | Why |
| --- | --- | --- | --- | --- |
| `DCiaBNodes` | `/nodes` | yes | `Sys.Audit` | see the nodes, their status and free resources, to place machines |
| `DCiaBVMs` | `/vms` | yes | `VM.Allocate`, `VM.Audit`, `VM.Clone`, `VM.Config.CDROM`, `VM.Config.CPU`, `VM.Config.Cloudinit`, `VM.Config.Disk`, `VM.Config.HWType`, `VM.Config.Memory`, `VM.Config.Network`, `VM.Config.Options`, `VM.GuestAgent.Audit`, `VM.GuestAgent.Unrestricted`, `VM.PowerMgmt` | clone the template, configure, start, stop and delete machines |
| `DCiaBStorage` | `/storage/<storage>` | no | `Datastore.AllocateSpace`, `Datastore.Audit` | the machines' disks |
| `DCiaBBootstrapISO` | `/storage/local` | no | `Datastore.Allocate`, `Datastore.AllocateTemplate`, `Datastore.Audit` | upload and delete each machine's bootstrap-data ISO |
| `DCiaBNetwork` | `/sdn/zones/<sdnZone>/<bridge>/<vlanTag>` | no | `SDN.Use` | attach machines' NICs to the bridge (and VLAN) |

When `<storage>` is `local`, `DCiaBStorage` and `DCiaBBootstrapISO` are one role on `/storage/local` with the privileges of both.

Notes:
- **Guest agent.** CAPMOX reads cloud-init's status inside each machine with the QEMU guest agent's `guest-exec`, which needs `VM.GuestAgent.Unrestricted` on Proxmox VE 9 (`VM.Monitor` was dropped). That privilege lets the token run commands inside machines it manages; it covers only `/vms`.
- **Bootstrap ISOs.** CAPMOX uploads each machine's bootstrap data as `local:iso/user-data-<vmid>.iso` and deletes it with the machine. Deleting needs `Datastore.Allocate` on `local`, which also allows deleting other volumes there. Keep templates and other images off `local` if that matters to the site.
- **No pool.** CAPMOX doesn't put machines in a pool, so the VM privileges propagate from `/vms`. They don't reach the hosts or other users.
- **CAPMOX's image.** CAPMOX v0.9.2 can't delete machines on Proxmox VE 9.2.31 and later: that pve-manager rewords how `/cluster/nextid` answers for a VMID in use, and the Proxmox library v0.9.2 is built with reads only the old wording. DCiaB runs its own build of v0.9.2 with that one fix (`bundle.lock`, `clusterAPI.imageOverrides`), from the archive like every other image, until a CAPMOX release carries it.
- **The template.** Publishing the node template is a separate, one-time task with its own credentials ([below](#the-node-templates-token)). It isn't part of this token.

### SDN VNets

A VNet of a Proxmox VE SDN zone is a bridge named after the VNet, so `bridge` is the VNet's name and `sdnZone` the zone it is in. Proxmox VE checks `SDN.Use` on `/sdn/zones/<zone>/<vnet>`, and lists a VNet among a node's bridges only to a token that holds it there, which is how `dciab validate --live` finds it. Leave `vlanTag` out unless the VNet is VLAN-aware. The template token's network grant follows the same zone. The hosts `dciab hypervisors` installs have no SDN zones, so a site with `spec.hypervisors` leaves `sdnZone` out.

## Creating them

On any Proxmox VE node, as an administrator (once per cluster):

```console
pveum role add DCiaBNodes --privs "Sys.Audit"
pveum role add DCiaBVMs --privs "VM.Allocate,VM.Audit,VM.Clone,VM.Config.CDROM,VM.Config.CPU,VM.Config.Cloudinit,VM.Config.Disk,VM.Config.HWType,VM.Config.Memory,VM.Config.Network,VM.Config.Options,VM.GuestAgent.Audit,VM.GuestAgent.Unrestricted,VM.PowerMgmt"
pveum role add DCiaBStorage --privs "Datastore.AllocateSpace,Datastore.Audit"
pveum role add DCiaBBootstrapISO --privs "Datastore.Allocate,Datastore.AllocateTemplate,Datastore.Audit"
pveum role add DCiaBNetwork --privs "SDN.Use"
pveum user add capmox@pve --comment "DCiaB: CAPMOX"
pveum user token add capmox@pve dciab --privsep 1
pveum acl modify /nodes --users capmox@pve --tokens 'capmox@pve!dciab' --roles DCiaBNodes --propagate 1
pveum acl modify /vms --users capmox@pve --tokens 'capmox@pve!dciab' --roles DCiaBVMs --propagate 1
pveum acl modify /storage/<storage> --users capmox@pve --tokens 'capmox@pve!dciab' --roles DCiaBStorage --propagate 0
pveum acl modify /storage/local --users capmox@pve --tokens 'capmox@pve!dciab' --roles DCiaBBootstrapISO --propagate 0
pveum acl modify /sdn/zones/<sdnZone>/<bridge>/<vlanTag> --users capmox@pve --tokens 'capmox@pve!dciab' --roles DCiaBNetwork --propagate 0
```

Put the token secret (shown once) where `spec.platform.proxmox.credentials.tokenSecret` points, with `tokenID: capmox@pve!dciab`. Then check it:

```console
$ ./dciab validate dciab.yaml --live
```

On hosts it installs, `dciab hypervisors` creates the same roles, user, token and ACLs through the API, seals the token's secret with age, and writes it where `tokenSecret` points for the host `platform.proxmox.url` names ([HYPERVISORS.md](HYPERVISORS.md#the-capmox-tokens-home)).

## The Proxmox CSI plugin's token

The Proxmox CSI plugin creates each volume as a VM disk on one Proxmox storage (`spec.storage.block.proxmoxCSI.storage`) and attaches it to the node VM that uses it. It gets its own user and token, never CAPMOX's (`dciab validate` refuses the same token ID), so each token holds only what it uses. It needs no Ceph key, no SSH and no access to the storage network. `dciab validate --live` checks this token the same way: missing privileges are errors, the privileges listed above that could change permissions or the hosts are warnings, the storage must exist on the nodes, and its `shared` flag in Proxmox must match `proxmoxCSI.shared`.

| Role | Path | Propagate | Privileges | Why |
| --- | --- | --- | --- | --- |
| `DCiaBCSIVMs` | `/vms` | yes | `VM.Audit`, `VM.Config.Disk` | attach and detach volumes as disks of the node VMs |
| `DCiaBCSIStorage` | `/storage/<csi storage>` | no | `Datastore.Allocate`, `Datastore.AllocateSpace`, `Datastore.Audit` | create, resize and delete volumes on the storage |

`<csi storage>` is `spec.storage.block.proxmoxCSI.storage` (or the one in a tier's override).

Notes:
- **Nothing else on VMs.** The token can't create, clone, start, stop or delete VMs, or run commands in them. `VM.Config.Disk` lets it add and remove disks of any VM under `/vms`.
- **Deleting volumes.** `Datastore.Allocate` on the storage is what lets the plugin delete a volume; it also allows deleting other volumes on that storage. Give the plugin a storage of its own if that matters to the site.
- **TLS.** The plugin trusts only the API certificate whose fingerprint is `spec.platform.proxmox.tlsFingerprint` (or, with none, the one the API host's install record pins: [HYPERVISORS.md](HYPERVISORS.md#trust-on-first-use)): `addons/csi` reads the certificate, checks the fingerprint, and names it as the plugin's `ca_file`, its only trusted certificate. Its host name check still applies, so `spec.platform.proxmox.url` must use a name or address the certificate lists. When the node's certificate is renewed, update `tlsFingerprint` and run `addons/csi/install.sh` again.
- **Zones.** The plugin finds node VMs by UUID. On shared storage that is enough. `proxmoxCSI.shared` says which kind the storage is (required: a storage's name doesn't tell). A volume on node-local storage (`shared: false`) is tied to its PVE node, matched against the nodes' `topology.kubernetes.io/zone` label, which DCiaB sets to the PVE node name (ADR 0010). In `r1` a Proxmox control plane gets a zone only on a one-domain site, so with node-local storage on a site with several domains, volumes go on worker nodes (`dciab validate` checks it).

```console
pveum role add DCiaBCSIVMs --privs "VM.Audit,VM.Config.Disk"
pveum role add DCiaBCSIStorage --privs "Datastore.Allocate,Datastore.AllocateSpace,Datastore.Audit"
pveum user add csi@pve --comment "DCiaB: Proxmox CSI"
pveum user token add csi@pve dciab --privsep 1
pveum acl modify /vms --users csi@pve --tokens 'csi@pve!dciab' --roles DCiaBCSIVMs --propagate 1
pveum acl modify /storage/<csi storage> --users csi@pve --tokens 'csi@pve!dciab' --roles DCiaBCSIStorage --propagate 0
```

Put its secret where `proxmoxCSI.credentials.tokenSecret` points, with `tokenID: csi@pve!dciab`.

## The node template's token

`dciab templates` publishes the node template ([TEMPLATES.md](TEMPLATES.md)). On a host `dciab hypervisors` installed it logs in as `root@pam`, as `post` does. Anywhere else it needs a token of its own, `spec.platform.proxmox.templateImport.credentials`, never CAPMOX's (`dciab validate` refuses the same token ID). It is a one-time task, so the token can be removed once the template is published, and made again for the next one. `dciab validate --live` checks this token the same way as the others.

| Role | Path | Propagate | Privileges | Why |
| --- | --- | --- | --- | --- |
| `DCiaBTemplateNodes` | `/nodes` | yes | `Sys.Audit` | see the node, its storage and its tasks |
| `DCiaBTemplateVM` | `/vms/<templateID>` | no | `VM.Allocate`, `VM.Audit`, `VM.Config.CPU`, `VM.Config.Disk`, `VM.Config.HWType`, `VM.Config.Memory`, `VM.Config.Network`, `VM.Config.Options` | create the template at templateID, and only there |
| `DCiaBTemplateStorage` | `/storage/<storage>` | no | `Datastore.AllocateSpace`, `Datastore.Audit` | the template's disk |
| `DCiaBTemplateUpload` | `/storage/local` | no | `Datastore.Allocate`, `Datastore.AllocateTemplate`, `Datastore.Audit` | upload the node disk (content type import), allow that type, delete the upload |
| `DCiaBTemplateNetwork` | `/sdn/zones/<sdnZone>/<bridge>/<vlanTag>` | no | `SDN.Use` | the template's NIC on the bridge (and VLAN) |

When `<storage>` is `local`, `DCiaBTemplateStorage` and `DCiaBTemplateUpload` are one role on `/storage/local` with the privileges of both.

Notes:
- **One VM ID.** The VM privileges are on `/vms/<templateID>` only, not propagated: the token can't touch any other VM, and `--replace` can delete only what is at that ID.
- **Replacing a template with this token.** Proxmox VE removes a VM's own ACLs when it destroys the VM, so deleting what is at `templateID` would also take this token's `/vms/<templateID>` grant, and it couldn't create the new template. `dciab templates` checks that before it deletes anything, and stops with nothing changed when the token's VM privileges aren't also on `/vms`, propagated. Then delete the old template yourself and run the `pveum acl modify /vms/<templateID>` line again before the step, or use a free `templateID` with that ACL ([TEMPLATES.md](TEMPLATES.md#replacing-a-template)). The first publish at an empty `templateID` needs only the one-VM grant.
- **The upload.** The node disk goes to `local` as the content type `import`. `Datastore.AllocateTemplate` uploads it; `Datastore.Allocate` deletes it afterwards and lets the step add `import` to `local`'s content types, the same as CAPMOX's bootstrap ISOs need there.

```console
pveum role add DCiaBTemplateNodes --privs "Sys.Audit"
pveum role add DCiaBTemplateVM --privs "VM.Allocate,VM.Audit,VM.Config.CPU,VM.Config.Disk,VM.Config.HWType,VM.Config.Memory,VM.Config.Network,VM.Config.Options"
pveum role add DCiaBTemplateStorage --privs "Datastore.AllocateSpace,Datastore.Audit"
pveum role add DCiaBTemplateUpload --privs "Datastore.Allocate,Datastore.AllocateTemplate,Datastore.Audit"
pveum role add DCiaBTemplateNetwork --privs "SDN.Use"
pveum user add template@pve --comment "DCiaB: node template"
pveum user token add template@pve dciab --privsep 1
pveum acl modify /nodes --users template@pve --tokens 'template@pve!dciab' --roles DCiaBTemplateNodes --propagate 1
pveum acl modify /vms/<templateID> --users template@pve --tokens 'template@pve!dciab' --roles DCiaBTemplateVM --propagate 0
pveum acl modify /storage/<storage> --users template@pve --tokens 'template@pve!dciab' --roles DCiaBTemplateStorage --propagate 0
pveum acl modify /storage/local --users template@pve --tokens 'template@pve!dciab' --roles DCiaBTemplateUpload --propagate 0
pveum acl modify /sdn/zones/<sdnZone>/<bridge>/<vlanTag> --users template@pve --tokens 'template@pve!dciab' --roles DCiaBTemplateNetwork --propagate 0
```

Put its secret where `templateImport.credentials.tokenSecret` points, with `tokenID: template@pve!dciab`.

## Memory overcommit: `memoryAdjustment`

Before CAPMOX clones a machine, it checks that the node has room for the machine's memory. A node's room is its physical memory times `spec.platform.proxmox.memoryAdjustment` percent, minus the configured memory of every VM and container already on the node. For a VM that is its memory setting, the most a ballooning VM can use, not its balloon minimum. Stopped VMs count. Only VM templates are skipped: containers always count, container templates included. When even the node with the most room has too little, the machine isn't created, and its `ProxmoxMachine` reports `cannot reserve <N>B of memory on node <node>: <M>B available memory left`.

Unset, DCiaB renders nothing and CAPMOX uses 100: CAPMOX never places a machine that would take the configured total past the node's memory. It checks only when it places a machine: VMs created outside CAPMOX, or resized later, can still take a node past it. When it is set, DCiaB puts it on every Proxmox cluster's `ProxmoxCluster` as `schedulerHints.memoryAdjustment`.

- **When to raise it.** When the nodes overcommit memory on purpose: VMs balloon, so most use less than their setting, or VMs that are kept stopped still hold memory in the count. 150 or 200 is typical. Base it on what the VMs on the node use at peak, not on what they are configured with.
- **The risk.** CAPMOX then places machines whose memory the node can't back when the VMs all need it at once. The node swaps, the kernel's OOM killer stops VMs, or a VM doesn't start. Nodes that run etcd suffer first. Keep an eye on the nodes' memory, and keep the balloon minimums of node VMs high enough for what they run.
- **0** turns the check off: CAPMOX then refuses only a machine with more memory than the node has in total. `dciab validate` warns about it. Prefer a percentage.

The setting applies to the whole site, on every node in `nodes`. Changing it changes the `ProxmoxCluster`s without rolling any nodes: it only affects where the next machines go.
