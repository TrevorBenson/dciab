"""images/lab-runner: the build plan, the job-started hook's refusals, and what the image wires up."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from conftest import shellchecked

ROOT = Path(__file__).resolve().parent.parent
HERE = ROOT / "images" / "lab-runner"
BUILD = HERE / "build.sh"
LIBEXEC = HERE / "rootfs" / "usr" / "libexec" / "dciab-lab-runner"
HOOK = LIBEXEC / "job-started.sh"
LOOP = LIBEXEC / "loop"
LOCK = yaml.safe_load((ROOT / "bundle.lock").read_text())
REPO = "TrevorBenson/dciab"


def plan(*args):
    return subprocess.run(["bash", str(BUILD), "--print", *args], capture_output=True, text=True)


def test_plan_shows_the_pins_and_the_base():
    r = plan()
    assert r.returncode == 0, r.stderr
    v = LOCK["labRunner"]["actionsRunner"]["version"]
    version = (ROOT / "VERSION").read_text().strip()
    assert f"lab runner {version}: actions runner {v}" in r.stdout
    assert f"https://github.com/actions/runner/releases/download/v{v}/actions-runner-linux-x64-{v}.tar.gz" in r.stdout
    base = LOCK["nodeImages"]["bootc"]["baseImage"] or f"localhost/dciab-rocky-bootc-base:{LOCK['nodeImages']['bootc']['manifest']}"
    assert f"base: {base}" in r.stdout
    assert f"-t localhost/dciab-lab-runner:{version} " in r.stdout
    assert "--type qcow2" in r.stdout  # the default disk
    assert LOCK["nodeImages"]["bootc"]["bootcImageBuilder"] in r.stdout


def test_plan_rejects_unknown_arguments():
    assert plan("--variant", "metal").returncode == 2


def test_actions_runner_is_pinned():
    r = LOCK["labRunner"]["actionsRunner"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", r["version"])
    assert re.fullmatch(r"[0-9a-f]{64}", r["sha256"])


def test_never_part_of_the_archive():
    sys.path.insert(0, str(ROOT / "build"))
    try:
        import package
    finally:
        sys.path.pop(0)
    assert not any(s == "images" or s.startswith("images/lab-runner") for s in package.SOURCES)


@pytest.fixture(autouse=True)
def stub_bin(tmp_path, monkeypatch):
    """logger and pkill stubs that record their arguments, ahead of the real ones on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("logger", "pkill"):
        stub = bin_dir / name
        stub.write_text(f'#!/bin/sh\necho "$*" >> "{tmp_path}/{name}.calls"\n')
        stub.chmod(0o755)
    monkeypatch.setenv("STUB_DIR", str(tmp_path))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    return tmp_path


def calls(stub_dir, name):
    f = stub_dir / f"{name}.calls"
    return f.read_text().splitlines() if f.exists() else []


def hook(**env):
    base = {"PATH": os.environ["PATH"], "DCIAB_LAB_REPO": REPO, "DCIAB_LAB_BRANCH": "main",
            "DCIAB_LAB_REFUSE_GRACE": "0",
            "GITHUB_REPOSITORY": REPO, "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main",
            "GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/lab.yml@refs/heads/main"}
    base.update(env)
    return subprocess.run(["bash", str(HOOK)], capture_output=True, text=True,
                          env={k: v for k, v in base.items() if v is not None})


@pytest.mark.parametrize("event", ["push", "schedule", "workflow_dispatch"])
def test_hook_accepts_the_branch(event):
    r = hook(GITHUB_EVENT_NAME=event)
    assert r.returncode == 0, r.stderr
    assert "accepted" in r.stdout


def test_hook_matches_the_repository_case_insensitively():
    assert hook(GITHUB_REPOSITORY=REPO.lower()).returncode == 0


@pytest.mark.parametrize("env, reason", [
    ({"GITHUB_EVENT_NAME": "pull_request"}, "event 'pull_request'"),
    ({"GITHUB_EVENT_NAME": "pull_request_target"}, "event 'pull_request_target'"),
    ({"GITHUB_EVENT_NAME": "workflow_run"}, "event 'workflow_run'"),
    ({"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/feature",
      "GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/lab.yml@refs/heads/feature"}, "ref 'refs/heads/feature'"),
    ({"GITHUB_REF": "refs/tags/v1"}, "ref 'refs/tags/v1'"),
    ({"GITHUB_REPOSITORY": "someone/fork"}, "repository 'someone/fork'"),
    ({"GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/lab.yml@refs/heads/feature"}, "workflow"),
    ({"GITHUB_WORKFLOW_REF": "other/repo/.github/workflows/x.yml@refs/heads/main"}, "workflow"),
    ({"DCIAB_LAB_REPO": None}, "DCIAB_LAB_REPO is not set"),
    ({"GITHUB_EVENT_NAME": None}, "event ''"),
    ({"GITHUB_REF": None}, "ref ''"),
    ({"GITHUB_WORKFLOW_REF": None}, "workflow ''"),
])
def test_hook_refuses(env, reason):
    r = hook(**env)
    assert r.returncode == 1
    assert "refused" in r.stderr and reason in r.stderr


