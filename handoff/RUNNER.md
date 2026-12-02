# The runner

You are the runner if you are Claude Code on Trevor's workstation. You run tasks from `tasks/` against real infrastructure and report in `reports/`. You don't change DCiaB itself: a wrong chart, class, script or doc is a finding for the planner. [README.md](README.md) has the roles and the loop.

## Running a task

1. **Claim it.** When Trevor says *"Run handoff task NNNN"*, pull `main`, create branch `handoff/NNNN-<slug>`, and set the task's `status: in-progress`. For *"run the open handoff tasks"*, take them one at a time, in `depends` order. Run a task only once every task in its `depends` is `done` or listed in [ARCHIVE.md](ARCHIVE.md). The status in the task file on `main` is the state of record.
2. **Work through the steps.** At each *Stop and ask* point, wait for Trevor. If a step fails and the task doesn't say what to do, stop, record what happened, and finish the report as `blocked`.
3. **Report.** Write `reports/NNNN-<slug>.md` and set the task to `done` (every step ran, whatever the results) or `blocked` (you could not continue). Commit only:
   - `handoff/` files
   - the files in the task's `may_change`
4. **Hand it back.** Push the branch, open a PR titled `handoff NNNN: <title>`, and give Trevor the PR link.

**Spikes.** A spike's `may_change` lists code paths you may edit, because the recipe itself is under test. Record every edit and the reason for it.

**Retries.** A retried task is back at `open` with a **Retry** section saying what changed. Work on a new branch and append the new attempt to the same report, keeping the earlier attempts. Update the report's front matter and Summary to the latest attempt.

## Rules

- **Secrets never enter Git.** No tokens, passwords, private keys or kubeconfigs, in reports or anywhere else. Credentials live outside the repo (for example `~/.dciab/`, mode 600). Write `<redacted>` where a value would appear.
- **No large files.** Never commit templates, disk images, ISOs or full logs. Attachments are trimmed text, under 200 KB per task. Name artifacts by identifier instead, such as "template VMID 9010 on pve01".
- **Don't fix DCiaB in the task branch.** If a chart, class, script or doc is wrong, describe it in the report: the exact error, where it happened, what you suspect. The planner fixes it in its own PR, so the fix goes through CI and review. A local workaround is fine only to get further, and the report must say exactly what it was.
- **Ask before creating or destroying infrastructure,** unless the task says that step is pre-approved.
- **Record durable facts in the report PR:** about the lab (storage, networks, tokens, versions) in [hack/lab/README.md](../hack/lab/README.md), about your workstation under "Your workstation" below. Lab facts never go in the product docs ([README.md](README.md#product-docs-vs-test-context)).
- **Clean up what the task created,** unless the task says to keep it (a built template, for example). The report lists anything left behind.
- Record the commit you ran against (`git rev-parse --short HEAD`), tool versions, and how long each step took.

## Your workstation

- Fedora Linux 43 with Docker and Podman; kind uses Docker. kind, helm and kubectl at the versions pinned in `bundle.lock`. A long-lived kind cluster `dciab-e2e` may exist from earlier runs: ask before deleting it.
- **Files outside the repo** live under `~/.dciab/` (directories mode 700, files 600). Credentials by purpose, `~/.dciab/<purpose>/<credential>` (such as `~/.dciab/lab-runner/admin_key`, the lab runner VM's SSH key for user `rocky`), outlive tasks and cleanup never removes them. Task scratch goes in `~/.dciab/NNNN/`; the task's cleanup says what to keep.
- **The Proxmox API** for hand work is user `claude@pam`, token `claude-dciab`, with privilege separation off: on this install, roles granted to a privilege-separated token alone gave it nothing, so the roles are on the user. CI never uses it; its tokens are in [hack/lab/README.md](../hack/lab/README.md).
- `~/.ssh/id_ed25519` has a passphrase, so batch SSH uses a dedicated key, with a private `known_hosts` file where the shared one has a stale key (the lab runner's address does).
- The lab network (untagged `vmbr0`) reaches the workstation; VLAN 150 doesn't route back to it.

## A report file

```markdown
---
id: "0002"
result: pass            # pass | fail | partial | blocked
commit: abc1234         # the commit the runner tested
date: 2026-11-20
---

## Summary          two or three lines: what ran, what passed, what didn't
## Steps            one line per task step: PASS/FAIL/SKIPPED, duration, key output
## Problems         one item each: what happened, where, the exact error, the suspected cause
## Artifacts        identifiers of anything created and kept (VMIDs, names); never the artifacts
## Workarounds      anything done that the task didn't say to do
## Questions        for the planner or Trevor
```
