# Lab CI: the infrastructure tests as workflows

DCiaB's infrastructure tests run as GitHub Actions workflows on a self-hosted runner next to a real Proxmox VE (`images/lab-runner/`). The scripts do the work (`hack/lab/`); the workflows only chain them, so each script can also be run by hand with the same environment. This page is test tooling: the product docs (`README.md`, `docs/`) describe DCiaB for any site and never refer to it.

## The lab

- **Proxmox VE 9.3.1, one node, `pve1`** (192.168.186.11). Storage: `pool0` (zfspool) and `local-lvm` (lvm-thin) for VM disks, so raw disks only; `local` (dir) for ISOs and imports.
- **Networks on `vmbr0`:** untagged is the lab network (192.168.186.0/24, gateway and DNS 192.168.186.1, an OPNsense VM), where the runner, the template build and `lab01` live. VLAN 150 is routed by the same OPNsense and isn't used by CI.
- **The lab runner** is VM 120, `dciab-lab-runner`, on `pve1`: `pool0`, 100G disk, 8 vCPU (x86-64-v3), 8 GiB, 192.168.186.73/24 (`net0`, `vmbr0`, its default route), on at boot. Its `net1` is on the offline VNet (below): a static address there (`LAB_NETWORK`'s `offline.runner`), `ipv4.never-default yes` in its NetworkManager profile, present at boot (the runner loop removes addresses and links that appear after boot). It runs the `images/lab-runner` bootc image pinned in `bundle.lock` (`labRunner`); moving to a newer pin is `bootc switch` on the VM. Its registration token is a fine-grained PAT for this repository only (Administration: write; [images/lab-runner/README.md](../../images/lab-runner/README.md) says why) in `/etc/dciab-lab-runner/token` (root, 0600). To rotate it, write the new token over that file (root, mode 0600, from stdin, never as an argument), then `systemctl restart dciab-lab-runner` between jobs: a restart stops a running job. Its memory and lab01's four 4 GiB VMs (three control plane nodes, one worker) fit on `pve1` only because memory there is overcommitted (below: `memoryAdjustment: 200`).
- **The site backup target** is an NFS export on `pve1`: ZFS dataset `pool0/dciab-backup` (quota 50G) mounted at `/exports/longhorn`, exported by `nfs-kernel-server` to 192.168.186.0/24 and to the offline VNet's 10.186.0.0/24 (`/etc/exports`), each with `rw,sync,no_subtree_check,no_root_squash` (the bootstrap host, the backup jobs and Longhorn write as root). `LAB_NETWORK`'s `backup.site` (pve1's lab address) and `offline.backupSite` (pve1 on the VNet) point the lab's site configs at it.
- **VM 121, `dciab-claude-dev`**, is a development box (an agent's), with a NIC on the offline VNet; CI doesn't use it.
- **Memory on `pve1` is overcommitted.** The runner, the development box, OPNsense and the clusters' VMs share one host, with ballooning on, so the configured memory of its VMs (stopped ones count too) is more than the host has. CAPMOX counts exactly that before it clones a machine, and with its default of 100% it refused lab01's control plane (lab run 47898534831: `cannot reserve 4294967296B of memory on node pve1: 0B available memory left`). The lab's Proxmox configs therefore set `memoryAdjustment: 200` (CAPMOX may hand out twice `pve1`'s memory): `site_config.py` for `mgmt` and `templates`, and `cluster.sh`'s `lab_values` for lab01. `appliance` doesn't build a cluster, so it doesn't. If VMs on `pve1` start swapping or failing to boot, lower it or free memory there rather than raising it.
- **The offline VNet** is where `lab-mgmt.yml` builds MGMT ([below](#the-offline-vnet)).

### The offline VNet

The offline proof (#418, below) can cut the runner's own egress, but not MGMT's VMs': on the lab network they route out through OPNsense. So `lab-mgmt.yml` builds MGMT on a network of its own where nothing routes out (#421). `lab01` and the template build stay on `vmbr0`.

| What | Value | Why |
| --- | --- | --- |
| SDN zone | `dciab`, type simple | the VNet's zone: CAPMOX's `SDN.Use` is on `/sdn/zones/dciab/dcoff` |
| VNet | `dcoff` (the bridge MGMT's NICs attach to, `spec.platform.proxmox.bridge`, with `sdnZone: dciab`) | |
| Subnet | 10.186.0.0/24, gateway 10.186.0.1 on `pve1`, SNAT off | `pve1` on the VNet: its API (`https://10.186.0.1:8006`, the same certificate, so the same `PVE_TLS_FINGERPRINT`), SSH and the NFS export. Nothing else routes there |
| Datacenter firewall | `enable: 1`, `policy_in: ACCEPT` | without it no rule applies |
| Host firewall backend | `nftables: 1` in `pve1`'s `host.fw` | an opt-in on 9.3: without it the host stays on iptables, where the forward rules below don't apply |
| VNet firewall | `enable: 1`, `policy_forward: DROP`, rule `FORWARD ACCEPT -source 10.186.0.0/24 -dest 10.186.0.0/24` | drops bridged frames from addresses outside the subnet, and keeps the VNet off `pve1`'s lab address (so MGMT uses 10.186.0.1). The ACCEPT is required: `policy_forward: DROP` alone also drops traffic between the VNet's guests, the runner included |
| Host forward rules | `FORWARD DROP -source 10.186.0.0/24`, `FORWARD DROP -dest 10.186.0.0/24` | **what keeps the VNet in.** The SDN gateway brings `dcoff` up with forwarding on, so `pve1` routes what a node sends to 10.186.0.1 for elsewhere, and routed packets meet the host's forward chain (policy ACCEPT), not the VNet's. Without these, a node's packets left `pve1` for OPNsense and the internet (they only failed for want of a route back) |
| NFS | 10.186.0.0/24 in `pve1`'s `/etc/exports` | MGMT's backup target (`offline.backupSite`) |
| VM 120 (the runner) | `net1` on `dcoff`, `offline.runner`, never default | the bootstrap host's interface and address for the offline run (`spec.bootstrap.interface` and `.address`): seed's registry and DNS, kind reaching MGMT's VIP. Its firewalld forwards nothing between its interfaces, so it doesn't route the VNet out either; the runner loop restores firewalld between jobs |

The zone, VNet, subnet and firewall rules were made with the netadmin token; the datacenter and host firewall options, `/etc/exports` and VM 120's `net1` as root. Enabling the datacenter firewall left every other guest reachable: no guest on `pve1` has a `<vmid>.fw` of its own.

`lab-mgmt.yml` checks the network before it builds anything on it (`mgmt.sh vnet`): that the runner holds `offline.runner` on exactly one interface, that the route to `offline.gateway` leaves by it and no default route does (that interface becomes the bootstrap interface), and, through the API with the publisher token, that `pve1`'s host firewall is on nftables and holds both forward DROP rules, with no forward ACCEPT or security group before them that could match the subnet (`hack/lab/vnet_firewall.py`). The publisher token holds `Sys.Audit` on `/nodes` only, so it can't read the datacenter firewall (`Sys.Audit` on `/`) or the VNet's firewall (`SDN.Audit` on the VNet). Proxmox VE 9.3 refuses the VNet firewall reads with HTTP 400, not 403 (run 48011855109); either answer makes them manual preconditions, and the notice shows Proxmox VE's reason. **Manual preconditions**, printed as a notice each run and checked only where the token may read them: the datacenter firewall is enabled and holds **no forward ACCEPT** (datacenter rules apply on every host, so one could accept the VNet's packets before the host's DROPs), and the VNet firewall is as in the table.

After `dciab mgmt`, `mgmt.sh egress` tests the whole from every one of MGMT's three nodes, from its Cilium agent (a host-network pod whose image the seed already holds), with TCP to IP addresses only:

- **The proof that nothing leaves:** while each node connects to the runner's lab address (port 22), a counter on the runner for packets from the VNet's subnet arriving by any interface but its VNet one must stay at 0, and the connection must time out. The runner shares the lab network with `pve1`, so a packet `pve1` forwarded off the VNet would arrive there whatever became of its reply. The counter is a chain of its own in the offline cut's table (`inet dciab_offline`, at `prerouting`, priority `raw`, before reverse-path filtering), removed when the step ends, and with the table by `offline.sh restore` and the runner loop's cleanup if not. The control: the same probe to `offline.runner` must connect.
- `pve1` on the VNet (`offline.pveURL`) must connect: the probe works.
- `pve1`'s lab address (`PVE_URL`) must time out. `pve1` answers that one itself, so a reply would come back; only the VNet firewall keeps it away, and with the datacenter firewall off it would answer, so this also tests the two manual preconditions.
- The lab gateway (TCP 53) and 1.1.1.1:443 must time out. With SNAT off no reply could come back even if `pve1` forwarded them, so these two only show that nothing answers; the counter is what shows nothing leaves.

Only a timeout counts as closed: a reset (something answered), a failed `kubectl exec`, a missing tool or any other error fails the step.

Settled for the offline site config (`site_config.py mgmt`):

- **DNS.** Nothing upstream answers on the VNet, so `upstreamResolvers` is empty and `network.isolated: true`: the seed DNS answers `network.domain` and refuses the rest, as at a site with no DNS of its own. A node that needs a name outside it fails here.
- **Time.** No NTP server outside the VNet is reachable, and `servedBy: dciab` needs `spec.hypervisors` (`dciab services` runs that NTP), which the lab doesn't use. So `servedBy: site` with `pve1` on the VNet (`offline.gateway`) as the one server: it answers if its chrony allows 10.186.0.0/24 (`allow 10.186.0.0/24` in `/etc/chrony/chrony.conf`, optional). Either way the nodes' clock (kvm-clock) follows `pve1`'s own NTP-synced clock, which is right for a three-hour run; `validate --live`'s NTP finding is printed but doesn't fail the token step.
- **Proxmox API.** The site config's `platform.proxmox.url` is `offline.pveURL`, the one MGMT's CAPMOX can reach; the runner's own calls (`hack/lab/pve.sh`, `PVE_URL`) stay on the lab network.

## Workflows

| Workflow | Kind | What it does | Task |
| --- | --- | --- | --- |
| `lab.yml` | entry, run by hand from the Actions tab | one approval per run ([below](#one-approval-per-run)); tick `template`, `cluster`, `mgmt` and `appliance`, any of them, run in that order; `replace-test`: also the replace token's `--replace` ([below](#the---replace-test-291)); `node-disk`: `build` (the recipe, built on the runner) or `pinned` (the published disk `bundle.lock` pins) | all |
| `lab-template.yml` | reusable | build the node image (root), lay it out as an archive payload (`build/archive.py nodes --local-disk`; with `node-disk: pinned`, pull the pinned disk instead, as the full archive build does: `build/archive.py nodes --require-built`), publish it with `dciab templates` (the publisher token as the site's `templateImport` token) and again (it must be kept), test a 25G clone (growth, SELinux module, `guest-exec cloud-init status`, iSCSI, reboot); on a failure, the clone's cloud-init diagnosis before it is dropped; then `dciab templates --replace` with the template tokens against a persistent fixture ([below](#the---replace-test-291)); a failure there fails the job, so `lab.yml` skips `cluster` and `mgmt` | 0006 |
| `lab-cluster.yml` | reusable | kind management cluster, `lab01` (3 control plane + 1 worker), Cilium, checks, replace a worker and a control plane node, scale the workers 1 → 0 → 1 (the general pool's count patched in the Cluster's topology: down first, so `lab01` never has more than its four VMs, and nothing checks the cluster while it has no worker), no permission failure in CAPMOX's logs, always clean up | 0003, 0008 |
| `lab-mgmt.yml` | reusable | the offline VNet checked first ([above](#the-offline-vnet): the runner on it, `pve1`'s firewall), payload (cached by `bundle.lock`), the capmox token checked live (`validate --live`) and, in the lab only, for any privilege beyond `docs/PROXMOX.md` in its whole permission tree, and for each grant's propagate flag at its own path (`hack/lab/token_exact.py`; a propagate mismatch is a warning until a lab run shows the lab's tokens have none, #408), `dciab seed` twice, `dciab mgmt` with each step timed, MGMT manages itself, replace a node on MGMT, MGMT's nodes reach `pve1` on the VNet and nothing beyond it, re-run changes nothing, no permission failure in CAPMOX's logs, always clean up and check that nothing is left; MGMT on the offline VNet, and from the payload on, the offline proof (below) | 0007, 0008 |
| `lab-appliance-boot.yml` | reusable (`appliance`) | the bootstrap appliance from the USB on a Secure Boot VM, through the API only ([below](#the-appliance-vm-lab-appliance-bootyml-247)): the installer ISO, a small archive and the stick (built in a container with `parted`), Secure Boot vars with Ventoy's CA, the VM, Ventoy's menu by `sendkey`, the unattended install; first boot, `dciab media` and its storage move on a second filesystem (#165), `dciab services` (the full pod), `dciab seed --until pki`; a reboot through the API (#81's reapply); a boot without the stick; `report.json` as an artifact; always deletes the VM and its uploads | 0005, 0009, 0014 |
| `lab-appliance.yml` | on a push to `main` or by hand | build the bootstrap appliance's bootc image (no installer ISO) and check it | |
| `lab-services.yml` | on a push to `main` or by hand | `dciab services` with Day 0 DHCP under SELinux enforcing (#413): `examples/proxmox-bare.yaml` on a local bridge, as the hosted services job runs it on Ubuntu; checks that Kea runs as `container_t`, that a client in a network namespace gets leases (`hack/e2e/dhcp_lease.py`, since the runner has no busybox), that the audit log and journal show no denial for the pod, and that `--down` removes it all; the bridge, veth and namespace are removed in its cleanup | |
| `lab-runner-smoke.yml` | by hand | the runner's own checks: pinned tools, nothing left from an earlier job, state left for the next run to check | |
| `.github/actions/lab-pve` | composite action | writes and checks `LAB_NETWORK`, then checks the TLS fingerprint, the token and the node; masks the secret | all |
| `hack/lab/check-credentials.sh` | script, the step after `lab-pve` | every credential the job uses is set (`lab-pve` checks only the token pair it is given); names what is missing, never a value | all |

`lab-node-image.yml` and `lab-runner-image.yml` build and publish the node image and the lab runner image to GHCR, once per tag. `lab-node-image.yml` boots the disk it built (`hack/e2e/boot-node-image.sh`, under QEMU on the runner, as `node-image-boot.yml` does) before it publishes anything, so the published disk is the one the boot test checked (#404); a run that finds its tag already published skips the build and the boot test. `lab-runner-image.yml` skips its build the same way when the runner tag's image and disk are both published (#415), so a merge that changes no tag input, such as an edit to the workflow, costs the runner seconds, not an hour. Both refuse a tag with only one half published: the missing half would come from another build, and bootc builds aren't reproducible. They read and push with a fresh login of the job's own (`hack/lab/ghcr.sh`: an auth file under `$RUNNER_TEMP`, removed in the job's cleanup), never a login saved by an earlier job, whose `GITHUB_TOKEN` has expired (#299: a published tag read as half published). Root's saved GHCR login is dropped before anything pulls as root, and again in the cleanup. A read that fails for any reason but "manifest unknown", "name unknown" or "not found" fails the step with the registry's message.

Rules every lab workflow follows (`tests/test_lab_runner.py`, `tests/test_lab_workflows.py`): `runs-on: [self-hosted, dciab-lab]`, no pull-request triggers, actions pinned by SHA, no inputs interpolated into `run:`. The **entry** workflow sets the `dciab-lab` concurrency group; reusable workflows must not repeat it (a called workflow that declares its caller's group is cancelled).

**Concurrency groups.** GitHub keeps at most one *pending* run per concurrency group: a new run cancels the one already waiting, even with `cancel-in-progress: false` (that only spares the run in progress). A push to `images/node-bootc/**` or `bundle.lock` starts several lab workflows at once, so in one shared group some were cancelled a second or two after they were created. So:

- Workflows that touch the lab (Proxmox API, lab VMs, `LAB_NETWORK` addresses, the `lab-write`/`lab-read` environments) use `dciab-lab`: `lab.yml` (and through it `lab-template.yml`, `lab-cluster.yml`, `lab-mgmt.yml`, `lab-appliance-boot.yml`) and `lab-runner-smoke.yml` (dispatched by hand, so nothing else queues in its group from a push).
- **Build-only** workflows, which work on the runner VM alone, each get a group of their own, `dciab-lab-build-${{ github.workflow }}`: `lab-node-image.yml`, `lab-runner-image.yml`, `lab-appliance.yml`, `lab-services.yml` and `node-image-boot.yml` (`node-image-boot.yml`, and `lab-node-image.yml` before it publishes, boot the image under QEMU on the runner itself, with user networking and a loopback SSH port, not on Proxmox). The single runner still runs one job at a time and is cleaned between jobs, so they can't clash with each other or with a lab job over podman storage, `/var/tmp` or ports; a build job may now run between two stages of a `lab.yml` run, which is fine, since those stages share only Proxmox state, which a build job doesn't touch.
- A second push can still cancel a workflow's own pending run in its group: the newest wins. Check a push's runs for a cancelled one and dispatch that workflow from `main` if it matters (the build-only workflows need no approval).

`tests/test_lab_runner.py` enforces the split: only the build-only list may leave `dciab-lab`, and none of them may name `LAB_NETWORK`, an environment, the `lab-pve` action, the Proxmox scripts or tokens, or call a reusable workflow. [images/lab-runner/README.md](../../images/lab-runner/README.md) states the same rule and points here for the list. Stages are separate reusable workflows because each is useful alone (publish a template without building a cluster) and because a later stage can take an existing template by name.

A job the runner refuses (a pull request, or a dispatch of a branch other than `main`) shows as failed only after about 10 minutes, because GitHub waits for the runner the hook killed ([images/lab-runner/README.md](../../images/lab-runner/README.md) says why it kills it). The refusal itself is immediate. The job's steps never start, `journalctl -t dciab-lab-runner` on the VM shows `refused job: …`, and a new runner is idle within seconds. Don't re-run a refused job, because it is refused again: merge the change, then dispatch the workflow from `main`.

Every Proxmox API call is bounded (`hack/lab/pve.sh`): 10 seconds to connect and 120 for the call (`PVE_CONNECT_TIMEOUT`, `PVE_MAX_TIME`), so a call that hangs fails its step instead of holding the job and its cleanup until the job's timeout. The disk upload in `template.sh publish` gets 30 minutes. When the template test fails, the clone's cloud-init state is printed before it is dropped, for any failure but a cancelled job (exit status 130 or 143).

The runs that hand `dciab` a site config, `mgmt.sh config`, `template.sh dciab` and `appliance.sh site`, build it with one builder (`hack/lab/site_config.py`; the first two through `lab_site_config` in `hack/lab/pve.sh`): `examples/proxmox.yaml` with the lab's network settings (`LAB_NETWORK`, below) filled in and the runner as the bootstrap host. `mgmt` is on the offline VNet ([above](#the-offline-vnet): `offline.*`, the runner's VNet interface and address) and adds the bootstrap's age recipients, MGMT's size and a site OIDC issuer; `templates` is on the lab network and adds the publisher token as `templateImport`. `appliance` starts from `examples/proxmox-bare.yaml` instead, on the lab network, with the appliance VM as the bootstrap host ([below](#the-appliance-vm-lab-appliance-bootyml-247)).

Templates are found **by name**, never by VMID (VMIDs changed on every template build), on the lab node only. Lookups by name and the teardown checks (`cluster.sh down`, `mgmt.sh down` and `leftovers`) read each node's own VM list (`pve_vms` in `hack/lab/pve.sh`), never `/cluster/resources`: it lags, and can list a VM made or deleted seconds ago without its name. A list that can't be read fails the lookup or the check rather than reading as "nothing left"; `cluster.sh down` deletes the kind cluster first, then fails if a `lab01-` VM is still there. `dciab templates` names each after its disk, `dciab-node-<sha256[:12]>`; `lab-template.yml` outputs that name for the later stages.

## The offline proof (`lab-mgmt.yml`, #418)

The r1alpha exit criteria say `seed` and `mgmt` run offline from the archive, but the lab has internet, so a step that quietly pulls an image, chart or binary would pass here and fail at a site. `lab-mgmt.yml` therefore cuts the runner's egress once the payload is built (the payload is the only step that needs the internet), and fails the run, naming each destination, if anything tried to leave the lab (`hack/lab/offline.sh`, ruleset from `hack/lab/offline.py`):

| Step | What |
| --- | --- |
| `Offline: no egress cut left over` | before the payload: removes a cut an earlier run left (`offline.sh restore`) |
| `Offline: cut egress to everything but the lab` | right after the payload (`offline.sh cut`), then the canary (below) |
| `Offline: seed, mgmt and their containers reached nothing outside the lab` | after the re-run, and after any failed step before it (`offline.sh check`): fails with one `offline: <address> port <n>/<proto> (<name>) was reached for from <where>` line per destination, where is the host (with the UID) or a container (with its bridge) |
| `Offline: restore egress` | always (`offline.sh restore`), before the denials check and Clean up |

**What is cut.** One nftables table, `inet dciab_offline`, with its own base chains at priority `filter - 10`. A packet must pass every base chain on its hook, so its reject is final whatever firewalld's and netavark's tables accept. It acts only on packets leaving by the **uplink** (the interfaces the default routes use), and only on:

- packets **root's** sockets send (`output`, `meta skuid 0`): `dciab seed`, `dciab mgmt` and every tool they run through `sudo` (kind, kubectl, helm, clusterctl, oras, podman), and seed's host-network containers (the services pod runs as root);
- **forwarded** packets (`forward`): rootful podman's bridged containers, that is the kind node (its containerd, CAPMOX, the Cluster API controllers) and the Zot registry.

Anything else, to anything outside the allowlist, is logged (prefix `dciab-offline:`, with the socket's UID; at most 20 a second), counted (counter `refused`) and rejected (ICMP administratively prohibited, so the step fails at once instead of hanging on a timeout).

**The canary.** Right after loading the table, `offline.sh cut` has root connect to `https://1.1.1.1` (an address, so it needs no DNS): the connection must fail and the `refused` counter must rise, or the cut is removed and the step fails. A wrong uplink or an allowlist that covers the internet fails there instead of passing silently. The counter is then reset, so the check counts only what came after. `offline.py` also refuses an allowlist element wider than `/8` (IPv4) or `/16` (IPv6), or one that holds `0.0.0.0` or `::`.

**What is allowed, and why.** Everything else is untouched: the runner user's own traffic (the Actions runner and its GitHub connection, `actions/checkout`'s post step, `curl` to the Proxmox API in `pve.sh`, `dciab validate --live` in the token step), traffic that never leaves by the uplink (the host and its containers, loopback), replies on connections made to the runner from elsewhere (`ct direction reply`: SSH into the runner and clients of the services pod, whose sockets are root's), and kernel sockets (NFS). On the uplink, root's and the containers' packets may reach:

| Destination | Why |
| --- | --- |
| the node network, `network.gateway`/`network.prefix` | the runner, `pve1` (the Proxmox API), the gateway |
| every other address, range or CIDR in `LAB_NETWORK`, and the host of any URL there (`backup.site`, `offline.pveURL`, `offline.backupSite`) | the lab's own addresses, wherever they are: VIPs, node ranges, LB pools, the DNS service addresses seed adds to the host, pod and service CIDRs. The offline VNet's (`offline.*`: MGMT's nodes and VIP, `pve1` there, the NFS target) are reached by the runner's VNet interface, never the uplink, so the cut doesn't see that traffic at all |
| `PVE_URL`'s host (resolved before the cut if it's a name) | the Proxmox API |
| `network.dns` and the resolvers in the runner's `/etc/resolv.conf`, **port 53 only** | root's name lookups and aardvark-dns for the kind network (the seed DNS forwards nothing: the offline site has no `upstreamResolvers`) |
| link-local, multicast, `255.255.255.255` | not the internet (Kea's DHCP replies, neighbour discovery) |

`network.ntp` isn't allowed: the runner runs no NTP client of its own, and the lab's site config sets `time.servedBy: site` (`pve1` on the VNet), so seed runs no NTP of its own.

**What it proves.** Nothing the bootstrap side runs reaches the internet: `dciab seed` (the registry, the services pod, kind and the bootstrap cluster's controllers, whose containerd pulls through the seed registry and falls back to the upstream registry only if an image is missing, which the cut catches), and `dciab mgmt`'s own work (charts and manifests from the payload, clusterctl, helm, kubectl) through `checks` and the re-run.

**What it doesn't.** The cut covers the runner; the VNet covers MGMT ([above](#the-offline-vnet)): MGMT's nodes reach only the runner and `pve1` there, so pulls made on them (a containerd that falls back to an upstream registry when the seed registry lacks an image), their NTP and the Cilium, cert-manager and CAPI controllers on MGMT after the move can't reach the internet either. They fail rather than being named, though: nothing on the VNet logs a refused destination as the cut does, so such a dependency shows as a step that times out (an image pull, a node that never joins), and `mgmt.sh egress` shows that the way out is closed (the runner's counter), not what tried to use it. Also outside it: processes on the runner that are neither root nor in a container (none of DCiaB's), and DNS names: the runner's resolver (the lab's) still answers for internet names, so a hidden dependency of the runner's shows up as a refused address, which the check reverse-resolves to a name where it can.

**False positives.** A root timer of the VM's own that reaches the internet while the cut is on is refused and fails the run too. The check prints the systemd units that ran since the cut, so it can be told apart from DCiaB.

**A leftover cut.** The runner's own loop runs as root and registers each runner with `api.github.com`, so a table left behind stops the runner from taking any job. Clean up can't be the only guard (a killed runner skips it), so `offline.sh cut` also arms a transient systemd timer, `dciab-offline-expire`, that deletes the table 190 minutes later (after the job's 180-minute timeout). The timer is armed before the table is loaded; `restore` deletes the table, checks that it's gone, and only then stops the timer. The runner loop's cleanup deletes the table (and stops the timer) before it registers the next runner (#422), but a runner image older than that doesn't, and firewalld's reload leaves other tables alone, so on one the runner is idle until then: on the VM, `nft delete table inet dciab_offline` (or a reboot) frees it at once.

### On hosted runners: `services` and `hypervisors-emulated.yml`

`dciab services` and `dciab hypervisors` don't run in `lab-mgmt.yml`, so the hosted jobs that run them for real use the same cut: the `services` job in `ci.yml`, and each leg of `hypervisors-emulated.yml`. Both run on every pull request that touches them.

`offline.sh cut --local` loads the same table, with the same canary, check and restore. It has no `LAB_NETWORK`: the hosted runner has no lab, and the job's own networks (the bridges, veths and network namespaces it makes, and the emulated BMC's network) are local interfaces, so their traffic never leaves by the uplink. The allowlist is only link-local, multicast and broadcast, plus any `--allow` address, range or CIDR (the jobs pass none). There is no DNS entry: root's lookups go to `systemd-resolved` on loopback, which runs as its own user and isn't cut.

Two things differ from the lab, both about the hosted runner's own agents, which run as root:

- **The runner isn't root.** Before it loads anything, `--local` checks that the Actions runner's processes (`Runner.Listener`, `Runner.Worker`) don't run as root, since the cut would cut the job off from GitHub. On GitHub's hosted runners they run as `runner`, and `sudo` steps are root.
- **The platform's agents are exempt by cgroup, not by address.** GitHub's `provjobd` runs as root in `system.slice/hosted-compute-agent.service` and talks to `github.com` and Azure storage; the job's steps run in that same cgroup. The Azure VM agent (`waagent`) runs as root in `azure.slice` and talks to the platform's wireserver, `168.63.129.16`. Allowing those addresses would also allow `ghcr.io` and much of Azure, which is exactly what the proof must catch. So `--local` moves the job to a cgroup of its own, `dciab-offline-job`: `Runner.Worker` (and with it every later step), the script itself (its canary), and whatever else of the job's is still in the cgroup it left, such as the current step's shell and processes an earlier step left running (`setup.sh`'s `nohup sushy-emulator`, whose parent has exited). It then lists what stays: only the platform's agent may, `provjobd` (known by its command name or executable, which start `provjobd`: it runs from a randomly named copy), the processes above it in that cgroup and what it started that isn't the job's, such as `Runner.Listener`. Each is logged. One limit: a process an earlier step left that the kernel re-parented to `provjobd` (if it were a subreaper) would count as the platform's and stay exempt; the log shows it. Anything else that stays fails the cut, named with its PID, user, command and executable. Root's sockets in the cgroup the job left are then exempt (`socket cgroupv2`). The jobs also pass `--exempt-cgroup azure.slice`, which is skipped on runners that have no such cgroup (some hosted runners run no Azure VM agent). A bad `--allow` or `--exempt-cgroup` fails before anything moves.

The Ubuntu image's own root jobs that reach the internet are stopped before the cut, not exempt: `hack/ci/quiet-runner.sh` logs `systemctl list-timers --all`, then stops the apt, `motd-news`, Ubuntu Pro (`ua-timer`, `esm-cache`) and `snapd.snap-repair` timers and the services they start, and snapd itself (socket-activated, so it may start only after the cut, in a cgroup there was no way to exempt). A unit the image doesn't have is skipped; one that won't stop fails the step before the cut. No step uses any of them.

After the cut, every process of DCiaB's runs in `dciab-offline-job` or in a cgroup of its own (the services pod's unit, podman's containers, libvirt's VM), and none in an exempt cgroup, so all of it is cut. The emulated server's and the BMC's traffic is forwarded through the runner, and the forward chain cuts it whatever cgroup sent it.

| Job | Before the cut (the payload's part) | Under the cut |
| --- | --- | --- |
| `services` | packages, this branch's chrony image, the runner's own timers stopped, the pod's pinned images (`hack/ci/day0-images.sh coredns caddy kea`, what the payload loads at a site) | every `dciab services` run: install, reruns, a simulated reboot, a changed config, `--down`, a tagged management VLAN |
| `hypervisors-emulated.yml` | packages, the Proxmox VE ISO, this branch's chrony and assistant images, the emulator (`setup.sh`: sushy-tools from PyPI, age), the runner's own timers stopped, the pod's pinned images (`coredns caddy`) | `run.py`: `dciab services`, `dciab hypervisors` (installs, post, reinstall, reboot), `dciab templates`, and the emulated server itself, whose traffic the runner routes |

The check runs after the last step that uses DCiaB, also after a failed one, and says what wasn't reached in the job's terms ("nothing outside the job's own networks"); the restore comes straight after it, before the report, the diagnostics and the artifact upload. The services job's forwarding check gives CoreDNS an upstream on the node network (`10.30.110.1`, where nothing answers), not a public resolver: it checks who may forward, not the answer. A node-network client must get an answer that isn't a refusal (`SERVFAIL`, since CoreDNS tried and nothing answered, or `NOERROR`); a client off the node network must get `REFUSED`.

A hosted runner is throwaway, so the expiry timer only matters while the job runs, and the job's timeout ends it first.

## The `--replace` test (#291)

`dciab templates` refuses to delete what is at `templateID` when the login couldn't create the new template there afterwards (`can_recreate`: Proxmox VE drops `/vms/<vmid>`'s ACLs with the VM, so a token made exactly to [docs/PROXMOX.md](../../docs/PROXMOX.md#the-node-templates-token) would be left with nothing there). The emulated e2e runs as `root@pam`, so only the lab checks that against the real `/access/permissions`.

`vmid.templateReplace` holds a **persistent fixture**: a node template named `dciab-replace-fixture`, whose description `dciab templates` reads as another node disk's template (its `sha256:` line), as a new archive's disk finds an old template. Routine runs never delete it, so the `exact` token's `/vms/9099` grant survives from run to run. `lab-template.yml`'s last steps (`template.sh replace`), after its own template passed its test, from the payload the publish step kept (`TEMPLATE_PAYLOAD`):

1. That VMID is empty or holds the fixture; anything else there stops the step, untouched. (A template made there from this payload's disk is this test's own, from a run that stopped before marking it: it becomes the fixture.)
2. The `exact` token holds exactly the template grants for that VMID (`token_exact.py --template`: the whole tree, nothing more).
3. No fixture yet: `dciab templates` with the `exact` token publishes the template there (the first run of a token made exactly to the template grants), and the publisher token makes it the fixture.
4. `dciab templates --replace` with the `exact` token must fail with `can_recreate`'s refusal ("couldn't create the new template there afterwards", "Nothing was changed"), the fixture's config digest unchanged.

With **`replace-test`** (an input of `lab.yml` and `lab-template.yml`, off by default; only then does the job ask for the `replace` token):

5. `dciab templates --replace` with the `replace` token must delete the fixture and publish a new template there (its description holds the disk's sha256, a new digest), which then becomes the fixture again.

What a run made at that VMID from this payload's disk is put right afterwards, also when the job is cancelled (the script's exit trap, and `Put right what the --replace test left`, `if: always()`): a template becomes the fixture, a VM `dciab templates` left part-way is deleted. The fixture, an empty VMID and anything else are left alone. A VM list or config that can't be read fails the step rather than reading as "nothing there".

**After a `replace-test` run, one manual step.** Step 5 deletes the VM, and Proxmox VE removes `/vms/9099`'s ACLs with it, for the user and both tokens. The `replace` token keeps working (its `/vms` grant), but the `exact` token is left with nothing there, so the next run's step 2 fails, printing this line; the `replace-test` run ends by printing it as a warning too. As root on `pve1`:

```console
pveum acl modify /vms/9099 --users dciab-template@pve --tokens 'dciab-template@pve!exact,dciab-template@pve!replace' --roles DCiaBTemplateVM --propagate 0
```

No CI token may change permissions, so CI can't do this itself; it is the same step docs/TEMPLATES.md asks of a site that replaces its template with such a token. Routine runs need nothing.

**Where it runs.** The step is in the template job, so a failure there fails the job and `lab.yml` skips `cluster` and `mgmt`. A job of its own after `mgmt` would need the node disk again (the payload goes with the template job), so it stays here.

## Environments, secrets and variables

| Where | Reviewers | Used by | Secrets | Variables |
| --- | --- | --- | --- | --- |
| Repository | | the lab workflows | | `LAB_NETWORK` (below) |
| Environment `lab-approve` | TrevorBenson (the run's one approval) | `lab.yml`'s `gate` job | none | none |
| Environment `lab-write` | none (main only; every job that uses it needs the gate) | `lab-template.yml`, `lab-cluster.yml`, `lab-mgmt.yml`, `lab-appliance-boot.yml` | `PVE_TOKEN_ID/SECRET` (publisher), `CAPMOX_TOKEN_ID/SECRET` (capmox), `JANITOR_TOKEN_ID/SECRET` (janitor: `cluster.sh sweep`), `TEMPLATE_EXACT_TOKEN_ID/SECRET` and `TEMPLATE_REPLACE_TOKEN_ID/SECRET` (the template tokens: `template.sh replace`; the replace token only with `replace-test`), `APPLIANCE_TOKEN_ID/SECRET` (appliance) | `PVE_URL` (`https://192.168.186.11:8006`), `PVE_TLS_FINGERPRINT` |
| Environment `lab-read` | none | nothing yet (meant for smoke checks and `validate --live`) | `PVE_TOKEN_ID/SECRET` (audit) | the same two |

Every environment deploys from `main` only. Nothing here uses SSH to a Proxmox host.

### One approval per run

`lab.yml`'s first job, `gate`, deploys to `lab-approve`, the only environment with a required reviewer. It prints the stages it will run and refuses a plan that can't work (nothing ticked; `cluster` or `mgmt` with no template ticked and no `template-name`; `replace-test` without `template`) before anyone approves it. The stages deploy to `lab-write`, which holds the secrets and has no reviewer, and each one needs `gate`. `tests/test_lab_workflows.py` keeps it that way: only `lab.yml` deploys to `lab-approve`; every job that deploys to `lab-write` is in a `workflow_call`-only workflow that only `lab.yml` calls; and every stage there needs the gate.

Settings, under Settings, Environments:

1. `lab-approve`: required reviewer TrevorBenson; deployment branches `main` only; no secrets or variables.
2. `lab-write`: no required reviewer; deployment branches `main` only (keep its secrets and variables).

What this trades away. Before, `lab-write`'s reviewer stopped anything that reached the tokens, whatever started it. Now the gate does, and two routes skip it:

- **A workflow merged to `main`** that deploys to `lab-write` without the gate would get the tokens unapproved. The test catches that by mistake, not on purpose, and `main` takes no required review today. To close it, require your review for PRs that touch `.github/workflows/**` (a ruleset rule scoped to those paths).
- **Re-running failed jobs** reuses the gate's approval: GitHub doesn't re-run a successful `gate`. To retry a stage with a fresh approval, start a new run with that stage ticked.

The tokens reach only pve1, with the privileges listed below.

### Proxmox users and tokens

One user and privilege-separated token per purpose, each with only the privileges its job needs, granted on both the user and the token as [docs/PROXMOX.md](../../docs/PROXMOX.md) says. The secrets are in the environments above, never in Git.

| Purpose | Token ID | Privileges | Use |
| --- | --- | --- | --- |
| capmox | `capmox@pve!dciab` | exactly [docs/PROXMOX.md](../../docs/PROXMOX.md), with `SDN.Use` (`DCiaBNetwork`) on both `/sdn/zones/localnetwork/vmbr0` (lab01) and `/sdn/zones/dciab/dcoff` (MGMT, the offline VNet); `token_exact.py` expects both (`--also-network`) | CAPMOX and `dciab mgmt`, the clusters (`lab-write`) |
| publisher | `dciab-publisher@pve!ci` | the same as capmox, a separate identity | publish node templates, test clones (`lab-write`) |
| template (exact) | `dciab-template@pve!exact` | exactly the node template token's grants in [docs/PROXMOX.md](../../docs/PROXMOX.md#the-node-templates-token) for `vmid.templateReplace` (roles `DCiaBTemplateNodes`, `DCiaBTemplateVM`, `DCiaBTemplateStorage`, `DCiaBTemplateUpload`, `DCiaBTemplateNetwork` on `/nodes`, `/vms/9099`, `/storage/pool0`, `/storage/local`, `/sdn/zones/localnetwork/vmbr0`) | `dciab templates` as a site's `templateImport` token; `--replace` must stop (`lab-write`, every run) |
| template (replace) | `dciab-template@pve!replace` | the same, and `DCiaBTemplateVM` on `/vms`, propagated (as the user) | `dciab templates --replace` must replace (`lab-write`, `replace-test` only) |
| janitor | `dciab-janitor@pve!ci` | `VM.Audit,VM.Allocate,VM.PowerMgmt` on `/vms`; delete on `/storage/local`; free space on `/storage/pool0` | remove leftover CI VMs and `user-data-*.iso` (`lab-write`) |
| appliance | `dciab-appliance@pve!ci` | `DCiaBApplianceVM` on `/pool/dciab-appliance-ci` (propagated); `Sys.Audit` on `/nodes`; `DCiaBStorage` on `/storage/pool0`; `DCiaBBootstrapISO` on `/storage/local`; `SDN.Use` on the bridge | the appliance VM: create it in its pool, import its disks, `sendkey`, power, delete; uploads to `local` (`lab-write`) |
| audit | `dciab-audit@pve!ci` | `PVEAuditor` on `/` | read-only checks (`lab-read`) |
| netadmin | `dciab-netadmin@pve!setup` | `PVESDNAdmin` on `/sdn`; `Sys.Audit,Sys.Modify` on `/nodes`; `PVEPoolAdmin` on `/pool` | one-time network setup (SDN, EVPN, pools); expires 2026-12-23; in no environment |

Roles: `DCiaBNodes`, `DCiaBVMs`, `DCiaBStorage`, `DCiaBBootstrapISO`, `DCiaBNetwork`, `DCiaBTemplateNodes`, `DCiaBTemplateVM`, `DCiaBTemplateStorage`, `DCiaBTemplateUpload`, `DCiaBTemplateNetwork`, `DCiaBJanitorVMs`, `DCiaBJanitorISO`, `DCiaBNetAdmin`, `DCiaBApplianceVM`. Other users and tokens on this Proxmox VE belong to other projects; leave them alone.

## The appliance VM (`lab-appliance-boot.yml`, #247)

The bootstrap appliance's own tests (handoff tasks 0005, 0009 and 0014), on a VM in place of server zero, from a stick image in place of a USB stick. `hack/lab/appliance.sh` does the work, one subcommand per step; every check is a line of `report.json` (the job's artifact), and a failed check fails its step at the end, after the step's other checks ran.

**The stick.** `images/bootstrap-bootc/build.sh` makes the installer ISO; `images/usb/build.sh` runs in a throwaway privileged container (`bundle.lock` `labTools.usbBuilder`, which adds `parted`, `exfatprogs` and `dosfstools` with `dnf` at run time, so those packages are whatever Rocky 10's repositories hold that day: only the base image is pinned; named `dciab-appliance-stick-<run id>`, which Clean up removes with any loop device left on a stick image), because the runner image has no `parted` (handoff 0015) and changing that image would need a runner rebuild and a `bootc switch`. The stick is the installer plus 2 GiB plus a small unsigned archive (`build/package.py`: the Day 0 images CoreDNS, Caddy and chrony, the binaries, charts and providers; about 5 GiB, most of it Caddy's Windows images, since the payload keeps whole image indexes). Its `DCIAB` partition gets the lab's `dciab.yaml` (`site_config.py appliance`: `examples/proxmox-bare.yaml` on the lab network, so `spec.hypervisors` makes `dciab services` run the full pod; one placeholder host at the highest node address no other field holds (nothing is sent to it: it is only a record in the appliance's own Day 0 zone) with its BMC in TEST-NET-1, never contacted; no `spec.dhcp`, since the lab network has its own; NTP from the local clock; a generated root CA sealed to two age recipients; the admin `ci` with a key made for the run), a placeholder BMC password, and the archive (with a `.ventoyignore`, so Ventoy's menu lists only the installer). Uploaded as qcow2, so only the written blocks travel.

**Secure Boot.** Method a of handoff 0015: Proxmox VE's own Microsoft-enrolled vars (`OVMF_VARS_4M.ms.fd`, what `pre-enrolled-keys=1` gives a VM: Debian's PK, Microsoft's KEKs 2011 and 2023, the Microsoft UEFI CAs 2011 and 2023 that sign shim) from Proxmox VE's public package (`labTools.pveOvmf`, checked by sha256; no SSH to `pve1`), with Ventoy's CA (`ENROLL_THIS_KEY_IN_MOKMANAGER.cer` from the stick's `VTOYEFI`) added to `db` by `virt-fw-vars` (`labTools.virtFirmware`, in a venv under `$RUNNER_TEMP`, `--require-hashes`). The job checks the result with `virt-fw-vars --print`, then that Secure Boot is on in the guest. No MokManager, and Ventoy's menu has no default and no timeout, so the job presses Enter through the API (`sendkey`) every 10 seconds: the installer, Ventoy's normal mode, the installer's own menu, until the VM has read 400 MiB (the install under way). Each poll logs what it has read; a stop at about 320 MiB means Anaconda stopped in the kickstart's `%pre`.

**The VM.** `dciab-appliance-ci-<vmid>`, at the first free VMID of `vmid.test` (asked with `GET /cluster/nextid?vmid=N`, which answers from the cluster's whole VM list), in the pool `dciab-appliance-ci` (tagged `dciab-ci` in a second call: at create, Proxmox VE checks tags on `/vms/<vmid>` alone, before the VM joins the pool, and every other option on the pool): q35, OVMF with `efidisk0: pool0:0,efitype=4m,pre-enrolled-keys=0,import-from=local:import/dciab-appliance-ci-vars.raw`, `cpu: x86-64-v3` (Rocky Linux 10 needs x86-64-v2 at least), 4 vCPU, 8 GiB, `virtio-scsi-single`; `scsi0` a blank 40 GiB work disk with `serial=dciab-work` (`spec.bootstrap.workDisk.disk`), first in the boot order, so the firmware falls through to the stick until the appliance is installed on it; `scsi1` the stick (`import-from=local:import/dciab-appliance-ci-stick.qcow2`; a SCSI disk, not a USB one: the API attaches a USB device only by passthrough of the host's own, and a disk image as USB storage needs `args`, which only `root@pam` may set); a virtio NIC on the lab bridge with a random locally administered MAC (`spec.bootstrap.interface`). The appliance takes `testVM.ip` (`spec.bootstrap.address`) and `site.dnsServiceIPs` on the lab network (MGMT's seed is on the offline VNet with `offline.dnsServiceIPs`); the template test's clone uses `testVM.ip` too, which is fine because `lab.yml`'s stages never overlap. The uploads are deleted once the VM has its own copies; a run deletes whatever an earlier one left named `dciab-appliance-ci-*` first, and Clean up deletes the VM, then checks that no such VM or upload is left.

**What it checks.** First boot: Secure Boot on (the `SecureBoot` EFI variable, and `mokutil` when installed), `bootc status`, `dciab-bootstrap-setup` copied the config and made the admin's login, the address on the NIC with that MAC, the site copy root-only, `dciab validate`, the root filesystem on the `dciab-work` disk, the stick's partitions on another disk, SELinux enforcing, root's default graphroot with its label and no images, `dciab media --print`, no SELinux denial since boot. #165: `dciab media --until preload` with `workDisk.path` on a loop-mounted XFS, which moves root's storage (`semanage`/`restorecon`; the loop file is twice the archive plus 6 GiB, room for the copy, the preloaded images and `dciab media`'s margin), runs a preloaded image from it with no pull, then undoes it in an exit trap that runs whatever failed and checks the undo (no drop-in, no equivalence rule, the default graphroot), since a leftover would point every later check at the loop mount. Then `dciab media` for real, the copy's executables still executable (#442), `dciab services` from the copy, the services' units, mounts, labels and ports, and DNS (both ways), NTP and HTTP from the runner; `dciab seed --until pki` without `--state`, and the CA key opens with an age identity that never left the runner. After a reboot through the API (the stick in): the site was copied again, `dciab-bootstrap-setup` left the unchanged node connection up rather than activating it again (#81), the state (but the pod's own folder) and the CA are unchanged, a seed rerun says `pki: unchanged`, the missing-key guard names `--force-new-ca`, the services came back, and after `nmcli device reapply` a restart of `dciab-services.service` brings the DNS service IPs back (#81). After a shutdown, the stick detached and a boot: the setup used its copy and left the connection alone, the address, Secure Boot and the services are back; then `dciab services --down` removes the units, the DNS service IPs and the ports (task 0014 step 11). After each boot, the services checks wait up to 180 seconds for the units (`activating`, or `inactive` while a start job is queued, until then; `failed` at once ends the wait) and for every DNS, NTP and HTTP answer.

**Not covered.** The registry and kind on the appliance (task 0005 step 7.1-7.2), seed's DNS-only services and registry across a reboot (task 0014 part A), the ambiguous-disk refusal and the Proxmox VE and Rocky installers from the same stick (task 0005 steps 8 and 9: the job can't read the screen), a physical stick on real server firmware, and the offline proof (the appliance routes through the lab's gateway).

### The appliance token

`lab-appliance-boot.yml`'s only Proxmox credential, `APPLIANCE_TOKEN_ID/SECRET` in `lab-write`, given only to the steps that call the API. Its VM privileges are on a pool, not on `/vms`: the token can see, create, configure, start, stop, send keys to and delete only VMs in `dciab-appliance-ci`, and only creates them there. They can't be on `/vms/<vmid>` instead, since Proxmox VE removes a VM's own ACLs when it destroys it, and the VMID changes. It finds a free VMID with `GET /cluster/nextid?vmid=N`, which any user may call, so it needs nothing on `/vms`. `VM.Console` (for `sendkey`) is in no other token. As a Proxmox admin, once:

```console
pveum role add DCiaBApplianceVM --privs "VM.Allocate,VM.Audit,VM.Config.CPU,VM.Config.Disk,VM.Config.HWType,VM.Config.Memory,VM.Config.Network,VM.Config.Options,VM.Console,VM.PowerMgmt,Pool.Audit"
pveum pool add dciab-appliance-ci --comment "DCiaB lab CI: lab-appliance-boot.yml's VM"
pveum user add dciab-appliance@pve --comment "DCiaB lab CI: lab-appliance-boot.yml"
pveum user token add dciab-appliance@pve ci --privsep 1
pveum acl modify /pool/dciab-appliance-ci --users dciab-appliance@pve --tokens 'dciab-appliance@pve!ci' --roles DCiaBApplianceVM --propagate 1
pveum acl modify /nodes --users dciab-appliance@pve --tokens 'dciab-appliance@pve!ci' --roles DCiaBNodes --propagate 1
pveum acl modify /storage/pool0 --users dciab-appliance@pve --tokens 'dciab-appliance@pve!ci' --roles DCiaBStorage --propagate 0
pveum acl modify /storage/local --users dciab-appliance@pve --tokens 'dciab-appliance@pve!ci' --roles DCiaBBootstrapISO --propagate 0
pveum acl modify /sdn/zones/localnetwork/vmbr0 --users dciab-appliance@pve --tokens 'dciab-appliance@pve!ci' --roles DCiaBNetwork --propagate 0
```

Then put the token ID and secret in `lab-write` as `APPLIANCE_TOKEN_ID` and `APPLIANCE_TOKEN_SECRET`. An earlier version of these commands also granted `VM.Audit` on `/vms`; if you ran it, remove that grant and its role:

```console
pveum acl delete /vms --users dciab-appliance@pve --tokens 'dciab-appliance@pve!ci' --roles DCiaBApplianceAudit
pveum role delete DCiaBApplianceAudit
```

## The lab's network settings

The lab's fixed, non-secret addresses and IDs (the Proxmox node, storage and bridge, the node network, the VMID ranges CI may use and the one VMID the `--replace` test uses (`vmid.templateReplace`, never handed out by `template.sh` otherwise), each cluster's VIP, node range and CIDRs, the site backup target, and the offline VNet's block, `offline`: its zone, VNet, subnet, `pve1`'s URL and the runner's address there, its backup target, DNS service addresses and MGMT's and INFRA's addresses) are one YAML document in the repository variable **`LAB_NETWORK`**. `.github/actions/lab-pve` writes it to `$RUNNER_TEMP/lab-network.yaml`, exports `LAB_NETWORK` with that path for the job's later steps, and checks it with `hack/lab/check-network.py`, which lists every key the scripts read and fails the job on a missing or mistyped one before anything is created. The scripts read it through `lab_get` (`hack/lab/pve.sh`); `site_config.py` and `cluster.sh values` read the same file.

To run a script by hand, save the variable's value to a file and export `LAB_NETWORK=<file>`. `tests/fixtures/lab-network.yaml` is a stand-in with documentation addresses, for the hosted tests only.

## Prerequisites on the lab (one time)

- **`local` storage allows the content type `import`**, so the publish can upload a disk image through the API and create the VM with `import-from`. `dciab templates` adds it itself (the publisher token has `Datastore.Allocate` on `local`); for `hack/lab/template.sh publish` by hand, as a Proxmox admin: `pvesm set local --content backup,vztmpl,iso,snippets,import` (keep the current list and add `import`).
- **The offline VNet** ([above](#the-offline-vnet)): the zone, VNet, subnet and both firewalls, `pve1`'s `/etc/exports` line for its subnet and VM 120's `net1` (then reboot the runner between jobs). The capmox user and token need `SDN.Use` there too, as root: `pveum acl modify /sdn/zones/dciab/dcoff --users capmox@pve --tokens 'capmox@pve!dciab' --roles DCiaBNetwork --propagate 0`.
- The addresses in `LAB_NETWORK` are free: lab jobs and hand runs share them, so don't run both at once.
- **The pool `dciab-appliance-ci` and the appliance token** ([above](#the-appliance-token)), for `lab-appliance-boot.yml`.

## Not done yet

- A scheduled **janitor** workflow for what a cancelled job leaves (CI VMs, `user-data-*.iso`). `cluster.sh sweep` covers lab01; a scheduled run needs an environment without reviewers.
- A scheduled run: it would need a way past the gate (or its own environment), which the gate test refuses today.
- The `untaint-control-plane` input on `lab.yml` and `lab-mgmt.yml` is a workaround for issue #112 (a worker-less MGMT can't schedule cert-manager). It is off by default so CI shows the failure.
