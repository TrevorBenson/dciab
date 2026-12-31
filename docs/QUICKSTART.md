# Quickstart: a first run

One run, on the bootstrap appliance, from bare servers to MGMT on Proxmox VE. Plan the site first ([PLAN.md](PLAN.md)); what is built today is in [ROADMAP.md](ROADMAP.md).

On the appliance it takes three commands after the config is written:

```console
$ sudo dciab validate --live
$ sudo dciab media --key ~/cosign.pub
$ sudo dciab up --age-identity ~/alice.agekey
```

![The Day 0 run: validate, media and up; the steps up runs; Cluster API moving into MGMT](diagrams/day0-run.png)

`dciab up` runs every step the site needs, in order, each with its own checks, and stops at the first problem. Fix what it reports (usually a value in the config) and run it again: finished steps go by quickly, because every step is safe to rerun. The rest of this page is what each of those moments looks like.

- **A site whose Proxmox VE already runs** has no `spec.hypervisors`, so `up` skips `hypervisors`, and `services` unless DCiaB serves NTP, DHCP or IPAM there. Its API token and fingerprint are in the config from the start. `up` runs `templates` only when `platform.proxmox.templateImport` gives it a token ([TEMPLATES.md](TEMPLATES.md#credentials)); without one, publish the node template yourself before `up`.
- **A Rocky Linux 10 host you provide:** unpack the archive there and give the config's path to each command (`./dciab validate dciab.yaml --live`, and so on). `media` prints the `up` command to run from its copy, with the paths spelled out.

## 1. Prepare the USB stick and the config

On any laptop, write the DCiaB USB image to a stick and open its `DCIAB` partition. Add:

- `dciab.yaml`, starting from [examples/proxmox-bare.yaml](../examples/proxmox-bare.yaml) ([CONFIG.md](CONFIG.md) explains every key);
- every file it references, under `secrets/` (the appliance copies only `dciab.yaml` and `secrets/`), except the CAPMOX token's;
- the pinned Proxmox VE installer ISO, under `isos/`.

The CAPMOX API token and the API certificate's fingerprint can't exist yet on a bare site, and the config needs neither. Keep `credentials.tokenSecret: {file: ./secrets/pve/token}` with no such file, and no `tlsFingerprint`, as the example does: `dciab hypervisors` creates the token on the bootstrap host (never on the stick) and pins the certificate it sees first. Until then, every check reports them as pending, not as errors.

A laptop with the archive unpacked and Python 3.12 or later (with `jsonschema` and `PyYAML`) can check the config now, offline: `./dciab validate dciab.yaml`.

## 2. Boot server zero and log in

Boot one server on the node network from the stick. With Secure Boot on, the first boot on each machine asks you to enroll Ventoy's key in MokManager at the console. Choose "install the bootstrap appliance" (it wipes `spec.bootstrap.workDisk.disk`), and boot the server from its disk.

At each boot the appliance copies `dciab.yaml` and `secrets/` from the stick to `/var/lib/dciab/site` (root-only), prints `dciab validate`'s report on the console, configures `spec.bootstrap.interface`, and creates a login for each `identity.initialAdmins` user. From the laptop, copy the release's public key and one recipient's age identity over, and log in:

```console
$ scp cosign.pub alice.agekey <you>@<spec.bootstrap.address>:
$ ssh <you>@<spec.bootstrap.address>
```

`cosign.pub` is the release's public key, obtained separately from the archive ([RELEASING.md](RELEASING.md)). The age identity lets `hypervisors` and `templates` open the root passwords DCiaB generates; delete it when `up` is done (step 5).

> [!NOTE]
> **Changing the config on the appliance.** Edit `dciab.yaml` and `secrets/` on the stick, which the appliance mounts root-only at `/var/mnt/dciab` (`sudoedit /var/mnt/dciab/dciab.yaml`), then run `sudo systemctl restart dciab-bootstrap-setup.service` (or reboot) to copy them in. An edit made only in `/var/lib/dciab/site` is replaced at the next boot or restart of that service with the stick plugged in. Secrets DCiaB generates on the appliance, such as the CAPMOX token, live in `/var/lib/dciab/site-local/secrets/` and survive every copy ([STATE.md](STATE.md#outside-the-state-folder)). Before taking the stick out after an edit, `sudo umount /var/mnt/dciab`.

## 3. Check the config against the site, and copy the archive

```console
$ sudo dciab validate --live
$ sudo dciab media --key ~/cosign.pub
```

On the appliance every step reads the site copy of the config, and keeps its state and ISOs on the work disk, so none of them needs a path. `--live` asks the BMCs, NTP and DNS servers whether the config fits them, and checks that the addresses DCiaB will use are free ([VALIDATE.md](VALIDATE.md)). On a bare site the Proxmox API checks stay pending until `hypervisors` has run; everything else must pass. `media` copies the archive and the ISOs to the work disk, verifies the signature and every file, and loads the Day 0 images ([MEDIA.md](MEDIA.md)). From then on `dciab` runs that verified copy.

**Check:** `media` ends by printing `sudo dciab up`.

## 4. Run the steps

Look at the plan first. It changes nothing: it checks the config, shows what `services` would set up and each host's answer file, and names the steps after them.

```console
$ sudo dciab up --print
$ sudo dciab up --age-identity ~/alice.agekey
```

It runs, in order, each step the config needs, printing `=== dciab up: <step> (n/N)` before each:

| Step | What it does | Its page |
| --- | --- | --- |
| `validate` | The config, offline, so an edit that broke it stops here (the live checks were step 3) | [VALIDATE.md](VALIDATE.md) |
| `services` | HTTP for the installers, and the Day 0 NTP, DNS, DHCP and IPAM the config gives DCiaB; with the site's DNS, a check of its records | [SERVICES.md](SERVICES.md) |
| `hypervisors` | Proxmox VE on each host through its BMC, then set up for CAPMOX; writes the CAPMOX token on the bootstrap host | [HYPERVISORS.md](HYPERVISORS.md) |
| `templates` | The node template, from the archive's node disk; kept if it's there already. Runs when DCiaB installed `templateNode` or `templateImport` gives it a token; otherwise publish the template yourself | [TEMPLATES.md](TEMPLATES.md) |
| `seed` | The platform CA, the read-only seed registry, the kind bootstrap cluster with Cluster API | [SEED.md](SEED.md) |
| `mgmt` | MGMT built, Cluster API moved into it; MGMT manages itself. The longest step | [MGMT.md](MGMT.md) |

**When it stops,** it names the step and its page, under that step's own message. Fix the cause and run the same `dciab up` again. To run only part of it, `--until <step>`; to run one step alone, `sudo dciab <step>` (each has a page above).

> [!WARNING]
> A host that shows any sign of an existing install is held, not wiped, and `up` stops there. To wipe and reinstall it, run `sudo dciab hypervisors --reinstall <host>` yourself, then `dciab up` again. Read [the reinstall guard](HYPERVISORS.md#the-reinstall-guard) before using it.

## 5. Check MGMT, and tidy up

```console
$ sudo dciab status                                          # MGMT's Cluster now lives on MGMT
$ sudo kubectl --kubeconfig /var/lib/dciab/work/state/mgmt.kubeconfig get nodes
$ rm ~/alice.agekey
```

Anyone who can read the age identity can open everything sealed to that recipient: keep identities off the bootstrap host once `up` is done, and copy one over again for a later step that needs it ([PLAN.md](PLAN.md#7-recipients-and-their-keys)).

## Afterwards

- **Keep the bootstrap host running.** MGMT's nodes still pull images from the seed registry, and resolve through the Day 0 DNS when DCiaB serves it, until Day 1 moves those services ([MGMT.md](MGMT.md#what-mgmt-needs-from-infra-nothing)).
- **Keep the state folder safe** ([STATE.md](STATE.md)).
- `infra`, `platform` and `finalize` are Day 1 (`r1beta`) and not built yet.
- When something stops: [TROUBLESHOOTING.md](TROUBLESHOOTING.md). Every step is safe to rerun once the cause is fixed.
