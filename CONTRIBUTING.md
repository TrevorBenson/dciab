# Contributing to DCiaB

How DCiaB itself is developed: the repository, its tests and CI, and the agents that build it. This page is for the source repository only; the archive doesn't ship it. What DCiaB is and how a site runs it: [README.md](README.md) and [docs/](docs/README.md).

## Development setup

```console
$ pip install -r requirements-dev.txt
$ python hack/fetch_crds.py      # CAPI and provider CRDs pinned in bundle.lock; prints their folder
$ python -m pytest
```

DCiaB's Python floor is Rocky Linux 10's `python3` ([docs/VALIDATE.md](docs/VALIDATE.md)). Before pushing, run `hack/check.sh`: what CI's quick jobs run, failing if a test CI runs was skipped (`--allow-skips` to let it). To run it before every push: `git config core.hooksPath .githooks`. It includes the complexity ratchet, `hack/complexity.sh`: no function over a cognitive complexity of 25, except those in `complexipy-snapshot.json`, which may only get simpler (`hack/complexity.sh --update` after simplifying one).

## What CI checks

On every PR, on GitHub-hosted runners (`.github/workflows/ci.yml`), summed up in the `ci-ok` check a merge needs. A PR that changes only docs (the top-level pages, `docs/`, `handoff/`, and READMEs outside `charts/`, `addons/` and the code folders; `hack/ci/changes.sh` decides) runs only the pytest suite, shellcheck and the frozen-classes check; every other PR, and every push to `main`, runs all of these:

- the pytest suite, and the schema and `dciab validate` checks;
- `docs/CONFIG.md` regenerated from the schema (`hack/gen_config_docs.py`): CI fails when they differ, or when a schema key has no description;
- `docs/CLI.md` regenerated from the commands (`hack/gen_cli_docs.py`): each Python command's `parser()` and each shell step's header (its usage lines and `Options:` block). CI fails when they differ, when an option has no help, or when `dciab help` gives a command other usage lines than its parser;
- both charts rendered with Helm and checked against the pinned CRDs: unknown fields, simple CEL rules, ClusterClass patch paths and the patches applied in order, template references, and topology variables;
- an end-to-end test on kind: Cluster API and every provider pinned in `bundle.lock`, the ClusterClasses and one Cluster per class, and the objects CAPI's topology controller generates. No VM or server is built. To run it locally, create a throwaway kind cluster and run `hack/e2e/run.sh`;
- every `bundle.lock` image is pinned by digest, and its registry still serves that digest. A tag that moved upstream doesn't fail this check; `.github/workflows/image-drift.yml` reports those weekly in one issue. Both retry Docker Hub's rate limit with backoff, and use a read-only Docker Hub token when the repository has the secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` (anonymous without them);
- ClusterClass revisions released in a GA release (`vN.0.0`) are unchanged ([docs/VERSIONING.md](docs/VERSIONING.md));
- every relative link in a page the archive ships resolves to a path the archive ships (`tests/test_docs_links.py`).

The pytest suite isn't scoped to the change: every PR runs all of it except the `pin_lag` tests, which run in the `pins` job. The CI review of 2026-11-25 ([handoff/ARCHIVE.md](handoff/ARCHIVE.md), findings Q2 and Q4) decided against running only the tests a change reaches. On a PR that changes code, the unit tests finish long before the e2e jobs, so picking tests saves no waiting. Most changes reach most tests anyway: `tests/conftest.py` imports both of `lib/`'s import cycles. For the same reason, moving the tests to Mojo isn't worth it.

Anything that needs real infrastructure runs on the self-hosted lab runner, from `main` only ([CLAUDE.md](CLAUDE.md), "Test in CI, on the right runner"). [hack/lab/README.md](hack/lab/README.md) has the lab, its workflows, and their environments, secrets and variables.

## Repository layout

The archive carries only the paths in `build/package.py`'s `SOURCES`: the entrypoint, `VERSION`, `bundle.lock`, `lib/`, `schema/`, `charts/`, `addons/`, two scripts from `hack/`, `README.md`, `docs/` and `examples/`, plus its payload. Everything else stays in the repository.

```text
dciab                    the entrypoint
VERSION                  the release being developed, as SemVer; configs must match it (spec.bundleVersion)
bundle.lock              every pinned version and checksum: Kubernetes, CAPI and providers, images, charts, tools
schema/                  JSON Schema for dciab.yaml
lib/                     one package per command (dciab_validate, dciab_media, dciab_services, dciab_hypervisors,
                         dciab_seed, dciab_status, ...) and lib/steps/*.sh
charts/                  capi-clusterclasses (ClusterClasses, in frozen revisions) and capi-cluster (one cluster)
addons/                  Cilium, Longhorn, CSI drivers, the vSphere CPI, kubelet-csr-approver
examples/                complete site configs
docs/                    the product docs: operators' pages, reference, roadmap, versioning, ADRs (adr/)
images/                  image recipes: node-bootc (nodes), day0-chrony, backup, pve-assistant,
                         bootstrap-bootc (the appliance), usb (the DCiaB stick), lab-runner (test tooling)
build/                   the archive build and the release (build/README.md)
hack/                    checks, the kind e2e test, lab CI (hack/lab/README.md) and Redfish tooling
handoff/                 planner and runner tasks and reports
tests/                   the pytest suite
```

## Writing docs

`README.md`, `docs/` and component READMEs ship to sites, so they describe DCiaB for any site: lab specifics go in [hack/lab/README.md](hack/lab/README.md), and run-specific steps in `handoff/` tasks. [docs/ROADMAP.md](docs/ROADMAP.md) is the one place that says what is built; other pages link to it. A shipped page links to a repository-only path by its GitHub URL (`https://github.com/TrevorBenson/dciab/blob/main/...`).

## How DCiaB is built

DCiaB is built by two agents: a planner that writes the code and docs, and a runner that runs tasks against real infrastructure.

| Page | What it covers |
| --- | --- |
| [CLAUDE.md](CLAUDE.md) | The rules for any change: branches, frozen class revisions, `bundle.lock`, product docs versus lab notes, tests in CI |
| [handoff/README.md](handoff/README.md) | How the planner and the runner hand work over; each role's rules are in `RUNNER.md` and `PLANNER.md` |
| [hack/lab/README.md](hack/lab/README.md) | The lab and its CI: workflows, scripts, environments, secrets and variables, Proxmox tokens |
| [build/README.md](build/README.md) | The archive build: image inventory, payload, packaging and signing |
| [docs/RELEASING.md](docs/RELEASING.md) | Cutting a release |
| [docs/VERSIONING.md](docs/VERSIONING.md) | Release names and their SemVer versions, the config schema, class revisions, charts and pins |