@pytest.mark.parametrize("branch", ["release", "Release"])
def test_hook_follows_the_configured_branch(branch):
    r = hook(DCIAB_LAB_BRANCH=branch, GITHUB_REF=f"refs/heads/{branch}",
             GITHUB_WORKFLOW_REF=f"{REPO.upper()}/.github/workflows/lab.yml@refs/heads/{branch}")
    assert r.returncode == 0, r.stderr
    assert hook(DCIAB_LAB_BRANCH=branch).returncode == 1  # main is now refused


def test_hook_keeps_branch_case():
    # Git branches are case-sensitive: Release is not release.
    r = hook(DCIAB_LAB_BRANCH="Release", GITHUB_REF="refs/heads/Release",
             GITHUB_WORKFLOW_REF=f"{REPO}/.github/workflows/lab.yml@refs/heads/release")
    assert r.returncode == 1 and "workflow" in r.stderr


def test_refusal_kills_the_runner_before_any_step(stub_bin):
    """A failed hook alone still lets `if: always()` steps run, so a refusal kills the runner user's processes."""
    import getpass
    me = getpass.getuser()
    r = hook(GITHUB_EVENT_NAME="pull_request", DCIAB_LAB_RUNNER_USER=me)
    assert r.returncode == 1
    assert calls(stub_bin, "pkill") == [f"-KILL -u {me}"]
    assert any("refused job" in c for c in calls(stub_bin, "logger"))


def test_refusal_kills_nothing_as_another_user(stub_bin):
    r = hook(GITHUB_EVENT_NAME="pull_request")  # the runner user is dciab-runner, not the test's user
    assert r.returncode == 1
    assert calls(stub_bin, "pkill") == []


def test_acceptance_kills_nothing(stub_bin):
    import getpass
    assert hook(DCIAB_LAB_RUNNER_USER=getpass.getuser()).returncode == 0
    assert calls(stub_bin, "pkill") == []


def test_loop_runs_each_job_with_the_hook_as_the_runner_user():
    text = LOOP.read_text()
    run = text[text.index("runuser -u"):]
    assert 'ACTIONS_RUNNER_HOOK_JOB_STARTED="$HOOK"' in run
    assert 'DCIAB_LAB_REPO="$repo"' in run and 'DCIAB_LAB_BRANCH="$branch"' in run
    assert "env -i" in run  # nothing from root's environment reaches the job
    assert "HOOK=/usr/libexec/dciab-lab-runner/job-started.sh" in text


def test_loop_keeps_the_token_off_command_lines():
    text = LOOP.read_text()
    assert "-H @<(printf 'Authorization: Bearer %s\\n'" in text
    assert "generate-jitconfig" in text
    assert re.search(r"\^0\\ \[46\]00\$", text)  # root-owned, 0600 or 0400
    assert text.count("Authorization: Bearer") == 1  # one helper makes every API call


def test_loop_deletes_each_runner_registration():
    text = LOOP.read_text()
    after_run = text[text.index('"$STATE/runner/run.sh"'):]
    assert 'gh_api DELETE "/$runner_id"' in after_run
    assert ".runner.id" in text


def cleanup_body():
    text = LOOP.read_text()
    start = text.index("cleanup() {")
    return text[start:text.index("\n}\n", start)]


def test_loop_starts_every_round_clean():
    text = LOOP.read_text()
    body = text[text.index("while true; do"):]
    assert body.index("if ! cleanup; then") < body.index("mint")
    assert "not registering a runner" in body
    clean = cleanup_body()
    for step in ("pkill -KILL -u", "podman rm --all", "podman pod rm --all", "podman volume prune",
                 "podman network prune", "firewall-cmd --quiet --reload", "ip addr del", "ip link del",
                 "! -name 'systemd-private-*' -exec rm -rf {} +",
                 'rm -rf "${STATE:?}/runner" "${STATE:?}/home"', 'cp -a "$SRC" "$STATE/runner"'):
        assert step in clean, step
    assert "/var/cache/dciab" not in clean  # the download cache survives


def _loop_functions(*names):
    text = LOOP.read_text()
    out = []
    for n in names:
        start = text.index(f"\n{n}() {{") + 1
        out.append(text[start:text.index("\n}\n", start) + 3])
    return "".join(out)


# Lab run 46770526232 waited an hour for a runner: a job left dciab seed's units (the registry
# has Restart=always), so systemd started the registry again after cleanup removed it, and the
# "no containers left" check never passed. Cleanup now removes the units a job installed first.
def test_cleanup_removes_the_units_jobs_install(tmp_path):
    quadlet, units = tmp_path / "containers-systemd", tmp_path / "systemd-system"
    (units / "multi-user.target.wants").mkdir(parents=True)
    quadlet.mkdir()
    for f in ("dciab-registry.container", "dciab-services.kube", "dciab-services.yaml", "x.pod"):
        (quadlet / f).write_text("[Unit]\n")
    (units / "dciab-services-addresses.service").write_text("[Unit]\n")
    (units / "multi-user.target.wants" / "dciab-services-addresses.service").symlink_to(
        units / "dciab-services-addresses.service")
    # Not a job's: the operator's drop-in and units, and a mask (a link that resolves).
    (units / "dciab-lab-runner.service.d").mkdir()
    (units / "dciab-lab-runner.service.d" / "override.conf").write_text("[Service]\n")
    (units / "chronyd.service").write_text("[Unit]\n")
    (units / "masked.service").symlink_to("/dev/null")
    log = tmp_path / "systemctl.log"
    script = f"""set -euo pipefail
QUADLET_DIR={quadlet} UNIT_DIR={units}
log() {{ echo "LOG $*"; }}
systemctl() {{ echo "$*" >>{log}; [[ "$1 ${{2:-}}" != "stop x-pod.service" ]] || return 5; }}
""" + _loop_functions("job_unit_files", "unit_of", "remove_job_units") + "remove_job_units\nremove_job_units\n"
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert not list(quadlet.iterdir())
    assert sorted(p.name for p in units.iterdir()) == ["chronyd.service", "dciab-lab-runner.service.d",
                                                       "masked.service", "multi-user.target.wants"]
    assert not list((units / "multi-user.target.wants").iterdir())
    calls = log.read_text().splitlines()
    assert sorted(c for c in calls if c.startswith("stop ")) == [
        "stop dciab-registry.service", "stop dciab-services-addresses.service", "stop dciab-services.service",
        "stop x-pod.service"]   # nothing for the .kube unit's YAML
    assert calls[-1] == "daemon-reload" and calls.count("daemon-reload") == 1   # the second round had nothing


