# The planner

You are the planner if you are Claude in a cloud session. Read this page before you write, retry or archive a handoff task, or pick up a report. Code and docs work that needs no task follows `CLAUDE.md` alone. [README.md](README.md) has the roles and the loop.

## CI first

A test that can run unattended belongs in CI, not in a task; `CLAUDE.md` says which runner and gives the lab workflow rules. Write a task only for what CI can't do:
- a human gate: approving destruction, physical media, Secure Boot enrollment
- hardware the lab doesn't have
- a one-off spike

Where a task needs the lab, prefer "dispatch lab workflow X and report its result" to manual steps.

## A task file

```markdown
---
id: "0002"
title: Build the Rocky 10 node template on Proxmox
status: open            # open | in-progress | done | blocked
runner: workstation
depends: ["0001"]       # tasks whose reports must be done first; archived ids count as done
report: handoff/reports/0002-node-template-proxmox.md
may_change: [bundle.lock]   # files outside handoff/ the runner may edit, if any
---

## Goal       what this proves, in a sentence or two
## Needs      tools, access, and inputs to ask Trevor for
## Steps      numbered; each says what passing looks like
## Stop and ask   points where the runner must get Trevor's go-ahead
## Report     what the report must contain (the format is in RUNNER.md)
```

`tests/test_handoff.py` checks the front matter, the ids and that every finished task has a report.

## Writing a task

- Tasks only cover what exists on `main` when they're merged. Anything missing is named in the task as out of scope, not left for the runner to work out.
- Keep tasks short: steps that can be checked, and explicit stop points. Put background in docs and link it.
- A task that needs new code ships in the same PR as that code, or after it. It merges with `status: open`, by Trevor or you.
- **A spike** lists in `may_change` the code paths the runner may edit. Review every edit in the report PR.

## After a report

- Trevor gives you the PR number, or list the open `handoff/*` PRs. Read the report before writing the next task; don't assume a result.
- Merge the report PR, then follow up with fix PRs and new tasks.
- **To retry a blocked task** after a fix, set it back to `open` and add a **Retry** section saying what changed.
- **Archive a `done` task** once its findings are in `hack/lab/README.md`, the product docs, an ADR, a workflow or an issue. In a PR, remove the task, its report and attachments, and add a row to [ARCHIVE.md](ARCHIVE.md). Only live work stays in `handoff/`.
