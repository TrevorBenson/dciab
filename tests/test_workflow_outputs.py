"""Steps that write $GITHUB_OUTPUT or $GITHUB_ENV from a command (#409).

`echo "tag=$(cmd)" >> "$GITHUB_OUTPUT"` exits with echo's status, not cmd's, even under
`set -e`, so a failed cmd writes an empty value and the step passes: a flake in
images/pve-assistant/build.sh showed up only later as `podman run ... ''` exit 125. Every such
value goes into a variable first (`v="$(cmd)"` fails the step under bash -e), then out.
"""

import os
import re
import subprocess
import sys

import pytest
import yaml
from conftest import ROOT

WORKFLOWS = sorted((ROOT / ".github/workflows").glob("*.yml"))
# A command substitution: $(...) but not arithmetic $((...)), or backticks.
_SUB = r"(?:\$\((?!\()|`)"
# Any character but a comment's #: a # is a comment only at the start of a word, so ${v#prefix}
# before the substitution doesn't end the match.
_NC = r"(?:[^#\n]|(?<=\S)#)"
_OUT = r"\$\{?GITHUB_(?:OUTPUT|ENV)\b"
# echo or printf with a command substitution in its arguments, appended to an output file
# (>> or tee), or inside a { ...; } group whose output is appended to one.
HIDDEN = re.compile(rf"""^\s*(?:echo|printf)\b{_NC}*{_SUB}{_NC}*(?:>>\s*|\|\s*tee\s+(?:-a\s+|--append\s+)?)"?{_OUT}""", re.M)
_GROUP = re.compile(rf"""(?:^|[;&|]\s*)\s*\{{\s(.*?)(?:^|;)\s*\}}\s*>>\s*"?{_OUT}""", re.M | re.S)
_GROUP_ECHO = re.compile(rf"""(?:^|[;&|])\s*(?:echo|printf)\b{_NC}*{_SUB}""", re.M)
# Not caught (none in use; write them the same way, a variable first): a heredoc
# (cat <<EOF >> "$GITHUB_OUTPUT" with $(cmd) in its body), exec >> "$GITHUB_OUTPUT", and an
# output file reached through another name or variable.


def hides(run: str) -> bool:
    return bool(HIDDEN.search(run) or any(_GROUP_ECHO.search(m.group(1)) for m in _GROUP.finditer(run)))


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


# Steps not fixed yet (none now: lab-runner-image.yml's Tag was the last, fixed with its skip, #415).
KNOWN: set[str] = set()


def test_no_step_hides_a_failed_command_in_an_output_line():
    found = {where for where, step in runs() if hides(step["run"])}
    assert found <= KNOWN, f"assign to a variable first, then echo it (#409): {sorted(found - KNOWN)}"
    assert found == KNOWN, f"fixed: drop {sorted(KNOWN - found)} from KNOWN"


@pytest.mark.parametrize("line", [
    'echo "tag=$(images/pve-assistant/build.sh --print-pins)" >> "$GITHUB_OUTPUT"',
    '  echo "X=$(cmd)" >> $GITHUB_ENV',
    'echo "X=${v#a}$(cmd)" >> "$GITHUB_ENV"',                 # a # that isn't a comment
    'echo "X=`cmd`" >> "$GITHUB_ENV"',
    'echo "X=$((1 + 2)) $(cmd)" >> "${GITHUB_OUTPUT}"',
    'printf "X=%s\\n" "$(cmd)" | tee -a "$GITHUB_OUTPUT"',
    '{ echo "a=$(cmd)"; echo b=1; } >> "$GITHUB_OUTPUT"',
    '{\n  echo "a=$(cmd)"\n  echo b=1\n} >> "$GITHUB_OUTPUT"',
])
def test_the_pattern_catches_a_hidden_failure(line):
    assert hides(line)


@pytest.mark.parametrize("line", [
    'tag="$(cmd)"\necho "tag=$tag" >> "$GITHUB_OUTPUT"',
    'hack/ci/changes.sh "$EVENT" >> "$GITHUB_OUTPUT"',
    'echo "n=$((a + 1))" >> "$GITHUB_OUTPUT"',               # arithmetic runs no command
    'echo "x=1" >> "$GITHUB_OUTPUT"  # not $(this)',
    'echo "x=$v" | tee -a "$GITHUB_OUTPUT"',
    '[[ -n "$t" ]] || { echo "::error::no tag $(date)"; exit 1; }\necho "t=$t" >> "$GITHUB_OUTPUT"',
    '{ echo "a=$v"; echo b=1; } >> "$GITHUB_OUTPUT"',
])
def test_the_pattern_leaves_safe_lines_alone(line):
    assert not hides(line)


def _step(workflow, job, name):
    """The step by its job id and its name: a name alone can match another job's step."""
    wf = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text())
    return next(s for s in wf["jobs"][job]["steps"] if s.get("name") == name)


LOCK = "kubernetes: {version: v1}\ntools: {helm: v3}\nredfishTesting: {mockupServer: {requirements: req.txt}}\n"
NO_HELM = "kubernetes: {version: v1}\n"
NO_K8S = "tools: {helm: v3}\n"
CHRONY, ASSISTANT = "images/day0-chrony/build.sh", "images/pve-assistant/build.sh"
EMULATED = "This branch's chrony and proxmox-auto-install-assistant images (root's podman)"


