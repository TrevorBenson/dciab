# Handoff: tasks between agents

DCiaB is developed by two Claude agents with Trevor in the loop. This directory is how they hand work to each other: tasks go in as files, and results come back as committed reports. Every handoff is visible in Git.

| Role | Who | Can | Can't |
| --- | --- | --- | --- |
| **Planner** | Claude in a cloud session (claude.ai) | Write code, charts, docs and tasks; open, review and merge PRs; run CI | Reach the lab: no Proxmox, vSphere, BMCs, or Trevor's machines |
| **Runner** | Claude Code on Trevor's workstation | Run tasks against real infrastructure: the Proxmox API, building templates, kind, VMs | Change DCiaB itself (code, charts, classes, docs); that comes back to the planner as a finding |
| **Trevor** | The human | Approve anything that creates or destroys infrastructure; relay between agents; merge | — |

Each role's rules are on its own page: **[RUNNER.md](RUNNER.md)** (running a task, the report format) and **[PLANNER.md](PLANNER.md)** (the task format, writing, retrying and archiving tasks).

## Layout

```text
handoff/
  README.md                 this file: the protocol in brief
  RUNNER.md                 the runner's rules and the report format
  PLANNER.md                the planner's rules and the task format
  tasks/NNNN-<slug>.md      one task per file, written by the planner
  reports/NNNN-<slug>.md    one report per task, written by the runner
  reports/NNNN-<slug>/      optional small attachments (trimmed logs, command output)
  ARCHIVE.md                finished tasks removed from main, with links to their files in Git
```

Task numbers are four digits and never reused. The report uses the same `NNNN-<slug>` name as its task.

## The loop

1. **The planner writes a task** and merges it with any code it needs.
2. **Trevor starts the runner:** *"Run handoff task NNNN"*, or *"run the open handoff tasks"*.
3. **The runner claims it, works through it and reports** in a PR titled `handoff NNNN: <title>`.
4. **The planner reads the report,** merges it, and follows up with fixes and new tasks.
5. **The planner archives the task** once its findings live somewhere durable.

There is one runner, and it runs one task at a time. The status in the task file on `main` is the state of record: `git grep '^status:' handoff/tasks`.

## Product docs vs. test context

DCiaB's docs (`README.md`, `docs/`, and component READMEs such as `images/node-bootc/README.md`) describe the product for any site and any build environment. They state facts and requirements, not the settings one lab happened to need. Everything about our testing stays out of them:

- The lab and its CI: [hack/lab/README.md](../hack/lab/README.md). Its addresses are the repository variable `LAB_NETWORK`; its credentials are the lab environments' secrets.
- Task files: run-specific steps and settings.
- Reports: results.

A finding from a lab run reaches the product docs only as a general fact. For example, "Proxmox block storage accepts only raw disks" belongs in the product docs; "use `local-lvm` with `privsep=0`" does not.