def test_cleanup_removes_job_units_before_containers():
    clean = cleanup_body()
    assert clean.index("remove_job_units || return 1") < clean.index("podman rm --all")
    funcs = _loop_functions("remove_job_units")
    assert "|| true" not in funcs and "2>/dev/null" not in funcs
    for line in funcs.splitlines():
        if line.strip().startswith(("systemctl ", "rm ", "find ")):
            assert line.rstrip().split("#")[0].rstrip().endswith("|| return 1"), line


def test_cleanup_failures_stop_the_round():
    clean = cleanup_body()
    assert "|| true" not in clean and "2>/dev/null" not in clean
    for line in clean.splitlines():
        if line.strip().startswith(("podman ", "rm ", "cp ", "chown ", "install ", "find ")):
            assert line.rstrip().endswith("|| return 1"), line
    assert "|| [[ $? == 1 ]] || return 1" in clean  # pkill: no processes is fine
    # The "nothing left" check must fail when podman can't list, not pass on empty output.
    assert 'left_containers="$(podman ps --all --quiet)" || return 1' in clean
    assert 'left_pods="$(podman pod ps --quiet)" || return 1' in clean


def test_loop_removes_network_state_added_after_boot():
    text = LOOP.read_text()
    assert 'comm -13 "$RUN/addrs" <(addrs)' in text and 'comm -13 "$RUN/dummies" <(dummies)' in text
    assert "RUN=/run/dciab-lab-runner" in text  # the baseline is per boot
    assert text.index("baseline\n") < text.index("while true; do")
    assert "export LC_ALL=C" in text



# #422: a job killed mid-run leaves bridges, veths, namespaces, permanent firewalld changes or the
# offline proof's nftables table. Cleanup removes what wasn't there at boot, best effort.
FAKE_IP = r"""#!/usr/bin/env python3
import json, os, sys
d = os.environ["FAKE"]
def read(n):
    p = os.path.join(d, n)
    return [l.split() for l in open(p).read().splitlines() if l.strip()] if os.path.exists(p) else []
def write(n, rows):
    open(os.path.join(d, n), "w").write("".join(" ".join(r) + "\n" for r in rows))
def fails(what):
    return what in [r[0] for r in read("fail")]
a = sys.argv[1:]
open(os.path.join(d, "ip.log"), "a").write(" ".join(a) + "\n")
links = read("links")   # name kind [peer]; kind "-" is a physical NIC or lo, "slave:K" a NIC in a K
def info(kind):
    if kind == "-": return {}
    if kind.startswith("slave:"): return {"linkinfo": {"info_slave_kind": kind[6:]}}
    return {"linkinfo": {"info_kind": kind}}
def show(rows):
    print(json.dumps([{"ifname": r[0], **info(r[1])} for r in rows]))
if a == ["-j", "-4", "addr", "show"]:
    print("[]")
elif a == ["-j", "link", "show", "type", "dummy"]:
    show([r for r in links if r[1] == "dummy"])
elif a == ["-d", "-j", "link", "show"]:
    if fails("list-links"): sys.exit(1)
    show(links)
elif a[:3] == ["link", "show", "dev"]:
    sys.exit(0 if any(r[0] == a[3] for r in links) else 1)
elif a[:2] == ["link", "del"]:
    name = a[-1]
    if fails(name) or not any(r[0] == name for r in links): sys.exit(1)
    if name in ("tunl0", "sit0"): sys.exit("RTNETLINK answers: Operation not supported")   # the kernel's own
    if name in [r[0] for r in read("stuck")]: sys.exit(0)   # says yes, stays
    gone = {name} | {r[2] for r in links if r[0] == name and len(r) > 2}
    write("links", [r for r in links if r[0] not in gone])
elif a == ["netns", "list"]:
    if fails("list-netns"): sys.exit(1)
    for r in read("netns"): print(r[0] + " (id: 0)")
elif a[:2] == ["netns", "del"]:
    if fails(a[2]): sys.exit(1)
    write("netns", [r for r in read("netns") if r[0] != a[2]])
else:
    sys.exit(f"fake ip: unexpected {a}")
"""
FAKE_NFT = r"""#!/usr/bin/env bash
echo "nft $*" >>"$FAKE/calls.log"
case "$*" in
  "list table inet dciab_offline")
    if grep -qx nft-list "$FAKE/fail" 2>/dev/null; then echo "Error: Operation not permitted" >&2; exit 1; fi
    [[ -e "$FAKE/table" ]] || { echo "Error: No such file or directory; did you mean table 'filter'?" >&2; exit 1; } ;;
  "delete table inet dciab_offline") ! grep -qx nft "$FAKE/fail" 2>/dev/null && rm "$FAKE/table" ;;
  *) exit 2 ;;
esac
"""
FAKE_LOGGED = r"""#!/usr/bin/env bash
echo "$(basename "$0") $*" >>"$FAKE/calls.log"
case "$(basename "$0") $*" in
  "pkill "*) exit 1 ;;       # no processes
  "podman ps "*|"podman pod ps "*) ;;
esac
"""


