# dciab media

`dciab media` is the first step on the bootstrap host ([ADR 0002](adr/0002-bootstrap-appliance-on-ventoy.md) §5). It copies the archive from the USB stick to `spec.bootstrap.workDisk`, checks the copy, and moves the bootstrap's heavy state there. Every later step then runs from the copy, and the stick is free.

```console
$ sudo ./dciab media dciab.yaml --key cosign.pub --print   # the plan; changes nothing
$ sudo ./dciab media dciab.yaml --key cosign.pub
```

Its options and their defaults: [CLI.md](CLI.md#dciab-media).

It runs as root; `--print` shows the plan (source, target, bytes to copy, state move, storage change) and changes nothing. Steps: `target`, `state`, `copy`, `verify`, `storage`, `isos`, `preload`. Each one is safe to rerun, and a finished run changes nothing. A lock stops two runs at once on the host.

`--key` is the cosign public key the site got separately from the archive; `--checksums-only` skips the signature, for unsigned builds only (the `MANIFEST` alone can't prove where the archive came from).

The source is the archive this `dciab` runs from, or `--source`. On the appliance, whose own `dciab` under `/usr/share/dciab` isn't a packaged archive, it defaults to the stick's `/var/mnt/dciab/dciab-<VERSION>`.

## Where it copies to

| `spec.bootstrap.workDisk` | Work directory |
| --- | --- |
| `path:` (a host you provide) | That directory. It must exist and be on a local filesystem (not NFS, SMB, sshfs, ...). |
| `disk:` (the DCiaB appliance) | `/var/lib/dciab/work`. The appliance installed its root filesystem onto the disk matching the rootDeviceHints, so this directory must be on that disk; otherwise `media` stops. It never partitions or formats a disk. |

Before copying it checks the free space: what is left to copy, plus 5% of the archive (at least 2 GiB), plus the state it moves across filesystems and the Day 0 images the preload step adds to root's container storage when that storage is on the work disk.

## What it does

- **state:** `<work>/state`, dciab's state folder (the CA, sealed passwords, kubeconfigs). State an earlier step left next to the config (`.dciab/state`, where a step puts it without `--state`) is moved there, and a link is left in its place, so a step run without `--state` still finds it. If `.dciab/state` is itself a link to state elsewhere (an earlier run's work disk after `workDisk` changed, or a link you made), that state is moved and the link repointed; a link to a folder that doesn't look like dciab state (none of `pki/ca.crt`, a dciab kubeconfig (`bootstrap.kubeconfig` or `mgmt.kubeconfig`), an `installs/<host>.json` record, or `dciab services`' record in `services/`: a `created` file of lifecycle lines or an `applied` sha256) or to a mount point is refused instead. An empty `.dciab/state` folder is replaced by the link. A move across filesystems copies to `<work>/state.partial`, syncs it, renames it into place, then renames the old folder aside (`<folder>.moved-<time>`) and removes it; the space check counts the state's size, and also the Day 0 images the preload step will load (those not already in root's container storage). If the link can't be made (a FAT or exFAT config folder), it says so: then every step needs `--state <work>/state`, as the printed commands give it. A missing link is put back on the next run. It stops while containers run (they may use the state), while another dciab step holds its lock (`dciab seed`, `services`, `hypervisors`, `mgmt`), when both folders hold state (keep the right one, move the other aside and rerun; it says which looks partial, or that the two are identical after an interrupted move), and when a `state.partial` from an interrupted run is there (the old folder is still complete: remove the partial copy and rerun). On the appliance, `<work>/state` is already the default.
- **copy:** the archive this `dciab` runs from (or `--source`) goes to `<work>/dciab-<VERSION>/`. Only the files its `MANIFEST` lists are copied, plus `MANIFEST` and `MANIFEST.sig`. Each copy gets the mode the archive's own tar gives it (one rule for both), whatever the source's filesystem says (a stick's exFAT partition has no Unix modes): `0755` for programs (ELF binaries and scripts that start with `#!`), `0644` for everything else. A file already there with the right size, mode and sha256 is skipped; a symlink inside the copy stops the run; any other is written to a temporary name, checked against the `MANIFEST`, given its mode and renamed into place. A source file that doesn't match its `MANIFEST` stops the run.
- **verify:** `dciab verify-archive` on the copy: the signature (with `--key`), then every file against `MANIFEST`. Any missing, changed or extra file stops the run; files left by an earlier build of the same version count as extra, so remove the old copy first.
- **storage:** root's podman storage (graphroot) moves to `<work>/containers`, with the drop-in `/etc/containers/storage.conf.d/50-dciab-media.conf` and the SELinux labels of the default graphroot (`/var/lib/containers/storage`). Nothing changes when root's storage is already on the work disk's filesystem, which is the case on the appliance with `workDisk.disk`: its whole root filesystem is the work disk, so `/var/lib/containers/storage` stays where it is. With containers running it stops: stop them and rerun. With SELinux enabled (enforcing or permissive), it refuses a work disk under a path the policy treats as an alias of another (an equivalence rule such as `/var/mnt = /mnt`; on bootc hosts `/mnt` is a link to `/var/mnt`), before copying anything: storage there can't get the default graphroot's labels. Use a path such as `/var/lib/<name>` instead. Images in the old storage stay there, unused; the preload step loads the Day 0 images into the new one.
- **isos:** `<work>/isos`, which `dciab services` serves. Installer ISOs the archive carries under `payload/isos/` are hard-linked there; a different file of the same name already there stops the run. The archive carries none today; instead, the installer ISO `bundle.lock` pins for the site's hypervisors (`hypervisors.<spec.hypervisors.type>`; none for a site without `spec.hypervisors`) is copied, if it isn't in `<work>/isos` yet, from `--isos-from` (default: the stick's `isos/`, `/var/mnt/dciab/isos`, where a stick built with `--with-isos` holds the shipped ones) or, for ESXi, from `spec.hypervisors.installerFile`, and checked against its `bundle.lock` sha256; a file that doesn't match stops the run, and files `bundle.lock` doesn't pin are ignored. A placed ISO's sha256 is recorded in `<work>/.cache/` (outside the served folder) with the file's size, times, device and inode, so a rerun doesn't hash it again and a replaced file is hashed anew. A site with `spec.hypervisors` gets a note naming its pinned ISO if it's still missing.
- **preload:** the Day 0 images (CoreDNS, Caddy, DCiaB's chrony, Kea, NetBox with its PostgreSQL and Valkey, Zot, the proxmox-auto-install-assistant) are loaded once into root's container storage from the copy's payload (`<work>/dciab-<VERSION>/payload`, the OCI layout `build/archive.py` fills with every image `bundle.lock` pins). Each one root's storage doesn't hold yet is pulled from the layout and checked against its `bundle.lock` digest (or one of that index's platform manifests) before it gets the pinned name; a copy that doesn't match is removed, never left tagged. A rerun loads nothing. `dciab services`, `dciab seed` (Zot) and `dciab hypervisors` (the proxmox-auto-install-assistant) then use these images as they are (`podman image exists`). Each loads its image from the payload only when root's storage doesn't hold it, say when `dciab media` wasn't run. A payload that lacks one of them is reported and the rest are loaded; `dciab services`, `seed` and `hypervisors` then stop until the archive is rebuilt with the missing image (`build/archive.py images`), since they don't fall back to a registry while a payload exists. An archive without an image payload skips the step. The appliance image carries no container images. Docker Hub's spellings of a name (`caddy`, `docker.io/caddy`, `index.docker.io/library/caddy`) all mean `docker.io/library/caddy`. DCiaB reads them that way wherever it compares image references: in this step, when `services`, `seed` and `hypervisors` look an image up in the payload, and in the archive's image inventory. So `bundle.lock` and the payload may spell the same image differently.

Keep the stick in until `dciab media` has finished: the archive, the pinned installer ISOs and (off the appliance) the config come from it.

When a whole run with `--key` has passed, it points `<work>/current` at the copy. On the appliance, `dciab` runs that copy for every command but `media` and `verify-archive` (which make and check it), so the steps use the archive's own `dciab`, with no `cd`. It runs it only when the copy is root's alone (owned by root, writable by nobody else); otherwise it says why and runs its own. A rerun that changes the copy removes the link first, and only a run that verifies again puts it back. With `--checksums-only` the link isn't made: the signature wasn't checked. On the appliance the steps also need no paths: the config defaults to the site copy, and the state and ISOs to the work disk. When it's done it prints the next commands. On the appliance:

```text
sudo dciab services      # sites with spec.hypervisors
sudo dciab hypervisors   # sites with spec.hypervisors
sudo dciab templates     # Proxmox VE, when the node template isn't there yet
sudo dciab seed
sudo dciab mgmt
```

On a host you provide, they run the copy with the paths spelled out (run each as root):

```text
<work>/dciab-<VERSION>/dciab services dciab.yaml --state <work>/state --isos <work>/isos   # sites with spec.hypervisors
<work>/dciab-<VERSION>/dciab hypervisors dciab.yaml --state <work>/state --isos <work>/isos   # sites with spec.hypervisors
<work>/dciab-<VERSION>/dciab seed dciab.yaml --state <work>/state
```

## Not yet

- The config stays where it is: on the appliance that's `/var/lib/dciab/site/dciab.yaml`, already off the stick. On a host you provide, keep the config and its secrets off the stick before removing it.

- kind's node lives in the container storage, and the seed registry's data under `--state`. Pass `--state <work>/state` as printed; the link the `state` step leaves only covers a step run with the same config path.
