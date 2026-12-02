# Lab CI: the infrastructure tests as workflows

What the runner did by hand in tasks 0003, 0006 and 0007 now runs as GitHub Actions workflows on the lab runner (`images/lab-runner/`). The scripts do the work (`hack/lab/`); the workflows only chain them, so each script can also be run by hand with the same environment.

## Workflows

| Workflow | Kind | What it does | Task |
| --- | --- | --- | --- |
| `lab.yml` | entry, run by hand from the Actions tab | `run`: `template`, `cluster`, `mgmt` or `all`, in that order | all |
| `lab-template.yml` | reusable | build the node image (root), lay it out as an archive payload (`build/archive.py nodes --local-disk`), publish it with `dciab templates` (the publisher token as the site's `templateImport` token) and again (it must be kept), test a 25G clone (growth, SELinux module, `guest-exec cloud-init status`, iSCSI, reboot); on a failure, the clone's cloud-init diagnosis before it is dropped | 0006 |
| `lab-cluster.yml` | reusable | kind management cluster, `lab01` (3 control plane + 1 worker), Cilium, checks, replace a worker and a control plane node, always clean up | 0003 |
| `lab-mgmt.yml` | reusable | payload (cached by `bundle.lock`), the capmox token checked live (`validate --live`), `dciab seed` twice, `dciab mgmt` with each step timed, MGMT manages itself, replace a node on MGMT, re-run changes nothing, no permission failure in CAPMOX's logs, always clean up and check that nothing is left | 0007, 0008 |
| `.github/actions/lab-pve` | composite action | checks the TLS fingerprint, the token and the node; masks the secret | all |

`lab-node-image.yml` and `lab-runner-image.yml` build and publish the node image and the lab runner image to GHCR, once per tag. They read and push with a fresh login of the job's own (`hack/lab/ghcr.sh`: an auth file under `$RUNNER_TEMP`, removed in the job's cleanup), never a login saved by an earlier job, whose `GITHUB_TOKEN` has expired (#299: a published tag read as half published). Root's saved GHCR login is dropped before anything pulls as root, and again in the cleanup. A read that fails for any reason but "manifest unknown", "name unknown" or "not found" fails the step with the registry's message.

Rules every lab workflow follows (`tests/test_lab_runner.py`, `tests/test_lab_workflows.py`): `runs-on: [self-hosted, dciab-lab]`, no pull-request triggers, actions pinned by SHA, no inputs interpolated into `run:`. The **entry** workflow sets the `dciab-lab` concurrency group; reusable workflows must not repeat it (a called workflow that declares its caller's group is cancelled). Stages are separate reusable workflows because each is useful alone (publish a template without building a cluster) and because a later stage can take an existing template by name.

Every Proxmox API call is bounded (`hack/lab/pve.sh`): 10 seconds to connect and 120 for the call (`PVE_CONNECT_TIMEOUT`, `PVE_MAX_TIME`), so a call that hangs fails its step instead of holding the job and its cleanup until the job's timeout. The disk upload in `template.sh publish` gets 30 minutes. When the template test fails, the clone's cloud-init state is printed before it is dropped, for any failure but a cancelled job (exit status 130 or 143).

Both runs that hand `dciab` a site config, `mgmt.sh config` and `template.sh dciab`, build it with one builder (`hack/lab/site_config.py`, called through `lab_site_config` in `hack/lab/pve.sh`): `examples/proxmox.yaml` with the lab's network settings (`LAB_NETWORK`, below) filled in and the runner as the bootstrap host. `mgmt` adds the bootstrap's age recipients, MGMT's size and a site OIDC issuer; `templates` adds the publisher token as `templateImport`.

Templates are found **by name**, never by VMID (VMIDs changed on every template build), on the lab node only. Lookups by name and the teardown checks (`cluster.sh down`, `mgmt.sh down` and `leftovers`) read each node's own VM list (`pve_vms` in `hack/lab/pve.sh`), never `/cluster/resources`: it lags, and can list a VM made or deleted seconds ago without its name. A list that can't be read fails the lookup or the check rather than reading as "nothing left"; `cluster.sh down` deletes the kind cluster first, then fails if a `lab01-` VM is still there. `dciab templates` names each after its disk, `dciab-node-<sha256[:12]>`; `lab-template.yml` outputs that name for the later stages.

## Environments and credentials

| Environment | Reviewers | Used by | Secrets | Variables |
| --- | --- | --- | --- | --- |
| `lab-write` | TrevorBenson (each job waits for approval) | the three reusable workflows | `PVE_TOKEN_ID/SECRET` (publisher), `CAPMOX_TOKEN_ID/SECRET`, `JANITOR_TOKEN_ID/SECRET` (unused yet) | `PVE_URL`, `PVE_TLS_FINGERPRINT` |
| `lab-read` | none | nothing yet (smoke checks, `validate --live`) | `PVE_TOKEN_ID/SECRET` (audit) | the same two |

Both deploy from `main` only. The tokens and their privileges are in `handoff/LAB.md`. Nothing here uses SSH to a Proxmox host.

## The lab's network settings

The lab's fixed, non-secret addresses and IDs (the Proxmox node, storage and bridge, the node network, the VMID ranges CI may use, each cluster's VIP, node range and CIDRs, the site backup target) are one YAML document in the repository variable **`LAB_NETWORK`**. `.github/actions/lab-pve` writes it to `$RUNNER_TEMP/lab-network.yaml`, exports `LAB_NETWORK` with that path for the job's later steps, and checks it with `hack/lab/check-network.py`, which lists every key the scripts read and fails the job on a missing or mistyped one before anything is created. The scripts read it through `lab_get` (`hack/lab/pve.sh`); `site_config.py` and `cluster.sh values` read the same file.

To run a script by hand, save the variable's value to a file and export `LAB_NETWORK=<file>`. `tests/fixtures/lab-network.yaml` is a stand-in with documentation addresses, for the hosted tests only.

## Prerequisites on the lab (one time)

- **The lab runner VM exists** (task 0011). Until then these workflows can't run.
- **`local` storage allows the content type `import`**, so the publish can upload a disk image through the API and create the VM with `import-from`. `dciab templates` adds it itself (the publisher token has `Datastore.Allocate` on `local`); for `hack/lab/template.sh publish` by hand, as a Proxmox admin: `pvesm set local --content backup,vztmpl,iso,snippets,import` (keep the current list and add `import`).
- The addresses in `LAB_NETWORK` are free: lab jobs and hand runs share them, so don't run both at once.

## Not done yet

- A **janitor** workflow: delete leftover CI VMs and `user-data-*.iso` files after a cancelled job. It needs its own Environment without reviewers so it can run on a schedule.
- A scheduled run, and per-job approval fatigue: `lab-write` asks for approval on each of the three stages of an `all` run.
- The `untaint-control-plane` input on `lab.yml` and `lab-mgmt.yml` is a workaround for issue #112 (a worker-less MGMT can't schedule cert-manager). It is off by default so CI shows the failure.
- The `mgmt` flow has not run yet. The move fix (#126) and the worker-less control plane fix (#112) are in; its first run is task 0007's Retry 2 (#113).