def _cleanup_harness(tmp_path):
    """Fakes for ip, nft, systemctl, firewall-cmd, podman and pkill, and a bash preamble that
    loads the loop's own functions with every path under TMP_PATH."""
    fake, bin_ = tmp_path / "fake", tmp_path / "fakebin"
    fake.mkdir(); bin_.mkdir()
    for name, body in [("ip", FAKE_IP), ("nft", FAKE_NFT)] + [(n, FAKE_LOGGED) for n in
                                                              ("systemctl", "firewall-cmd", "podman", "pkill",
                                                               "restorecon")]:
        (bin_ / name).write_text(body); (bin_ / name).chmod(0o755)
    (fake / "links").write_text("lo -\neth0 -\npodman0 bridge\nbr-boot bridge\n")
    (fake / "netns").write_text("boot-ns\n")
    fw = tmp_path / "etc-firewalld"
    (fw / "zones").mkdir(parents=True)
    (fw / "firewalld.conf").write_text("DefaultZone=public\n")
    (fw / "zones" / "public.xml").write_text("<zone><service name='ssh'/></zone>\n")
    src = tmp_path / "src"; src.mkdir(); (src / "run.sh").write_text("")
    pre = f"""set -euo pipefail
export LC_ALL=C FAKE={fake} PATH={bin_}:$PATH
T={tmp_path}
RUN=$T/run STATE=$T/state SRC={src} RUNNER_USER=nobody FIREWALLD_DIR={fw}
QUADLET_DIR=$T/q UNIT_DIR=$T/u OFFLINE_TABLE=dciab_offline OFFLINE_TIMER=dciab-offline-expire
command mkdir -p "$STATE"
log() {{ echo "LOG $*"; }}
# What cleanup does outside the network, kept off the host.
find() {{ if [[ "$1" == /tmp ]]; then echo "find $*" >>"$FAKE/calls.log"; else command find "$@"; fi; }}
rm() {{ local a keep=(); for a; do [[ "$a" == -* || "$a" == "$T"/* ]] && keep+=("$a"); done; command rm "${{keep[@]}}"; }}
chown() {{ :; }}
install() {{ command mkdir -p "${{@: -1}}"; }}
""" + _loop_functions("addrs", "dummies", "virtual_links", "netns", "baseline", "remove_offline_table",
                      "restore_firewalld", "remove_job_links", "cleanup") + """
remove_job_units() { echo "units" >>"$FAKE/calls.log"; }
"""
    return fake, fw, pre


def _job_leaves_state(fake, fw):
    with open(fake / "links", "a") as f:
        f.write("kind bridge\nveth-a veth veth-b\nveth-b veth veth-a\nvlan110 vlan\n")
    (fake / "netns").write_text("boot-ns\njob-ns\nnetns-1234\n")
    (fake / "table").write_text("")
    (fw / "zones" / "public.xml").write_text("<zone><service name='ssh'/><port port='5000' protocol='tcp'/></zone>\n")
    (fw / "zones" / "job.xml").write_text("<zone/>\n")
    (fw / "zones" / "public.xml.old").write_text("<zone/>\n")


def _run(pre, body):
    return subprocess.run(["bash", "-c", pre + body], capture_output=True, text=True)


def test_cleanup_removes_links_namespaces_firewalld_changes_and_the_offline_table_made_after_boot(tmp_path):
    fake, fw, pre = _cleanup_harness(tmp_path)
    r = _run(pre, "baseline\n")
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "run/links").read_text() == "br-boot\npodman0\n"   # no lo, no NIC: not virtual
    _job_leaves_state(fake, fw)
    r = _run(pre, 'if cleanup; then echo "cleanup ok"; else echo "cleanup failed"; fi\n')
    assert r.returncode == 0 and "cleanup ok" in r.stdout, r.stdout + r.stderr
    assert (fake / "links").read_text().split("\n")[:-1] == ["lo -", "eth0 -", "podman0 bridge", "br-boot bridge"]
    assert (fake / "netns").read_text() == "boot-ns\n"
    assert not (fake / "table").exists()
    assert (fw / "zones" / "public.xml").read_text() == "<zone><service name='ssh'/></zone>\n"
    assert sorted(p.name for p in (fw / "zones").iterdir()) == ["public.xml"]
    assert not list(tmp_path.glob("etc-firewalld.dciab-*"))
    calls = (fake / "calls.log").read_text().splitlines()
    assert calls.index("nft delete table inet dciab_offline") < calls.index("systemctl stop dciab-offline-expire.timer")
    assert "firewall-cmd --quiet --reload" in calls
    assert f"restorecon -RF {fw}" in calls
    ip = (fake / "ip.log").read_text().splitlines()
    assert not any(c.startswith("link del") and c.split()[-1] in ("lo", "eth0", "podman0", "br-boot") for c in ip)
    assert "netns del boot-ns" not in ip
    # veth-b went with veth-a: looked up, not deleted twice.
    assert sum(c.startswith("link del dev veth-") for c in ip) == 1
    # A second round has nothing to do.
    (fake / "calls.log").unlink(); (fake / "ip.log").unlink()
    r = _run(pre, "cleanup\n")
    assert r.returncode == 0, r.stderr
    assert "removing" not in r.stdout and "restoring" not in r.stdout
    assert not any("del" in c for c in (fake / "ip.log").read_text().splitlines())


