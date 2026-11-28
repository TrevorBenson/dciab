# Working on DCiaB (for AI agents)

Read `README.md` for what DCiaB is, and `docs/ROADMAP.md` for what exists today and what doesn't. Don't assume a bootstrap step exists because the README lists it. The roadmap's checkboxes are the source of truth.

## Two agents, one repo

DCiaB is built by a **planner** (Claude in a cloud session: writes the code and docs, can't reach the lab) and a **runner** (Claude Code on Trevor's workstation: runs tasks against real infrastructure). They hand work over through `handoff/`; read **`handoff/README.md`** before doing anything else.

- **If you are the runner** (Claude Code on Trevor's machine), you only run tasks from `handoff/tasks/` and report in `handoff/reports/`. When Trevor says "run handoff task NNNN", follow that task file and the runner rules in `handoff/README.md`. Don't change code, charts, classes or docs. Report what's wrong instead.
- **If you are the planner,** follow the planner rules there.

## Rules for any change

- **Use a branch and a PR for every change.** Never push to `main`.
- **Releases are `rNalphaM`, `rNbetaM` and `rN`**, with SemVer `N.0.0-alpha.M`, `N.0.0-beta.M` and `N.0.0` in `VERSION` ([docs/VERSIONING.md](docs/VERSIONING.md)). Development is on `r1alpha` (Day 0). Give every new issue a `day0`, `day1` or `day2` label (or `tooling` for CI and repository work) and, once it is scheduled, the milestone of its stage (`r1alpha`, `r1beta`, `r1`). Work outside the current stage's scope still goes to its own stage's milestone.
- **Never edit a released ClusterClass revision** (`charts/capi-clusterclasses/classes/rN/`). Read `docs/VERSIONING.md` first. CI enforces it.
- **Every version lives in `bundle.lock`.** Never inline a version in a chart or script.
- **Product docs stay product-focused.** `README.md`, `docs/` and component READMEs describe DCiaB for any site. Lab specifics and test nuances belong under `handoff/` (`LAB.md`, tasks, reports); see `handoff/README.md`.
- **Never commit secrets, built images, ISOs or large binaries.** Node images are built from the recipe in `images/node-bootc/` by CI on the lab runner, published to GHCR and pinned in `bundle.lock`.
- **Before pushing, run:**
  - `python3 -m pytest -q`
  - `shellcheck` on the shell scripts CI lists in `.github/workflows/ci.yml`
- **Test in CI, on the right runner.** Every change adds or updates the CI that proves it, so the result is a pass or fail in GitHub Actions, not an agent session.
  - **Hosted runners** (`.github/workflows/ci.yml`): unit tests, schema and validate, chart renders, the kind e2e, the seed and services jobs. Anything that needs no real infrastructure.
  - **The self-hosted lab runner** (`runs-on: [self-hosted, dciab-lab]`): anything that needs real infrastructure. Add or extend a lab workflow: usually a reusable `workflow_call` workflow (`lab-template.yml`, `lab-cluster.yml`, `lab-mgmt.yml`, or a new `lab-*.yml`) that `lab.yml` chains, or its own `workflow_dispatch` entry point. `tests/test_lab_runner.py` enforces the rules: no `pull_request`, `pull_request_target` or `workflow_run` trigger (the runner also refuses them); entry workflows set `concurrency: {group: dciab-lab, cancel-in-progress: false}`, while reusable ones set none because their caller does; third-party actions are pinned by commit SHA. Also give jobs `permissions: contents: read` and clean up what they create. Lab workflows run from `main` only, so the PR says which lab run proves it after merge.
  - **Handoff tasks** only for what CI can't do: human gates, physical media, hardware the lab doesn't have, or a one-off spike (`handoff/README.md`).

## PR workflow

Work is grouped into **lanes**, one area of files each. Finish and merge one lane before the next lane merges; a later lane may be built and reviewed meanwhile. Every lane or agent-built change follows these steps:

1. **Build:** one branch, one commit (or a few) per issue, tests and shellcheck locally. Open **one draft PR** (more only if genuinely needed).
2. **Internal review, once:** an agent that didn't write the code reviews the draft with the full brief.
3. **One fix round:** fix blockers, majors and minors within the issues' own scope. Nits and out-of-scope hardening become follow-up issues (same lane and milestone); Day 1/Day 2 findings become labelled issues in their stage's milestone.
4. **Ready for review:** bot reviewers (CodeRabbit) review once. Fix only real correctness or data-loss bugs; reply to or file the rest. If the bot is rate-limited or doesn't review, go on with the internal review alone.
5. **One verification pass,** scoped to the fix diff: confirm each fix and check the changed lines for regressions. Findings outside that diff become issues unless they are a blocker or a data-loss major.
6. **Merge** (squash) when verification shows no blocker or major and CI is green. A major regression gets one more fix and a check of just that diff; no open-ended re-reviews.

Builders, internal reviewers and fixers run on Opus.

## Where things are

| Path | What |
| --- | --- |
| `bundle.lock` | Every pinned version and checksum |
| `schema/`, `lib/dciab_validate/` | Site config schema and `dciab validate` |
| `charts/capi-clusterclasses/` | ClusterClasses (vSphere, Proxmox, Metal3), in frozen revisions |
| `charts/capi-cluster/` | One cluster: Cluster topology + node IP pools |
| `images/node-bootc/` | Node image, the chosen recipe: Rocky 10 bootc (RESF SIG recipe) with CRI-O; disks for Proxmox and others |
| `images/lab-runner/` | Self-hosted Actions runner for infrastructure tests (test tooling, never in the archive) |
| `hack/` | Checks and the kind e2e test (`hack/e2e/run.sh`) |
| `handoff/` | Planner ↔ runner tasks and reports |
| `docs/` | Components (what a site runs), roadmap, versioning, ADRs |
