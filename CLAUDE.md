# Working on DCiaB (for AI agents)

Read `README.md` for what DCiaB is, and `docs/ROADMAP.md` for what exists today and what doesn't. Don't assume a bootstrap step exists because the README lists it. The roadmap's checkboxes are the source of truth.

## Two agents, one repo

DCiaB is built by a **planner** (Claude in a cloud session: writes the code and docs, can't reach the lab) and a **runner** (Claude Code on Trevor's workstation: runs tasks against real infrastructure). They hand work over through `handoff/` ([handoff/README.md](handoff/README.md) has the protocol).

- **If you are the runner** (Claude Code on Trevor's machine), you only run tasks from `handoff/tasks/` and report in `handoff/reports/`. Read **`handoff/RUNNER.md`** first. When Trevor says "run handoff task NNNN", follow that task file and those rules. Don't change code, charts, classes or docs. Report what's wrong instead.
- **If you are the planner,** read **`handoff/PLANNER.md`** before you write, retry or archive a task, or pick up a report. Other work needs neither handoff page.

## Rules for any change

- **Use a branch and a PR for every change.** Never push to `main`.
- **Releases are `rNalphaM`, `rNbetaM` and `rN`**, with SemVer `N.0.0-alpha.M`, `N.0.0-beta.M` and `N.0.0` in `VERSION` ([docs/VERSIONING.md](docs/VERSIONING.md)). Development is on `r1alpha` (Day 0). Give every new issue a `day0`, `day1` or `day2` label (or `tooling` for CI and repository work) and, once it is scheduled, the milestone of its stage (`r1alpha`, `r1beta`, `r1`). Work outside the current stage's scope still goes to its own stage's milestone.
- **Never edit a released ClusterClass revision** (`charts/capi-clusterclasses/classes/rN/`). Read `docs/VERSIONING.md` first. CI enforces it.
- **Every version lives in `bundle.lock`.** Never inline a version in a chart or script.
- **Docs follow the design, not the code.** When a review finding (an agent's, CodeRabbit's or anyone's) says the code differs from a doc, don't change the doc to match the code until you've checked the ADRs, or asked Trevor, whether the code is the intended design. If it isn't, keep the doc's design, file an issue for the code (with the ADR it misses), and add an unticked line to `docs/ROADMAP.md`, the only page that says what's built. Only a doc that was wrong about the design gets corrected.
- **Product docs stay product-focused.** `README.md`, `docs/` and component READMEs describe DCiaB for any site. Lab specifics belong with the lab tooling: the lab and its CI in [hack/lab/README.md](hack/lab/README.md), its addresses in the repository variable `LAB_NETWORK`, its credentials in the lab environments' secrets. Runner tasks and reports stay under `handoff/`; see [handoff/README.md](handoff/README.md#product-docs-vs-test-context).
- **Never commit secrets, built images, ISOs or large binaries.** Node images are built from the recipe in `images/node-bootc/` by CI on the lab runner: `lab-template.yml` makes the lab's Proxmox template, and `lab-node-image.yml` publishes the disks to GHCR, pinned in `bundle.lock` (`nodeImages.published`) once published. Use what CI builds; don't build images by hand.
- **Before pushing, run `hack/check.sh`**: what CI's quick jobs run (the CRDs, the pytest suite, `hack/lint.sh`, the config and CLI docs checks, the complexity ratchet and the frozen-classes check). It fails if a test CI runs was skipped. It only warns when a `pin_lag` test fails, which is expected after a recipe change until CI's published image is pinned in a follow-up PR: never hand-edit a pin to pass it. Pass `--allow-skips` when a tool such as helm can't be installed. `git config core.hooksPath .githooks` runs it before every push.
- **Test in CI, on the right runner.** Every change adds or updates the CI that proves it, so the result is a pass or fail in GitHub Actions, not an agent session.
  - **Hosted runners** (`.github/workflows/ci.yml`): unit tests, schema and validate, chart renders, the kind e2e, the seed and services jobs. Anything that needs no real infrastructure.
  - **The self-hosted lab runner** (`runs-on: [self-hosted, dciab-lab]`): anything that needs real infrastructure. Usually a reusable `lab-*.yml` that `lab.yml` chains, or its own `workflow_dispatch` entry point. `tests/test_lab_runner.py` enforces the trigger, concurrency and pinning rules ([images/lab-runner/README.md](images/lab-runner/README.md) explains them); also give jobs `permissions: contents: read` and clean up what they create. Lab workflows run from `main` only, so the PR says which lab run proves it after merge.
  - **Handoff tasks** only for what CI can't do: human gates, physical media, hardware the lab doesn't have, or a one-off spike (`handoff/PLANNER.md`).

## Keep it simple

DCiaB sets up a whole data center; the operator's path through it should stay as short as the topic allows. Before adding a command, a flag or a config key, ask whether a default from the config, or a rerun of an existing step, would do. A pivot from a Day 0 service to the site's (or to MGMT's) is a config change and a rerun, not a new command. `hack/complexity.sh` caps a function's cognitive complexity at 25 (older functions over it, in `complexipy-snapshot.json`, may only get simpler), and `tests/test_simplicity.py` caps an operator page (`README.md` and `docs/*.md`) at 250 lines.

## Where things are

| Path | What |
| --- | --- |
| `bundle.lock` | Every pinned version and checksum |
| `keys/` | The release public key (`docs/RELEASING.md`) |
| `schema/`, `lib/dciab_validate/` | Site config schema and `dciab validate` |
| `charts/capi-clusterclasses/` | ClusterClasses (vSphere, Proxmox, Metal3), in frozen revisions |
| `charts/capi-cluster/` | One cluster: Cluster topology + node IP pools |
| `images/node-bootc/` | Node image, the chosen recipe: Rocky 10 bootc (RESF SIG recipe) with CRI-O; disks for Proxmox and others |
| `images/lab-runner/` | Self-hosted Actions runner for infrastructure tests (test tooling, never in the archive) |
| `dciab`, `lib/` | The CLI and its steps (`lib/dciab_*` per command, `lib/steps/` shell steps) |
| `addons/` | Cluster add-ons (Cilium, CSI, Longhorn, kubelet CSR approver, vSphere CPI) |
| `examples/` | Example site configs (`dciab.yaml`) |
| `build/` | The archive build (`build/README.md`) |
| `tests/` | pytest suite; many tests enforce the rules above |
| `hack/` | Lint (`hack/lint.sh`), checks, the kind e2e (`hack/e2e/run.sh`) and lab scripts (`hack/lab/`) |
| `.github/workflows/` | `ci.yml` (hosted), `lab*.yml` (self-hosted lab runner), archive and release |
| `handoff/` | Planner ↔ runner tasks and reports; finished ones in `handoff/ARCHIVE.md` |
| `docs/` | Components (what a site runs), roadmap, versioning, ADRs |
| `docs/diagrams/` | Excalidraw sources and their PNGs (`hack/render_diagrams.py`) |