def test_cleanup_restores_firewalld_before_it_reloads(tmp_path):
    fake, fw, pre = _cleanup_harness(tmp_path)
    assert _run(pre, "baseline\n").returncode == 0
    _job_leaves_state(fake, fw)
    # The reload must see the boot-time config.
    with open(tmp_path / "fakebin/firewall-cmd", "a") as f:
        f.write(f'grep -q port= {fw}/zones/public.xml && echo "reloaded the job config" >>"$FAKE/calls.log"; exit 0\n')
    r = _run(pre, "cleanup\n")
    assert r.returncode == 0, r.stderr
    assert "reloaded the job config" not in (fake / "calls.log").read_text()
    clean = cleanup_body()
    assert clean.index("restore_firewalld") < clean.index("firewall-cmd --quiet --reload")


def test_network_cleanup_failures_are_logged_and_the_round_goes_on(tmp_path):
    fake, fw, pre = _cleanup_harness(tmp_path)
    assert _run(pre, "baseline\n").returncode == 0
    _job_leaves_state(fake, fw)
    (fake / "fail").write_text("nft\nkind\njob-ns\n")
    failing_cp = 'cp() { [[ "$*" != *firewalld* ]] || return 1; command cp "$@"; }\n'
    r = _run(pre, failing_cp + 'if cleanup; then echo "cleanup ok"; fi\n')
    assert "cleanup ok" in r.stdout, r.stdout + r.stderr
    for msg in ("can't delete table inet dciab_offline", "can't remove link kind", "can't remove network namespace job-ns",
                "can't copy the boot-time firewalld config"):
        assert msg in r.stderr, msg
    calls = (fake / "calls.log").read_text()
    assert "systemctl stop dciab-offline-expire.timer" not in calls   # the timer is the backstop
    assert "firewall-cmd --quiet --reload" in calls
    # The rest still went.
    assert [line.split()[0] for line in (fake / "links").read_text().splitlines()] == ["lo", "eth0", "podman0", "br-boot", "kind"]
    assert (fake / "netns").read_text() == "boot-ns\njob-ns\n"
    assert (fw / "zones" / "job.xml").exists() and not list(tmp_path.glob("etc-firewalld.dciab-*"))
    # Nothing to compare against: listing fails, or no baseline was recorded.
    (fake / "fail").write_text("list-links\nlist-netns\n")
    r = _run(pre, 'if cleanup; then echo "cleanup ok"; fi\n')
    assert "cleanup ok" in r.stdout and "can't list links" in r.stderr and "can't list network namespaces" in r.stderr
    (fake / "fail").unlink()
    for f in ("links", "netns"):
        (tmp_path / "run" / f).unlink()
    import shutil
    shutil.rmtree(tmp_path / "run" / "firewalld")
    r = _run(pre, 'if cleanup; then echo "cleanup ok"; fi\n')
    assert "cleanup ok" in r.stdout and "removed link" not in r.stdout and (fake / "netns").read_text() == "boot-ns\njob-ns\n"


def test_cleanup_never_touches_a_nic_in_a_jobs_bridge_or_the_kernels_tunnels(tmp_path):
    fake, fw, pre = _cleanup_harness(tmp_path)
    assert _run(pre, "baseline\n").returncode == 0
    # A job bridged a physical NIC (only info_slave_kind), loaded ipip and sit (the kernel's fallback
    # devices, which can't be deleted), and left a link that ip says it deletes but that stays.
    with open(fake / "links", "a") as f:
        f.write("eth1 slave:bridge\njobbr bridge\ntunl0 ipip\nsit0 sit\nstuck0 vxlan\n")
    (fake / "stuck").write_text("stuck0\n")
    r = _run(pre, 'if cleanup; then echo "cleanup ok"; fi\n')
    assert "cleanup ok" in r.stdout, r.stdout + r.stderr
    assert [line.split()[0] for line in (fake / "links").read_text().splitlines()] == \
        ["lo", "eth0", "podman0", "br-boot", "eth1", "tunl0", "sit0", "stuck0"]
    ip = (fake / "ip.log").read_text().splitlines()
    assert not any(c.startswith("link del") and c.split()[-1] in ("eth1", "tunl0", "sit0") for c in ip), ip
    assert "removed link jobbr (added after boot)" in r.stdout
    assert r.stderr.count("can't remove link stuck0") == 1 and "removed link stuck0" not in r.stdout
    assert "eth1" not in (tmp_path / "run/links").read_text()


