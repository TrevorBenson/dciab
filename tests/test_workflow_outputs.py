"""Steps that write $GITHUB_OUTPUT or $GITHUB_ENV from a command (#409).

`echo "tag=$(cmd)" >> "$GITHUB_OUTPUT"` exits with echo's status, not cmd's, even under
`set -e`, so a failed cmd writes an empty value and the step passes: a flake in
images/pve-assistant/build.sh showed up only later as `podman run ... ''` exit 125. Every such
value goes into a variable first (`v="$(cmd)"` fails the step under bash -e), then out.
"""

import os
import re
import subprocess

import pytest
import yaml
from conftest import ROOT

WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml"))
# echo or printf with a command substitution in its arguments, appended to an output file.
HIDDEN = re.compile(r"""^\s*(echo|printf)\b[^#\n]*\$\([^#\n]*>>\s*"?\$\{?GITHUB_(OUTPUT|ENV)\b""", re.M)


def runs():
    for f in WORKFLOWS + sorted((ROOT / ".github/actions").rglob("action.yml")):
        doc = yaml.safe_load(f.read_text())
        for name, job in (doc.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if "run" in step:
                    yield f"{f.name}:{name}:{step.get('name', step['run'][:40])}", step
        for step in (doc.get("runs") or {}).get("steps") or []:
            if "run" in step:
                yield f"{f.name}:{step.get('name', step['run'][:40])}", step


# Not fixed yet, on purpose: lab-runner-image.yml has no "already published" skip before its
# build, and a change to the workflow starts it on merge, so editing it costs the lab runner an
# hour's rebuild that publishes nothing. A failed runner-image-id.sh there still fails the
# publish (an empty tag is no reference GHCR can read), only an hour late. Fix it with that skip.
KNOWN = {"lab-runner-image.yml:image:Tag"}


def test_no_step_hides_a_failed_command_in_an_output_line():
    found = {where for where, step in runs() if HIDDEN.search(step["run"])}
    assert found <= KNOWN, f"assign to a variable first, then echo it (#409): {sorted(found - KNOWN)}"
    assert found == KNOWN, f"fixed: drop {sorted(KNOWN - found)} from KNOWN"


def test_the_pattern_catches_the_line_from_409():
    assert HIDDEN.search('echo "tag=$(images/pve-assistant/build.sh --print-pins)" >> "$GITHUB_OUTPUT"')
    assert HIDDEN.search('  echo "X=$(cmd)" >> $GITHUB_ENV')
    assert not HIDDEN.search('tag="$(cmd)"\necho "tag=$tag" >> "$GITHUB_OUTPUT"')
    assert not HIDDEN.search('hack/ci/changes.sh "$EVENT" >> "$GITHUB_OUTPUT"')


def _ci_step(job, name):
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    return next(s for s in ci["jobs"][job]["steps"] if s.get("name") == name)


def _job_with_step(workflow, name):
    wf = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())
    for job in wf["jobs"].values():
        for step in job.get("steps") or []:
            if step.get("name") == name:
                return step
    raise KeyError(name)


@pytest.mark.parametrize("workflow,name,script,out", [
    ("ci.yml", "Build the assistant image (prints the pins it used)", "images/pve-assistant/build.sh", "GITHUB_OUTPUT"),
    ("ci.yml", "Build", "images/day0-chrony/build.sh", "GITHUB_OUTPUT"),
    ("ci.yml", "Fetch the CRDs pinned in bundle.lock", "hack/fetch_crds.py", "GITHUB_ENV"),
    ("lab-node-image.yml", "Tag", "hack/lab/node-image-id.sh", "GITHUB_OUTPUT"),
])
def test_a_failed_command_fails_the_step_and_writes_nothing(tmp_path, workflow, name, script, out):
    run = _job_with_step(workflow, name)["run"]
    assert script in run
    work = tmp_path / "work"
    fake = work / script
    fake.parent.mkdir(parents=True)
    fake.write_text("#!/bin/sh\necho 'download.proxmox.com: 503' >&2\nexit 7\n")
    fake.chmod(0o755)
    # python runs the fake too (python hack/fetch_crds.py), through a shim on PATH.
    shim = tmp_path / "bin"
    shim.mkdir()
    for py in ("python", "python3"):
        (shim / py).write_text('#!/bin/sh\ncase "$1" in -c) exec /usr/bin/env python3 "$@";; *) exec "$@";; esac\n')
        (shim / py).chmod(0o755)
    (work / "bundle.lock").write_text("kubernetes: {version: v1}\n")
    target = tmp_path / "out"
    target.touch()
    env = {**os.environ, "PATH": f"{shim}:{os.environ['PATH']}", out: str(target)}
    # GitHub runs a run: block with bash -e (no shell: given).
    r = subprocess.run(["bash", "-e", "-c", run], capture_output=True, text=True, cwd=work, env=env)
    assert r.returncode != 0, r.stdout + r.stderr
    assert target.read_text() == "", target.read_text()


def test_the_pve_assistant_tag_is_written_when_the_build_prints_one(tmp_path):
    run = _ci_step("pve-assistant", "Build the assistant image (prints the pins it used)")["run"]
    fake = tmp_path / "images/pve-assistant/build.sh"
    fake.parent.mkdir(parents=True)
    fake.write_text('#!/bin/sh\n[ "$1" = --print-pins ] && echo pins >&2; echo localhost/dciab/pve-assistant:x\n')
    fake.chmod(0o755)
    target = tmp_path / "out"
    target.touch()
    r = subprocess.run(["bash", "-e", "-c", run], capture_output=True, text=True, cwd=tmp_path,
                       env={**os.environ, "GITHUB_OUTPUT": str(target)})
    assert r.returncode == 0, r.stderr
    assert target.read_text() == "tag=localhost/dciab/pve-assistant:x\n"