# (workflow, job, step, the output line it writes, scripts that fail / succeed, bundle.lock).
# The ok scripts let the step reach the failing one; the output line proves it's the step meant.
@pytest.mark.parametrize("workflow,job,name,out,fail,ok,lock", [
    ("ci.yml", "pve-assistant", "Build the assistant image (prints the pins it used)",
     'echo "tag=$tag" >> "$GITHUB_OUTPUT"', [ASSISTANT], [], LOCK),
    ("ci.yml", "day0-chrony", "Build", 'echo "tag=$tag" >> "$GITHUB_OUTPUT"', [CHRONY], [], LOCK),
    ("ci.yml", "charts", "Fetch the CRDs pinned in bundle.lock",
     'echo "CRDS=$crds" >> "$GITHUB_ENV"', ["hack/fetch_crds.py"], [], LOCK),
    # python -c fails on its own: bundle.lock has no tools.helm.
    ("ci.yml", "charts", "Read the Helm version from bundle.lock",
     'echo "helm=$helm" >> "$GITHUB_OUTPUT"', [], [], NO_HELM),
    ("ci.yml", "redfish-mockups", "The pinned Mockup Server, its requirements and DMTF's mockups",
     'echo "DCIAB_REDFISH_MOCKUPS=$mockups" >> "$GITHUB_ENV"', ["hack/redfish/fetch.py"], [], LOCK),
    ("hypervisors-emulated.yml", "emulated", EMULATED,
     'echo "DCIAB_CHRONY_IMAGE=$chrony" >> "$GITHUB_ENV"', [CHRONY], [ASSISTANT], LOCK),
    ("hypervisors-emulated.yml", "emulated", EMULATED,
     'echo "DCIAB_PVE_ASSISTANT_IMAGE=$assistant" >> "$GITHUB_ENV"', [ASSISTANT], [CHRONY], LOCK),
    ("lab-node-image.yml", "image", "Tag", 'echo "tag=$tag" >> "$GITHUB_OUTPUT"', ["hack/lab/node-image-id.sh"], [], LOCK),
    ("lab-runner-image.yml", "image", "Tag", 'echo "tag=$tag" >> "$GITHUB_OUTPUT"', ["hack/lab/runner-image-id.sh"], [], LOCK),
    # The tag script succeeds, so the step reaches k8s; python -c fails: no kubernetes.version.
    ("lab-node-image.yml", "image", "Tag", 'echo "k8s=$k8s" >> "$GITHUB_OUTPUT"', [], ["hack/lab/node-image-id.sh"], NO_K8S),
], ids=["pve-assistant", "day0-chrony", "charts-crds", "charts-helm", "redfish", "emulated-chrony",
        "emulated-assistant", "node-image-tag", "runner-image-tag", "node-image-k8s"])
def test_a_failed_command_fails_the_step_and_writes_nothing(tmp_path, workflow, job, name, out, fail, ok, lock):
    run = _step(workflow, job, name)["run"]
    assert out in run
    work = tmp_path / "work"
    work.mkdir()
    for script in fail + ok:
        assert script in run
        fake = work / script
        fake.parent.mkdir(parents=True, exist_ok=True)
        body = "echo 'download.proxmox.com: 503' >&2\nexit 7" if script in fail else "echo value"
        fake.write_text(f"#!/bin/sh\n{body}\n")
        fake.chmod(0o755)
    # python runs the fakes too (python hack/fetch_crds.py), through a shim on PATH; python -c
    # runs this Python. sudo runs its command; pip installs nothing.
    shim = tmp_path / "bin"
    shim.mkdir()
    for py in ("python", "python3"):
        (shim / py).write_text(f'#!/bin/sh\ncase "$1" in -c) exec "{sys.executable}" "$@";; *) exec "$@";; esac\n')
    (shim / "sudo").write_text('#!/bin/sh\nexec "$@"\n')
    (shim / "pip").write_text("#!/bin/sh\nexit 0\n")
    for f in shim.iterdir():
        f.chmod(0o755)
    (work / "bundle.lock").write_text(lock)
    target = tmp_path / "out"
    target.touch()
    var = "GITHUB_ENV" if "GITHUB_ENV" in out else "GITHUB_OUTPUT"
    env = {**os.environ, "PATH": f"{shim}:{os.environ['PATH']}", var: str(target), "RUNNER_TEMP": str(tmp_path)}
    # GitHub runs a run: block with bash -e (no shell: given).
    r = subprocess.run(["bash", "-e", "-c", run], capture_output=True, text=True, cwd=work, env=env)
    assert r.returncode != 0, r.stdout + r.stderr
    assert target.read_text() == "", target.read_text()


def test_the_pve_assistant_tag_is_written_when_the_build_prints_one(tmp_path):
    run = _step("ci.yml", "pve-assistant", "Build the assistant image (prints the pins it used)")["run"]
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


def test_runner_image_tag_step_refuses_an_empty_tag(tmp_path):
    """The tag script exiting 0 with no output fails the step and writes nothing (#415)."""
    run = _step("lab-runner-image.yml", "image", "Tag")["run"]
    work = tmp_path / "work"
    fake = work / "hack/lab/runner-image-id.sh"
    fake.parent.mkdir(parents=True)
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    out = tmp_path / "out"
    out.write_text("")
    r = subprocess.run(["bash", "-e", "-c", run], cwd=work, capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin", "GITHUB_OUTPUT": str(out)})
    assert r.returncode != 0 and out.read_text() == ""