def test_offline_table_errors_other_than_no_table_keep_the_timer(tmp_path):
    fake, fw, pre = _cleanup_harness(tmp_path)
    assert _run(pre, "baseline\n").returncode == 0
    (fake / "table").write_text("")
    (fake / "fail").write_text("nft-list\n")
    r = _run(pre, 'if cleanup; then echo "cleanup ok"; fi\n')
    assert "cleanup ok" in r.stdout, r.stdout + r.stderr
    assert "can't list table inet dciab_offline (Error: Operation not permitted)" in r.stderr
    calls = (fake / "calls.log").read_text()
    assert "systemctl stop dciab-offline-expire.timer" not in calls and (fake / "table").exists()
    # No table: nft says "No such file or directory", and the timer is stopped.
    (fake / "fail").unlink(); (fake / "table").unlink(); (fake / "calls.log").unlink()
    r = _run(pre, "cleanup\n")
    assert r.returncode == 0 and "can't list table" not in r.stderr, r.stderr
    assert "systemctl stop dciab-offline-expire.timer" in (fake / "calls.log").read_text()


def _fw_files(fw):
    return sorted(str(p.relative_to(fw)) for p in fw.rglob("*"))


def test_firewalld_restored_when_a_job_removed_it(tmp_path):
    fake, fw, pre = _cleanup_harness(tmp_path)
    assert _run(pre, "baseline\n").returncode == 0
    boot = _fw_files(fw)
    import shutil
    shutil.rmtree(fw)
    r = _run(pre, 'if cleanup; then echo "cleanup ok"; fi\n')
    assert "cleanup ok" in r.stdout, r.stdout + r.stderr
    assert _fw_files(fw) == boot and not list(tmp_path.glob("etc-firewalld.dciab-*"))
    assert f"restorecon -RF {fw}" in (fake / "calls.log").read_text()


def test_firewalld_rollback_puts_the_jobs_config_back(tmp_path):
    fake, fw, pre = _cleanup_harness(tmp_path)
    assert _run(pre, "baseline\n").returncode == 0
    _job_leaves_state(fake, fw)
    job = _fw_files(fw)
    failing_mv = 'mv() { [[ "${2:-}" != *.dciab-new ]] || return 1; command mv "$@"; }\n'
    r = _run(pre, failing_mv + 'if cleanup; then echo "cleanup ok"; fi\n')
    assert "cleanup ok" in r.stdout, r.stdout + r.stderr
    assert "can't put the boot-time firewalld config in place; putting the job's back" in r.stderr
    assert _fw_files(fw) == job and (fw / "zones" / "job.xml").exists()
    assert not list(tmp_path.glob("etc-firewalld.dciab-*"))
    assert "restorecon" not in (fake / "calls.log").read_text()


def test_firewalld_leftover_copies_never_nest(tmp_path):
    fake, fw, pre = _cleanup_harness(tmp_path)
    assert _run(pre, "baseline\n").returncode == 0
    boot = _fw_files(fw)
    _job_leaves_state(fake, fw)
    # A round killed mid-swap left both copies.
    for left in ("etc-firewalld.dciab-new", "etc-firewalld.dciab-old"):
        (tmp_path / left / "zones").mkdir(parents=True)
        (tmp_path / left / "zones" / "stale.xml").write_text("<zone/>\n")
    r = _run(pre, 'if cleanup; then echo "cleanup ok"; fi\n')
    assert "cleanup ok" in r.stdout, r.stdout + r.stderr
    assert _fw_files(fw) == boot and not (fw / "etc-firewalld.dciab-new").exists()
    assert not list(tmp_path.glob("etc-firewalld.dciab-*"))
    # A leftover that can't be removed: the job's config stays as it is, nothing nests.
    _job_leaves_state(fake, fw)
    job = _fw_files(fw)
    (tmp_path / "etc-firewalld.dciab-new" / "zones").mkdir(parents=True)
    failing_rm = ('rm() { [[ "$*" != *dciab-new* ]] || return 1; local a keep=(); '
                  'for a; do [[ "$a" == -* || "$a" == "$T"/* ]] && keep+=("$a"); done; command rm "${keep[@]}"; }\n')
    r = _run(pre, failing_rm + 'if cleanup; then echo "cleanup ok"; fi\n')
    assert "cleanup ok" in r.stdout, r.stdout + r.stderr
    assert "can't remove a leftover" in r.stderr
    assert _fw_files(fw) == job and not any("dciab" in f or f.startswith("etc-firewalld") for f in job)


def test_best_effort_steps_never_fail_the_round():
    clean = cleanup_body()
    for step in ("remove_offline_table", "restore_firewalld", "remove_job_links"):
        line = next(line for line in clean.splitlines() if line.strip().startswith(step))
        assert "return 1" not in line, line
    funcs = _loop_functions("remove_offline_table", "restore_firewalld", "remove_job_links")
    assert "return 1" not in funcs and "exit" not in funcs
    for name in ("remove_offline_table", "restore_firewalld", "remove_job_links"):
        body = _loop_functions(name)
        assert body.rstrip().endswith("return 0\n}"), name
    text = LOOP.read_text()
    assert "nftables" in (HERE / "Containerfile").read_text() and "diffutils" in (HERE / "Containerfile").read_text()
    assert "FIREWALLD_DIR=/etc/firewalld" in text and "OFFLINE_TABLE=dciab_offline" in text
    assert "TABLE=dciab_offline" in (ROOT / "hack/lab/offline.sh").read_text()
    assert "TIMER=dciab-offline-expire" in (ROOT / "hack/lab/offline.sh").read_text()

def test_image_wires_up_the_service_user_and_sudoers():
    cf = (HERE / "Containerfile").read_text()
    enable = next(line for line in cf.splitlines() if "systemctl enable" in line)
    assert "dciab-lab-runner.service" in enable
    assert "chmod 0440 /etc/sudoers.d/dciab-lab-runner" in cf
    assert "bootc container lint" in cf
    unit = (HERE / "rootfs/usr/lib/systemd/system/dciab-lab-runner.service").read_text()
    assert "ExecStart=/usr/libexec/dciab-lab-runner/loop" in unit
    assert "ConditionPathExists=/etc/dciab-lab-runner/runner.conf" in unit
    users = (HERE / "rootfs/usr/lib/sysusers.d/dciab-lab-runner.conf").read_text()
    assert re.search(r"^u dciab-runner .* /var/lib/dciab-lab-runner/home ", users, re.M)
    for f in (BUILD, HOOK, LOOP):
        assert os.access(f, os.X_OK), f


def test_ci_shellchecks_the_scripts():
    for f in (BUILD, HOOK, LOOP):
        assert str(f.relative_to(ROOT)) in shellchecked()


def test_root_grows_with_the_node_images_script():
    cf = (HERE / "Containerfile").read_text()
    assert "COPY images/node-bootc/rootfs/usr/libexec/dciab/growroot /usr/libexec/dciab/growroot" in cf
    assert "COPY images/node-bootc/rootfs/etc/cloud/cloud.cfg.d/90-dciab.cfg" in cf
    enable = next(line for line in cf.splitlines() if "systemctl enable" in line)
    assert "dciab-growroot" in enable.split()
    unit = (HERE / "rootfs/usr/lib/systemd/system/dciab-growroot.service").read_text()
    assert "RequiredBy=dciab-lab-runner.service" in unit and "kubelet" not in unit
    assert (ROOT / "images/node-bootc/rootfs/usr/libexec/dciab/growroot").is_file()


def triggers_of(wf):
    t = wf.get(True, wf.get("on"))  # PyYAML reads the key `on` as True
    return set(t) if isinstance(t, (dict, list)) else {t}


def lab_workflows():
    """Every workflow that runs on the lab runner, or is an entry or reusable lab workflow."""
    for f in sorted((ROOT / ".github/workflows").glob("*.yml")):
        wf = yaml.safe_load(f.read_text())
        jobs = wf.get("jobs", {})
        on_lab = any("self-hosted" in (j.get("runs-on") if isinstance(j.get("runs-on"), list) else [j.get("runs-on")])
                     for j in jobs.values())
        if on_lab or f.name == "lab.yml":
            yield f, wf


# GitHub keeps one pending run per concurrency group, and a new run cancels the one waiting
# (cancel-in-progress only spares the one running). A push to images/node-bootc/** or bundle.lock
# starts several of these at once, so in one shared group some were cancelled. Workflows that
# build on the runner VM alone, touching no Proxmox, lab VM or LAB_NETWORK address, each get a
# group of their own; the single runner still runs one job at a time (hack/lab/README.md).
BUILD_ONLY = {"lab-node-image.yml", "lab-runner-image.yml", "node-image-boot.yml", "lab-appliance.yml",
              "lab-services.yml"}
BUILD_GROUP = {"group": "dciab-lab-build-${{ github.workflow }}", "cancel-in-progress": False}
# What a workflow that touches the lab uses: any of these keeps it in the dciab-lab group.
LAB_MARKERS = ("LAB_NETWORK", "environment:", "lab-pve", "hack/lab/pve.sh", "hack/lab/cluster.sh",
               "hack/lab/mgmt.sh", "hack/lab/template.sh", "PVE_", "CAPMOX_", "lab-write", "lab-read")


def test_only_build_only_workflows_leave_the_lab_group():
    found = {f.name: f for f, _ in lab_workflows()}
    assert BUILD_ONLY <= set(found)
    for name, f in found.items():
        wf = yaml.safe_load(f.read_text())
        group = (wf.get("concurrency") or {}).get("group", "")
        if group != "dciab-lab" and triggers_of(wf) != {"workflow_call"}:
            assert name in BUILD_ONLY and wf["concurrency"] == BUILD_GROUP, name
    for name in BUILD_ONLY:
        text = found[name].read_text()
        # Reusable workflows they could call would bring the lab in with them.
        assert not re.search(r"uses:\s*\./\.github/workflows/", text), name
        for marker in LAB_MARKERS:
            assert marker not in text, f"{name} uses {marker}: it touches the lab, so it belongs in the dciab-lab group"


def test_lab_workflows_follow_the_rules():
    found = list(lab_workflows())
    assert {"lab-runner-smoke.yml", "lab.yml", "lab-template.yml", "lab-cluster.yml", "lab-mgmt.yml"} <= {f.name for f, _ in found}
    for f, wf in found:
        names = triggers_of(wf)
        assert not names & {"pull_request", "pull_request_target", "workflow_run"}, f.name
        if names == {"workflow_call"}:
            # A reusable workflow that repeats its caller's concurrency group is cancelled.
            assert "concurrency" not in wf, f"{f.name}: the caller sets the concurrency group"
        elif f.name in BUILD_ONLY:
            assert wf.get("concurrency") == BUILD_GROUP, f.name
        else:
            assert wf.get("concurrency") == {"group": "dciab-lab", "cancel-in-progress": False}, f.name
        for job in wf["jobs"].values():
            for step in job.get("steps", []):
                if "uses" in step and not step["uses"].startswith("./"):
                    assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", step["uses"]), f"{f.name}: pin {step['uses']} by SHA"


def test_smoke_leaves_state_that_the_next_run_checks():
    wf = yaml.safe_load((ROOT / ".github/workflows/lab-runner-smoke.yml").read_text())
    steps = {s.get("name"): s for s in wf["jobs"]["smoke"]["steps"]}
    check, leave = steps["Nothing left from an earlier job"]["run"], steps["Leave state for the next run to check"]["run"]
    for marker in ("/tmp/dciab-smoke-root", "/var/tmp/dciab-smoke-root", "dciab-smoke0", "192.0.2.1/32", "$HOME/.dciab-smoke",
                   "dciab-smoke-unit.container", "dciab-smoke-unit.service", "dciab-smoke-br0", "dciab-smoke-v0",
                   "65431/tcp"):
        assert marker in leave and marker.replace(".", "\\.") in check or marker in check, marker
    assert steps["Always runs (refused jobs must never get here)"]["if"] == "always()"
    assert "$PAUSE_IMAGE" in leave
    # The unit is only left where the installed loop can remove it (#356).
    assert leave.index("grep -q '^remove_job_units()' /usr/libexec/dciab-lab-runner/loop") \
        < leave.index("dciab-smoke-unit.container")
    assert "\nremove_job_units() {" in LOOP.read_text()
    # Links, a namespace and a firewalld port only where the loop removes them (#422).
    assert leave.index("grep -q '^remove_job_links()' /usr/libexec/dciab-lab-runner/loop") \
        < leave.index("dciab-smoke-br0")
    assert "ip netns add dciab-smoke" in leave and "ip netns list | grep -qw dciab-smoke" in check
    assert "\nremove_job_links() {" in LOOP.read_text()


def test_runner_unit_is_not_ordered_after_cloud_final_from_multi_user():
    """cloud-final.service runs after multi-user.target; a unit wanted by multi-user that
    is After=cloud-final.service is an ordering cycle and its start job is deleted."""
    unit = (ROOT / "images/lab-runner/rootfs/usr/lib/systemd/system/dciab-lab-runner.service").read_text()
    assert "After=network-online.target cloud-final.service" in unit
    assert "WantedBy=cloud-init.target" in unit
    assert "WantedBy=multi-user.target" not in unit


def test_the_image_has_bubblewrap_so_a_staged_update_can_finalize():
    """bootc upgrade stages, then ostree needs bwrap at shutdown to finalize the SELinux policy.
    Without it the VM reboots into the old image with only a finalize-failure stamp in /boot."""
    text = (ROOT / "images/lab-runner/Containerfile").read_text()
    assert "bubblewrap" in text.split("dnf -y install", 1)[1].split("dnf clean", 1)[0]


def test_old_payload_caches_are_pruned_so_the_disk_does_not_fill():
    text = (ROOT / "hack/lab/mgmt.sh").read_text()
    assert "! -name \"payload-$KEY\"" in text and "-exec rm -rf" in text


def test_the_runner_drops_cloud_inits_package_module_with_the_node_images_script():
    """#298: Proxmox VE's cloud-init drive asks for package_upgrade (ciupgrade defaults to on);
    dnf can't change the read-only /usr, and cloud-init ended in status: error."""
    cf = (HERE / "Containerfile").read_text()
    assert "COPY images/node-bootc/no-package-module.py /tmp/no-package-module.py" in cf
    assert "RUN python3 /tmp/no-package-module.py \\" in cf
    assert "python3 /tmp/no-package-module.py --check /etc/cloud/cloud.cfg.d/91-dciab-no-package-module.cfg" in cf
    # After the cloud-init package and the shared 90-dciab.cfg are in place; one script, not a copy.
    run = cf.index("RUN python3 /tmp/no-package-module.py")
    assert run > cf.index("cloud-init qemu-guest-agent") and run > cf.index("90-dciab.cfg /etc/cloud/cloud.cfg.d/")
    assert not list(HERE.rglob("no-package-module*"))
    assert (ROOT / "images/node-bootc/no-package-module.py").is_file()
    # The runner image's tag covers the script (it hashes images/node-bootc's tree), so a change to it rebuilds the runner.
    assert "HEAD:images/node-bootc" in (ROOT / "hack/lab/runner-image-id.sh").read_text()


# Lab run 46818682301: dciab mgmt's backup before the move couldn't mount the NFS site target
# ("NFS: mount program didn't pass remote address": no mount.nfs). docs/BACKUP.md has dciab mgmt
# mount it on the bootstrap host, so the appliance and the runner standing in for it need it.
def test_bootstrap_host_and_runner_have_the_nfs_client():
    for f in ("images/bootstrap-bootc/Containerfile", "images/lab-runner/Containerfile"):
        text = (ROOT / f).read_text()
        installs = " ".join(m for m in re.findall(r"dnf -y install((?:[^\n]*\\\n)*[^\n]*)", text))
        assert re.search(r"(?<![\w-])nfs-utils(?![\w-])", installs), f
