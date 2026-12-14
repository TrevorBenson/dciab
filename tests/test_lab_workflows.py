"""The lab CI workflows (.github/workflows/lab*.yml) and their scripts (hack/lab/)."""
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from conftest import shellchecked

ROOT = Path(__file__).resolve().parent.parent
WF = ROOT / ".github/workflows"
REUSABLE = ["lab-template.yml", "lab-cluster.yml", "lab-mgmt.yml", "lab-appliance-boot.yml"]
SCRIPTS = ["pve.sh", "check-token.sh", "check-credentials.sh", "template.sh", "cluster.sh", "mgmt.sh", "offline.sh",
           "appliance.sh"]


def load(name):
    return yaml.safe_load((WF / name).read_text())


def triggers(wf):
    t = wf.get(True, wf.get("on"))
    return set(t) if isinstance(t, (dict, list)) else {t}


@pytest.mark.parametrize("name", REUSABLE)
def test_reusable_workflows_run_on_the_lab_in_the_write_environment(name):
    wf = load(name)
    assert triggers(wf) == {"workflow_call"}
    for job in wf["jobs"].values():
        assert job["runs-on"] == ["self-hosted", "dciab-lab"]
        assert job["environment"] == "lab-write"
        assert "timeout-minutes" in job
        assert wf["permissions"] == {"contents": "read"}


def test_entry_chains_the_stages_in_order_without_overlap():
    jobs = load("lab.yml")["jobs"]
    assert list(jobs) == ["plan", "gate", "template", "cluster", "mgmt", "appliance"]
    assert jobs["template"]["uses"] == "./.github/workflows/lab-template.yml"
    assert jobs["template"]["needs"] == ["gate"] and jobs["template"]["if"] == "${{ inputs.template }}"
    assert jobs["cluster"]["needs"] == ["gate", "template"]
    assert jobs["mgmt"]["needs"] == ["gate", "template", "cluster"]
    for name in ("cluster", "mgmt"):
        # A stage still runs when an earlier one was skipped (an existing template), not when it failed.
        assert "needs.template.result != 'failure'" in jobs[name]["if"] and "!cancelled()" in jobs[name]["if"]
        assert f"inputs.{name}" in jobs[name]["if"]
        assert "inputs.template-name" in jobs[name]["with"]["template-name"]
    # The appliance needs no template, but shares the lab's addresses: after the others, whatever
    # their result (#247).
    a = jobs["appliance"]
    assert a["uses"] == "./.github/workflows/lab-appliance-boot.yml" and a["secrets"] == "inherit"
    assert a["needs"] == ["gate", "template", "cluster", "mgmt"] and "!cancelled()" in a["if"]
    assert "inputs.appliance" in a["if"] and "failure" not in a["if"]
    doc = load("lab.yml")
    inputs = doc[True]["workflow_dispatch"]["inputs"]
    assert "run" not in inputs
    for stage in ("template", "cluster", "mgmt", "appliance"):
        assert inputs[stage]["type"] == "boolean" and inputs[stage]["default"] is False
        assert f"inputs.{stage} && ' {stage}'" in doc["run-name"]   # the approver sees the plan


def _env_name(job):
    env = job.get("environment")
    name = env.get("name") if isinstance(env, dict) else env
    return None if name is None else str(name)


STAGES = {"lab-template.yml", "lab-cluster.yml", "lab-mgmt.yml", "lab-appliance-boot.yml"}


def test_one_approval_per_run_and_no_way_around_the_gate():
    """lab-approve holds the run's one approval; lab-write (the secrets) has no reviewer, so
    nothing may reach it but the stages behind the gate."""
    jobs = load("lab.yml")["jobs"]
    plan, gate = jobs["plan"], jobs["gate"]
    assert "environment" not in plan and "needs" not in plan
    assert gate["needs"] == ["plan"] and gate["environment"] == "lab-approve"
    for job in (plan, gate):
        assert "secrets" not in job and job["permissions"] == {"contents": "read"}
        assert "${{ secrets" not in yaml.safe_dump(job)
    for name, job in jobs.items():
        if name in ("plan", "gate"):
            continue
        assert isinstance(job["needs"], list) and "gate" in job["needs"], name
        cond = job["if"]
        assert "||" not in cond, f"{name}: an || could run it without the gate"
        # No status function: GitHub adds success(), so the gate must have succeeded. Otherwise
        # the only one allowed is !cancelled(), with the gate's success required beside it.
        functions = set(re.findall(r"\b(success|failure|always|cancelled)\(\)", cond))
        if functions:
            assert functions == {"cancelled"} and "!cancelled() &&" in cond, name
            assert "needs.gate.result == 'success' &&" in cond, name
    # Every job that deploys to lab-write (or lab-approve) is where it should be, named plainly.
    users = set()
    for path in sorted((ROOT / ".github/workflows").glob("*.y*ml")):
        doc = yaml.safe_load(path.read_text())
        for job in (doc.get("jobs") or {}).values():
            name = _env_name(job)
            if name is None:
                continue
            assert "${{" not in name, f"{path.name}: an environment named by an expression"
            if name.strip().lower() == "lab-write":
                users.add(path.name)
                assert set(doc[True]) == {"workflow_call"}, f"{path.name} reaches lab-write without the gate"
            if name.strip().lower() == "lab-approve":
                assert path.name == "lab.yml", path.name
            # Only the documented spelling, so the check above can't be dodged by case.
            assert name in ("lab-write", "lab-approve") or name.strip().lower() not in ("lab-write", "lab-approve")
    assert users == STAGES
    # Only lab.yml calls the stages, in any form (local path or owner/repo/...@ref).
    for path in sorted((ROOT / ".github/workflows").glob("*.y*ml")):
        for job in (yaml.safe_load(path.read_text()).get("jobs") or {}).values():
            target = job.get("uses", "").split("@", 1)[0].rsplit("/", 1)[-1]
            if target in STAGES:
                assert path.name == "lab.yml", f"{path.name} calls {target}"
                assert job["uses"] == f"./.github/workflows/{target}"


def test_the_plan_refuses_a_plan_that_cannot_run(tmp_path):
    run = load("lab.yml")["jobs"]["plan"]["steps"][0]["run"]

    def plan(**inputs):
        env = {"PATH": "/usr/bin:/bin", "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
               "TEMPLATE": "false", "CLUSTER": "false", "MGMT": "false", "APPLIANCE": "false",
               "TEMPLATE_NAME": "", "REPLACE_TEST": "false"}
        env.update(inputs)
        return subprocess.run(["bash", "-c", run], env=env, capture_output=True, text=True)

    assert "tick at least one stage" in plan().stdout
    assert "need a template" in plan(MGMT="true").stdout
    assert "replace-test is part of the template stage" in plan(APPLIANCE="true", REPLACE_TEST="true").stdout
    assert "don't go together" in plan(TEMPLATE="true", TEMPLATE_NAME="dciab-node-x").stdout
    assert "isn't a template name" in plan(MGMT="true", TEMPLATE_NAME="x\n::error::y").stdout
    ok = plan(MGMT="true", TEMPLATE_NAME="dciab-node-x", APPLIANCE="true")
    assert ok.returncode == 0 and "lab: mgmt appliance (template dciab-node-x)" in ok.stdout
    assert plan(TEMPLATE="true", CLUSTER="true", MGMT="true").returncode == 0


def test_cleanup_always_runs_and_nothing_interpolates_inputs_into_scripts():
    for name in ("lab-cluster.yml", "lab-mgmt.yml"):
        steps = load(name)["jobs"][name.split("-")[1].split(".")[0]]["steps"]
        assert steps[-1]["if"] == "always()" and steps[-1]["name"] == "Clean up"
    for name in REUSABLE:
        for job in load(name)["jobs"].values():
            for step in job["steps"]:
                assert "${{" not in step.get("run", ""), f"{name}: {step.get('name')} puts an expression in run:"


def test_token_check_action_wraps_the_script():
    action = yaml.safe_load((ROOT / ".github/actions/lab-pve/action.yml").read_text())
    assert action["runs"]["using"] == "composite"
    assert action["runs"]["steps"][-1]["run"] == "hack/lab/check-token.sh"
    assert all("${{" not in step["run"] for step in action["runs"]["steps"])
    assert set(action["inputs"]) == {"network", "url", "fingerprint", "token-id", "token-secret"}


def test_environments_match_what_the_lab_has():
    # hack/lab/README.md: lab-write holds the publisher, capmox and janitor tokens; both have the variables.
    text = "\n".join((WF / n).read_text() for n in REUSABLE)
    for secret in ("PVE_TOKEN_ID", "PVE_TOKEN_SECRET", "CAPMOX_TOKEN_ID", "CAPMOX_TOKEN_SECRET"):
        assert f"secrets.{secret}" in text
    assert "vars.PVE_URL" in text and "vars.PVE_TLS_FINGERPRINT" in text


def test_scripts_exist_are_executable_and_shellchecked_by_ci():
    for s in SCRIPTS:
        path = ROOT / "hack/lab" / s
        assert path.is_file(), s
        if s != "pve.sh":  # pve.sh is sourced, never run
            assert path.stat().st_mode & 0o111, s
            assert subprocess.run(["bash", "-n", str(path)]).returncode == 0
        assert f"hack/lab/{s}" in shellchecked(), f"{s} is not shellchecked by hack/lint.sh"


def test_scripts_never_use_ssh_to_proxmox_or_put_secrets_on_command_lines():
    for s in SCRIPTS:
        text = (ROOT / "hack/lab" / s).read_text()
        assert not re.search(r"ssh[^\n]*root@", text) and "qm " not in re.sub(r"#.*", "", text), s
        for line in text.splitlines():
            if "PVE_TOKEN_SECRET" in line and not line.lstrip().startswith("#"):
                # A local copy of another variable (sweep's janitor token) puts nothing on a command line.
                local_copy = re.fullmatch(r'\s*local( [A-Z_]+="\$[A-Z_]+")+', line)
                assert "printf" in line or ":?" in line or "add-mask" in line or "export" in line or local_copy, f"{s}: {line}"
    # The seed's token reaches root through the environment.
    assert "--preserve-env=DCIAB_PVE_TOKEN" in (ROOT / "hack/lab/mgmt.sh").read_text()


def test_masking_only_happens_inside_actions():
    # Outside Actions the ::add-mask:: line would print the secret.
    assert '[[ "${GITHUB_ACTIONS:-}" == true ]] && echo "::add-mask::' in (ROOT / "hack/lab/pve.sh").read_text()


def test_the_lab_network_file_has_what_the_scripts_read():
    # The fixture passes the checker that runs on LAB_NETWORK in every lab job, which also holds
    # the rules the lab relies on (VMID ranges, lab01 == mgmt); lab_get reads it from the shell.
    n = yaml.safe_load(Path(LAB_NETWORK).read_text())
    assert _check_network().problems(n) == []
    out = subprocess.run(["bash", "-c", ". hack/lab/pve.sh; lab_get network.gateway; lab_get vmid.test.first"],
                         cwd=ROOT, capture_output=True, text=True, check=True,
                         env={**os.environ, "LAB_NETWORK": LAB_NETWORK}).stdout.split()
    assert out == [n["network"]["gateway"], str(n["vmid"]["test"]["first"])]


def test_mgmt_run_is_also_the_token_only_end_to_end():
    """Task 0008 (#212): MGMT's token is the only credential, checked live before seed,
    CAPMOX's logs checked for permission failures, and nothing left behind after cleanup."""
    steps = load("lab-mgmt.yml")["jobs"]["mgmt"]["steps"]
    runs = [s.get("run", "") for s in steps]
    order = ["hack/lab/mgmt.sh token", "hack/lab/mgmt.sh seed", "hack/lab/mgmt.sh rerun",
             "hack/lab/mgmt.sh denials", "hack/lab/mgmt.sh down"]
    assert [r for r in runs if r in order] == order
    denials = next(s for s in steps if s.get("run") == "hack/lab/mgmt.sh denials")
    assert denials["if"] == "${{ !cancelled() }}"  # the evidence matters most after a failure
    script = (ROOT / "hack/lab/mgmt.sh").read_text()
    down = script[script.index("\ndown() {"):]
    # The verdicts come last, after every cleanup step: leftovers, then seed's units (#355).
    assert "\n  leftovers\n  (( unseeded )) || lab_die" in down[:down.index("\n}\n") + 3]
    assert "--live --output json" in script
    # Only the CAPMOX token reaches dciab: the site config carries no other Proxmox credential.
    builder = (ROOT / "hack/lab/site_config.py").read_text()
    assert 'px["credentials"] = {"tokenID": env("CAPMOX_TOKEN_ID"), "tokenSecret": {"env": "DCIAB_PVE_TOKEN"}}' in builder
    assert "lab_site_config mgmt " in script


def _live_report(tmp_path, token, *, missing=None, broad=None, confirmed=True, other_error=False):
    """A real `dciab validate --live --output json` report, built with live.Results."""
    sys.path.insert(0, str(ROOT / "lib"))
    try:
        from dciab_validate import findings, live
    finally:
        sys.path.remove(str(ROOT / "lib"))   # #255: not for every later test
    r = live.Results()
    base = ("spec", "platform", "proxmox")
    if missing:
        r.error(base + ("credentials", "tokenID"), f"the token lacks {missing}", "grant it")
    if broad:
        r.warn(base + ("credentials", "tokenID"), f"the token can do more than DCiaB needs: {broad}", "remove it")
    if confirmed and not missing:
        r.note(f"token {token} has every privilege docs/PROXMOX.md lists")
    if other_error:
        r.error(("spec", "time", "servers"), "pool.ntp.org did not answer", "check NTP")
    path = tmp_path / "live.json"
    path.write_text(findings.render_json("dciab.yaml", r.findings, r.notes))
    return path


@pytest.mark.parametrize("case,ok", [
    ({}, True),
    ({"other_error": True}, True),            # unrelated live findings don't fail the token check
    ({"missing": "VM.Allocate on /vms"}, False),
    ({"broad": "Sys.Modify on /"}, False),
    ({"confirmed": False}, False),            # the Proxmox check stopped before confirming
])
def test_token_findings_decides_on_the_token_alone(tmp_path, case, ok):
    token = "capmox@pve!dciab"
    report = _live_report(tmp_path, token, **case)
    r = subprocess.run([sys.executable, str(ROOT / "hack/lab/token_findings.py"), str(report), token],
                       capture_output=True, text=True)
    assert (r.returncode == 0) is ok, r.stdout + r.stderr


def test_token_findings_without_a_report_fails_clearly(tmp_path):
    empty = tmp_path / "live.json"
    empty.write_text("")
    r = subprocess.run([sys.executable, str(ROOT / "hack/lab/token_findings.py"), str(empty), "t@pve!x"],
                       capture_output=True, text=True)
    assert r.returncode == 1 and "wrote no report" in r.stderr and "Traceback" not in r.stderr


def test_denial_pattern_matches_proxmox_refusals_only(tmp_path):
    # One pattern for mgmt.sh denials and cluster.sh denials (capmox_denials in pve.sh).
    script = (ROOT / "hack/lab/pve.sh").read_text()
    pattern = re.search(r"^CAPMOX_DENIAL='([^']+)'$", script, re.M).group(1)
    for s in ("mgmt.sh", "cluster.sh"):
        text = (ROOT / "hack/lab" / s).read_text()
        assert "capmox_denials " in text and "DENIAL='" not in text, s
    hits = ['error: 403 Permission check failed (/vms/110, VM.Config.Disk)',
            'unable to clone: 403 Forbidden',
            'request failed: status code: 403']
    misses = ['resourceVersion "403" changed', 'took 0.403s', 'Reconciling ProxmoxMachine mgmt-cp-403',
              'machines.cluster.x-k8s.io is forbidden: User "x" cannot list']
    for line in hits + misses:
        found = subprocess.run(["grep", "-qiE", pattern], input=line, text=True).returncode == 0
        assert found is (line in hits), line
    # Thousands of matches are still found (no head/pipefail race).
    log = tmp_path / "capmox.log"
    log.write_text("403 Permission check failed (/vms/1, VM.Allocate)\n" * 5000)
    assert subprocess.run(["bash", "-o", "pipefail", "-c", f"grep -qiE '{pattern}' {log}"]).returncode == 0


def test_denials_keeps_capmox_logs_a_drain_would_lose_and_fails_on_lookup_errors():
    script = (ROOT / "hack/lab/mgmt.sh").read_text()
    checks = script[script.index("\nchecks() {"):]
    checks = checks[:checks.index("\n}\n")]
    # MGMT's CAPMOX logs are saved before the replacement deletes a Machine (its drain can evict the pod).
    assert checks.index("save_capmox_logs mgmt") < checks.index("delete machine")
    save = script[script.index("\nsave_capmox_logs() {"):]
    save = save[:save.index("\n}\n")]
    assert "--ignore-not-found" in save and "|| return 1" in save  # absent != lookup failed
    denials = script[script.index("\ndenials() {"):]
    denials = denials[:denials.index("\n}\n")]
    assert '"$LAB_DIR"/capmox-*.log' in denials and 'lab_die "can\'t read' in denials
    seed = script[script.index("\nseed() {"):]
    assert 'rm -f "$LAB_DIR"/capmox-*.log' in seed[:seed.index("\n}\n")]


def test_lab_yml_lets_the_reusable_workflows_read_lab_write_secrets():
    """Without secrets: inherit, a called workflow's job deployed to lab-write gets the
    environment's variables but empty secrets (lab runs 45745673160, 45751385186)."""
    calls = [job for job in load("lab.yml")["jobs"].values() if "uses" in job]
    assert len(calls) == len(REUSABLE)
    for job in calls:
        assert job.get("secrets") == "inherit", job["uses"]


def test_lab_pve_action_names_empty_inputs_before_running_the_check():
    action = yaml.safe_load((ROOT / ".github/actions/lab-pve/action.yml").read_text())
    steps = action["runs"]["steps"]
    assert "::error::lab-pve: input network is empty" in steps[0]["run"]
    assert "::error::lab-pve: input" in steps[1]["run"]
    assert steps[-1]["run"] == "hack/lab/check-token.sh"


# The lab's addresses are the repository variable LAB_NETWORK, not a file in the repository.
# lab-pve writes it before anything else (a later cleanup step, if: always(), reads it too),
# exports its path and checks it; check-token.sh reads proxmox.node from it.
def test_lab_pve_writes_and_checks_lab_network_first():
    action = yaml.safe_load((ROOT / ".github/actions/lab-pve/action.yml").read_text())
    assert action["inputs"]["network"]["required"] is True
    first = action["runs"]["steps"][0]
    assert first["env"]["NETWORK"] == "${{ inputs.network }}"
    run = first["run"]
    assert run.index('> "$RUNNER_TEMP/lab-network.yaml"') < run.index('LAB_NETWORK=$RUNNER_TEMP/lab-network.yaml" >> "$GITHUB_ENV"') \
        < run.index('hack/lab/check-network.py "$RUNNER_TEMP/lab-network.yaml"')
    assert action["runs"]["steps"][-1]["env"]["LAB_NETWORK"] == "${{ runner.temp }}/lab-network.yaml"
    for w in ("lab-cluster.yml", "lab-mgmt.yml", "lab-template.yml"):
        steps = load(w)["jobs"][next(iter(load(w)["jobs"]))]["steps"]
        i = next(n for n, s in enumerate(steps) if s.get("uses") == "./.github/actions/lab-pve")
        assert steps[i]["with"]["network"] == "${{ vars.LAB_NETWORK }}", w
        # No step before it runs a lab script (they all read LAB_NETWORK).
        assert not any("hack/lab/" in str(s.get("run", "")) for s in steps[:i]), w
    # Workflows that run hack/lab scripts without lab-pve read no lab address.
    # The build-only workflows (their own concurrency groups, tests/test_lab_runner.py) included.
    for w in ("lab-node-image.yml", "lab-runner-image.yml", "node-image-boot.yml", "lab-appliance.yml",
              "lab-services.yml"):
        text = (ROOT / ".github/workflows" / w).read_text()
        for script in set(re.findall(r"hack/(?:lab|e2e)/[\w.-]+\.sh", text)):
            body = (ROOT / script).read_text()
            assert "lab_get" not in body and "LAB_NETWORK" not in body and "pve.sh" not in body, (w, script)


def test_no_lab_script_reads_a_repository_file_for_the_lab_network():
    for f in (ROOT / "hack" / "lab").iterdir():
        if f.is_file() and f.suffix in ("", ".sh", ".py"):
            assert "network.yaml" not in f.read_text(), f.name
    assert not (ROOT / "handoff" / "lab" / "network.yaml").exists()


def _check_network():
    spec = importlib.util.spec_from_file_location("check_network", ROOT / "hack" / "lab" / "check-network.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# check-network.py fails a job on a key the scripts read before anything is created; every key
# they read must be on its list.
def test_check_network_lists_every_key_the_lab_scripts_read():
    required = set(_check_network().REQUIRED)
    used = set()
    for f in (ROOT / "hack" / "lab").iterdir():
        if f.is_file():
            used |= set(re.findall(r"lab_get ([a-zA-Z]\w*(?:\.\w+)+)", f.read_text()))
    # site_config.py and cluster.sh lab_values index the parsed document directly.
    site = (ROOT / "hack" / "lab" / "site_config.py").read_text()
    lab_values = _functions_in("cluster.sh", "lab_values")
    for section, keys in [("network", ["prefix", "gateway", "dns", "ntp"]), ("proxmox", ["node", "storage", "bridge"])]:
        for k in keys:
            if f'["{k}"]' in site or f'["{k}"]' in lab_values:
                used.add(f"{section}.{k}")
    for k in re.findall(r'm\["(\w+)"\]', site):
        used.add(f"clusters.mgmt.{k}")
    for k in re.findall(r'site\["(\w+)"\]', site):
        if k != "infra":
            used.add(f"site.{k}")
    for k in re.findall(r'site\["infra"\]\["(\w+)"\]', site):
        used.add(f"site.infra.{k}")
    for k in re.findall(r'c\["(\w+)"\]', lab_values):
        used.add(f"clusters.lab01.{k}")
    if 'n["backup"]["site"]' in site:
        used.add("backup.site")
    used.discard("KEY.PATH")
    assert used and used <= required, sorted(used - required)
    assert "backup.site" in used and "clusters.lab01.nodeIPRange" in used and "site.infra.serviceCIDR" in used


def test_check_network_fails_on_a_missing_or_mistyped_key(tmp_path):
    cn = _check_network()
    good = yaml.safe_load(Path(LAB_NETWORK).read_text())
    assert cn.problems(good) == []
    bad = yaml.safe_load(Path(LAB_NETWORK).read_text())
    del bad["backup"]
    bad["network"]["prefix"] = "24"
    bad["clusters"]["lab01"] = dict(bad["clusters"]["lab01"], apiVIP="not-an-ip")
    found = cn.problems(bad)
    assert "backup.site: missing" in found
    rules = yaml.safe_load(Path(LAB_NETWORK).read_text())
    rules["vmid"]["template"]["first"] = 800
    rules["clusters"]["mgmt"] = dict(rules["clusters"]["mgmt"], apiVIP="198.51.100.250")
    found_rules = cn.problems(rules)
    assert any(p.startswith("vmid:") for p in found_rules) and any(p.startswith("clusters:") for p in found_rules)
    assert any(p.startswith("network.prefix:") for p in found)
    assert any(p.startswith("clusters.lab01.apiVIP:") for p in found)
    f = tmp_path / "n.yaml"
    f.write_text(yaml.safe_dump(bad))
    r = subprocess.run([sys.executable, str(ROOT / "hack/lab/check-network.py"), str(f)], capture_output=True, text=True)
    assert r.returncode == 1 and "LAB_NETWORK backup.site: missing" in r.stderr


def test_lab_get_needs_lab_network():
    script = ". hack/lab/pve.sh\nlab_get proxmox.node\n"
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=ROOT, env={"PATH": "/usr/bin:/bin"})
    assert r.returncode != 0 and "LAB_NETWORK must name a file" in r.stderr
    r = _run_lab(script)
    assert r.returncode == 0 and r.stdout.strip() == "pve1"


# The repository variable LAB_NETWORK's stand-in (hack/lab/README.md): the scripts read no default.
LAB_NETWORK = str(ROOT / "tests" / "fixtures" / "lab-network.yaml")


def _bash(script: str) -> str:
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=ROOT,
                       env={**os.environ, "LAB_NETWORK": LAB_NETWORK})
    assert r.returncode == 0, r.stderr
    return r.stdout


def _functions(*names: str) -> str:
    text = (ROOT / "hack" / "lab" / "template.sh").read_text()
    out = []
    for name in names:
        start = text.index(f"\n{name}() {{") + 1
        out.append(text[start:text.index("\n}\n", start) + 3])
    return "".join(out)


FAKE_PVE = r'''
set -euo pipefail
PVE_NODE=pve; Q=/nodes/pve/qemu
lab_log() { echo "== $*"; }
lab_get() { case "$1" in vmid.template.first) echo 9000;; vmid.template.last) echo 9099;; vmid.templateReplace) echo 9005;; vmid.templateReplaceTest) echo 9006;; esac; }
pve() {
  case "$1 $2" in
    "GET /cluster/resources?type=vm") echo '[{"vmid":9001,"node":"pve","name":"dciab-node-aaaaaaaaaaaa","template":1},
      {"vmid":9005,"node":"pve","name":"dciab-node-dddddddddddd","template":1},
      {"vmid":9006,"node":"pve","name":"dciab-node-eeeeeeeeeeee","template":1},
      {"vmid":9003,"node":"pve","template":1},{"vmid":9002,"node":"pve","name":"dciab-node-bbbbbbbbbbbb","template":0},
      {"vmid":9004,"node":"other","template":1},{"vmid":100,"node":"pve","template":1},
      {"vmid":9000,"node":"pve","name":"dciab-node-bbbbbbbbbbbb","template":0}]';;
    "GET /nodes/pve/qemu/9000/config") echo '{"description":"someone else'"'"'s","template":0}';;
    "GET /nodes/pve/qemu/9001/config") echo '{"description":"DCiaB node template (dciab templates). Do not edit.\nsha256: aaaa\nfrom: x","template":1}';;
    "GET /nodes/pve/qemu/9003/config") echo '{"description":"DCiaB node template (dciab templates). Do not edit.\nsha256: cccc\n","template":1}';;
    "GET /nodes/pve/qemu/9002/config") echo '{"description":"DCiaB node template (dciab templates). Do not edit.\nsha256: bbbb\n","template":0}';;
    "GET /nodes/pve/qemu/9005/config") echo '{"description":"DCiaB node template (dciab templates). Do not edit.\nsha256: dddd\n","template":1}';;
    "GET /nodes/pve/qemu/9006/config") echo '{"description":"DCiaB node template (dciab templates). Do not edit.\nsha256: eeee\n","template":1}';;
    "GET /nodes/pve/qemu/9004/config"|"GET /nodes/pve/qemu/100/config") echo '{"description":"sha256: cccc"}';;
    "DELETE "*) echo "DELETED $2" >&2; echo UPID;;
    *) return 1;;
  esac
}
task() { :; }
'''


def test_lab_template_reuses_the_template_of_the_same_disk():
    # PR #280 review: every run took a new VMID, and a second template with the same name could follow.
    script = FAKE_PVE + _functions("find_disk_template") + '''
echo "a=$(find_disk_template aaaa)"; echo "b=$(find_disk_template bbbb)"; echo "c=$(find_disk_template cccc)"
echo "d=$(find_disk_template dddd)"; echo "e=$(find_disk_template eeee)"'''
    out = _bash(script).split()
    # Matched by the description's sha256 (a lagging /cluster/resources has no name for a new one),
    # in CI's range on the node only, and never the --replace test's fixtures (9005 and 9006 here).
    assert out == ["a=9001", "1", "b=9002", "0", "c=9003", "1", "d=", "e="]


def test_lab_template_cleans_up_what_it_made_on_any_failure():
    # PR #280 review: a failure after the template existed (the final name lookup) skipped cleanup.
    cases = {"made": ("PUB_VMID=9001; PUB_REUSED=0; PUB_DONE=0", True),
             "reused": ("PUB_VMID=9001; PUB_REUSED=1; PUB_DONE=0", False),
             "done": ("PUB_VMID=9001; PUB_REUSED=0; PUB_DONE=1", False),
             "none yet": ('PUB_VMID=""; PUB_REUSED=0; PUB_DONE=0', False)}
    for what, (state, deleted) in cases.items():
        script = FAKE_PVE + 'sudo() { "$@"; }\nPUB_WORK=""\n' + _functions("dciab_publish_cleanup") + \
            f"{state}\ntrap dciab_publish_cleanup EXIT\nfalse\n"
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=ROOT)
        assert r.returncode == 1, what
        assert ("DELETED /nodes/pve/qemu/9001?purge=1" in r.stderr) is deleted, (what, r.stderr)
    text = (ROOT / "hack" / "lab" / "template.sh").read_text()
    body = _functions("dciab_publish")
    assert "trap dciab_publish_cleanup EXIT" in body and "failed()" not in text
    assert body.index("find_disk_template") < body.index("pve_free_vmid")
    assert "pve_vmid_by_name" not in body          # the final check reads the VM's own config


def test_pve_vmid_by_name_prefers_a_template_then_the_lowest_vmid():
    script = (ROOT / "hack" / "lab" / "pve.sh").read_text() + r'''
pve() {
  case "$2" in
    /nodes) echo '[{"node":"pve1","status":"online"},{"node":"pve2","status":"online"},{"node":"pve3","status":"offline"}]';;
    /nodes/pve1/qemu) echo '[{"vmid":9005,"name":"n"},{"vmid":9007,"name":"n","template":1},{"vmid":9001,"name":"m","template":1}]';;
    /nodes/pve2/qemu) echo '[{"vmid":9006,"name":"n","template":1}]';;
    /nodes/pve3/qemu) echo "pve3 must not be asked" >&2; return 22;;
    *) echo "unexpected $*" >&2; return 22;;
  esac
}
pve_vmid_by_name n; pve_vmid_by_name m; echo "[$(pve_vmid_by_name none)]"'''
    assert _bash(script).split() == ["9006", "9001", "[]"]


def test_pve_vmid_by_name_reads_the_nodes_not_the_lagging_cluster_resources():
    # Lab run 46166604667: a template made seconds earlier was in /cluster/resources without its name.
    text = (ROOT / "hack" / "lab" / "pve.sh").read_text()
    for fn in ("pve_vms", "pve_vmid_by_name", "pve_vms_named"):
        body = text[text.index(f"\n{fn}() {{"):text.index("\n}\n", text.index(f"\n{fn}() {{"))]
        assert "/cluster/resources" not in body, fn
    assert '"/nodes/$node/qemu"' in text[text.index("\npve_vms() {"):]
    script = text + r'''
pve() {
  case "$2" in
    /nodes) echo '[{"node":"pve1","status":"online"},{"node":"pve2","status":"online"}]';;
    /nodes/pve1/qemu) echo '[{"vmid":9001,"name":"dciab-node-aaaa","template":1}]';;
    /nodes/pve2/qemu) echo '[{"vmid":9002,"name":"dciab-node-aaaa","template":1}]';;
    /cluster/resources*) echo '[{"vmid":9001,"template":0}]';;
  esac
}
pve_vmid_by_name dciab-node-aaaa; pve_vmid_by_name dciab-node-aaaa pve2'''
    assert _bash(script).split() == ["9001", "9002"]        # NODE restricts the search to that node


LOOKUP_FAILS = r'''
pve() {
  case "$2" in
    /nodes) [[ "$FAIL" != nodes ]] || return 22
            [[ "$FAIL" != offline ]] || { echo '[{"node":"pve1","status":"offline"}]'; return 0; }
            echo '[{"node":"pve1","status":"online"},{"node":"pve2","status":"online"}]';;
    /nodes/pve1/qemu) echo '[{"vmid":9001,"name":"x","template":1}]';;
    /nodes/pve2/qemu) [[ "$FAIL" != pve2 ]] || return 22; echo '[]';;
    DELETE*|*) echo "CALLED $*" >&2;;
  esac
}
'''


def test_pve_vmid_by_name_fails_when_it_cannot_tell():
    # PR #295 review: a failed list must not read as "no such VM" (the delete step then reported success).
    lib = (ROOT / "hack" / "lab" / "pve.sh").read_text() + LOOKUP_FAILS
    for fail, msg in {"nodes": "can't list the Proxmox nodes", "offline": "no online Proxmox node",
                      "pve2": "can't list the VMs on pve2"}.items():
        r = subprocess.run(["bash", "-c", "set -euo pipefail\n" + lib + 'id="$(pve_vmid_by_name x)" || exit 7\necho "id=$id"'],
                           capture_output=True, text=True, cwd=ROOT, env={"PATH": "/usr/bin:/bin", "FAIL": fail})
        assert r.returncode == 7 and msg in r.stderr and "id=" not in r.stdout, (fail, r.stderr)
    r = subprocess.run(["bash", "-c", "set -euo pipefail\n" + lib + 'pve_vmid_by_name x pve1'],
                       capture_output=True, text=True, cwd=ROOT, env={"PATH": "/usr/bin:/bin", "FAIL": "pve2"})
    assert r.returncode == 0 and r.stdout.split() == ["9001"]    # pve2 isn't asked when NODE is pve1


def test_lab_template_delete_does_not_report_success_when_the_lookup_fails():
    lib = (ROOT / "hack" / "lab" / "pve.sh").read_text() + LOOKUP_FAILS
    script = "set -euo pipefail\n" + lib + 'lab_die() { echo "lab: $*" >&2; exit 1; }\nPVE_NODE=pve2; Q=/nodes/pve2/qemu\ntask() { :; }\n' \
        + _functions("delete_template") + "delete_template x\n"
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=ROOT,
                       env={"PATH": "/usr/bin:/bin", "FAIL": "pve2"})
    assert r.returncode == 1 and "not deleted" in r.stderr and "no template called" not in r.stdout
    text = (ROOT / "hack" / "lab" / "template.sh").read_text()
    assert '[[ -z "$(pve_vmid_by_name' not in text          # a lookup inside [[ ]] hides its failure


def test_lab_template_test_shows_why_before_dropping_a_failed_clone(tmp_path):
    # #292: cloud-init ended in "status: error", and the clone was dropped without a word on why.
    fakes = r'''
set -euo pipefail
Q=/nodes/pve/qemu
pve() { echo "PVE $*" >>"$LOG"; echo "PVE $*" >&2; [[ "$*" != *agent/ping* || "${AGENT_UP:-1}" == 1 ]]; }
sleep() { :; }
vm_ssh() { [[ "${SSH_OK:-1}" == 1 ]] || return 255; echo "SSH ${*: -1}" | head -2 >&2; echo SSH >>"$LOG"; }
agent_exec() { echo "AGENT $*" >&2; echo AGENT >>"$LOG"; [[ "${AGENT_DIES:-0}" == 0 ]] || { echo "lab: died" >&2; exit 1; }; }
''' + _functions("diagnose_test_vm", "drop_test_vm")
    runs = iter(range(100))

    def run(tail, **env):
        log = tmp_path / f"log{next(runs)}"
        log.touch()
        r = subprocess.run(["bash", "-c", fakes + tail], capture_output=True, text=True, cwd=ROOT,
                           env={"PATH": "/usr/bin:/bin", "LOG": str(log), **env})
        return r.returncode, r.stderr, log.read_text()

    rc, err, log = run('TEST_VM=9100; IP=192.0.2.9; KEY="$(mktemp)"; WORK="$(mktemp -d)"\ntrap drop_test_vm EXIT\nfalse\n')
    assert rc == 1 and "diagnosis of test VM 9100" in err and "cloud-init status --long" in err
    assert log.index("SSH") < log.index("PVE DELETE")                               # before the clone goes
    rc, err, log = run('TEST_VM=9100; IP=192.0.2.9; KEY="$(mktemp)"; WORK="$(mktemp -d)"\ntrap drop_test_vm EXIT\nfalse\n',
                  SSH_OK="0")
    assert rc == 1 and "AGENT 9100 cloud-init status --long" in err
    assert log.index("AGENT") < log.index("PVE DELETE")
    rc, err, log = run('TEST_VM=9100; IP=192.0.2.9; KEY="$(mktemp)"; WORK="$(mktemp -d)"\ntrap drop_test_vm EXIT\ntrue\n')
    assert rc == 0 and "diagnosis" not in err and "PVE DELETE" in log             # a pass stays quiet
    start = 'TEST_VM=9100; IP=192.0.2.9; KEY="$(mktemp)"; WORK="$(mktemp -d)"\ntrap drop_test_vm EXIT\n'
    # Never fails: a diagnosis that dies (lab_die in agent_exec) still leaves cleanup and the status.
    rc, err, log = run(start + "exit 3\n", SSH_OK="0", AGENT_DIES="1")
    assert rc == 3 and "AGENT" in log and log.index("AGENT") < log.index("PVE DELETE")
    # No agent either: one ping, no 60-second wait on exec-status.
    rc, err, log = run(start + "false\n", SSH_OK="0", AGENT_UP="0")
    assert rc == 1 and "AGENT" not in log and "no guest agent either" in err and "PVE DELETE" in log
    # Cancelled (a signal's status): straight to cleanup.
    rc, err, log = run(start + "exit 130\n")
    assert rc == 130 and "diagnosis" not in err and "PVE DELETE" in log
    # A command that hangs on the clone can't hold cleanup up: the diagnosis's session is bounded.
    text = (ROOT / "hack" / "lab" / "template.sh").read_text()
    assert "VM_SSH_TIMEOUT=120 vm_ssh 'set +e" in _functions("diagnose_test_vm")
    start_ssh = text.index("vm_ssh() {")
    real_ssh = text[start_ssh:text.index('"$@"; }', start_ssh) + len('"$@"; }')]
    out = _bash("KEY=k; IP=192.0.2.9\nssh() { echo \"ARGS $*\"; }\ntimeout() { echo \"TIMEOUT $*\"; }\n" + real_ssh
                + "\nvm_ssh plain\nVM_SSH_TIMEOUT=120 vm_ssh bounded\n")
    assert out.splitlines()[0].startswith("ARGS -i k") and out.splitlines()[1].startswith("TIMEOUT --kill-after=10 120 ssh -i k")
    text = (ROOT / "hack" / "lab" / "template.sh").read_text()
    assert "cloud-init status --long | head" not in text


def _fake_curl_pve(tail: str, **env) -> str:
    """pve() from pve.sh with a curl that prints its arguments (and valid JSON for the parser)."""
    script = (ROOT / "hack" / "lab" / "pve.sh").read_text() + r'''
PVE_PIN=sha256//x; PVE_URL=https://pve.invalid:8006; PVE_TOKEN_ID=t; PVE_TOKEN_SECRET=s
curl() { printf 'ARG %s\n' "$@" >&2; echo '{"data":"ok"}'; }
''' + tail
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=ROOT,
                       env={"PATH": "/usr/bin:/bin", **env})
    assert r.returncode == 0, r.stderr
    return r.stderr


def _curl_args(err: str) -> list:
    return [line[4:] for line in err.splitlines() if line.startswith("ARG ")]


def test_pve_bounds_every_call_with_connect_and_total_timeouts():
    # #254, #294: a hung API call (the agent ping, the stop, the delete) held a job and its cleanup.
    args = _curl_args(_fake_curl_pve("pve GET /version >/dev/null\n"))
    assert args[args.index("--connect-timeout") + 1] == "10"
    assert args[args.index("--max-time") + 1] == "120"
    # A long call raises its own bound; the environment can change both.
    args = _curl_args(_fake_curl_pve("PVE_MAX_TIME=1800 pve POST /upload >/dev/null\n"))
    assert args[args.index("--max-time") + 1] == "1800"
    args = _curl_args(_fake_curl_pve("pve GET /version >/dev/null\n", PVE_CONNECT_TIMEOUT="3", PVE_MAX_TIME="7"))
    assert args[args.index("--connect-timeout") + 1] == "3" and args[args.index("--max-time") + 1] == "7"
    # The certificate read is bounded too.
    text = (ROOT / "hack" / "lab" / "pve.sh").read_text()
    assert 'timeout "${PVE_CONNECT_TIMEOUT:-10}" openssl s_client' in text


def test_the_disk_upload_gets_a_longer_bound_than_other_calls():
    # The only call that moves a disk; every other pve call returns at once (a task UPID) or polls.
    text = (ROOT / "hack" / "lab" / "template.sh").read_text()
    uploads = [line for line in text.splitlines() if "/upload" in line and "pve " in line]
    assert uploads and all("PVE_MAX_TIME=1800 pve POST" in line for line in uploads)
    assert "PVE_MAX_TIME" not in text.replace("PVE_MAX_TIME=1800 pve POST", "")


@pytest.mark.parametrize("rc,diagnosed", [(1, True), (255, True), (137, True), (130, False), (143, False)])
def test_lab_template_test_diagnoses_every_failure_but_a_cancellation(tmp_path, rc, diagnosed):
    # #294: any status above 128 skipped the diagnosis, ssh's 255 and SIGKILL's 137 included.
    log = tmp_path / "log"
    script = r'''
set -euo pipefail
Q=/nodes/pve/qemu
pve() { echo "PVE $*" >>"$LOG"; }
sleep() { :; }
diagnose_test_vm() { echo DIAGNOSED >>"$LOG"; }
''' + _functions("drop_test_vm") + f'TEST_VM=9100; WORK="$(mktemp -d)"\ntrap drop_test_vm EXIT\nexit {rc}\n'
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=ROOT,
                       env={"PATH": "/usr/bin:/bin", "LOG": str(log)})
    out = log.read_text()
    assert r.returncode == rc and ("DIAGNOSED" in out) is diagnosed and "PVE DELETE" in out, (rc, out)


def _functions_in(script: str, *names: str) -> str:
    text = (ROOT / "hack" / "lab" / script).read_text()
    out = []
    for name in names:
        start = text.index(f"\n{name}() {{") + 1
        out.append(text[start:text.index("\n}\n", start) + 3])
    return "".join(out)


# The nodes' own lists hold mgmt-a (9101), lab01-x (9201) and lab01-y (9202); /cluster/resources
# lags: it has none of their names (lab run 46166604667).
NODE_LISTS = (ROOT / "hack" / "lab" / "pve.sh").read_text() + r'''
pve() {
  case "$1 $2" in
    "GET /nodes") echo '[{"node":"pve","status":"online"},{"node":"pve2","status":"online"}]';;
    "GET /nodes/pve/qemu") [[ "${FAIL:-}" != pve ]] || return 22
      if [[ "${GONE:-0}" == 1 ]]; then echo '[{"vmid":100,"name":"other"}]'; return 0; fi
      echo '[{"vmid":9202,"name":"lab01-y"},{"vmid":9101,"name":"mgmt-a","template":0},{"vmid":9201,"name":"lab01-x"},{"vmid":9300}]';;
    "GET /nodes/pve2/qemu") echo '[{"vmid":9401,"name":"mgmt-b"}]';;
    "GET /cluster/resources?type=vm") echo '[{"vmid":9101},{"vmid":9201},{"vmid":9202}]';;
    "GET /nodes/pve/storage/local/content?content=iso") echo '[]';;
    *) echo "unexpected $*" >&2; return 22;;
  esac
}
'''


def _run_lab(script: str, **env):
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=ROOT,
                          env={"PATH": "/usr/bin:/bin", "LAB_NETWORK": LAB_NETWORK, **env})


def test_pve_vms_named_reads_the_nodes_own_lists():
    # #296: teardown checks matched names in the lagging /cluster/resources.
    out = _bash("set -euo pipefail\n" + NODE_LISTS + 'pve_vms_named lab01- pve; echo "--"; pve_vms_named mgmt-; '
                'echo "--"; pve_vms_named mgmt- pve; echo "--"; echo "[$(pve_vms_named nope pve)]"')
    assert out.split("--") == ["9201\n9202\n", "\n9101\n9401\n", "\n9101\n", "\n[]\n"]
    r = _run_lab("set -euo pipefail\n" + NODE_LISTS + 'left="$(pve_vms_named lab01- pve)" || exit 7\necho "left=$left"', FAIL="pve")
    assert r.returncode == 7 and "can't list the VMs on pve" in r.stderr and "left=" not in r.stdout


def test_pve_wait_vms_gone_retries_a_failed_read_and_never_takes_it_as_gone():
    fake_clock = 'T=0; date() { echo "$T"; }; sleep() { T=$((T + $1)); }\n'
    lib = "set -euo pipefail\n" + NODE_LISTS + fake_clock
    assert _run_lab(lib + "pve_wait_vms_gone lab01- pve 60", GONE="1").returncode == 0
    r = _run_lab(lib + "pve_wait_vms_gone lab01- pve 60")
    assert r.returncode == 1 and "after 60s, lab01-* on pve: VMs 9201 9202 are left" in r.stderr
    r = _run_lab(lib + "pve_wait_vms_gone lab01- pve 60", FAIL="pve")
    assert r.returncode == 1 and "the VM list can't be read" in r.stderr
    # A read that fails once, then shows nothing left: still gone.
    # (The count is kept in a file: each read runs in a subshell.)
    r = _run_lab(lib + 'eval "orig_$(declare -f pve)"\nN="$(mktemp)"\n'
                 'pve() { if [[ "$2" == /nodes/pve/qemu ]]; then echo x >>"$N"; (( $(wc -l <"$N") > 1 )) || return 22; fi; orig_pve "$@"; }\n'
                 "pve_wait_vms_gone lab01- pve 60", GONE="1")
    assert r.returncode == 0, r.stderr


def test_cluster_down_fails_when_lab01_vms_are_left_or_cannot_be_seen(tmp_path):
    # #296: a lagging /cluster/resources row without its name let the wait end while VMs remained,
    # and a failed list read as "nothing left". #322: the chart keeps the Cluster on uninstall,
    # so down deletes it first, and sweeps lab01's VMs (only lab01's) when CAPI didn't.
    fakes = "set -euo pipefail\n" + NODE_LISTS + r'''
eval "orig_$(declare -f pve)"
pve() { case "$1" in POST|DELETE) echo "PVE $1 $2" >>"$LOG"; echo '"UPID:x"';; *) orig_pve "$@";; esac; }
pve_wait() { :; }
NAME=lab01 NS=cluster-lab01 KIND=dciab-ci
T=0; date() { echo "$T"; }; sleep() { T=$((T + $1)); }
lab_die() { echo "lab: $*" >&2; exit 1; }
lab_get() { echo pve; }
kubectl() { echo "KUBECTL $*" >>"$LOG"; }
helm() { echo "HELM $*" >>"$LOG"; }
sudo() { echo "SUDO $*" >>"$LOG"; }
pve_init() { [[ "${INIT_FAILS:-0}" == 0 ]] || lab_die "cannot read the TLS certificate"; }
''' + _functions_in("cluster.sh", "sweep", "down") + "down\n"
    for case, env, ok in [("gone", {"GONE": "1"}, True), ("left", {}, False), ("unreadable", {"FAIL": "pve"}, False),
                          ("no API", {"INIT_FAILS": "1"}, False)]:
        log = tmp_path / case.replace(" ", "-")
        log.touch()
        r = _run_lab(fakes, LOG=str(log), JANITOR_TOKEN_ID="j", JANITOR_TOKEN_SECRET="s", **env)
        assert (r.returncode == 0) is ok, (case, r.stderr)
        lines = log.read_text().splitlines()
        assert "SUDO env KIND_EXPERIMENTAL_PROVIDER=podman kind delete cluster --name dciab-ci" in lines, case
        deleted = [i for i, l in enumerate(lines) if l.startswith("KUBECTL -n cluster-lab01 delete cluster lab01")]
        uninstalled = [i for i, l in enumerate(lines) if l.startswith("HELM -n cluster-lab01 uninstall lab01")]
        assert deleted and uninstalled and deleted[0] < uninstalled[0], (case, lines)
        destroyed = [l for l in lines if l.startswith("PVE DELETE")]
        if case == "left":
            assert destroyed == ["PVE DELETE /nodes/pve/qemu/9201?purge=1&destroy-unreferenced-disks=1",
                                 "PVE DELETE /nodes/pve/storage/local/content/local:iso/user-data-9201.iso",
                                 "PVE DELETE /nodes/pve/qemu/9202?purge=1&destroy-unreferenced-disks=1",
                                 "PVE DELETE /nodes/pve/storage/local/content/local:iso/user-data-9202.iso"], lines
        else:
            assert not destroyed, (case, lines)
        if not ok:
            assert "CAPI didn't delete lab01's VMs from pve" in r.stderr, (case, r.stderr)

    # An ISO the sweep couldn't delete is named: once its VM is gone nothing ties it to lab01.
    iso = fakes.replace('''"GET /nodes/pve/storage/local/content?content=iso") echo '[]';;''',
                        '''"GET /nodes/pve/storage/local/content?content=iso") echo '[{"volid":"local:iso/user-data-9202.iso"},{"volid":"local:iso/user-data-77.iso"}]';;''')
    assert iso != fakes
    log = tmp_path / "iso"
    log.touch()
    r = _run_lab(iso.replace("down\n", "") + 'pve_wait_vms_gone() { :; }\nsweep\n',
                 LOG=str(log), JANITOR_TOKEN_ID="j", JANITOR_TOKEN_SECRET="s")
    assert r.returncode == 1 and "delete these by hand, their VMs are gone: local:iso/user-data-9202.iso" in r.stderr, r.stderr
    assert "user-data-77" not in r.stderr


# #322: build waited for every Machine before the cilium step, but nodes are NotReady without a
# CNI and the health check replaces them after 5 minutes. Like dciab mgmt, build waits for the
# first control plane node; cilium installs the CNI and kubelet-csr-approver, then waits.
def test_cluster_build_waits_for_the_control_plane_and_cilium_for_the_machines():
    build = _functions_in("cluster.sh", "build")
    assert "ControlPlaneInitialized=True" in build and "get machines" not in build
    cilium = _functions_in("cluster.sh", "cilium")
    steps = [cilium.index(s) for s in ('cilium/install.sh" "$v" --no-wait', "addons/kubelet-csr-approver/install.sh",
                                       'cilium/install.sh" "$v" --wait', "all_running")]
    assert steps == sorted(steps)
    assert "curl -fsk" in build      # a 503 from /readyz isn't ready
    waits = _functions_in("cluster.sh", "all_running")
    assert 'start="$(now)"' in waits and "T0" not in waits      # its own deadline
    mgmt = (ROOT / "lib" / "steps" / "mgmt.sh").read_text()
    assert "ControlPlaneInitialized" in mgmt and "kubelet-csr-approver/install.sh" in mgmt


# Lab run 46224098839: with serverTLSBootstrap, the control plane controller can't reach etcd
# through the kubelet until kubelet-csr-approver runs, so waiting for every node first never ends.
# dciab mgmt had the same order.
def test_mgmt_approves_kubelet_certificates_before_waiting_for_nodes():
    mgmt = (ROOT / "lib" / "steps" / "mgmt.sh").read_text()
    step = mgmt[mgmt.index("\nstep cilium"):mgmt.index("finish_if cilium")]
    order = [step.index(s) for s in ('cilium/install.sh" "$values" --no-wait', "kubelet-csr-approver/install.sh",
                                     'cilium/install.sh" "$values" --wait', 'vsphere-cpi/install.sh" "$config" --wait')]
    assert order == sorted(order), step


# Lab run 46783318155: dciab mgmt's Cilium install (--no-wait, before kubelet-csr-approver)
# timed out on "cilium-operator not ready, Available: 1/2". helm's --wait wants both operator
# replicas, and the second needs a second control plane node, which only joins after the
# approver. Install waits for what can be ready on the nodes there are; --wait for the rest.
def test_cilium_install_waits_only_for_what_one_node_can_run():
    script = (ROOT / "addons" / "cilium" / "install.sh").read_text()
    body = script[script.index("    if (( install )); then"):]
    install = body[:body.index("(( wait )) || exit 0")]
    helm = next(l for l in install.splitlines() if "helm upgrade --install cilium" in l)
    assert "--wait" not in helm
    assert install.index(helm) < install.index("rollout status ds/cilium") < install.index("operator_ready one")
    rest = body[body.index("(( wait )) || exit 0"):]
    assert rest.index("wait node --all --for=condition=Ready") < rest.index("rollout status ds/cilium") \
        < rest.index("operator_ready all")
    # Not Available (true with no replica on a 1-node control plane) nor rollout status on the
    # operator (it fails at once past the progress deadline): operator_ready polls the counts.
    assert "condition=Available" not in script and "rollout status deploy/cilium-operator" not in script


def test_cilium_operator_ready_counts_replicas():
    script = (ROOT / "addons" / "cilium" / "install.sh").read_text()
    start = script.index("\noperator_ready() {") + 1
    func = script[start:script.index("\n}\n", start) + 3]
    for counts, want, ok in [("1 0 1", "one", False), ("2 1 2", "one", True), ("2 1 2", "all", False),
                             ("2 2 2", "all", True), ("2 2 1", "all", False), ("", "one", False)]:
        r = subprocess.run(["bash", "-c", "set -euo pipefail\nkubeconfig=k\nsleep() { :; }\n"
                            f"kubectl() {{ case \"$*\" in *jsonpath*) echo '{counts}';; esac; }}\n"
                            + func + f"operator_ready {want}\n"], capture_output=True, text=True)
        assert (r.returncode == 0) is ok, (counts, want, r.stderr)
        if not ok:
            assert f"wanted {want}" in r.stderr


def test_csr_approver_runs_before_the_cpi_initializes_a_node():
    values = yaml.safe_load((ROOT / "addons" / "kubelet-csr-approver" / "values.yaml").read_text())
    assert {"key": "node.cloudprovider.kubernetes.io/uninitialized", "operator": "Exists",
            "effect": "NoSchedule"} in values["tolerations"]


def test_cilium_install_splits_install_from_the_node_wait(tmp_path):
    script = (ROOT / "addons" / "cilium" / "install.sh").read_text()
    body = script[script.index("    if (( install )); then"):]
    assert body.index("helm upgrade --install") < body.index("(( wait )) || exit 0") < body.index("waiting for $nodes nodes")
    # A bad mode still prints the usage.
    r = subprocess.run(["bash", str(ROOT / "addons" / "cilium" / "install.sh"), "a", "--bogus", "b"],
                       capture_output=True, text=True)
    assert r.returncode == 2 and "--no-wait <kubeconfig>" in r.stderr


def test_cluster_values_sweeps_before_it_builds():
    values = _functions_in("cluster.sh", "values")
    assert values.index("sweep") < values.index("lab_values")


def test_sweep_destroys_as_the_janitor_token():
    pve = (ROOT / "hack" / "lab" / "pve.sh").read_text()
    sweep = pve[pve.index("\npve_sweep() {"):]
    sweep = sweep[:sweep.index("\n}\n") + 3]
    assert 'local PVE_TOKEN_ID="$JANITOR_TOKEN_ID" PVE_TOKEN_SECRET="$JANITOR_TOKEN_SECRET"' in sweep
    assert '\nsweep() { pve_sweep "$NAME-"; }\n' in (ROOT / "hack" / "lab" / "cluster.sh").read_text()
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "lab-cluster.yml").read_text())
    steps = {s.get("name"): s for s in wf["jobs"]["cluster"]["steps"]}
    for name in ("Values, secrets and CA", "Clean up"):
        assert steps[name]["env"]["JANITOR_TOKEN_ID"] == "${{ secrets.JANITOR_TOKEN_ID }}", name


# A moved MGMT deletes itself, and the controllers doing it run on the machines they delete, so
# its last VMs stay (no run had got past the move to show it). mgmt.sh down sweeps mgmt-* as
# the janitor after its wait, before leftovers checks; the Clean up step has the janitor token.
def test_mgmt_down_sweeps_what_a_self_deleting_mgmt_leaves():
    down = _functions_in("mgmt.sh", "down")
    wait = down.index('pve_wait_vms_gone mgmt- "$PVE_NODE" 900')
    sweep = down.index("( pve_sweep mgmt- ) ||")
    assert wait < sweep < down.index("\n  leftovers\n")
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "lab-mgmt.yml").read_text())
    steps = {s.get("name"): s for s in wf["jobs"]["mgmt"]["steps"]}
    assert steps["Clean up"]["env"]["JANITOR_TOKEN_ID"] == "${{ secrets.JANITOR_TOKEN_ID }}"
    assert steps["Clean up"]["env"]["JANITOR_TOKEN_SECRET"] == "${{ secrets.JANITOR_TOKEN_SECRET }}"


def test_mgmt_leftovers_reads_the_nodes_own_lists():
    fakes = "set -euo pipefail\n" + NODE_LISTS + r'''
T=0; date() { echo "$T"; }; sleep() { T=$((T + $1)); }
lab_die() { echo "lab: $*" >&2; exit 1; }
lab_get() { echo pve; }
pve_init() { :; }
''' + _functions_in("mgmt.sh", "leftovers") + "leftovers\n"
    r = _run_lab(fakes)      # /cluster/resources has no names: the old check passed here
    assert r.returncode == 1 and "MGMT VMs are still on Proxmox: 9101" in r.stderr, r.stderr
    r = _run_lab(fakes, FAIL="pve")
    assert r.returncode == 1 and "can't tell whether MGMT VMs are left" in r.stderr, r.stderr
    r = _run_lab(fakes, GONE="1")
    assert r.returncode == 0 and "no MGMT VMs and no orphaned user-data ISOs left" in r.stdout, r.stderr
    text = (ROOT / "hack" / "lab" / "mgmt.sh").read_text()
    for fn in ("down", "leftovers"):
        assert "/cluster/resources" not in _functions_in("mgmt.sh", fn), fn
    assert "/cluster/resources" not in _functions_in("cluster.sh", "down")
    assert "pve_init 2>/dev/null &&" not in text


@pytest.mark.parametrize("script", ["cluster.sh", "mgmt.sh"])
def test_the_template_is_looked_up_on_the_lab_node_only(script):
    # #296 (comment): a node that refuses its list failed the lookup, and a same-named template
    # on another node could be picked.
    text = (ROOT / "hack" / "lab" / script).read_text()
    lookups = re.findall(r"pve_vmid_by_name [^)]*\)", text)
    assert lookups and all(call.endswith('"$PVE_NODE")') for call in lookups), lookups


# #299: lab node image's "Already published?" read a published tag as half published. skopeo's
# read failed (its output was thrown away) while oras read the disk; a saved login with an
# expired GITHUB_TOKEN is the likely cause. The stubs answer as GHCR does through each tool.
GHCR_STUBS = {
    "skopeo": r'''#!/bin/bash
echo "skopeo $*" >>"$CALLS"
case "$1" in
  login) cat >/dev/null; for a; do [[ "$prev" == --authfile ]] && echo '{"auths":{"ghcr.io":{"auth":"x"}}}' >"$a"; prev="$a"; done; exit 0;;
  inspect) case "${SKOPEO:-ok}" in
      ok) echo '{}';;
      absent) echo "time=x level=fatal msg=\"Error parsing image name ${@: -1}: reading manifest in ghcr.io/o/dciab-node: manifest unknown\"" >&2; exit 1;;
      stale) echo "level=fatal msg=\"Error parsing image name ${@: -1}: unable to retrieve auth token: invalid username/password: unauthorized: authentication required\"" >&2; exit 1;;
    esac;;
esac
''',
    "oras": r'''#!/bin/bash
echo "oras $*" >>"$CALLS"
case "${ORAS:-ok}" in
  ok) echo '{}';;
  absent) echo "Error: ${@: -1}: not found" >&2; exit 1;;
  stale) echo "Error: failed to fetch ${@: -1}: GET \"https://ghcr.io/token\": response status code 403: denied: denied" >&2; exit 1;;
esac
''',
    "sudo": '#!/bin/bash\necho "sudo $*" >>"$CALLS"\n',
}


def _ghcr_env(tmp_path, **env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in GHCR_STUBS.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "calls").touch()
    (tmp_path / "out").touch()
    (tmp_path / "summary").touch()
    return {"PATH": f"{bin_dir}:/usr/bin:/bin", "CALLS": str(tmp_path / "calls"), "RUNNER_TEMP": str(tmp_path),
            "GH_TOKEN": "tok", "GITHUB_ACTOR": "ci", "GITHUB_REPOSITORY_OWNER": "Owner",
            "GITHUB_OUTPUT": str(tmp_path / "out"), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"), **env}


def _step(workflow, job, name):
    return next(s for s in load(workflow)["jobs"][job]["steps"] if s.get("name") == name)


@pytest.mark.parametrize("skopeo,oras,rc,expect", [
    ("ok", "ok", 0, "skip=true"),
    ("absent", "absent", 0, "skip=false"),
    ("absent", "ok", 1, "is half published (image: false, disk: true)"),
    ("stale", "ok", 1, "can't tell whether ghcr.io/owner/dciab-node:T is published"),   # #299's run
    ("ok", "stale", 1, "can't tell whether ghcr.io/owner/dciab-node-disk:T-proxmox is published"),
])
def test_node_image_already_published_tells_absent_from_cant_read(tmp_path, skopeo, oras, rc, expect):
    run = _step("lab-node-image.yml", "image", "Already published?")["run"]
    env = _ghcr_env(tmp_path, TAG="T", SKOPEO=skopeo, ORAS=oras)
    r = subprocess.run(["bash", "-c", run], capture_output=True, text=True, cwd=ROOT, env=env)
    out = r.stdout + r.stderr + (tmp_path / "out").read_text()
    assert r.returncode == rc and expect in out, out
    if skopeo == "stale":
        assert "unauthorized: authentication required" in r.stderr and "half published" not in out
    calls = (tmp_path / "calls").read_text()
    auth = str(tmp_path / "ghcr-auth.json")
    # The job's own fresh login, read by both tools: never a saved one.
    assert f"skopeo login --authfile {auth} -u ci --password-stdin ghcr.io" in calls
    assert f"skopeo inspect --raw --authfile {auth} docker://ghcr.io/owner/dciab-node:T" in calls
    if skopeo != "stale":
        assert f"oras manifest fetch --registry-config {auth} ghcr.io/owner/dciab-node-disk:T-proxmox" in calls
    assert "tok" not in calls                                  # the token goes on stdin


def test_ghcr_has_never_takes_a_failed_read_or_a_tag_for_absent(tmp_path):
    lib = (ROOT / "hack/lab/ghcr.sh").read_text()

    def has(kind, ref, **env):
        r = subprocess.run(["bash", "-c", lib + f'ghcr_login\nghcr_has {kind} "{ref}"'], capture_output=True, text=True,
                           cwd=ROOT, env=_ghcr_env(tmp_path, **env))
        return r.returncode, r.stderr

    assert has("image", "ghcr.io/o/i:t")[0] == 0
    assert has("image", "ghcr.io/o/i:t", SKOPEO="absent")[0] == 1
    assert has("artifact", "ghcr.io/o/d:t", ORAS="absent")[0] == 1
    rc, err = has("image", "ghcr.io/o/i:t", SKOPEO="stale")
    assert rc == 2 and "can't tell whether ghcr.io/o/i:t is on GHCR" in err and "unauthorized" in err
    assert has("artifact", "ghcr.io/o/d:t", ORAS="stale")[0] == 2
    # A tag that holds a word of an "absent" message still needs the registry to say it.
    assert has("image", "ghcr.io/o/i:v1-manifest-unknown-not-found", SKOPEO="stale")[0] == 2
    # Without this job's login, no read happens at all.
    (tmp_path / "ghcr-auth.json").unlink()
    r = subprocess.run(["bash", "-c", lib + 'ghcr_has image ghcr.io/o/i:t'], capture_output=True, text=True,
                       cwd=ROOT, env=_ghcr_env(tmp_path))
    assert r.returncode == 2 and "run ghcr_login first" in r.stderr


def test_ghcr_login_is_private_to_the_job_and_cleanup_removes_it(tmp_path):
    lib = (ROOT / "hack/lab/ghcr.sh").read_text()
    auth = tmp_path / "ghcr-auth.json"
    subprocess.run(["bash", "-c", lib + "ghcr_login"], check=True, cwd=ROOT, env=_ghcr_env(tmp_path))
    assert auth.stat().st_mode & 0o077 == 0
    subprocess.run(["bash", "-c", lib + "ghcr_logout"], check=True, cwd=ROOT, env=_ghcr_env(tmp_path))
    assert not auth.exists() and "sudo -n podman logout ghcr.io" in (tmp_path / "calls").read_text()


@pytest.mark.parametrize("workflow", ["lab-node-image.yml", "lab-runner-image.yml"])
def test_publish_workflows_use_the_jobs_own_login_and_clean_it_up(workflow):
    job = load(workflow)["jobs"]["image"]
    runs = "\n".join(s.get("run", "") for s in job["steps"])
    for saved_login in ("podman login", "oras login", '"$oras" login', ">/dev/null 2>&1; then"):
        assert saved_login not in runs, saved_login
    assert ". hack/lab/ghcr.sh" in runs and "ghcr_login" in runs
    for line in runs.splitlines():
        if "podman push" in line:
            assert '--authfile "$auth"' in line, line
        if "oras" in line and ("push" in line or "manifest fetch" in line):
            assert '--registry-config "$auth"' in line, line
        if line.strip().startswith("skopeo inspect") or "$(skopeo inspect" in line:
            assert '--authfile "$auth"' in line, line
    cleanup = job["steps"][-1]
    assert cleanup["name"] == "Clean up" and cleanup["if"] == "always()" and "ghcr_logout" in cleanup["run"]
    # Every step that reads or writes GHCR has this job's token.
    for step in job["steps"]:
        if "ghcr_login" in step.get("run", ""):
            assert step["env"]["GH_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}", step["name"]


@pytest.mark.parametrize("workflow", ["lab-node-image.yml", "lab-runner-image.yml"])
def test_roots_saved_login_is_forgotten_before_root_pulls_anything(workflow, tmp_path):
    # PR #317 review: root pulled the build's base image from GHCR with its stale saved login,
    # which was only removed in the cleanup at the end.
    steps = load(workflow)["jobs"]["image"]["steps"]
    names = [s.get("name") for s in steps]
    forget = names.index("Forget root's saved GHCR login")
    assert "ghcr_forget_root" in steps[forget]["run"]
    first_root = next(i for i, s in enumerate(steps) if "sudo " in s.get("run", "") and i != forget)
    assert forget < first_root, names
    lib = (ROOT / "hack/lab/ghcr.sh").read_text()
    subprocess.run(["bash", "-c", lib + "ghcr_forget_root"], check=True, cwd=ROOT, env=_ghcr_env(tmp_path))
    assert "sudo -n podman logout ghcr.io" in (tmp_path / "calls").read_text()


def test_ghcr_sh_is_shellchecked_by_ci():
    assert "hack/lab/ghcr.sh" in shellchecked()          # hack/lint.sh, CI's one shellcheck entry point


@pytest.mark.parametrize("skopeo,oras,expect,pushed", [
    ("ok", "absent", "appeared on GHCR during this run", False),
    ("absent", "ok", "appeared on GHCR during this run", False),
    ("stale", "absent", "can't tell whether ghcr.io/owner/dciab-node:T is published", False),
    ("absent", "stale", "can't tell whether ghcr.io/owner/dciab-node-disk:T-proxmox is published", False),
    ("absent", "absent", "", True),
])
def test_node_image_publish_rechecks_with_the_same_rules(tmp_path, skopeo, oras, expect, pushed):
    run = _step("lab-node-image.yml", "image", "Publish (main only; each tag once)")["run"]
    env = _ghcr_env(tmp_path, TAG="T", K8S="v1", SKOPEO=skopeo, ORAS=oras)
    r = subprocess.run(["bash", "-c", run], capture_output=True, text=True, cwd=_built_disk(tmp_path), env=env)
    calls = (tmp_path / "calls").read_text()
    assert expect in r.stdout + r.stderr, r.stdout + r.stderr
    assert ("sudo podman push --authfile" in calls) is pushed, calls


def test_node_image_boots_before_it_is_published():
    # #404: the disk this job built is boot-tested before the publish pushes it; a separate
    # workflow would boot another (non-reproducible) build of the same recipe.
    job = load("lab-node-image.yml")["jobs"]["image"]
    names = [s.get("name") for s in job["steps"]]
    boot_i = names.index("Boot it and check (before anything is published)")
    boot = job["steps"][boot_i]
    # The "already published" skip is decided first, so a run that finds its tag published (a
    # merge that changes no tag input) skips the build and the boot test: no hour on the runner.
    assert names.index("Already published?") < names.index("Node image and qcow2 disk") \
        < names.index("What was built") < boot_i < names.index("Publish (main only; each tag once)")
    assert boot["if"] == "steps.published.outputs.skip != 'true'"
    assert "hack/e2e/boot-node-image.sh images/node-bootc/output/qcow2/disk.qcow2 25" in boot["run"]
    assert "sudo" not in boot["run"]                      # QEMU as the runner user, as node-image-boot.yml
    # The publish has no status function in its if, so GitHub adds success(): a failed boot skips it.
    publish = job["steps"][names.index("Publish (main only; each tag once)")]
    assert not re.search(r"always\(\)|failure\(\)|cancelled\(\)", publish["if"]), publish["if"]
    # The boot test's own limit fits in the job's, next to the build's 75 minutes.
    assert boot["timeout-minutes"] <= 20 and job["timeout-minutes"] >= 75 + boot["timeout-minutes"]
    # The VM it starts is the one node-image-boot.yml already runs on this runner (#404: RAM).
    script = (ROOT / "hack/e2e/boot-node-image.sh").read_text()
    assert "-smp 2 -m 4096" in script and 'qemu-img convert -O qcow2 "$disk_in" "$work/disk.qcow2"' in script


def test_node_image_boot_test_runs_on_the_built_disk_and_fails_the_step(tmp_path):
    run = _step("lab-node-image.yml", "image", "Boot it and check (before anything is published)")["run"]
    if not os.access("/dev/kvm", os.W_OK):
        run = run.replace("[ -w /dev/kvm ]", "true")       # hosted test runners have no KVM
    work = tmp_path / "work"
    (work / "hack/e2e").mkdir(parents=True)
    disk = work / "images/node-bootc/output/qcow2/disk.qcow2"
    disk.parent.mkdir(parents=True)
    disk.write_bytes(b"built")
    fake = work / "hack/e2e/boot-node-image.sh"
    fake.write_text('#!/bin/sh\necho "booted $*" >> "$CALLS"; exit "${BOOT_RC:-0}"\n')
    fake.chmod(0o755)
    calls = tmp_path / "calls"
    for rc in (0, 1):
        env = {**os.environ, "CALLS": str(calls), "BOOT_RC": str(rc)}
        r = subprocess.run(["bash", "-e", "-c", run], capture_output=True, text=True, cwd=work, env=env)
        assert r.returncode == rc, r.stderr
    assert calls.read_text() == "booted images/node-bootc/output/qcow2/disk.qcow2 25\n" * 2


def _built_disk(tmp_path, sums=None):
    """A checkout with a built disk (images/node-bootc/output/qcow2) and the repository's hack/."""
    work = tmp_path / "work"
    out = work / "images/node-bootc/output/qcow2"
    out.mkdir(parents=True)
    (work / "hack").symlink_to(ROOT / "hack")
    (out / "disk.qcow2").write_bytes(b"qcow2")
    import hashlib
    (out / "disk.qcow2.sha256sum").write_text(sums or f"{hashlib.sha256(b'qcow2').hexdigest()}  disk.qcow2\n")
    return work


def test_node_image_publish_hashes_the_disk_itself_before_pushing(tmp_path):
    # #249: the sha256 came from the file beside the disk. It is computed from the disk before
    # anything is pushed, and a file that says otherwise stops the publish.
    import hashlib
    run = _step("lab-node-image.yml", "image", "Publish (main only; each tag once)")["run"]
    assert run.index('sha256sum "$out/disk.qcow2"') < run.index("podman push") < run.index("oras push")
    env = _ghcr_env(tmp_path, TAG="T", K8S="v1", SKOPEO="absent", ORAS="absent")
    work = _built_disk(tmp_path, sums="0" * 64 + "  disk.qcow2\n")
    r = subprocess.run(["bash", "-c", run], capture_output=True, text=True, cwd=work, env=env)
    assert r.returncode == 1 and "disk.qcow2.sha256sum doesn't match the disk" in r.stdout + r.stderr
    assert hashlib.sha256(b"qcow2").hexdigest() in r.stdout + r.stderr
    assert "podman push" not in (tmp_path / "calls").read_text()


def test_node_image_publish_names_a_missing_checksum_file(tmp_path):
    run = _step("lab-node-image.yml", "image", "Publish (main only; each tag once)")["run"]
    env = _ghcr_env(tmp_path, TAG="T", K8S="v1", SKOPEO="absent", ORAS="absent")
    work = _built_disk(tmp_path)
    (work / "images/node-bootc/output/qcow2/disk.qcow2.sha256sum").unlink()
    r = subprocess.run(["bash", "-c", run], capture_output=True, text=True, cwd=work, env=env)
    assert r.returncode == 1 and "the build left no images/node-bootc/output/qcow2/disk.qcow2.sha256sum" in r.stdout + r.stderr
    assert "podman push" not in (tmp_path / "calls").read_text()


def test_node_image_cleanup_removes_the_built_image(tmp_path):
    # #249: clean-up left localhost/dciab-node:<k8s> in root's storage on the lab VM.
    step = _step("lab-node-image.yml", "image", "Clean up")
    assert step["if"] == "always()" and step["env"]["K8S"] == "${{ steps.tag.outputs.k8s }}"
    calls = tmp_path / "calls"
    for k8s, removed in (("v1.36.6", True), ("", False)):
        calls.write_text("")
        env = _ghcr_env(tmp_path, K8S=k8s)
        r = subprocess.run(["bash", "-c", step["run"]], capture_output=True, text=True, cwd=_built_disk(tmp_path / (k8s or "none")), env=env)
        assert r.returncode == 0, r.stderr
        log = calls.read_text()
        assert ("sudo podman rmi -f localhost/dciab-node:v1.36.6" in log) is removed, log
        assert "sudo -n podman logout ghcr.io" in log and "sudo podman image prune -f" in log


def test_runner_image_publish_stops_when_it_cannot_tell_rather_than_pushing(tmp_path):
    # #299's pattern in lab-runner-image.yml: a failed read meant "not published", then a push.
    run = _step("lab-runner-image.yml", "image", "Publish (main only; each tag once)")["run"]
    r = subprocess.run(["bash", "-c", run], capture_output=True, text=True, cwd=ROOT,
                       env=_ghcr_env(tmp_path, TAG="T", SKOPEO="stale"))
    calls = (tmp_path / "calls").read_text()
    assert r.returncode == 1 and "can't tell whether ghcr.io/owner/dciab-rocky-bootc-base:" in r.stdout + r.stderr
    assert "podman push" not in calls


@pytest.mark.parametrize("skopeo,oras,rc,expect", [
    ("ok", "ok", 0, "skip=true"),
    ("absent", "absent", 0, "skip=false"),
    ("absent", "ok", 1, "is half published (image: false, disk: true)"),
    ("ok", "absent", 1, "is half published (image: true, disk: false)"),
    ("stale", "ok", 1, "can't tell whether ghcr.io/owner/dciab-lab-runner:T is published"),
    ("ok", "stale", 1, "can't tell whether ghcr.io/owner/dciab-lab-runner-disk:T is published"),
])
def test_runner_image_already_published_tells_absent_from_cant_read(tmp_path, skopeo, oras, rc, expect):
    # #415: the runner image had no skip, so an edit to its workflow cost an hour's build.
    run = _step("lab-runner-image.yml", "image", "Already published?")["run"]
    env = _ghcr_env(tmp_path, TAG="T", SKOPEO=skopeo, ORAS=oras)
    r = subprocess.run(["bash", "-c", run], capture_output=True, text=True, cwd=ROOT, env=env)
    out = r.stdout + r.stderr + (tmp_path / "out").read_text()
    assert r.returncode == rc and expect in out, out
    if rc:
        assert "skip=" not in (tmp_path / "out").read_text()
    if skopeo == "stale":
        assert "unauthorized: authentication required" in r.stderr and "half published" not in out
    calls = (tmp_path / "calls").read_text()
    auth = str(tmp_path / "ghcr-auth.json")
    assert f"skopeo login --authfile {auth} -u ci --password-stdin ghcr.io" in calls
    assert f"skopeo inspect --raw --authfile {auth} docker://ghcr.io/owner/dciab-lab-runner:T" in calls
    if skopeo != "stale":
        assert f"oras manifest fetch --registry-config {auth} ghcr.io/owner/dciab-lab-runner-disk:T" in calls
    assert "tok" not in calls and "sudo" not in calls              # a read: nothing built, nothing pushed


def test_runner_image_build_and_publish_wait_on_the_skip():
    steps = load("lab-runner-image.yml")["jobs"]["image"]["steps"]
    names = [s.get("name") for s in steps]
    skip = "steps.published.outputs.skip != 'true'"
    assert names.index("Tag") < names.index("Forget root's saved GHCR login") < names.index("Already published?") \
        < names.index("Base image (the SIG recipe, minimal manifest)") < names.index("Lab runner image and qcow2 disk") \
        < names.index("What was built") < names.index("Publish (main only; each tag once)") < names.index("Clean up")
    assert steps[names.index("Already published?")]["id"] == "published"
    for name in ("Base image (the SIG recipe, minimal manifest)", "Lab runner image and qcow2 disk", "What was built"):
        assert steps[names.index(name)]["if"] == skip, name
    assert steps[names.index("Publish (main only; each tag once)")]["if"] == f"{skip} && github.ref == 'refs/heads/main'"
    # Every step that runs something before the skip is decided is quick: no build, no sudo but the logout.
    for step in steps[:names.index("Already published?")]:
        run = step.get("run", "")
        assert "build.sh" not in run, step.get("name")
        assert "sudo" not in run or step.get("name") == "Forget root's saved GHCR login", step.get("name")


@pytest.mark.parametrize("skopeo,oras,expect", [
    ("ok", "absent", "ghcr.io/owner/dciab-lab-runner:T appeared on GHCR during this run"),
    ("absent", "ok", "ghcr.io/owner/dciab-lab-runner-disk:T appeared on GHCR during this run"),
])
def test_runner_image_publish_never_pairs_two_builds(tmp_path, skopeo, oras, expect):
    # A half that appeared since "Already published?" stops the publish before either push.
    run = _step("lab-runner-image.yml", "image", "Publish (main only; each tag once)")["run"]
    (tmp_path / "base.digest").write_text("sha256:" + "0" * 64)   # the base push (skopeo absent) reads it
    r = subprocess.run(["bash", "-c", run], capture_output=True, text=True, cwd=ROOT,
                       env=_ghcr_env(tmp_path, TAG="T", SKOPEO=skopeo, ORAS=oras))
    calls = (tmp_path / "calls").read_text()
    assert r.returncode == 1 and expect in r.stdout + r.stderr, r.stdout + r.stderr
    assert "dciab-lab-runner:T" not in "".join(l for l in calls.splitlines() if "podman push" in l)
    assert "oras push" not in calls


# #288: one site-config builder for mgmt.sh config and template.sh dciab.
SITE_ENV = {"PVE_URL": "https://pve.invalid:8006", "CAPMOX_TOKEN_ID": "capmox@pve!dciab", "PVE_TOKEN_ID": "pub@pve!x",
            "PVE_TLS_FINGERPRINT": ":".join(["AB"] * 32), "LAB_NETWORK": LAB_NETWORK}
ADMIN_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBcZ ci"
AGE = ["age1qyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqszqgpqyqs3290gq",
       "age1zvkyg2lqzraa2lnjvqej32nkuu0ues2s82hzrye869xeexvn73equnujwj"]


# The lab runner's `ip`: enp6s19 on the lab network (its default route), enp6s20 on the offline
# VNet (#421: net1, never default). ADDRS, VNET_ROUTE_DEV and DEFAULT_DEVS change what it answers.
FAKE_IP = r'''
ip() {
  case "$*" in
    "-4 route get $GW") echo "$GW dev enp6s19 src $HOST uid 1000";;
    "-4 route get $OGW") echo "$OGW dev ${VNET_ROUTE_DEV:-enp6s20} src $ORUN uid 1000";;
    "-j -4 addr show")
      if [[ -n "${ADDRS:-}" ]]; then echo "$ADDRS"; return 0; fi
      printf '[{"ifname":"lo","addr_info":[{"local":"127.0.0.1","prefixlen":8}]},'
      printf '{"ifname":"enp6s19","addr_info":[{"local":"%s","prefixlen":24}]},' "$HOST"
      printf '{"ifname":"enp6s20","addr_info":[{"local":"%s","prefixlen":24}]}]\n' "$ORUN";;
    "-j -4 route show default") printf '['; sep=""
      for d in ${DEFAULT_DEVS:-enp6s19}; do printf '%s{"dst":"default","dev":"%s"}' "$sep" "$d"; sep=,; done; echo ']';;
    *) return 2;;
  esac
}
'''


def _fake_ip_env():
    n = yaml.safe_load(Path(LAB_NETWORK).read_text())
    gw = n["network"]["gateway"]
    return {"GW": gw, "HOST": gw.rsplit(".", 1)[0] + ".50", "OGW": n["offline"]["gateway"], "ORUN": n["offline"]["runner"]}


def _site(tmp_path, purpose, *recipients, **env):
    """lab_site_config from pve.sh, with an `ip` that answers as the lab runner's does."""
    key = tmp_path / "admin-key.pub"
    key.write_text(ADMIN_KEY + "\n")
    host = _fake_ip_env()["HOST"]
    script = ". hack/lab/pve.sh\n" + FAKE_IP + \
        f"lab_site_config {purpose} 9005 {key} {' '.join(recipients)}\n"
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=ROOT,
                       env={"PATH": "/usr/bin:/bin", **SITE_ENV, **_fake_ip_env(), **env})
    return r, host


def test_one_site_config_builder_serves_both_lab_runs():
    for script in ("mgmt.sh", "template.sh"):
        text = (ROOT / "hack/lab" / script).read_text()
        assert "<<'PY' >" not in text and "examples/proxmox.yaml" not in text, script
        assert "ip -4 route get" not in text, script
    assert "lab_site_config mgmt " in _functions_in("mgmt.sh", "config")
    assert "lab_site_config templates " in _functions("dciab_publish")


def test_the_site_configs_share_the_lab_and_differ_only_where_their_runs_do(tmp_path):
    r, host = _site(tmp_path, "templates")
    assert r.returncode == 0, r.stderr
    tpl = yaml.safe_load(r.stdout)
    r, _ = _site(tmp_path, "mgmt", *AGE)
    assert r.returncode == 0, r.stderr
    mgmt = yaml.safe_load(r.stdout)
    n = yaml.safe_load(Path(LAB_NETWORK).read_text())
    for c in (tpl, mgmt):
        s, px = c["spec"], c["spec"]["platform"]["proxmox"]
        assert px["templateID"] == 9005 and px["nodes"] == [n["proxmox"]["node"]] and "vlanTag" not in px
        assert px["memoryAdjustment"] == 200       # pve1 is shared and ballooning (lab run 47898534831)
        assert px["credentials"] == {"tokenID": "capmox@pve!dciab", "tokenSecret": {"env": "DCIAB_PVE_TOKEN"}}
        assert s["identity"]["initialAdmins"][0]["sshPublicKey"] == ADMIN_KEY
        assert s["storage"]["block"]["provider"] == "longhorn"
    # dciab templates on the lab network, the runner's route there.
    s, px = tpl["spec"], tpl["spec"]["platform"]["proxmox"]
    assert s["bootstrap"]["address"] == host and s["bootstrap"]["interface"] == "enp6s19"
    assert px["url"] == SITE_ENV["PVE_URL"] and px["bridge"] == n["proxmox"]["bridge"] and "sdnZone" not in px
    assert s["network"]["nodes"]["gateway"] == n["network"]["gateway"]
    assert s["network"]["upstreamResolvers"] == n["network"]["dns"] and not s["network"].get("isolated")
    assert s["clusters"]["mgmt"]["apiVIP"] == n["clusters"]["mgmt"]["apiVIP"]
    assert s["backup"]["targets"]["site"] == {"url": n["backup"]["site"]}
    # #421: seed and mgmt on the offline VNet, its every address from LAB_NETWORK's offline block.
    s, px, o = mgmt["spec"], mgmt["spec"]["platform"]["proxmox"], n["offline"]
    assert s["bootstrap"]["address"] == o["runner"] and s["bootstrap"]["interface"] == "enp6s20"
    assert px["url"] == o["pveURL"] and px["bridge"] == o["vnet"] and px["sdnZone"] == o["zone"]
    assert px["tlsFingerprint"] == SITE_ENV["PVE_TLS_FINGERPRINT"]          # pve1's one certificate
    assert s["network"]["nodes"] == {"cidr": "203.0.113.0/24", "gateway": o["gateway"], "vlan": 1}
    assert s["network"]["upstreamResolvers"] == [] and s["network"]["isolated"] is True
    assert s["network"]["dnsServiceIPs"] == o["dnsServiceIPs"]
    assert s["time"] == {"servedBy": "site", "servers": [o["gateway"]]}
    assert {k: s["clusters"]["mgmt"][k] for k in ("apiVIP", "nodeIPRange", "lbPool")} == o["mgmt"]
    assert s["clusters"]["mgmt"]["podCIDR"] == n["clusters"]["mgmt"]["podCIDR"]
    assert {k: s["clusters"]["infra"][k] for k in ("apiVIP", "nodeIPRange", "lbPool")} == o["infra"]
    assert s["backup"]["targets"]["site"] == {"url": o["backupSite"]}
    # Only dciab templates gets the publisher token; only seed/mgmt get recipients, MGMT's size and OIDC.
    assert tpl["spec"]["platform"]["proxmox"]["templateImport"]["credentials"]["tokenID"] == "pub@pve!x"
    assert "templateImport" not in mgmt["spec"]["platform"]["proxmox"]
    assert mgmt["spec"]["bootstrap"]["recipients"] == AGE
    assert mgmt["spec"]["clusters"]["mgmt"]["workerPools"] == []
    assert mgmt["spec"]["clusters"]["mgmt"]["controlPlane"]["replicas"] == 3
    assert mgmt["spec"]["identity"]["provider"] == "external"
    example = yaml.safe_load((ROOT / "examples/proxmox.yaml").read_text())["spec"]
    assert tpl["spec"]["bootstrap"].get("recipients") == example["bootstrap"].get("recipients")
    assert tpl["spec"]["identity"].get("provider") == example["identity"].get("provider")
    assert tpl["spec"]["clusters"]["mgmt"].get("controlPlane") == example["clusters"]["mgmt"].get("controlPlane")
    # Both are valid site configs.
    for name, c in (("tpl", tpl), ("mgmt", mgmt)):
        path = tmp_path / f"{name}.yaml"
        path.write_text(yaml.safe_dump(c, sort_keys=False))
        v = subprocess.run([str(ROOT / "dciab"), "validate", str(path)], capture_output=True, text=True, cwd=ROOT,
                           env={**os.environ, "DCIAB_PVE_TOKEN": "x", "DCIAB_TEMPLATE_TOKEN": "y"})
        assert v.returncode == 0, (name, v.stdout + v.stderr)


def test_the_site_config_builder_refuses_what_its_run_cant_use(tmp_path):
    r, _ = _site(tmp_path, "mgmt")
    assert r.returncode != 0 and "mgmt needs at least one --recipient" in r.stderr
    r, _ = _site(tmp_path, "templates", "age1one")
    assert r.returncode != 0 and "templates takes no --recipient" in r.stderr
    r, _ = _site(tmp_path, "templates", PVE_TOKEN_ID="")
    assert r.returncode != 0 and "PVE_TOKEN_ID is not set" in r.stderr and "Traceback" not in r.stderr
    # No route to the lab: a message, not a config with an empty address.
    script = f". hack/lab/pve.sh\nip() {{ :; }}\nlab_site_config templates 9005 {tmp_path}/k\n"
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=ROOT,
                       env={"PATH": "/usr/bin:/bin", **SITE_ENV})
    assert r.returncode != 0 and "no route to the lab gateway" in r.stderr and not r.stdout
    # PR #317 review: when ip itself fails (no route at all), errexit ended the script on ip's error.
    script = ("set -euo pipefail\n. hack/lab/pve.sh\nip() { echo 'RTNETLINK answers: Network is unreachable' >&2; return 2; }\n"
              f"lab_site_config templates 9005 {tmp_path}/k\n")
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=ROOT,
                       env={"PATH": "/usr/bin:/bin", **SITE_ENV})
    assert r.returncode != 0 and "no route to the lab gateway" in r.stderr and not r.stdout


# cluster.sh builds lab01's values by hand, so they drifted from the chart's schema when it
# began requiring podSecurity and nodes.mirroredRegistries (#320, lab run 46201870636). The
# values must pass the schema the same way dciab cluster-values output does, on a hosted runner.
def test_lab_cluster_values_pass_the_chart_schema(tmp_path):
    import json
    import jsonschema
    ca = tmp_path / "ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\nMIIBdummy\n-----END CERTIFICATE-----\n")
    out = _bash(f'ROOT="{ROOT}"\n' + _functions_in("cluster.sh", "lab_values")
                + f'lab_values 9000 "ssh-ed25519 AAAAtest lab" "{ca}"\n')
    values = yaml.safe_load(out)
    chart = ROOT / "charts" / "capi-cluster"
    defaults = yaml.safe_load((chart / "values.yaml").read_text()) or {}
    jsonschema.validate({**defaults, **values}, json.loads((chart / "values.schema.json").read_text()))
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())
    assert values["kubernetesVersion"] == lock["kubernetes"]["version"]
    assert values["nodes"]["mirroredRegistries"] == lock["mirroredRegistries"]
    assert values["proxmox"]["templateID"] == 9000
    assert values["proxmox"]["memoryAdjustment"] == 200   # as site_config.py: pve1 is shared and ballooning


# Lab run 46589885522: "wk get ds kube-proxy 2>&1 | grep -q NotFound" failed under pipefail (kubectl
# exits 1 on the NotFound the check wants), so checks ended the job silently on a healthy cluster.
def test_cluster_checks_pass_a_healthy_cluster_and_say_what_failed():
    fake = r'''set -euo pipefail
lab_die() { echo "lab: $*" >&2; exit 1; }
lab_get() { case "$1" in *podCIDR) echo 10.244.0.0/16;; esac; }
wk() {
  case "$*" in
    "-n kube-system get ds kube-proxy")
      [[ "${PROXY:-}" == runs ]] && { echo "kube-proxy 4 4"; return 0; }
      [[ "${PROXY:-}" == api ]] && { echo "connection refused" >&2; return 1; }
      echo 'Error from server (NotFound): daemonsets.apps "kube-proxy" not found' >&2; return 1;;
    *"cilium-dbg status") echo "KubeProxyReplacement:    ${KPR:-True}   [eth0]";;
    "get nodes -o json") echo '{"items":[{"metadata":{"name":"n1"},"spec":{"podCIDRs":["10.244.1.0/24"]}}]}';;
    *"get lease plndr-cp-lock"*) echo lab01-abcde-fghij;;
    *) :;;
  esac
}
''' + _functions_in("cluster.sh", "checks") + "checks\n"
    r = _run_lab(fake)
    assert r.returncode == 0 and "checks ok" in r.stdout, r.stdout + r.stderr
    for env, msg in [({"PROXY": "runs"}, "kube-proxy is running"),
                     ({"PROXY": "api"}, "can't tell whether kube-proxy runs: connection refused"),
                     ({"KPR": "False"}, "KubeProxyReplacement isn't True")]:
        r = _run_lab(fake, **env)
        assert r.returncode == 1 and msg in r.stderr, (env, r.stdout, r.stderr)


# Lab run 46770526232 waited for a runner for over an hour: mgmt down ran podman rm on seed's
# registry, systemd started it again (Restart=always), and the runner's cleanup (no root
# containers left) never passed. down now runs seed --remove, then unseed, before podman rm.
def test_mgmt_down_removes_seeds_units_before_its_containers(tmp_path):
    fakes = r'''set -euo pipefail
lab_die() { echo "lab: $*" >&2; exit 1; }
lab_get() { case "$1" in proxmox.node) echo pve;; offline.dnsServiceIPs) echo '[]';; offline.prefix) echo 24;; esac; }
lab_route_to_gateway() { echo eth0; }
pve_init() { :; }; pve_wait_vms_gone() { :; }; leftovers() { echo LEFTOVERS >>"$LOG"; }
sk() { return 1; }
rootenv() { echo "ROOTENV $*" >>"$LOG"; }
systemctl() {
  echo "SYSTEMCTL $*" >>"$LOG"
  [[ "$1" == daemon-reload ]] && { [[ -z "${RELOAD_FAILS:-}" ]]; return; }
  [[ "$1 ${2:-}" == "is-active --quiet" ]] && [[ "${3:-}" == "${STUCK:-none}" ]]
}
sudo() {
  case "$1" in
    test) [[ "$*" == "test -d /etc/containers/systemd" ]] || [[ -n "${HAVE_STATE:-}" ]];;
    find) echo "SUDO $*" >>"$LOG"; [[ " $* " == *" -delete "* ]] || echo "${LEFT:-}";;
    rm) echo "SUDO $*" >>"$LOG";;
    systemctl) shift; systemctl "$@";;
    podman) echo "PODMAN ${*:2}" >>"$LOG"; [[ "${2:-} ${3:-}" == "ps -a" ]] && echo dciab-registry; return 0;;
    *) echo "SUDO $*" >>"$LOG";;
  esac
}
''' + f'ROOT=/repo STATE=/root/.dciab/ci-state CONFIG="{tmp_path}/dciab.yaml"\n' \
        + _functions_in("mgmt.sh", "unseed", "down") + "down\n"
    (tmp_path / "dciab.yaml").write_text("x: 1\n")
    for case, env, ok in [("state", {"HAVE_STATE": "1"}, True), ("no state", {}, True),
                          ("stuck", {"HAVE_STATE": "1", "STUCK": "dciab-registry.service"}, False),
                          ("file left", {"HAVE_STATE": "1", "LEFT": "/etc/containers/systemd/dciab-registry.container"}, False),
                          ("reload fails", {"HAVE_STATE": "1", "RELOAD_FAILS": "1"}, False)]:
        log = tmp_path / case.replace(" ", "-")
        log.touch()
        r = _run_lab(fakes, LOG=str(log), **env)
        assert (r.returncode == 0) is ok, (case, r.stdout, r.stderr)
        lines = log.read_text().splitlines()
        remove = [i for i, l in enumerate(lines) if l.startswith("ROOTENV /repo/dciab seed") and "--remove" in l]
        stop = lines.index("SYSTEMCTL stop dciab-registry.service")
        rm = lines.index("PODMAN rm -f dciab-registry")
        assert (bool(remove) == bool(env.get("HAVE_STATE"))), (case, lines)
        assert all(i < stop for i in remove) and stop < rm, (case, lines)
        if case != "file left":
            assert stop < lines.index("SYSTEMCTL daemon-reload") < rm, (case, lines)
        assert any("find /etc/containers/systemd -maxdepth 1 -name dciab-* -delete" in l for l in lines), lines
        assert "LEFTOVERS" in lines, case      # the rest of the cleanup still ran
        if not ok:
            assert "seed's systemd units are still there" in r.stderr, r.stderr


# Lab run 46818682301 pointed the site backup target at the gateway (OPNsense), which serves no
# NFS. The target is LAB_NETWORK's backup.site (the lab's export on pve1).
# #421: MGMT on the offline VNet backs up to pve1's export there (offline.backupSite).
def test_lab_site_config_backs_up_to_lab_networks_target(tmp_path):
    n = yaml.safe_load(Path(LAB_NETWORK).read_text())
    r, _ = _site(tmp_path, "mgmt", *AGE)
    assert r.returncode == 0, r.stderr
    assert yaml.safe_load(r.stdout)["spec"]["backup"]["targets"]["site"] == {"url": n["offline"]["backupSite"]}
    r, _ = _site(tmp_path, "templates")
    assert r.returncode == 0, r.stderr
    assert yaml.safe_load(r.stdout)["spec"]["backup"]["targets"]["site"] == {"url": n["backup"]["site"]}


# #421: the runner's interface on the VNet is the one that holds offline.runner; anything else
# about it that would let the run leak out or miss the VNet fails, saying what.
@pytest.mark.parametrize("env,why", [
    ({}, None),
    ({"ADDRS": '[{"ifname":"enp6s19","addr_info":[{"local":"198.51.100.50","prefixlen":24}]}]'},
     "offline.runner 203.0.113.2/24 is on 0 interfaces here"),
    ({"ADDRS": '[{"ifname":"a","addr_info":[{"local":"203.0.113.2","prefixlen":24}]},'
               '{"ifname":"b","addr_info":[{"local":"203.0.113.2","prefixlen":24}]}]'},
     "is on 2 interfaces here (a,b)"),
    ({"ADDRS": '[{"ifname":"enp6s20","addr_info":[{"local":"203.0.113.2","prefixlen":16}]}]'},
     "is on 0 interfaces"),                                        # the wrong prefix isn't the VNet
    ({"VNET_ROUTE_DEV": "enp6s19"}, "the route to offline.gateway 203.0.113.1 leaves by 'enp6s19', not enp6s20"),
    ({"DEFAULT_DEVS": "enp6s19 enp6s20"}, "a default route uses enp6s20"),
])
def test_lab_offline_iface_is_the_vnets_and_never_the_way_out(env, why):
    r = _run_lab(". hack/lab/pve.sh\n" + FAKE_IP + "lab_offline_iface\n", **_fake_ip_env(), **env)
    if why is None:
        assert r.returncode == 0 and r.stdout.strip() == "enp6s20", r.stderr
    else:
        assert r.returncode == 1 and why in r.stderr and not r.stdout, r.stderr


# Lab run 46906109955: install.sh --wait ended silently 88s into the node wait: the API dropped
# out as a control plane node joined etcd, and under set -e and pipefail the failed kubectl in
# the poll ended the script (its error sent to /dev/null). It now waits through API blips.
def test_cilium_node_wait_survives_api_blips(tmp_path):
    values = tmp_path / "values.yaml"
    values.write_text("name: mgmt\nclass: proxmox\napiVIP: 198.51.100.80\npodCIDR: 10.244.0.0/16\n"
                      "serviceCIDR: 10.96.0.0/12\ncontrolPlane: {replicas: 3}\nworkerPools: []\n")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "sleep").write_text("#!/bin/sh\nexit 0\n")
    # Each kind of call fails once (connection refused) before it answers.
    (bin_ / "kubectl").write_text(r'''#!/bin/bash
echo "$*" >> "$LOG"
key="$(echo "$*" | sha256sum | cut -c1-16)"
if [[ ! -e "$STATE/$key" ]]; then touch "$STATE/$key"; echo "The connection to the server was refused" >&2; exit 1; fi
case "$*" in
  *"get nodes --no-headers"*) echo "Warning: a server warning on stderr" >&2; printf 'a Ready\nb Ready\nc Ready\n';;
  *jsonpath*) echo "2 2 2";;
  *) :;;
esac
''')
    for f in ("sleep", "kubectl"):
        (bin_ / f).chmod(0o755)
    state = tmp_path / "state"
    state.mkdir()
    log = tmp_path / "log"
    env = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "LOG": str(log), "STATE": str(state)}
    kc = tmp_path / "kubeconfig"
    kc.write_text("apiVersion: v1\nkind: Config\n")
    r = subprocess.run(["bash", str(ROOT / "addons/cilium/install.sh"), str(values), "--wait", str(kc)],
                       capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text().splitlines()
    assert sum("get nodes --no-headers" in c for c in calls) == 2       # one blip, then 3 nodes
    assert sum("wait node --all" in c for c in calls) == 2
    assert sum("rollout status ds/cilium" in c for c in calls) == 2
    assert "retrying in 10s" in r.stderr


def test_cilium_counts_nodes_from_stdout_and_keeps_to_its_deadline():
    script = (ROOT / "addons" / "cilium" / "install.sh").read_text()
    poll = script[script.index('last_err="" err_file='):script.index('rm -f "$err_file"')]
    assert '2>"$err_file"' in poll and "2>&1" not in poll   # a warning on stderr isn't a node
    start = script.index("\nuntil_ok() {") + 1
    func = script[start:script.index("\n}\n", start) + 3]
    # A command that always fails: until_ok gives up at its deadline, never sleeping past it.
    r = subprocess.run(["bash", "-c", "set -euo pipefail\nSECONDS=0\nsleep() { echo \"SLEEP $1\"; SECONDS=$(( SECONDS + $1 )); }\n"
                        + func + "until_ok 25 false\n"], capture_output=True, text=True)
    assert r.returncode == 1 and "still failing after 25s: false" in r.stderr
    assert [l for l in r.stdout.splitlines() if l.startswith("SLEEP")] == ["SLEEP 10", "SLEEP 10", "SLEEP 5"]


# Lab run 46918465636: clusterctl move found "Clusters=0" and moved nothing. Its discovery lists
# only CRDs labelled clusterctl.cluster.x-k8s.io (clusterctl v1.14 getCRDList), which clusterctl
# init adds and DCiaB's plain apply didn't. capi-providers.sh, which installs the providers on the
# bootstrap cluster (dciab seed) and on MGMT, labels every provider CRD and checks it did.
def test_capi_providers_labels_crds_for_clusterctl_move():
    text = (ROOT / "lib" / "steps" / "capi-providers.sh").read_text()
    apply = text.index('retry 5 15 kubectl apply --server-side --force-conflicts -f "$components"')
    label = text.index("kubectl label crd -l cluster.x-k8s.io/provider clusterctl.cluster.x-k8s.io= --overwrite")
    check = text.index("kubectl get crd -l 'cluster.x-k8s.io/provider,!clusterctl.cluster.x-k8s.io' -o name")
    cluster = text.index("grep -x 'customresourcedefinition.apiextensions.k8s.io/clusters.cluster.x-k8s.io' >/dev/null")
    assert apply < label < check < cluster
    seed = (ROOT / "lib" / "dciab_seed" / "cli.py").read_text()
    mgmt = (ROOT / "lib" / "steps" / "mgmt.sh").read_text()
    assert '"capi-providers.sh", "--with-classes"' in seed and 'on_mgmt "$ROOT/lib/steps/capi-providers.sh"' in mgmt


def test_ci_checks_clusterctl_move_discovery_on_kind():
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    for job in ci["jobs"].values():
        names = [s.get("name") for s in job.get("steps", [])]
        if "clusterctl move finds MGMT's Cluster (dry run)" in names:
            i = names.index("clusterctl move finds MGMT's Cluster (dry run)")
            assert names.index("dciab mgmt up to the Cluster (the example infrastructure doesn't exist)") < i
            run = job["steps"][i]["run"]
            assert "clusterctl move --dry-run --namespace cluster-mgmt" in run and "Clusters=1" in run
            return
    raise AssertionError("no CI step checks clusterctl move's discovery")


# CodeRabbit on #373: CAPMOX can delete a VM after pve_sweep listed it (MGMT's clean-up sweeps
# while it may still be at it). No task and no VM means it's gone: go on with its ISO and the
# other VMs. No task with the VM still there must fail.
def test_pve_sweep_treats_a_vm_gone_since_the_list_as_destroyed(tmp_path):
    fake = NODE_LISTS.replace('''    *) echo "unexpected $*" >&2; return 22;;''', '''    "DELETE /nodes/pve/qemu/9201?purge=1&destroy-unreferenced-disks=1") echo "PVE DELETE 9201" >>"$LOG"; return 22;;
    "DELETE /nodes/pve/qemu/9202?purge=1&destroy-unreferenced-disks=1") echo "PVE DELETE 9202" >>"$LOG"; echo '"UPID:x"';;
    "GET /nodes/pve/qemu/9201/config") [[ -n "${STILL_THERE:-}" ]] && echo '{}' || return 22;;
    POST*) return 22;;
    DELETE*) echo "PVE $1 $2" >>"$LOG"; echo null;;
    *) echo "unexpected $*" >&2; return 22;;''')
    assert fake != NODE_LISTS
    script = "set -euo pipefail\n" + fake + r'''
pve_wait() { [[ -n "$1" && "$1" != null ]] || { echo "pve_wait without a task" >&2; return 1; }; }
pve_wait_vms_gone() { :; }
lab_get() { echo pve; }
pve_init() { :; }
pve_sweep lab01-
'''
    for case, env, ok in [("gone", {}, True), ("still there", {"STILL_THERE": "1"}, False)]:
        log = tmp_path / case.replace(" ", "-")
        log.touch()
        r = _run_lab(script, LOG=str(log), JANITOR_TOKEN_ID="j", JANITOR_TOKEN_SECRET="s", **env)
        assert (r.returncode == 0) is ok, (case, r.stdout, r.stderr)
        lines = log.read_text().splitlines()
        if ok:
            assert "sweep: VM 9201 is already gone" in r.stdout
            # Its ISO and the next VM are still handled.
            assert "PVE DELETE /nodes/pve/storage/local/content/local:iso/user-data-9201.iso" in lines
            assert "PVE DELETE 9202" in lines
        else:
            assert "VM 9201 is still on pve and its delete started no task" in r.stderr


def test_mgmt_checks_wait_for_three_ready_nodes_after_the_replacement():
    checks = _functions_in("mgmt.sh", "checks")
    replaced = checks.index('echo "MGMT replaced $machine')
    wait = checks.index('[[ "$(grep -c . <<<"$nodes")" == 3 ]]')
    assert replaced < wait and "! grep -qv ' Ready ' <<<\"$nodes\"" in checks
    assert checks.count("sk mgmt --request-timeout=20s get nodes") == 3
    assert "doesn't have exactly 3 Ready nodes after replacing" in checks


def test_cilium_waits_show_what_they_waited_for():
    script = (ROOT / "addons" / "cilium" / "install.sh").read_text()
    assert script.count("--timeout=60s || cilium_state") == 3
    assert script.count("--request-timeout=20s") == 2
    start = script.index("\ncilium_state() {") + 1
    func = script[start:script.index("\n}\n", start) + 3]
    assert "get nodes -o wide" in func and "-l k8s-app=cilium" in func and func.rstrip().endswith("exit 1\n}")


# --- #255: mgmt.sh denials -------------------------------------------------------------------

# A fake of what denials reads: STATE holds the kubeconfigs that exist; CAPMOX_<where> is
# present, absent or fail (the lookup), LOGFAIL_<where> fails the log read, and LOG_<where> is
# the log CAPMOX would print.
DENIALS_FAKES = r'''set -euo pipefail
. hack/lab/pve.sh
sudo() { "$@"; }
sk() {
  local where=$1; shift
  local state="CAPMOX_$where" logfail="LOGFAIL_$where" log="LOG_$where"
  case "$*" in
    *"get deploy/capmox-controller-manager"*)
      case "${!state:-present}" in present) echo deployment.apps/capmox-controller-manager;; absent) ;; fail) return 1;; esac;;
    *"logs deploy/capmox-controller-manager"*"--previous"*) return 1;;
    *"logs deploy/capmox-controller-manager"*) [[ -z "${!logfail:-}" ]] || return 1; echo "${!log:-reconciled}";;
    *) echo "unexpected sk $where $*" >&2; return 1;;
  esac
}
'''


def _denials(tmp_path, kubeconfigs=("bootstrap", "mgmt"), saved=None, **env):
    state, lab = tmp_path / "state", tmp_path / "lab"
    state.mkdir(parents=True, exist_ok=True)
    lab.mkdir(parents=True, exist_ok=True)
    for k in kubeconfigs:
        (state / f"{k}.kubeconfig").write_text("x")
    for name, text in (saved or {}).items():
        (lab / name).write_text(text)
    script = DENIALS_FAKES + f'STATE="{state}" LAB_DIR="{lab}"\n' + _functions_in("mgmt.sh", "save_capmox_logs", "denials") + "denials\n"
    return _run_lab(script, **env)


def test_mgmt_denials_scans_every_saved_log_before_a_failed_lookup_fails_it(tmp_path):
    # #255: a failed lookup on MGMT stopped the check before the saved logs were scanned.
    r = _denials(tmp_path, saved={"capmox-mgmt-before-replacement.log": "error: 403 Permission check failed (/vms/1, VM.Allocate)\n"},
                 CAPMOX_mgmt="fail")
    assert r.returncode == 1 and "capmox-mgmt-before-replacement.log: 1 permission failure line(s)" in r.stdout
    assert "CAPMOX hit Proxmox permission failures" in r.stderr and "scanning the saved logs first" in r.stderr
    # No refusal in what was saved: the failed lookup is the verdict, after the scan.
    r = _denials(tmp_path / "b", saved={"capmox-mgmt-before-replacement.log": "ok\n"}, CAPMOX_mgmt="fail")
    assert r.returncode == 1 and "can't read CAPMOX's controller or logs on mgmt (the saved logs had no permission failure)" in r.stderr
    r = _denials(tmp_path / "c", LOGFAIL_bootstrap="1")
    assert r.returncode == 1 and "on bootstrap" in r.stderr
    # Nothing saved to scan: the message says so rather than vouch for logs that don't exist.
    r = _denials(tmp_path / "d", CAPMOX_mgmt="fail", CAPMOX_bootstrap="absent")
    assert r.returncode == 1 and "can't read CAPMOX's controller or logs on mgmt (no saved logs)" in r.stderr, r.stderr


def test_mgmt_denials_passes_a_clean_run_and_fails_on_a_refusal(tmp_path):
    r = _denials(tmp_path)
    assert r.returncode == 0 and "no permission failures (2 log(s) scanned, 2 live controller(s))" in r.stdout, r.stderr
    r = _denials(tmp_path / "b", CAPMOX_bootstrap="absent", LOG_mgmt="unable to clone: 403 Forbidden")
    assert r.returncode == 1 and "capmox-mgmt-final.log: 1 permission failure" in r.stdout


def test_mgmt_denials_skips_quietly_when_nothing_was_built(tmp_path):
    # #255: after an early failure (token, payload, config) it went red with "no CAPMOX controller".
    r = _denials(tmp_path, kubeconfigs=())
    assert r.returncode == 0 and "no cluster was built" in r.stdout and not r.stderr
    # Built, but no CAPMOX ran: skipped after an earlier failure, a failure otherwise.
    r = _denials(tmp_path / "b", kubeconfigs=("bootstrap",), CAPMOX_bootstrap="absent", EARLIER_FAILED="1")
    assert r.returncode == 0 and "an earlier step failed" in r.stdout
    r = _denials(tmp_path / "c", kubeconfigs=("bootstrap",), CAPMOX_bootstrap="absent")
    assert r.returncode == 1 and "no CAPMOX controller was found to check" in r.stderr


def test_mgmt_checks_says_when_capmox_is_absent_rather_than_unreadable():
    checks = _functions_in("mgmt.sh", "checks")
    assert "2) lab_die \"MGMT has no CAPMOX controller" in checks and "*) lab_die \"can't read CAPMOX" in checks


@pytest.mark.parametrize("name", ["lab-mgmt.yml", "lab-cluster.yml"])
def test_denials_steps_run_after_failures_and_know_about_them(name):
    job = next(iter(load(name)["jobs"].values()))
    step = next(s for s in job["steps"] if s.get("name") == "No Proxmox permission failure in CAPMOX's logs")
    assert step["if"] == "${{ !cancelled() }}"
    assert step["env"]["EARLIER_FAILED"] == "${{ job.status == 'failure' && '1' || '' }}"
    names = [s.get("name") for s in job["steps"]]
    assert names.index(step["name"]) == len(names) - 2 and names[-1] == "Clean up"


# --- #319: one retry in mgmt.sh leftovers -----------------------------------------------------

def test_lab_retry_once_reads_again_once_then_gives_the_second_answer(tmp_path):
    lib = "set -euo pipefail\n. hack/lab/pve.sh\nsleep() { echo SLEPT >&2; }\nN=\"$(mktemp)\"\n"
    flaky = 'read_it() { echo x >>"$N"; (( $(wc -l <"$N") > FAILS )) || return 22; echo "list"; }\n'
    for fails, ok, slept in ((0, True, False), (1, True, True), (2, False, True)):
        r = _run_lab(lib + flaky + 'out="$(lab_retry_once read_it)" || exit 9\necho "got=$out"', FAILS=str(fails))
        assert (r.returncode == 0) is ok and ("SLEPT" in r.stderr) is slept, (fails, r.stderr)
        assert ("got=list" in r.stdout) is ok


def test_mgmt_leftovers_survives_one_failed_vm_list_read():
    fakes = "set -euo pipefail\n" + NODE_LISTS + r'''
T=0; date() { echo "$T"; }; sleep() { T=$((T + $1)); }
lab_die() { echo "lab: $*" >&2; exit 1; }
lab_get() { echo pve; }
pve_init() { :; }
eval "orig_$(declare -f pve)"
N="$(mktemp)"
pve() { if [[ "$2" == /nodes/pve/qemu ]]; then echo x >>"$N"; (( $(wc -l <"$N") > 1 )) || return 22; fi; orig_pve "$@"; }
''' + _functions_in("mgmt.sh", "leftovers") + "leftovers\n"
    r = _run_lab(fakes, GONE="1")
    assert r.returncode == 0 and "no MGMT VMs and no orphaned user-data ISOs left" in r.stdout, r.stderr
    assert "trying once more" in r.stderr
    leftovers = _functions_in("mgmt.sh", "leftovers")
    assert leftovers.count("lab_retry_once ") == 3        # both VM lists and the ISO list


@pytest.mark.parametrize("workflow", ["lab-node-image.yml", "lab-runner-image.yml"])
def test_a_change_to_ghcr_sh_runs_the_publish_workflows(workflow):
    # #319: ghcr.sh is part of both publishes; a change to it alone ran neither on main.
    assert "hack/lab/ghcr.sh" in triggers_paths(workflow)


def test_ghcr_sh_is_not_an_input_of_the_image_tags():
    # Adding it to the push paths doesn't change a tag: the runner image's hashes images/lab-runner,
    # images/node-bootc and bundle.lock sections, and the node image's images/node-bootc and
    # bundle.lock, so a run for a ghcr.sh change finds its tags published and pushes nothing new.
    for script in ("runner-image-id.sh", "node-image-id.sh"):
        text = (ROOT / "hack/lab" / script).read_text()
        assert "hack/lab" not in text and "ghcr" not in text, script


def triggers_paths(workflow):
    wf = load(workflow)
    return (wf.get(True) or wf.get("on"))["push"]["paths"]


# --- #257: every credential a lab job uses, up front -----------------------------------------

CREDENTIALS = {
    "lab-template.yml": ["PVE_URL", "PVE_TLS_FINGERPRINT", "PVE_TOKEN_ID", "PVE_TOKEN_SECRET", "CAPMOX_TOKEN_ID",
                         "TEMPLATE_EXACT_TOKEN_ID", "TEMPLATE_EXACT_TOKEN_SECRET"],
    "lab-cluster.yml": ["PVE_URL", "PVE_TLS_FINGERPRINT", "PVE_TOKEN_ID", "PVE_TOKEN_SECRET", "CAPMOX_TOKEN_ID",
                        "CAPMOX_TOKEN_SECRET", "JANITOR_TOKEN_ID", "JANITOR_TOKEN_SECRET"],
    "lab-mgmt.yml": ["PVE_URL", "PVE_TLS_FINGERPRINT", "PVE_TOKEN_ID", "PVE_TOKEN_SECRET", "CAPMOX_TOKEN_ID",
                     "CAPMOX_TOKEN_SECRET", "JANITOR_TOKEN_ID", "JANITOR_TOKEN_SECRET"],
    "lab-appliance-boot.yml": ["PVE_URL", "PVE_TLS_FINGERPRINT", "APPLIANCE_TOKEN_ID", "APPLIANCE_TOKEN_SECRET"],
}


@pytest.mark.parametrize("name", REUSABLE)
def test_each_lab_job_checks_every_credential_it_uses_first(name):
    job = next(iter(load(name)["jobs"].values()))
    steps = job["steps"]
    i = next(n for n, s in enumerate(steps) if s.get("name") == "Every credential this job uses is set")
    # Right after lab-pve (it writes LAB_NETWORK, which Clean up reads), before any other lab step.
    assert steps[i - 1].get("uses") == "./.github/actions/lab-pve"
    run = steps[i]["run"]
    assert run.startswith("hack/lab/check-credentials.sh ")
    names = run.split()[1:]
    assert names == CREDENTIALS[name]
    # Every secret or variable a step of this job maps into its environment is on the list...
    used = set()
    for env in [job.get("env", {})] + [s.get("env", {}) for s in steps]:
        used |= {k for k, v in env.items() if re.search(r"\$\{\{ (secrets|vars)\.", str(v)) and k != "GH_TOKEN"}
    # (lab-template maps CAPMOX_TOKEN_SECRET, but dciab templates never uses it: template.sh's ${...:-}.)
    # (and the replace token only with replace-test: its own check, "The replace token is set").
    optional = {"CAPMOX_TOKEN_SECRET", "TEMPLATE_REPLACE_TOKEN_ID", "TEMPLATE_REPLACE_TOKEN_SECRET"} \
        if name == "lab-template.yml" else set()
    assert used - optional == set(names), (name, used ^ set(names))
    # ...and reaches the check: from the job's environment or the step's own.
    available = set(job.get("env", {})) | set(steps[i].get("env", {}))
    assert set(names) <= available, set(names) - available
    # The janitor token stays off the job's environment: only this step and the steps that use it.
    assert not any(k.startswith("JANITOR_") for k in job.get("env", {}))


def test_check_credentials_names_whats_missing_and_never_prints_a_value(tmp_path):
    script = str(ROOT / "hack/lab/check-credentials.sh")
    env = {"PATH": "/usr/bin:/bin", "A_ID": "id-value", "A_SECRET": "s3cret-value", "EMPTY": ""}
    r = subprocess.run([script, "A_ID", "A_SECRET"], capture_output=True, text=True, env=env)
    assert r.returncode == 0 and "s3cret-value" not in r.stdout + r.stderr and "id-value" not in r.stdout
    r = subprocess.run([script, "A_SECRET", "EMPTY", "UNSET"], capture_output=True, text=True, env=env)
    out = r.stdout + r.stderr
    assert r.returncode == 1 and "::error::EMPTY is empty" in out and "::error::UNSET is empty" in out
    assert "A_SECRET is empty" not in out and "s3cret-value" not in out
    assert subprocess.run([script], capture_output=True, env=env).returncode == 2
    assert subprocess.run([script, "not a name"], capture_output=True, env=env).returncode == 2


def test_check_credentials_reads_no_lab_address():
    text = (ROOT / "hack/lab/check-credentials.sh").read_text()
    assert "lab_get" not in text and "LAB_NETWORK" not in text and "pve.sh" not in text
    assert "hack/lab/check-credentials.sh" in shellchecked()


# --- #253: the lab's exact token check --------------------------------------------------------

def _token_exact():
    spec = importlib.util.spec_from_file_location("token_exact", ROOT / "hack" / "lab" / "token_exact.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PX = {"storage": "pool0", "bridge": "vmbr0"}


def _exact_tree(px=PX):
    """The effective tree of a token granted exactly docs/PROXMOX.md, as /access/permissions gives it."""
    te = _token_exact()
    tree = {g.path: {p: int(g.propagate) for p in g.privileges} for g in te.grants(px)}
    tree["/vms/9101"] = dict(tree["/vms"])            # inherited below a propagating grant
    tree["/storage"] = {}                             # a path the API lists with nothing on it
    return tree


@pytest.mark.parametrize("change,ok,expect", [
    (lambda t: None, True, ""),
    (lambda t: t.setdefault("/", {}).update({"VM.Monitor": 1}), False, "extra on /: VM.Monitor"),   # #253's example
    (lambda t: t["/vms"].update({"VM.Backup": 1}), False, "extra on /vms: VM.Backup"),
    # local holds only the bootstrap ISOs when the disks are on pool0: no space for disks there.
    (lambda t: t["/storage/local"].update({"Datastore.AllocateSpace": 0}), False, "extra on /storage/local: Datastore.AllocateSpace"),
    (lambda t: t.update({"/storage/pool0/x": {"Datastore.Audit": 0}}), False, "extra on /storage/pool0/x"),  # no propagate
    (lambda t: t["/nodes"].pop("Sys.Audit"), False, "missing on /nodes: Sys.Audit"),
])
def test_token_exact_fails_on_any_privilege_beyond_the_grants(change, ok, expect):
    te = _token_exact()
    tree = _exact_tree()
    change(tree)
    found = te.findings(te.grants(PX), tree)
    assert (not found) is ok, found
    if expect:
        assert any(f.startswith(expect) for f in found), found


def test_token_exact_cli_reads_the_tree_and_the_site_config(tmp_path):
    import json
    perms, cfg = tmp_path / "perms.json", tmp_path / "dciab.yaml"
    cfg.write_text(yaml.safe_dump({"spec": {"platform": {"proxmox": PX}}}))
    script = [sys.executable, str(ROOT / "hack/lab/token_exact.py"), str(perms), str(cfg), "capmox@pve!dciab"]
    perms.write_text(json.dumps(_exact_tree()))
    r = subprocess.run(script, capture_output=True, text=True)
    assert r.returncode == 0 and "exactly docs/PROXMOX.md's privileges" in r.stdout, r.stderr
    tree = _exact_tree()
    tree["/"] = {"VM.Monitor": 1}
    perms.write_text(json.dumps(tree))
    r = subprocess.run(script, capture_output=True, text=True)
    assert r.returncode == 1 and "extra on /: VM.Monitor" in r.stderr
    perms.write_text("")
    r = subprocess.run(script, capture_output=True, text=True)
    assert r.returncode == 1 and "can't read" in r.stderr and "Traceback" not in r.stderr


@pytest.mark.parametrize("path,priv,flag", [
    ("/sdn/zones/localnetwork/vmbr0", "SDN.Use", 1),     # #408's example: SDN.Use on every VLAN
    ("/storage/pool0", "Datastore.Audit", 1),
    ("/vms", "VM.Clone", 0),                              # a propagating grant set without it
])
def test_token_exact_compares_each_grants_propagate_flag_at_its_own_path(path, priv, flag):
    te = _token_exact()
    assert te.propagate_findings(te.grants(PX), _exact_tree()) == []
    tree = _exact_tree()
    assert tree[path][priv] != flag                       # the fixture holds the documented flag
    tree[path][priv] = flag
    found = te.propagate_findings(te.grants(PX), tree)
    assert len(found) == 1 and found[0].startswith(f"propagate on {path}: {priv} held with propagate {flag}"), found
    assert te.findings(te.grants(PX), tree) == []         # the privileges themselves are exact
    # Only a grant's own path: a path below a propagating grant inherits its flag, unchecked.
    tree = _exact_tree()
    tree["/vms/9101"]["VM.Clone"] = 0
    assert te.propagate_findings(te.grants(PX), tree) == []


def test_token_exact_cli_warns_on_a_propagate_mismatch_until_strict(tmp_path, monkeypatch):
    import json
    perms, cfg = tmp_path / "perms.json", tmp_path / "dciab.yaml"
    cfg.write_text(yaml.safe_dump({"spec": {"platform": {"proxmox": PX}}}))
    tree = _exact_tree()
    tree["/sdn/zones/localnetwork/vmbr0"]["SDN.Use"] = 1
    perms.write_text(json.dumps(tree))
    script = [sys.executable, str(ROOT / "hack/lab/token_exact.py"), str(perms), str(cfg), "capmox@pve!dciab"]
    r = subprocess.run(script, capture_output=True, text=True)
    # A warning for now (#408): the lab's tokens may predate the check; the next lab run shows them.
    assert r.returncode == 0, r.stderr
    assert "::warning::lab: token capmox@pve!dciab: propagate on /sdn/zones/localnetwork/vmbr0: SDN.Use" in r.stdout
    te = _token_exact()
    assert te.STRICT_PROPAGATE is False
    monkeypatch.setattr(te, "STRICT_PROPAGATE", True)
    assert te.main(["token_exact.py", str(perms), str(cfg), "capmox@pve!dciab"]) == 1
    perms.write_text(json.dumps(_exact_tree()))
    r = subprocess.run(script, capture_output=True, text=True)
    assert r.returncode == 0 and "::warning::" not in r.stdout and "propagate flags" in r.stdout, r.stdout


def _token_permissions() -> str:
    """mgmt.sh's token_permissions, a function whose body is a subshell."""
    text = (ROOT / "hack/lab/mgmt.sh").read_text()
    start = text.index("\ntoken_permissions() (") + 1
    return text[start:text.index("\n)\n", start) + 3]


def test_mgmt_token_step_runs_both_checks_with_the_capmox_token():
    token = _functions_in("mgmt.sh", "token")
    assert token.index("token_findings.py") < token.index("token_exact.py") and "|| rc=1" in token
    perms = _token_permissions()
    assert 'local PVE_TOKEN_ID="$CAPMOX_TOKEN_ID" PVE_TOKEN_SECRET="$CAPMOX_TOKEN_SECRET"' in perms
    assert "pve GET /access/permissions" in perms and "?path" not in perms     # the whole tree
    assert "token_exact" not in (ROOT / "lib").as_posix() and \
        not any("token_exact" in f.read_text() for f in (ROOT / "lib").rglob("*.py"))   # lab CI only


# --- #252: cluster.sh scale and denials -----------------------------------------------------

# lab01 on a fake management cluster: kubectl patch sets the general pool's count (from the JSON
# patch it is given), and each read of the Machines moves the pool one Machine toward it, unless
# STUCK=1. Nodes follow the Machines.
SCALE_FAKES = r"""set -euo pipefail
. hack/lab/pve.sh
NAME=lab01 NS=cluster-lab01 ROOT=.
T=0; date() { echo "$T"; }; sleep() { T=$((T + $1)); }
now() { date +%s; }; note() { echo "note: $*"; }
diagnostics() { echo DIAGNOSED; }
echo lab01-general-aaaaa-00000 >"$S/workers"; echo 1 >"$S/want"; echo 0 >"$S/made"
step() {
  [[ -z "${STUCK:-}" ]] || return 0
  local have want made; have="$(grep -c . "$S/workers" || true)"; want="$(cat "$S/want")"
  if (( have < want )); then made=$(( $(cat "$S/made") + 1 )); echo "$made" >"$S/made"
    echo "lab01-general-bbbbb-new$made" >>"$S/workers"
  elif (( have > want )); then sed -i 1d "$S/workers"; echo "REMOVED" >>"$S/log"; fi
  echo "WORKERS $(grep -c . "$S/workers" || true)" >>"$S/log"
}
kubectl() {
  case "$*" in
    *"patch cluster"*) echo "PATCH $*" >>"$S/log"
      python3 -c 'import json, sys; p = json.loads(sys.argv[-1]); print(p[-1]["value"])' "$@" >"$S/want";;
    *"get machines -o jsonpath"*) step
      printf 'lab01-cp%s Running\n' 1 2 3; sed 's/$/ Running/' "$S/workers";;
    *"get machines -o name"*) printf 'machine.cluster.x-k8s.io/lab01-cp%s\n' 1 2 3; sed 's|^|machine.cluster.x-k8s.io/|' "$S/workers";;
    *) echo "KUBECTL $*" >>"$S/log";;
  esac
}
wk() {
  case "$*" in
    *"get nodes -o jsonpath"*) printf 'cp%s True\n' 1 2 3; sed 's/$/ True/' "$S/workers";;
    *) echo "WK $*" >>"$S/log";;
  esac
}
"""


def _scale(tmp_path, **env):
    s = tmp_path / "s"
    s.mkdir(parents=True)
    (s / "log").touch()
    script = SCALE_FAKES + f'LAB_DIR="{s}"\n' + _functions_in("cluster.sh", "workers_now", "general_machines",
                                                             "scale_workers", "scale") + "scale\n"
    r = _run_lab(script, S=str(s), **{**env, "LAB_NETWORK": LAB_NETWORK})
    return r, (s / "log").read_text(), s


def test_cluster_scale_goes_1_0_1_and_waits_for_each(tmp_path):
    """Down first, then up: lab01 never has more than its usual four VMs (one worker)."""
    r, log, s = _scale(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    patches = [l for l in log.splitlines() if l.startswith("PATCH")]
    assert len(patches) == 2
    for p, want in zip(patches, (0, 1)):
        assert "--request-timeout=60s -n cluster-lab01 patch cluster lab01 --type=json -p" in p
        ops = json.loads(p.split(" -p ", 1)[1])
        assert ops == [{"op": "test", "path": "/spec/topology/workers/machineDeployments/0/name", "value": "general"},
                       {"op": "replace", "path": "/spec/topology/workers/machineDeployments/0/replicas", "value": want}]
    assert "scaled down: removed lab01-general-aaaaa-00000" in r.stdout
    assert "scaled up: added lab01-general-bbbbb-new1" in r.stdout
    assert r.stdout.index("milestone: 0 worker(s)") < r.stdout.index("milestone: 1 worker(s)")
    counts = [int(l.split()[1]) for l in log.splitlines() if l.startswith("WORKERS")]
    assert max(counts) == 1 and 0 in counts           # never a second worker
    assert "helm" not in _functions_in("cluster.sh", "scale_workers", "scale")


def test_cluster_scale_times_out_with_diagnostics(tmp_path):
    r, _, _ = _scale(tmp_path, STUCK="1", SCALE_DOWN_LIMIT="120")
    assert r.returncode == 1 and "DIAGNOSED" in r.stdout
    assert "lab01 didn't get to 0 worker(s) in 120s (pool Machines, Running, Nodes, Ready: 1 1 4 4" in r.stderr


def test_cluster_scale_never_needs_a_fifth_address():
    """#406 review: scaling down first needs no address beyond the four lab01 already has."""
    body = _functions_in("cluster.sh", "scale")
    assert "nodeIPRange" not in body and "scale_workers 2" not in body


def test_cluster_scale_runs_after_replace_and_before_denials_and_clean_up():
    steps = load("lab-cluster.yml")["jobs"]["cluster"]["steps"]
    runs = [s.get("run", "") for s in steps]
    order = ["hack/lab/cluster.sh replace", "hack/lab/cluster.sh scale", "hack/lab/cluster.sh denials", "hack/lab/cluster.sh down"]
    assert [r for r in runs if r in order] == order
    scale = next(s for s in steps if s.get("run") == "hack/lab/cluster.sh scale")
    assert "if" not in scale            # only after everything before it passed
    # Every kubectl the scale step's waits make is bounded.
    for fn in ("workers_now", "general_machines"):
        body = _functions_in("cluster.sh", fn)
        for line in body.splitlines():
            if re.search(r"\b(kubectl|wk) ", line):
                assert "--request-timeout=" in line, (fn, line)


def _cluster_denials(tmp_path, kubeconfig=True, capmox="present", log="reconciled", **env):
    lab = tmp_path / "lab"
    lab.mkdir(parents=True)
    kc = lab / "kind.kubeconfig"
    if kubeconfig:
        kc.write_text("x")
    fakes = r'''set -euo pipefail
. hack/lab/pve.sh
NAME=lab01
kubectl() {
  case "$*" in
    *"get deploy/capmox-controller-manager"*) case "$CAPMOX" in present) echo deployment.apps/capmox-controller-manager;; absent) ;; *) return 1;; esac;;
    *"--previous"*) return 1;;
    *"logs deploy/capmox-controller-manager"*) echo "$LOG";;
  esac
}
'''
    script = fakes + f'LAB_DIR="{lab}" KUBECONFIG="{kc}"\n' + _functions_in("cluster.sh", "denials") + "denials\n"
    return _run_lab(script, CAPMOX=capmox, LOG=log, **env)


def test_cluster_denials_shares_the_scan_and_skips_what_never_ran(tmp_path):
    r = _cluster_denials(tmp_path / "a")
    assert r.returncode == 0 and "no permission failures" in r.stdout
    r = _cluster_denials(tmp_path / "b", log="E: 403 Permission check failed (/storage/pool0, Datastore.AllocateSpace)")
    assert r.returncode == 1 and "capmox-lab01.log: 1 permission failure line(s)" in r.stdout
    r = _cluster_denials(tmp_path / "c", kubeconfig=False)
    assert r.returncode == 0 and "no management cluster was built" in r.stdout
    r = _cluster_denials(tmp_path / "d", capmox="absent", EARLIER_FAILED="1")
    assert r.returncode == 0 and "an earlier step failed" in r.stdout
    r = _cluster_denials(tmp_path / "e", capmox="absent")
    assert r.returncode == 1 and "no CAPMOX controller was found" in r.stderr
    r = _cluster_denials(tmp_path / "f", capmox="fail")
    assert r.returncode == 1 and "can't look up CAPMOX" in r.stderr


def test_mgmt_token_step_end_to_end_with_fakes(tmp_path):
    # Both verdicts, with the tree read as the CAPMOX token; pve_init's ::add-mask:: line (on
    # stdout in Actions) must not end up in the tree it reads.
    import json
    token = "capmox@pve!dciab"
    work = tmp_path / "root"
    work.mkdir()
    (work / "hack").symlink_to(ROOT / "hack")
    (work / "lib").symlink_to(ROOT / "lib")
    report = _live_report(tmp_path, token)
    (work / "dciab").write_text(f"#!/bin/bash\ncat {report}\n")
    (work / "dciab").chmod(0o755)
    cfg = tmp_path / "dciab.yaml"
    cfg.write_text(yaml.safe_dump({"spec": {"platform": {"proxmox": PX}}}))
    tree = tmp_path / "tree.json"
    fakes = r'''set -euo pipefail
. hack/lab/pve.sh
pve_init() { echo "::add-mask::$PVE_TOKEN_SECRET"; }
pve() { echo "PVE as $PVE_TOKEN_ID" >&2; [[ "$PVE_TOKEN_ID" == "$CAPMOX_TOKEN_ID" && "$1 $2" == "GET /access/permissions" ]] && cat "$TREE"; }
''' + f'ROOT="{work}" LAB_DIR="{tmp_path}" CONFIG="{cfg}"\n' + _functions_in("mgmt.sh", "token") \
        + _token_permissions() + "token\n"
    env = {"CAPMOX_TOKEN_ID": token, "CAPMOX_TOKEN_SECRET": "sec", "PVE_TOKEN_ID": "pub@pve!ci", "PVE_TOKEN_SECRET": "p",
           "GITHUB_ACTIONS": "true", "TREE": str(tree)}
    tree.write_text(json.dumps(_exact_tree()))
    r = _run_lab(fakes, **env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PVE as capmox@pve!dciab" in r.stderr and "nothing more" in r.stdout
    t = _exact_tree()
    t["/"] = {"VM.Monitor": 1}
    tree.write_text(json.dumps(t))
    r = _run_lab(fakes, **env)
    assert r.returncode == 1 and "extra on /: VM.Monitor" in r.stderr
    assert "every privilege docs/PROXMOX.md lists" in r.stdout    # validate's verdict is still printed


# #176: the published disk's end-to-end test (lab.yml node-disk: pinned).
@pytest.mark.parametrize("arg, want", [
    ("--pinned", "nodes --out {work}/payload --require-built DOCKER_CONFIG={work}/docker {{}}"),
    ("{disk}", "nodes --out {work}/payload --local-disk proxmox={disk} DOCKER_CONFIG= "),
])
def test_lab_template_publishes_a_built_disk_or_the_pinned_one(tmp_path, arg, want):
    disk = tmp_path / "disk.qcow2"
    disk.write_text("x")
    # The archive build is stubbed: it reports what it was asked, then stops the run.
    script = FAKE_PVE + f'HERE="{ROOT}/hack/lab"\nlab_die() {{ echo "DIE $*" >&2; exit 1; }}\nsudo() {{ "$@"; }}\n' + r'''
python3() { shift; echo "ARGS $* DOCKER_CONFIG=${DOCKER_CONFIG:-} $(cat "${DOCKER_CONFIG:-/nonexistent}/config.json" 2>/dev/null)" > "$OUT"; return 1; }
''' + _functions("dciab_publish_cleanup", "dciab_publish") + f'PUB_WORK=""\ndciab_publish {arg.format(disk=disk)}\n'
    out = tmp_path / "out"
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=ROOT,
                       env={**{k: v for k, v in os.environ.items() if k != "DOCKER_CONFIG"}, "OUT": str(out)})
    assert r.returncode == 1 and "DIE" not in r.stderr, r.stderr
    line = out.read_text().strip()
    work = re.search(r"--out (\S+)/payload", line)[1]
    assert line == "ARGS " + want.format(work=work, disk=disk).strip()
    assert not Path(work).exists()                     # the cleanup trap removed the work folder


def test_lab_template_takes_the_pinned_disk_only_when_asked():
    wf = load("lab-template.yml")
    assert wf[True]["workflow_call"]["inputs"]["node-disk"]["default"] == "build"
    steps = wf["jobs"]["template"]["steps"]
    build = next(s for s in steps if "node-bootc/build.sh" in s.get("run", ""))
    assert build["if"] == "inputs.node-disk != 'pinned'"
    publish = next(s for s in steps if s.get("id") == "publish")
    assert publish["env"]["NODE_DISK"] == "${{ inputs.node-disk }}"
    assert "pinned) disk=--pinned" in publish["run"] and 'template.sh dciab "$disk"' in publish["run"]
    lab = load("lab.yml")
    node_disk = lab[True]["workflow_dispatch"]["inputs"]["node-disk"]
    assert node_disk["options"] == ["build", "pinned"] and node_disk["default"] == "build"
    assert lab["jobs"]["template"]["with"]["node-disk"] == "${{ inputs.node-disk }}"


# --- #418: the offline proof in lab-mgmt.yml -------------------------------------------------

def _offline():
    spec = importlib.util.spec_from_file_location("offline", ROOT / "hack" / "lab" / "offline.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_offline_cut_spans_seed_and_mgmt_and_is_always_removed():
    steps = load("lab-mgmt.yml")["jobs"]["mgmt"]["steps"]
    runs = [s.get("run", "") for s in steps]
    # A cut an earlier run left goes before the payload (which needs the internet); the cut
    # comes right after it, and stays on through seed, mgmt, checks and the re-run.
    order = ["hack/lab/offline.sh restore", "hack/lab/mgmt.sh payload", "hack/lab/offline.sh cut",
             "hack/lab/mgmt.sh seed", "hack/lab/mgmt.sh mgmt", "hack/lab/mgmt.sh rerun",
             "hack/lab/offline.sh check", "hack/lab/offline.sh restore", "hack/lab/mgmt.sh denials",
             "hack/lab/mgmt.sh down"]
    assert [r for r in runs if r in order] == order
    assert runs.index("hack/lab/offline.sh cut") == runs.index("hack/lab/mgmt.sh payload") + 1
    first_restore = runs.index("hack/lab/offline.sh restore")
    assert steps[first_restore].get("if") is None and first_restore < runs.index("hack/lab/mgmt.sh payload")
    check = steps[runs.index("hack/lab/offline.sh check")]
    assert check["if"] == "${{ !cancelled() }}"   # names what made seed or mgmt fail
    assert check["env"]["EARLIER_FAILED"] == "${{ job.status == 'failure' && '1' || '' }}"
    assert check["name"].startswith("Offline: ")
    last_restore = len(runs) - 1 - runs[::-1].index("hack/lab/offline.sh restore")
    assert steps[last_restore]["if"] == "always()"


def test_offline_allowlist_is_the_lab_from_lab_network(monkeypatch):
    off = _offline()
    n = yaml.safe_load(Path(LAB_NETWORK).read_text())
    allow = off.allowlist(n, "https://198.51.100.11:8006", ["192.0.2.53"])
    lab = allow["lab4"]
    assert lab[0] == "198.51.100.0/24"   # the node network, from network.gateway and network.prefix
    for want in ["198.51.100.11", n["testVM"]["ip"], n["clusters"]["mgmt"]["apiVIP"], n["clusters"]["mgmt"]["nodeIPRange"],
                 n["site"]["lbPool"], *n["site"]["dnsServiceIPs"], n["site"]["infra"]["nodeIPRange"],
                 n["clusters"]["mgmt"]["podCIDR"], n["site"]["infra"]["serviceCIDR"]]:
        assert want in lab, want
    # The resolvers get DNS only; NTP names and other names (node, domain) aren't addresses.
    assert allow["dns4"] == ["198.51.100.1", "192.0.2.53"] and "192.0.2.53" not in lab
    assert not any(x in str(allow) for x in ("pool.ntp.org", "pve1", "lab.invalid", "0.0.0.0/0"))
    # An address outside the node network is allowed by itself, from any key or URL.
    n["backup"]["site"] = "nfs://203.0.113.9:/exports/x"
    assert "203.0.113.9" in off.allowlist(n)["lab4"]
    # A Proxmox API by name is resolved before the cut.
    assert "203.0.113.7" in off.allowlist(n, "https://pve.example:8006", resolve=lambda h, w: ["203.0.113.7"])["lab4"]
    # So is a URL in LAB_NETWORK by name, with the same error when it can't be.
    n["backup"]["site"] = "nfs://nas.example:/exports/x"
    seen = []
    allow = off.allowlist(n, resolve=lambda h, w: seen.append((h, w)) or ["203.0.113.8"])
    assert "203.0.113.8" in allow["lab4"] and seen == [("nas.example", "backup.site")]
    def no_name(*a, **k):
        raise off.socket.gaierror("no such name")
    monkeypatch.setattr(off.socket, "getaddrinfo", no_name)
    with pytest.raises(SystemExit, match="can't resolve backup.site's host nas.example"):
        off.allowlist(n)
    with pytest.raises(SystemExit, match="can't resolve PVE_URL's host pve.example"):
        off.allowlist(yaml.safe_load(Path(LAB_NETWORK).read_text()), "https://pve.example:8006")


@pytest.mark.parametrize("key, value, why", [
    (("site", "lbPool"), "0.0.0.0/0", "holds 0.0.0.0"),
    (("site", "lbPool"), "0.0.0.0", "holds 0.0.0.0"),
    (("site", "lbPool"), "0.0.0.0-10.0.0.1", "holds 0.0.0.0"),
    (("clusters", "mgmt", "podCIDR"), "10.0.0.0/7", "wider than /8"),
    (("site", "lbPool"), "10.0.0.0-11.0.0.0", "wider than /8"),
    (("site", "infra", "podCIDR"), "fd00::/15", "wider than /16"),
    (("site", "infra", "podCIDR"), "::/0", "holds ::"),
    (("network", "dns"), ["0.0.0.0/1"], "holds 0.0.0.0"),
])
def test_offline_allowlist_refuses_the_internet(key, value, why):
    off = _offline()
    n = yaml.safe_load(Path(LAB_NETWORK).read_text())
    d = n
    for k in key[:-1]:
        d = d[k]
    d[key[-1]] = value
    with pytest.raises(SystemExit, match=why):
        off.allowlist(n)
    # As broad as a lab gets is fine.
    n = yaml.safe_load(Path(LAB_NETWORK).read_text())
    n["clusters"]["mgmt"]["podCIDR"] = "10.0.0.0/8"
    n["site"]["infra"]["podCIDR"] = "fd00::/16"
    allow = off.allowlist(n)
    assert "10.0.0.0/8" in allow["lab4"] and "fd00::/16" in allow["lab6"]


def test_offline_ruleset_refuses_roots_and_forwarded_egress_on_the_uplink_only():
    off = _offline()
    rules = off.ruleset(off.allowlist(yaml.safe_load(Path(LAB_NETWORK).read_text())), ["ens18"])
    # Loading it twice is loading it once: delete-then-add in one transaction.
    assert rules.splitlines()[1:4] == ["table inet dciab_offline", "delete table inet dciab_offline",
                                       "table inet dciab_offline {"]
    out = rules[rules.index("chain output"):rules.index("chain forward")]
    fwd = rules[rules.index("chain forward"):]
    assert "hook output priority filter - 10" in out and 'oifname { "ens18" } meta skuid 0 jump egress' in out
    assert "hook forward priority filter - 10" in fwd and 'oifname { "ens18" } jump egress' in fwd
    assert "skuid" not in fwd
    egress = rules[rules.index("chain egress"):rules.index("chain output")].splitlines()
    # Replies first: sshd and the services pod listen as root, and their replies to a client
    # off the lab's networks aren't the host reaching for the internet.
    assert egress[1] == "\t\tct direction reply return"
    assert egress[2:6] == ["\t\tip daddr @lab4 return", "\t\tip6 daddr @lab6 return",
                           "\t\tip daddr @dns4 meta l4proto { tcp, udp } th dport 53 return",
                           "\t\tip6 daddr @dns6 meta l4proto { tcp, udp } th dport 53 return"]
    assert 'log prefix "dciab-offline: " flags skuid' in egress[6]
    assert egress[7:9] == ["\t\tcounter name refused", "\t\treject with icmpx type admin-prohibited"]
    with pytest.raises(SystemExit, match="no uplink"):
        off.ruleset({"lab4": [], "lab6": [], "dns4": [], "dns6": []}, [])
    with pytest.raises(SystemExit, match="interface name"):
        off.ruleset({"lab4": [], "lab6": [], "dns4": [], "dns6": []}, ['x" accept'])


COUNTER = '{"nftables": [{"metainfo": {}}, {"counter": {"family": "inet", "name": "refused", "table": "dciab_offline", "packets": %d, "bytes": 0}}]}'
KLOG = ("dciab-offline: IN= OUT=ens18 SRC=198.51.100.73 DST=140.82.112.6 LEN=60 PROTO=TCP SPT=40000 DPT=443 SYN UID=0 GID=0\n"
        "dciab-offline: IN= OUT=ens18 SRC=198.51.100.73 DST=140.82.112.6 LEN=60 PROTO=TCP SPT=40001 DPT=443 SYN UID=0 GID=0\n"
        "dciab-offline: IN=podman1 OUT=ens18 SRC=10.89.0.2 DST=104.16.1.1 LEN=60 PROTO=TCP SPT=1 DPT=443 SYN\n"
        "some other kernel line DST=9.9.9.9\n")


def test_offline_report_passes_zero_and_names_every_destination_otherwise():
    off = _offline()
    rc, lines = off.report(COUNTER % 0, "", names=False)
    assert rc == 0 and "0 packets refused" in lines[0]
    rc, lines = off.report(COUNTER % 3, KLOG, names=False)
    assert rc == 1 and "3 packet(s)" in lines[0]
    assert lines[1:] == ["offline: 140.82.112.6 port 443/tcp was reached for from the host, uid 0 (2 logged)",
                         "offline: 104.16.1.1 port 443/tcp was reached for from a container (via podman1) (1 logged)"]
    # Refused but not logged: still a failure, saying the destinations are unknown.
    rc, lines = off.report(COUNTER % 1, "", names=False)
    assert rc == 1 and "destinations are unknown" in lines[-1]
    # A counter that can't be read proves nothing.
    rc, lines = off.report("", "", names=False)
    assert rc == 1 and "nothing is proven" in lines[0]


FAKE_OFFLINE_BIN = {
    "sudo": 'exec "$@"\n',
    "ip": 'case "$*" in *"-4 route show default"*) echo \'[{"dst":"default","gateway":"198.51.100.1","dev":"ens18"}]\';; *) echo "[]";; esac\n',
    "nft": r'''echo "nft $*" >> "$FAKE_LOG"
case "$*" in
  "-f -") cat > "$FAKE_DIR/loaded.nft"; touch "$FAKE_DIR/table";;
  "list table inet dciab_offline")
    [[ ! -e "$FAKE_DIR/nft-broken" ]] || { echo "Error: Could not process rule: Operation not permitted" >&2; exit 1; }
    [[ -e "$FAKE_DIR/table" ]] || { echo "Error: No such file or directory" >&2; exit 1; };;
  "list chain inet dciab_offline "*) [[ -e "$FAKE_DIR/table" && ! -e "$FAKE_DIR/no-chain" ]];;
  "delete table inet dciab_offline") rm "$FAKE_DIR/table";;
  "reset counter inet dciab_offline refused") rm -f "$FAKE_DIR/packets";;
  "-j list counter inet dciab_offline refused")
    if [[ -e "$FAKE_DIR/packets" ]]; then printf "$FAKE_COUNTER_TPL" "$(cat "$FAKE_DIR/packets")"
    else printf '%s' "$FAKE_COUNTER"; fi;;
  *) exit 1;;
esac
''',
    # The canary: refused and counted unless told otherwise.
    "curl": r'''echo "curl $*" >> "$FAKE_LOG"
[[ -z "${FAKE_CURL_OK:-}" ]] || exit 0
[[ -n "${FAKE_CANARY_UNCOUNTED:-}" ]] || echo 1 > "$FAKE_DIR/packets"
echo "curl: (7) Failed to connect to 1.1.1.1 port 443" >&2; exit 7
''',
    "systemctl": 'echo "systemctl $*" >> "$FAKE_LOG"; exit 5\n',
    "systemd-run": 'echo "systemd-run $*" >> "$FAKE_LOG"\n',
    # journalctl -o cat of PID 1, in systemd's own words (a oneshot timer unit logs Finished).
    "journalctl": r'''if [[ "$1" == -k ]]; then printf "%s" "$FAKE_KLOG"; else
  printf '%s\n' "Starting dnf-makecache.service - dnf makecache..." "Finished dnf-makecache.service - dnf makecache." \
    "Starting fstrim.service - Discard unused blocks on filesystems from /etc/fstab..." \
    "Started session-3.scope - Session 3 of User runner."
fi
''',
    "getent": "exit 2\n",
    # Writing a PID to a cgroup.procs moves it, as the kernel does: out of every other cgroup,
    # and its /proc/PID/cgroup follows. FAKE_TEE_FAIL: the write fails for that PID;
    # FAKE_TEE_STICKY: it "succeeds" but the PID stays where it was too.
    "tee": r'''target="${*: -1}"
[[ "$target" == */cgroup.procs ]] || exec /usr/bin/tee "$@"
pid="$(cat)"
[[ "$pid" != "${FAKE_TEE_FAIL:-}" ]] || { echo "tee: write error: No such process" >&2; exit 1; }
if [[ "$pid" != "${FAKE_TEE_STICKY:-}" ]]; then
  find "$OFFLINE_CGROUP_ROOT" -name cgroup.procs ! -path "$target" -exec sed -i "/^$pid\$/d" {} +
fi
echo "$pid" >> "$target"
rel="${target#"$OFFLINE_CGROUP_ROOT"/}"
[[ ! -d "$OFFLINE_PROC/$pid" ]] || echo "0::/${rel%/cgroup.procs}" > "$OFFLINE_PROC/$pid/cgroup"
''',
    # ps -eo user=,comm=: the Actions runner's processes (cut --local checks they aren't root).
    # ps -eo pid=,comm=: Runner.Worker's PID (cut --local moves it to a cgroup of its own).
    "ps": r'''case "$*" in
  *pid=*) printf "%s" "${FAKE_PS_PIDS-$'1 systemd\n1902 provjobd\n1967 Runner.Worker\n'}";;
  *) printf "%s" "${FAKE_PS-$'root systemd\nrunner Runner.Listener\nrunner Runner.Worker\n'}";;
esac
''',
}


# The hosted runner's hosted-compute-agent.service, as ubuntu-24.04 runs it (a services job's
# log), plus what the job's steps leave there: pid -> (ppid, comm, exe). GitHub's agent runs
# from a randomly named, deleted copy, and comm is cut to 15 characters.
AGENT_CGROUP = "system.slice/hosted-compute-agent.service"
FAKE_PROCS = {
    "1900": ("1", "hosted-compute-", "/opt/hca/hosted-compute-agent"),   # the service's main process
    "1901": ("1900", "sudo", "/usr/bin/sudo"),
    "1902": ("1901", "provjobd4153135", "/tmp/provjobd4153135479 (deleted)"),   # GitHub's agent (root)
    "1950": ("1902", "Runner.Listener", "/home/runner/actions-runner/cached/2.338.2/bin/Runner.Listener"),
    "1967": ("1950", "Runner.Worker", "/home/runner/actions-runner/bin/Runner.Worker"),
    "2100": ("1967", "bash", "/usr/bin/bash"),                            # this step's shell
    "2200": ("1", "sushy-emulator", "/usr/bin/python3.12"),               # setup.sh's nohup, orphaned
}


def _fake_procs(tmp_path, procs=FAKE_PROCS):
    for pid, (ppid, comm, exe) in procs.items():
        d = tmp_path / "proc" / pid
        d.mkdir(parents=True)
        (d / "status").write_text(f"Name:\t{comm}\nPPid:\t{ppid}\n")
        (d / "comm").write_text(comm + "\n")
        (d / "exe").symlink_to(exe)
        (d / "cgroup").write_text(f"0::/{AGENT_CGROUP}\n")
    cg = tmp_path / "cg" / AGENT_CGROUP
    cg.mkdir(parents=True, exist_ok=True)
    (cg / "cgroup.procs").write_text("".join(f"{p}\n" for p in procs))


def _offline_sh(tmp_path, cmd, *args, **env):
    bin_dir = tmp_path / "bin"
    if not bin_dir.exists():
        bin_dir.mkdir()
        for name, body in FAKE_OFFLINE_BIN.items():
            (bin_dir / name).write_text("#!/usr/bin/env bash\n" + body)
            (bin_dir / name).chmod(0o755)
    if not (tmp_path / "proc").exists():
        _fake_procs(tmp_path)
    return subprocess.run([str(ROOT / "hack/lab/offline.sh"), cmd, *args], capture_output=True, text=True, cwd=ROOT,
                          env={"PATH": f"{bin_dir}:/usr/bin:/bin", "LAB_NETWORK": LAB_NETWORK, "RUNNER_TEMP": str(tmp_path),
                               "OFFLINE_PROC": str(tmp_path / "proc"), "OFFLINE_CGROUP_ROOT": str(tmp_path / "cg"),
                               "FAKE_LOG": str(tmp_path / "log"), "FAKE_DIR": str(tmp_path),
                               "PVE_URL": "https://198.51.100.11:8006", "FAKE_COUNTER": COUNTER % 0, "FAKE_KLOG": "",
                               "FAKE_COUNTER_TPL": COUNTER.replace("%d", "%s"),
                               **env})


def test_offline_sh_cuts_arms_the_expiry_and_checks(tmp_path):
    # Never cut: passes only after an earlier failure.
    r = _offline_sh(tmp_path, "check")
    assert r.returncode == 1 and "never loaded" in r.stderr
    r = _offline_sh(tmp_path, "check", EARLIER_FAILED="1")
    assert r.returncode == 0 and "never loaded" in r.stdout
    r = _offline_sh(tmp_path, "cut")
    assert r.returncode == 0, r.stderr
    loaded = (tmp_path / "loaded.nft").read_text()
    assert 'oifname { "ens18" } meta skuid 0 jump egress' in loaded and "delete table inet dciab_offline" in loaded
    log = (tmp_path / "log").read_text()
    assert "systemd-run --quiet --collect --unit dciab-offline-expire --on-active=190min" in log
    assert log.index("systemctl stop dciab-offline-expire.timer") < log.index("systemd-run")  # an old timer goes first
    # The safety net is armed before the table exists; the canary (root to an address, no DNS)
    # comes after it, and the counter is reset before the check's count starts.
    assert log.index("systemd-run") < log.index("nft -f -") < log.index("curl ") < log.index("nft reset counter")
    assert "curl -sS -m 5 -o /dev/null https://1.1.1.1" in log
    assert "the canary (root to https://1.1.1.1) was refused" in r.stdout
    assert (tmp_path / "dciab-offline.since").read_text().strip().isdigit()
    r = _offline_sh(tmp_path, "check")
    assert r.returncode == 0 and "0 packets refused" in r.stdout, r.stderr
    assert "nothing outside the lab was reached" in r.stdout
    r = _offline_sh(tmp_path, "check", FAKE_COUNTER=COUNTER % 3, FAKE_KLOG=KLOG)
    assert r.returncode == 1
    assert "offline: 140.82.112.6 port 443/tcp was reached for from the host, uid 0" in r.stdout
    # What else ran meanwhile, to tell the VM's own from DCiaB's: each unit once, whatever it logged.
    assert r.stdout.count("  dnf-makecache.service - dnf makecache\n") == 1
    assert "  fstrim.service - Discard unused blocks on filesystems from /etc/fstab\n" in r.stdout
    assert "session-3.scope" in r.stdout
    (tmp_path / "no-chain").touch()
    r = _offline_sh(tmp_path, "check")
    assert r.returncode == 1 and "something removed the cut" in r.stderr


def test_offline_sh_restore_is_idempotent_and_verifies(tmp_path):
    (tmp_path / "table").touch()
    r = _offline_sh(tmp_path, "restore")
    assert r.returncode == 0 and "removed table inet dciab_offline" in r.stdout and not (tmp_path / "table").exists()
    log = (tmp_path / "log").read_text()
    # The table goes, and is seen gone, before its safety net is stopped.
    assert (log.index("nft delete table") < log.rindex("nft list table inet dciab_offline")
            < log.index("systemctl stop dciab-offline-expire.timer"))
    r = _offline_sh(tmp_path, "restore")
    assert r.returncode == 0 and "no table" in r.stdout
    # nft failing for another reason isn't "nothing to remove", and the timer stays armed.
    (tmp_path / "table").touch()
    (tmp_path / "nft-broken").touch()
    (tmp_path / "log").write_text("")
    r = _offline_sh(tmp_path, "restore")
    assert r.returncode == 1 and "can't tell whether table inet dciab_offline is loaded" in r.stderr
    assert "Operation not permitted" in r.stderr and "systemctl" not in (tmp_path / "log").read_text()


@pytest.mark.parametrize("env, why", [
    ({"FAKE_CURL_OK": "1"}, "the canary reached https://1.1.1.1 as root"),
    ({"FAKE_CANARY_UNCOUNTED": "1"}, "the refused counter didn't rise (0 -> 0)"),
])
def test_offline_cut_fails_and_removes_itself_when_the_canary_gets_through(tmp_path, env, why):
    # A wrong uplink or an allowlist that covers the internet: the cut proves nothing, so it goes.
    r = _offline_sh(tmp_path, "cut", **env)
    assert r.returncode == 1 and why in r.stderr
    assert not (tmp_path / "table").exists() and not (tmp_path / "dciab-offline.since").exists()
    assert "nft reset counter" not in (tmp_path / "log").read_text()


def test_offline_cut_finds_the_uplink_of_a_multipath_default_route(tmp_path):
    _offline_sh(tmp_path, "restore")
    (tmp_path / "bin" / "ip").write_text(
        "#!/usr/bin/env bash\ncase \"$*\" in *\"-4 route show default\"*) echo '[{\"dst\":\"default\",\"nexthops\":"
        "[{\"gateway\":\"198.51.100.1\",\"dev\":\"ens18\"},{\"gateway\":\"198.51.100.2\",\"dev\":\"ens19\"}]}]';; "
        "*) echo '[]';; esac\n")
    r = _offline_sh(tmp_path, "cut")
    assert r.returncode == 0, r.stderr
    assert 'oifname { "ens18", "ens19" } meta skuid 0 jump egress' in (tmp_path / "loaded.nft").read_text()


def test_offline_cut_needs_a_default_route(tmp_path):
    bin_dir = tmp_path / "bin"
    _offline_sh(tmp_path, "restore")
    (bin_dir / "ip").write_text("#!/usr/bin/env bash\necho '[]'\n")
    r = _offline_sh(tmp_path, "cut")
    assert r.returncode == 1 and "no default route" in r.stderr and not (tmp_path / "loaded.nft").exists()


def test_dciab_mgmt_never_asks_github_for_a_clusterctl_release():
    # clusterctl checks GitHub for a newer release on every run unless told not to: offline,
    # dciab mgmt's preflight (clusterctl version) and move would each try (#418).
    text = (ROOT / "lib/steps/mgmt.sh").read_text()
    assert "\nexport CLUSTERCTL_DISABLE_VERSIONCHECK=true\n" in text
    assert text.index("export CLUSTERCTL_DISABLE_VERSIONCHECK") < text.index("clusterctl version")


# --- #418 on hosted runners: offline.sh cut --local in the services and hypervisors jobs ----------

def test_offline_lab_invocation_is_unchanged():
    # The lab passes no flags: its allowlist is LAB_NETWORK, never --local or --allow.
    runs = [s.get("run", "") for s in load("lab-mgmt.yml")["jobs"]["mgmt"]["steps"]]
    assert [r for r in runs if "offline.sh cut" in r] == ["hack/lab/offline.sh cut"]


def test_offline_local_allowlist_is_only_what_is_allowed():
    off = _offline()
    rules = off.ruleset(off.local_allowlist(["168.63.129.16", "10.30.0.0/16", "fd00::/64"]), ["eth0"])
    lab4 = rules[rules.index("set lab4"):rules.index("set lab6")]
    assert "elements = { 168.63.129.16, 10.30.0.0/16, 169.254.0.0/16, 224.0.0.0/4, 255.255.255.255 }" in lab4
    assert "fd00::/64" in rules[rules.index("set lab6"):rules.index("set dns4")]
    # No resolvers: DNS has no way out either.
    for name in ("dns4", "dns6"):
        block = rules[rules.index(f"set {name}"):]
        assert block.split("}", 1)[0].count("elements") == 0
    assert 'oifname { "eth0" } meta skuid 0 jump egress' in rules
    # Nothing allowed is fine: the job's own networks never leave by the uplink.
    assert off.local_allowlist([]) == {"lab4": [], "lab6": [], "dns4": [], "dns6": []}
    for bad, why in [("0.0.0.0/0", "holds 0.0.0.0"), ("10.0.0.0/7", "wider than /8"), ("::/0", "holds ::"),
                     ("github.com", "not an address")]:
        with pytest.raises(SystemExit, match=why):
            off.local_allowlist([bad])


def test_offline_py_modes_dont_mix(tmp_path, capsys):
    off = _offline()
    assert off.main(["rules", "--local", "--allow", "192.0.2.7", "--uplink", "eth0"]) == 0
    assert "192.0.2.7" in capsys.readouterr().out
    for argv in (["rules", "--local", "--network", LAB_NETWORK, "--uplink", "eth0"],
                 ["rules", "--uplink", "eth0"],
                 ["rules", "--network", LAB_NETWORK, "--allow", "192.0.2.7", "--uplink", "eth0"],
                 ["rules", "--network", LAB_NETWORK, "--exempt-cgroup", "azure.slice", "--uplink", "eth0"],
                 ["rules", "--local", "--resolver", "192.0.2.53", "--uplink", "eth0"],
                 ["rules", "--local", "--pve-url", "https://192.0.2.9:8006", "--uplink", "eth0"]):
        with pytest.raises(SystemExit) as e:
            off.main(argv)
        assert e.value.code == 2, argv


def test_offline_sh_cut_local_needs_no_lab_and_checks_the_runner_isnt_root(tmp_path):
    (tmp_path / "cg" / "azure.slice").mkdir(parents=True)
    r = _offline_sh(tmp_path, "cut", "--local", "--allow", "192.0.2.7", "--exempt-cgroup", "azure.slice",
                    "--exempt-cgroup", "nosuch.slice", LAB_NETWORK="", PVE_URL="")
    assert r.returncode == 0, r.stderr
    assert "the Actions runner runs as runner, not root" in r.stdout
    assert "except to the job's own networks (uplink: ens18)" in r.stdout
    # The job (Runner.Worker, and the script itself for its canary) moves to a cgroup of its own;
    # the one it leaves (the platform's agent, provjobd) and --exempt-cgroup aren't cut.
    procs = (tmp_path / "cg" / "dciab-offline-job" / "cgroup.procs").read_text().split()
    # Runner.Worker, then the script (its own PID), then the job's and earlier steps' leftovers:
    # this step's shell and the orphaned sushy-emulator.
    assert procs[0] == "1967" and procs[2:] == ["2100", "2200"] and len(procs) == 4
    assert "offline: moving job 2100 " in r.stdout and " bash /usr/bin/bash to dciab-offline-job" in r.stdout
    assert "offline: moving leftover 2200 " in r.stdout and " sushy-emulator /usr/bin/python3.12 to" in r.stdout
    # Only the platform's stays exempt, each logged: the agent, the service above it, its listener.
    assert (tmp_path / "cg" / AGENT_CGROUP / "cgroup.procs").read_text().split() == ["1900", "1901", "1902", "1950"]
    for pid, comm in [("1900", "hosted-compute-"), ("1901", "sudo"), ("1902", "provjobd4153135"),
                      ("1950", "Runner.Listener")]:
        assert f"stays exempt in {AGENT_CGROUP} (the platform's): {pid} " in r.stdout and comm in r.stdout
    assert (tmp_path / "dciab-offline.cgroup").read_text().strip() == "system.slice/hosted-compute-agent.service"
    assert "root's sockets in system.slice/hosted-compute-agent.service (the platform's) aren't cut" in r.stdout
    # A runner without that agent: nothing to exempt (nft can't name a cgroup that isn't there).
    assert "no cgroup nosuch.slice on this host: nothing to exempt" in r.stdout
    loaded = (tmp_path / "loaded.nft").read_text()
    assert "192.0.2.7" in loaded and "198.51.100.0/24" not in loaded
    out = loaded[loaded.index("chain output"):loaded.index("chain forward")].splitlines()
    assert out[2:5] == ['\t\tsocket cgroupv2 level 1 "azure.slice" return',
                        '\t\tsocket cgroupv2 level 2 "system.slice/hosted-compute-agent.service" return',
                        '\t\toifname { "ens18" } meta skuid 0 jump egress']
    log = (tmp_path / "log").read_text()
    assert log.index("systemd-run") < log.index("nft -f -") < log.index("curl ") < log.index("nft reset counter")
    r = _offline_sh(tmp_path, "check")
    assert r.returncode == 0 and "0 packets refused" in r.stdout, r.stderr
    assert "nothing outside the job's own networks was reached" in r.stdout
    r = _offline_sh(tmp_path, "check", FAKE_COUNTER=COUNTER % 3, FAKE_KLOG=KLOG)
    assert r.returncode == 1 and "destinations outside the job's own networks were refused" in r.stdout
    # Again, with the job moved already: the cgroup it came from is still the one exempted.
    (tmp_path / "proc" / "1967" / "cgroup").write_text("0::/dciab-offline-job\n")
    r = _offline_sh(tmp_path, "cut", "--local")
    assert r.returncode == 0, r.stderr
    assert 'level 2 "system.slice/hosted-compute-agent.service" return' in (tmp_path / "loaded.nft").read_text()


@pytest.mark.parametrize("args, env, why", [
    (["--local"], {"FAKE_PS": "root Runner.Listener\nroot Runner.Worker\n"}, "the Actions runner runs as root"),
    (["--local"], {"FAKE_PS": "root systemd\n"}, "can't find the Actions runner's processes"),
    (["--local"], {"FAKE_PS_PIDS": "1 systemd\n"}, "want one Runner.Worker process, found: none"),
    (["--local", "--exempt-cgroup", "../x"], {}, "isn't a plain cgroup path"),
    (["--exempt-cgroup", "azure.slice"], {}, "go with --local"),
    (["--allow", "192.0.2.7"], {}, "go with --local"),
    (["--local", "--allow"], {}, "--allow takes an address"),
    (["--remote"], {}, "unknown argument --remote"),
    (["--local", "--allow", "0.0.0.0/0"], {}, "holds 0.0.0.0"),
])
def test_offline_sh_cut_local_refuses(tmp_path, args, env, why):
    r = _offline_sh(tmp_path, "cut", *args, **env)
    assert r.returncode != 0 and why in r.stderr, r.stderr
    assert not (tmp_path / "loaded.nft").exists() and not (tmp_path / "dciab-offline.since").exists()


def test_offline_sh_cut_local_identifies_the_agent_by_its_executable_too(tmp_path):
    procs = dict(FAKE_PROCS, **{"1902": ("1901", "agent-main", "/tmp/provjobd4153135479 (deleted)")})
    _fake_procs(tmp_path, procs)
    r = _offline_sh(tmp_path, "cut", "--local", LAB_NETWORK="", PVE_URL="")
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "cg" / AGENT_CGROUP / "cgroup.procs").read_text().split() == ["1900", "1901", "1902", "1950"]
    # Neither name nor executable: nothing in the cgroup is the platform's, so all of it moves.
    other = tmp_path / "other"
    other.mkdir()
    _fake_procs(other, dict(FAKE_PROCS, **{"1902": ("1901", "agent-main", "/opt/x/agent")}))
    r = _offline_sh(other, "cut", "--local", LAB_NETWORK="", PVE_URL="")
    assert r.returncode == 0, r.stderr
    assert (other / "cg" / AGENT_CGROUP / "cgroup.procs").read_text().split() == []
    assert "moving leftover 1902 " in r.stdout


@pytest.mark.parametrize("env, why", [
    # A leftover that won't move (and hasn't exited) fails, named.
    ({"FAKE_TEE_FAIL": "2200"}, "can't move sushy-emulator (2200) to dciab-offline-job"),
    # Anything not the platform's still in the exempt cgroup after the moves fails, each named.
    ({"FAKE_TEE_STICKY": "2200"}, "1 process(es) in system.slice/hosted-compute-agent.service aren't the platform's"),
])
def test_offline_sh_cut_local_fails_when_dciab_would_stay_exempt(tmp_path, env, why):
    r = _offline_sh(tmp_path, "cut", "--local", LAB_NETWORK="", PVE_URL="", **env)
    assert r.returncode == 1 and why in r.stderr, r.stderr
    if "FAKE_TEE_STICKY" in env:
        assert "not the platform's, but still in system.slice/hosted-compute-agent.service: 2200 " in r.stderr
        assert "sushy-emulator /usr/bin/python3.12" in r.stderr
    assert not (tmp_path / "loaded.nft").exists() and not (tmp_path / "dciab-offline.since").exists()


def test_offline_sh_cut_local_checks_its_arguments_before_moving_anything(tmp_path):
    r = _offline_sh(tmp_path, "cut", "--local", "--allow", "0.0.0.0/0", LAB_NETWORK="", PVE_URL="")
    assert r.returncode != 0 and "holds 0.0.0.0" in r.stderr
    assert not (tmp_path / "cg" / "dciab-offline-job").exists()
    assert (tmp_path / "proc" / "1967" / "cgroup").read_text() == f"0::/{AGENT_CGROUP}\n"


def test_offline_allowlist_holds_the_offline_vnet_too():
    # #421: the VNet's addresses are LAB_NETWORK's like any other. The runner reaches them by its
    # VNet interface, never the uplink, so the cut doesn't see that traffic; listing them changes
    # nothing but keeps "every address in LAB_NETWORK" true.
    off = _offline()
    n = yaml.safe_load(Path(LAB_NETWORK).read_text())
    lab4 = off.allowlist(n)["lab4"]
    o = n["offline"]
    for a in [o["gateway"], o["runner"], *o["dnsServiceIPs"], o["mgmt"]["apiVIP"], o["mgmt"]["nodeIPRange"]]:
        assert a in lab4, a


def test_offline_lab_ruleset_is_byte_identical_to_before_local_mode(tmp_path):
    # The lab's table for the fixture, as hack/lab/offline.py made it before --local existed
    # (#418, PR #425): the hosted-runner mode must never change what the lab loads.
    off = _offline()
    n = yaml.safe_load(Path(LAB_NETWORK).read_text())
    n.pop("offline")                    # the fixture as it was then; #421 added the offline VNet
    old = tmp_path / "lab-network.yaml"
    old.write_text(yaml.safe_dump(n, sort_keys=False))
    rules = off.ruleset(off.allowlist(n, "https://198.51.100.11:8006", ["192.0.2.53"]), ["ens18"])
    assert rules == (ROOT / "tests" / "fixtures" / "lab-offline.nft").read_text()
    # And through the CLI, as offline.sh calls it.
    r = subprocess.run([sys.executable, str(ROOT / "hack/lab/offline.py"), "rules", "--network", str(old),
                        "--uplink", "ens18", "--pve-url", "https://198.51.100.11:8006", "--resolver", "192.0.2.53"],
                       capture_output=True, text=True, check=True)
    assert r.stdout == rules


def test_quiet_runner_logs_the_timers_and_stops_what_reaches_out(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sudo").write_text('#!/usr/bin/env bash\nexec "$@"\n')
    # An image without snapd: its units aren't found and are skipped; the rest stop.
    (bin_dir / "systemctl").write_text(
        '#!/usr/bin/env bash\necho "systemctl $*" >> "$FAKE_LOG"\n'
        'if [[ "$1" == show ]]; then [[ "$*" == *snapd* ]] && echo not-found || echo loaded; exit 0; fi\n'
        '[[ "$*" != *"stop ${FAIL_UNIT:-none}"* ]] || { echo "Job failed" >&2; exit 1; }\n')
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FAKE_LOG": str(tmp_path / "log")}
    r = subprocess.run([str(ROOT / "hack/ci/quiet-runner.sh")], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    log = (tmp_path / "log").read_text().splitlines()
    assert log[0] == "systemctl list-timers --all --no-pager"
    stops = [l.split()[-1] for l in log if l.startswith("systemctl stop ")]
    want = ["apt-daily.timer", "apt-daily-upgrade.timer", "motd-news.timer", "ua-timer.timer", "esm-cache.timer",
            "apt-daily.service", "apt-daily-upgrade.service", "motd-news.service", "ua-timer.service",
            "esm-cache.service"]
    assert stops == want   # timers before their services; snapd's units skipped as not found
    assert "stopped apt-daily.service" in r.stdout and "snapd.socket isn't on this image" in r.stdout
    # An installed unit that won't stop fails the step before the cut.
    (tmp_path / "log").unlink()
    r = subprocess.run([str(ROOT / "hack/ci/quiet-runner.sh")], capture_output=True, text=True,
                       env={**env, "FAIL_UNIT": "apt-daily.service"})
    assert r.returncode == 1 and "can't stop apt-daily.service: Job failed" in r.stderr
    assert "hack/ci/quiet-runner.sh" in shellchecked()


def _hosted_offline_steps(steps):
    runs = [s.get("run", "") for s in steps]
    cut = runs.index("hack/lab/offline.sh cut --local --exempt-cgroup azure.slice")
    check = runs.index("hack/lab/offline.sh check")
    restore = len(runs) - 1 - runs[::-1].index("hack/lab/offline.sh restore")
    assert cut < check < restore
    assert steps[check]["if"] == "${{ !cancelled() }}"
    assert steps[check]["env"]["EARLIER_FAILED"] == "${{ job.status == 'failure' && '1' || '' }}"
    assert steps[restore]["if"] == "always()" and restore == check + 1
    assert all(steps[i]["name"].startswith("Offline: ") for i in (cut, check, restore))
    # The image's own root timers and snapd (socket-activated) are logged and stopped before the cut.
    assert "hack/ci/quiet-runner.sh" in runs[:cut]
    # While the cut is on, nothing fetches: no action (it may download) and no download command.
    fetch = re.compile(r"apt-get|pip |curl -fsSL|podman pull|build\.sh|day0-images|setup\.sh|oras |quiet-runner")
    for s in steps[cut + 1:restore]:
        assert "uses" not in s, s
        assert not fetch.search(s.get("run", "")), s["name"]
    return runs, cut, restore


def test_hosted_services_job_runs_offline_after_its_payload():
    steps = load("ci.yml")["jobs"]["services"]["steps"]
    runs, cut, restore = _hosted_offline_steps(steps)
    # The payload's equivalent comes first: the chrony build and the pod's pinned images.
    assert runs.index("hack/ci/day0-images.sh coredns caddy kea") == cut - 1
    assert any("images/day0-chrony/build.sh" in r for r in runs[:cut])
    assert any("nftables" in r for r in runs[:cut])
    # Every dciab services run is under the cut, and nothing after the restore needs the internet.
    for i, r in enumerate(runs):
        if "./dciab services" in r:
            assert cut < i < restore, steps[i]["name"]
    assert all(s.get("if") == "failure()" for s in steps[restore + 1:])
    # The forwarding check's upstream is on the node network, not the internet.
    text = (WF / "ci.yml").read_text()
    assert '"upstreamResolvers"] = ["10.30.110.1"]' in text and "8.8.8.8" not in text
    # A node-network client is forwarded for: CoreDNS answers, and not with a refusal.
    step = next(s for s in steps if s.get("name", "").startswith("A changed config (new DNS service IP"))["run"]
    assert "dig +time=10 +tries=1 -b 10.30.110.5 @10.30.110.53 example.org" in step
    assert "grep -qE 'status: (SERVFAIL|NOERROR)'" in step


def test_hosted_services_ipam_job_runs_offline_after_its_payload():
    """Day 0 IPAM (ADR 0012): NetBox starts and is seeded with no internet, from the pinned images."""
    job = load("ci.yml")["jobs"]["services-ipam"]
    runs, cut, restore = _hosted_offline_steps(job["steps"])
    assert runs.index("hack/ci/day0-images.sh coredns caddy kea netbox postgres valkey") == cut - 1
    for i, r in enumerate(runs):
        if "./dciab services" in r and "--print" not in r:
            assert cut < i < restore, job["steps"][i]["name"]
    assert all(s.get("if") == "failure()" for s in job["steps"][restore + 1:])
    text = "\n".join(runs)
    for proof in ("^ipam: NetBox unchanged", "pod dciab-ipam already runs this config", "--down", "PG_VERSION",
                  "rq-workers-running", "8000/tcp"):
        assert proof in text, proof


def test_hosted_hypervisors_job_runs_offline_after_the_iso_and_emulator():
    wf = load("hypervisors-emulated.yml")
    steps = wf["jobs"]["emulated"]["steps"]
    runs, cut, restore = _hosted_offline_steps(steps)
    names = [s.get("name", "") for s in steps]
    before = [names.index("Download and check the ISO"), names.index("Emulated server, switch and BMC"),
              next(i for i, r in enumerate(runs) if "images/pve-assistant/build.sh" in r),
              runs.index("hack/ci/day0-images.sh coredns caddy")]
    assert max(before) == cut - 1
    assert cut < names.index("Scenarios") < restore
    # Report, diagnostics and the artifact upload come after the restore.
    assert restore < names.index("Report") and restore < names.index("Diagnostics")
    assert restore < next(i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("actions/upload-artifact"))
    t = wf.get(True, wf.get("on"))
    for event in ("pull_request", "push"):
        assert {"hack/lab/offline.*", "hack/ci/day0-images.sh", "hack/ci/quiet-runner.sh"} <= set(t[event]["paths"])


def test_day0_images_pulls_only_pinned_images(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "sudo").write_text('#!/usr/bin/env bash\nexec "$@"\n')
    (bin_dir / "podman").write_text('#!/usr/bin/env bash\necho "podman $*" >> "$FAKE_LOG"\n')
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FAKE_LOG": str(tmp_path / "log")}
    script = str(ROOT / "hack/ci/day0-images.sh")
    r = subprocess.run([script, "coredns", "kea"], capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    images = yaml.safe_load((ROOT / "bundle.lock").read_text())["day0"]["images"]
    log = (tmp_path / "log").read_text().splitlines()
    assert log == [f"podman pull -q {images['coredns']}", f"podman image exists {images['coredns']}",
                   f"podman pull -q {images['kea']}", f"podman image exists {images['kea']}"]
    r = subprocess.run([script, "nosuch"], capture_output=True, text=True, env=env)
    assert r.returncode != 0 and "day0.images.nosuch isn't pinned by digest" in r.stderr
    assert subprocess.run([script], capture_output=True, text=True, env=env).returncode == 2
    assert "hack/ci/day0-images.sh" in shellchecked()


# --- #421: the offline proof's MGMT on an isolated VNet ---------------------------------------

def test_check_network_holds_the_offline_vnet_apart_and_whole():
    cn = _check_network()
    good = yaml.safe_load(Path(LAB_NETWORK).read_text())
    assert cn.problems(good) == []
    for change, want in [
        (lambda d: d["offline"].update(gateway="198.51.100.1"), "overlaps the lab network"),
        (lambda d: d["offline"].update(runner="198.51.100.2"), "offline.runner: 198.51.100.2 is outside the offline VNet"),
        (lambda d: d["offline"]["mgmt"].update(nodeIPRange="203.0.113.250-203.0.114.3"), "offline.mgmt.nodeIPRange"),
        (lambda d: d["offline"].update(backupSite="nfs://198.51.100.11:/exports/longhorn"), "offline.backupSite"),
        (lambda d: d["offline"].update(pveURL="https://198.51.100.11:8006"), "offline.pveURL"),
        (lambda d: d["offline"].update(pveURL="http://203.0.113.1:8006"), "offline.pveURL: 'http://"),
        (lambda d: d["offline"]["infra"].pop("lbPool"), "offline.infra.lbPool: missing"),
        (lambda d: d["offline"].update(zone="dciab-offline"), "offline.zone: 'dciab-offline' isn't a Proxmox VE SDN zone ID"),
    ]:
        doc = yaml.safe_load(Path(LAB_NETWORK).read_text())
        change(doc)
        found = cn.problems(doc)
        assert any(want in p for p in found), (want, found)


def test_site_config_reads_only_listed_offline_keys():
    required = set(_check_network().REQUIRED)
    site = (ROOT / "hack" / "lab" / "site_config.py").read_text()
    used = {f"offline.{k}" for k in re.findall(r'\bo\["(\w+)"\](?!\[)', site)}
    used |= {f"offline.mgmt.{k}" for k in re.findall(r'\bo\["mgmt"\]\["(\w+)"\]', site)}
    used |= {f"offline.infra.{k}" for k in ("apiVIP", "nodeIPRange", "lbPool")} if 'o["infra"][k]' in site else set()
    assert {"offline.pveURL", "offline.vnet", "offline.zone", "offline.backupSite", "offline.mgmt.apiVIP"} <= used
    assert used <= required, sorted(used - required)


def _vnet_fw(tmp_path, *, node_options=None, node_rules=None, cluster=None, vopts=None, vrules=None):
    import json
    subnet = "203.0.113.0/24"
    files = {}
    for name, value in [("node-options", node_options if node_options is not None else {"nftables": 1}),
                        ("node-rules", node_rules if node_rules is not None else [
                            {"pos": 0, "type": "forward", "action": "DROP", "source": subnet, "enable": 1},
                            {"pos": 1, "type": "forward", "action": "DROP", "dest": subnet, "enable": 1}]),
                        ("cluster-options", cluster), ("vnet-options", vopts), ("vnet-rules", vrules)]:
        if value == "-" or value is None:
            files[name] = "-"
        else:
            f = tmp_path / f"{name}.json"
            f.write_text(json.dumps(value))
            files[name] = str(f)
    args = [sys.executable, str(ROOT / "hack/lab/vnet_firewall.py"), "--subnet", subnet, "--node", "pve1", "--vnet", "dcoff"]
    for k, v in files.items():
        args += [f"--{k}", v]
    return subprocess.run(args, capture_output=True, text=True)


GOOD_VNET = {"vopts": {"enable": 1, "policy_forward": "DROP"},
             "vrules": [{"pos": 0, "type": "forward", "action": "ACCEPT", "source": "203.0.113.0/24",
                         "dest": "203.0.113.0/24", "enable": 1}],
             "cluster": {"enable": 1}}


def test_vnet_firewall_passes_the_findings_setup_and_notes_what_it_cant_read(tmp_path):
    r = _vnet_fw(tmp_path)
    assert r.returncode == 0, r.stderr
    # The job's token can't read the datacenter's or the VNet's firewall: a notice, never a pass in silence.
    assert r.stdout.count("::notice::") == 2 and "manual precondition" in r.stdout
    r = _vnet_fw(tmp_path, **GOOD_VNET)
    assert r.returncode == 0 and "::notice::" not in r.stdout and "the datacenter firewall is on" in r.stdout


@pytest.mark.parametrize("kw,why", [
    ({"node_options": {}}, "nftables isn't 1"),
    ({"node_options": {"nftables": 1, "enable": 0}}, "the host firewall is off"),
    ({"node_rules": []}, "no enabled FORWARD DROP -source 203.0.113.0/24"),
    ({"node_rules": [{"pos": 0, "type": "forward", "action": "DROP", "source": "203.0.113.0/24", "enable": 0},
                     {"pos": 1, "type": "forward", "action": "DROP", "dest": "203.0.113.0/24", "enable": 1}]},
     "no enabled FORWARD DROP -source"),                                   # disabled
    ({"node_rules": [{"pos": 0, "type": "forward", "action": "DROP", "source": "203.0.113.0/24", "proto": "tcp", "enable": 1},
                     {"pos": 1, "type": "forward", "action": "DROP", "dest": "203.0.113.0/24", "enable": 1}]},
     "no enabled FORWARD DROP -source"),                                   # only TCP
    ({"node_rules": [{"pos": 0, "type": "forward", "action": "ACCEPT", "enable": 1},
                     {"pos": 1, "type": "forward", "action": "DROP", "source": "203.0.113.0/24", "enable": 1},
                     {"pos": 2, "type": "forward", "action": "DROP", "dest": "203.0.113.0/24", "enable": 1}]},
     "forward ACCEPT at pos 0"),                                           # accepted before the drop
    ({"node_rules": [{"pos": 0, "type": "group", "action": "lab", "enable": 1},
                     {"pos": 1, "type": "forward", "action": "DROP", "source": "203.0.113.0/24", "enable": 1},
                     {"pos": 2, "type": "forward", "action": "DROP", "dest": "203.0.113.0/24", "enable": 1}]},
     "security group 'lab' at pos 0"),                                     # its rules may accept the subnet
    ({**GOOD_VNET, "cluster": {"enable": 0}}, "the datacenter firewall is off"),
    ({**GOOD_VNET, "vopts": {"enable": 1, "policy_forward": "ACCEPT"}}, "policy_forward is ACCEPT, not DROP"),
    ({**GOOD_VNET, "vrules": []}, "no enabled forward ACCEPT -source 203.0.113.0/24 -dest 203.0.113.0/24"),
])
def test_vnet_firewall_fails_on_what_would_let_the_vnet_out(tmp_path, kw, why):
    r = _vnet_fw(tmp_path, **kw)
    assert r.returncode == 1 and why in r.stderr, r.stdout + r.stderr


def _mgmt_vnet(tmp_path, codes):
    """mgmt.sh vnet with lab_offline_iface's fake ip and an API whose answers are CODES (path -> status)."""
    import json
    lab = tmp_path / "lab"
    lab.mkdir(parents=True)
    fakes = "set -euo pipefail\n. hack/lab/pve.sh\n" + FAKE_IP + r'''
pve_init() { :; }
pve_get_status() {
  local code="${CODES[$1]:-200}"
  [[ "$code" == 200 ]] && case "$1" in
    */firewall/options) echo '{"nftables":1,"enable":1,"policy_forward":"DROP"}' > "$2";;
    /nodes/*/firewall/rules) echo '[{"pos":0,"type":"forward","action":"DROP","source":"203.0.113.0/24","enable":1},{"pos":1,"type":"forward","action":"DROP","dest":"203.0.113.0/24","enable":1}]' > "$2";;
    */firewall/rules) echo '[{"pos":0,"type":"forward","action":"ACCEPT","source":"203.0.113.0/24","dest":"203.0.113.0/24","enable":1}]' > "$2";;
  esac
  echo "$code"
}
declare -A CODES=()
''' + "".join(f'CODES[{p}]={c}\n' for p, c in codes.items()) \
        + f'ROOT="{ROOT}" LAB_DIR="{lab}"\n' + _functions_in("mgmt.sh", "vnet") + "vnet\n"
    return _run_lab(fakes, **_fake_ip_env())


def test_mgmt_vnet_checks_the_runner_then_reads_pve1s_firewall(tmp_path):
    r = _mgmt_vnet(tmp_path / "a", {"/cluster/firewall/options": 403, "/cluster/sdn/vnets/dcoff/firewall/options": 403,
                                    "/cluster/sdn/vnets/dcoff/firewall/rules": 403})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "holds offline.runner 203.0.113.2 on enp6s20" in r.stdout and r.stdout.count("::notice::") == 2
    r = _mgmt_vnet(tmp_path / "b", {})
    assert r.returncode == 0 and "::notice::" not in r.stdout, r.stdout + r.stderr
    # The host firewall must be readable: a refusal there isn't a precondition, it fails.
    r = _mgmt_vnet(tmp_path / "c", {"/nodes/pve1/firewall/rules": 403})
    assert r.returncode == 1 and "must be readable" in r.stderr
    r = _mgmt_vnet(tmp_path / "d", {"/nodes/pve1/firewall/options": 500})
    assert r.returncode == 1 and "answered HTTP 500" in r.stderr
    # Run 48011855109: Proxmox VE 9.3 refused the VNet firewall reads with 400; a precondition too.
    r = _mgmt_vnet(tmp_path / "e", {"/cluster/sdn/vnets/dcoff/firewall/options": 400,
                                    "/cluster/sdn/vnets/dcoff/firewall/rules": 400})
    assert r.returncode == 0 and r.stdout.count("answered HTTP 400") == 2, r.stdout + r.stderr
    # ... but not on the host's firewall, which must be readable.
    r = _mgmt_vnet(tmp_path / "f", {"/nodes/pve1/firewall/rules": 400})
    assert r.returncode == 1 and "must be readable" in r.stderr


def _egress(tmp_path, **env):
    fakes = r"""set -euo pipefail
. hack/lab/pve.sh
sk() {
  case "$*" in
    *"get pods -l k8s-app=cilium"*) printf '%s' "${PODS:-cilium-a mgmt-cp-1
cilium-b mgmt-cp-2
cilium-c mgmt-cp-3
}";;
    *" exec "*)
      local host="${*: -2:1}" port="${*: -1}" pod
      pod="$(sed -n 's/.* exec \([^ ]*\) .*/\1/p' <<<"$*")"
      [[ "${EXEC_FAILS:-}" != "$pod" ]] || { echo "error: unable to upgrade connection"; return 1; }
      case " ${OPEN:-203.0.113.2:22 203.0.113.1:8006} " in *" $host:$port "*) echo open; return 0;; esac
      case " ${REFUSED:-} " in *" $host:$port "*) echo refused; return 0;; esac
      case " ${ERRORS:-} " in *" $host:$port "*) echo "error 127: bash: timeout: command not found"; return 0;; esac
      echo timeout;;
    *) return 1;;
  esac
}
lab_route_to_gateway() { echo 198.51.100.73; }
lab_offline_iface() { echo eth1; }
sudo() {
  case "$*" in
    "nft list table inet dciab_offline") [[ -z "${NO_CUT:-}" ]];;
    "nft -f -") cat >> "$NFT"; echo ADDED >> "$LOG";;
    "nft -j list counter inet dciab_offline vnet_leak") echo "{\"nftables\":[{\"counter\":{\"packets\":${LEAK:-0}}}]}";;
    "nft delete chain inet dciab_offline vnet_leak") echo "REMOVED chain" >> "$LOG";;
    "nft delete counter inet dciab_offline vnet_leak") echo "REMOVED counter" >> "$LOG";;
    *) echo "unexpected sudo $*" >&2; return 1;;
  esac
}
PVE_URL=https://198.51.100.11:8006
""" + _functions_in("mgmt.sh", "egress", "leak_counter_add", "leak_counter_read", "leak_counter_remove",
                    "url_hostport", "tcp_probe") + "EGRESS_NODES=3; LEAK_CHAIN=vnet_leak\negress\n"
    log, nft = tmp_path / "log", tmp_path / "nft"
    log.write_text("")
    nft.write_text("")
    r = _run_lab(fakes, LOG=str(log), NFT=str(nft), **env)
    return r, log.read_text().splitlines(), nft.read_text()


def test_mgmt_egress_needs_the_vnet_and_nothing_beyond(tmp_path):
    r, log, nft = _egress(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    # An agent being replaced (a deletionTimestamp) is left out: still 3 to probe from.
    r2, _, _ = _egress(tmp_path, PODS="cilium-a mgmt-cp-1\ncilium-old mgmt-cp-1 2026-12-06T10:00:00Z\n"
                                     "cilium-b mgmt-cp-2\ncilium-c mgmt-cp-3\n")
    assert r2.returncode == 0 and "cilium-old" not in r2.stdout + r2.stderr, r2.stdout + r2.stderr
    for line in ("mgmt-cp-1: 203.0.113.2:22 open", "mgmt-cp-1: 198.51.100.73:22 timeout",
                 "mgmt-cp-3: 203.0.113.1:8006 open", "mgmt-cp-2: 198.51.100.1:53 timeout",
                 "mgmt-cp-1: 198.51.100.11:8006 timeout", "mgmt-cp-2: 1.1.1.1:443 timeout",
                 "saw 0 packets from 203.0.113.0/24"):
        assert line in r.stdout, r.stdout
    # The counter: on every interface but the VNet's, from its subnet, before rp_filter; removed.
    assert 'iifname != "eth1" ip saddr 203.0.113.0/24 counter name vnet_leak' in nft
    assert "hook prerouting priority raw" in nft
    assert log == ["ADDED", "REMOVED chain", "REMOVED counter"], log
    for env, why in [({"LEAK": "4"}, "4 packet(s) from 203.0.113.0/24 reached the runner by an interface other than eth1"),
                     ({"OPEN": "203.0.113.2:22 203.0.113.1:8006 198.51.100.73:22"}, "TCP to 198.51.100.73:22: open, want timeout"),
                     ({"OPEN": "203.0.113.1:8006"}, "TCP to 203.0.113.2:22: timeout, want open"),
                     ({"REFUSED": "1.1.1.1:443"}, "TCP to 1.1.1.1:443: refused, want timeout"),
                     ({"OPEN": "203.0.113.2:22 203.0.113.1:8006 198.51.100.11:8006"}, "TCP to 198.51.100.11:8006: open"),
                     ({"ERRORS": "198.51.100.1:53"}, "couldn't run: error 127: bash: timeout: command not found"),
                     ({"EXEC_FAILS": "cilium-b"}, "the probe in cilium-b on mgmt-cp-2 to 203.0.113.2:22 couldn't run"),
                     ({"PODS": "cilium-a mgmt-cp-1\n"}, "want 3 Cilium agents on MGMT"),
                     ({"NO_CUT": "1"}, "the offline cut (table inet dciab_offline) isn't loaded")]:
        r, log, _ = _egress(tmp_path, **env)
        assert r.returncode == 1 and why in r.stderr, (env, r.stdout, r.stderr)
        if "ADDED" in log:
            assert log[-2:] == ["REMOVED chain", "REMOVED counter"], (env, log)   # always removed


def test_mgmt_egress_takes_ip_literals_only(tmp_path):
    r, _, _ = _egress(tmp_path, OFFLINE_CANARY="https://one.one.one.one")
    assert r.returncode == 1 and "not an IP address" in r.stderr


def test_mgmt_egress_probes_from_the_node_with_what_the_seed_holds():
    body = _functions_in("mgmt.sh", "tcp_probe")
    # The Cilium agent: a hostNetwork pod (the node's own namespace) whose image is already there.
    assert "exec \"$1\" -c cilium-agent" in body and "/dev/tcp/" in body and "timeout 5" in body
    assert "rc == 124" in body and "kubectl debug" not in body and "--image" not in body


def test_lab_mgmt_checks_the_vnet_first_and_the_nodes_egress_after_mgmt():
    steps = load("lab-mgmt.yml")["jobs"]["mgmt"]["steps"]
    runs = [s.get("run", "") for s in steps]
    creds = next(i for i, s in enumerate(steps) if s.get("name") == "Every credential this job uses is set")
    assert runs[creds + 1] == "hack/lab/mgmt.sh vnet"
    assert runs.index("hack/lab/mgmt.sh vnet") < runs.index("hack/lab/mgmt.sh payload")
    order = ["hack/lab/mgmt.sh checks", "hack/lab/mgmt.sh egress", "hack/lab/mgmt.sh rerun"]
    assert [r for r in runs if r in order] == order
    egress = next(s for s in steps if s.get("run") == "hack/lab/mgmt.sh egress")
    assert "if" not in egress
    # The site config's bootstrap interface is the one lab_offline_iface found.
    assert "lab_offline_iface" in (ROOT / "hack/lab/pve.sh").read_text()
    assert "lab_offline_iface" in _functions_in("mgmt.sh", "vnet")
    # seed put the VNet's DNS service addresses on that interface; down takes them off it.
    down = _functions_in("mgmt.sh", "down")
    assert "lab_get offline.dnsServiceIPs" in down and "site.dnsServiceIPs" not in down


def test_token_exact_accepts_both_lab_networks_and_nothing_more(tmp_path):
    import json
    te = _token_exact()
    vnet_px = dict(PX, bridge="dcoff", sdnZone="dciab")
    want = te.expected(vnet_px, ["localnetwork/vmbr0"])
    assert [g.path for g in want if g.role == "DCiaBNetwork"] == ["/sdn/zones/dciab/dcoff", "/sdn/zones/localnetwork/vmbr0"]
    assert te.expected(PX, ["localnetwork/vmbr0"]) == te.grants(PX)      # no repeat
    tree = _exact_tree(vnet_px)
    tree["/sdn/zones/localnetwork/vmbr0"] = {"SDN.Use": 0}
    assert te.findings(want, tree) == []
    # Without the second network, lab01's grant is an extra; without the grant, it's missing.
    assert te.findings(te.grants(vnet_px), tree) == ["extra on /sdn/zones/localnetwork/vmbr0: SDN.Use"]
    del tree["/sdn/zones/localnetwork/vmbr0"]
    assert te.findings(want, tree) == ["missing on /sdn/zones/localnetwork/vmbr0: SDN.Use"]
    # Any other bridge is still an extra.
    tree = _exact_tree(vnet_px)
    tree["/sdn/zones/localnetwork/vmbr0"] = {"SDN.Use": 0}
    tree["/sdn/zones/localnetwork/vmbr1"] = {"SDN.Use": 0}
    assert te.findings(want, tree) == ["extra on /sdn/zones/localnetwork/vmbr1: SDN.Use"]
    # Through the CLI, as mgmt.sh token calls it.
    perms, cfg = tmp_path / "perms.json", tmp_path / "dciab.yaml"
    cfg.write_text(yaml.safe_dump({"spec": {"platform": {"proxmox": vnet_px}}}))
    t = _exact_tree(vnet_px)
    t["/sdn/zones/localnetwork/vmbr0"] = {"SDN.Use": 0}
    perms.write_text(json.dumps(t))
    cli = [sys.executable, str(ROOT / "hack/lab/token_exact.py"), str(perms), str(cfg), "capmox@pve!dciab"]
    r = subprocess.run(cli + ["--also-network", "localnetwork/vmbr0"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    r = subprocess.run(cli, capture_output=True, text=True)
    assert r.returncode == 1 and "extra on /sdn/zones/localnetwork/vmbr0" in r.stderr
    for bad in (["--also-network", "vmbr0"], ["--also-network"]):
        assert subprocess.run(cli + bad, capture_output=True, text=True).returncode == 2
    assert '--also-network "localnetwork/$(lab_get proxmox.bridge)"' in _functions_in("mgmt.sh", "token")


# --- #291: dciab templates --replace with the template tokens ---------------------------------

def test_free_vmid_never_picks_the_replace_tests_vmid():
    script = (ROOT / "hack" / "lab" / "pve.sh").read_text() + r'''
pve() { echo '[{"vmid":9000},{"vmid":9001}]'; }
pve_free_vmid 9000 9003 9002; pve_free_vmid 9000 9002
'''
    assert _bash(script).split() == ["9003", "9002"]
    r = _run_lab((ROOT / "hack" / "lab" / "pve.sh").read_text() + "pve() { echo '[{\"vmid\":9000}]'; }\npve_free_vmid 9000 9001 9001\n")
    assert r.returncode == 1 and "no free VMID between 9000 and 9001 (kept: 9001)" in r.stderr
    text = (ROOT / "hack" / "lab" / "template.sh").read_text()
    calls = re.findall(r"pve_free_vmid [^\n]*vmid\.template\.first[^\n]*", text)
    assert len(calls) == 2 and all('"$(lab_get vmid.templateReplace)" "$(lab_get vmid.templateReplaceTest)"' in c
                                   for c in calls), calls


def test_check_network_keeps_the_replace_vmid_out_of_the_test_range():
    cn = _check_network()
    doc = yaml.safe_load(Path(LAB_NETWORK).read_text())
    assert doc["vmid"]["templateReplace"] == 9099 and cn.problems(doc) == []
    doc["vmid"]["templateReplace"] = 9150
    assert any(p.startswith("vmid.templateReplace: 9150") for p in cn.problems(doc))
    del doc["vmid"]["templateReplace"]
    assert "vmid.templateReplace: missing" in cn.problems(doc)
    doc = yaml.safe_load(Path(LAB_NETWORK).read_text())
    doc["vmid"]["templateReplaceTest"] = 9099
    assert any(p.startswith("vmid.templateReplaceTest: must differ") for p in cn.problems(doc))
    doc["vmid"]["templateReplaceTest"] = 9150
    assert any(p.startswith("vmid.templateReplaceTest: 9150") for p in cn.problems(doc))


def test_token_exact_template_mode_checks_the_template_grants(tmp_path):
    import json
    te = _token_exact()
    px = dict(PX, templateID=9099)
    tree = {g.path: {p: int(g.propagate) for p in g.privileges} for g in te.template_grants(px)}
    assert sorted(tree) == ["/nodes", "/sdn/zones/localnetwork/vmbr0", "/storage/local", "/storage/pool0", "/vms/9099"]
    perms, cfg = tmp_path / "perms.json", tmp_path / "dciab.yaml"
    cfg.write_text(yaml.safe_dump({"spec": {"platform": {"proxmox": px}}}))
    perms.write_text(json.dumps(tree))
    cli = [sys.executable, str(ROOT / "hack/lab/token_exact.py"), str(perms), str(cfg), "dciab-template@pve!exact"]
    assert subprocess.run(cli + ["--template"], capture_output=True, text=True).returncode == 0
    assert subprocess.run(cli, capture_output=True, text=True).returncode == 1      # not CAPMOX's grants
    # The replace token's extra DCiaBTemplateVM on /vms is beyond the exact grants.
    tree["/vms"] = dict(tree["/vms/9099"])
    perms.write_text(json.dumps(tree))
    r = subprocess.run(cli + ["--template"], capture_output=True, text=True)
    assert r.returncode == 1 and "extra on /vms: " in r.stderr
    # What the last run's --replace leaves: nothing on /vms/9099.
    del tree["/vms"], tree["/vms/9099"]
    perms.write_text(json.dumps(tree))
    r = subprocess.run(cli + ["--template"], capture_output=True, text=True)
    assert r.returncode == 1 and "missing on /vms/9099" in r.stderr


def test_lab_template_runs_the_replace_test_after_its_own_and_puts_right_what_it_left():
    wf = load("lab-template.yml")
    assert wf[True]["workflow_call"]["inputs"]["replace-test"] == {
        "description": wf[True]["workflow_call"]["inputs"]["replace-test"]["description"], "type": "boolean", "default": False}
    lab = load("lab.yml")
    assert lab[True]["workflow_dispatch"]["inputs"]["replace-test"]["default"] is False
    assert lab["jobs"]["template"]["with"]["replace-test"] == "${{ inputs.replace-test }}"
    steps = wf["jobs"]["template"]["steps"]
    runs = [s.get("run", "") for s in steps]
    i_delete = next(i for i, s in enumerate(steps) if s.get("name") == "Delete a template that failed its test")
    i_replace = runs.index("hack/lab/template.sh replace")
    i_cleanup = runs.index("hack/lab/template.sh replace-cleanup")
    # After the failure-only delete, so a failed --replace test never deletes the template that passed.
    assert i_delete < i_replace < i_cleanup == len(steps) - 1
    assert "if" not in steps[i_replace] and "continue-on-error" not in steps[i_replace]
    assert steps[i_cleanup]["if"] == "always() && steps.replace.outcome != 'skipped'" and steps[i_replace]["id"] == "replace"
    env = steps[i_replace]["env"]
    publish = next(s for s in steps if s.get("id") == "publish")
    assert publish["env"]["TEMPLATE_PAYLOAD"] == env["TEMPLATE_PAYLOAD"] == steps[i_cleanup]["env"]["TEMPLATE_PAYLOAD"] \
        == "${{ runner.temp }}/template-payload"
    assert env["REPLACE_TEST"] == "${{ inputs.replace-test && '1' || '' }}"
    # The replace token reaches the step only with replace-test; its own check runs only then.
    assert env["TEMPLATE_REPLACE_TOKEN_SECRET"] == "${{ inputs.replace-test && secrets.TEMPLATE_REPLACE_TOKEN_SECRET || '' }}"
    check = next(s for s in steps if s.get("name") == "The replace token is set (replace-test)")
    assert check["if"] == "inputs.replace-test"
    assert check["run"] == "hack/lab/check-credentials.sh TEMPLATE_REPLACE_TOKEN_ID TEMPLATE_REPLACE_TOKEN_SECRET"
    job = wf["jobs"]["template"]
    assert not any(k.startswith("TEMPLATE_") for k in job["env"])
    for s in steps:
        if any(k.startswith("TEMPLATE_EXACT") or k.startswith("TEMPLATE_REPLACE") for k in s.get("env", {})):
            assert s.get("name") in ("Every credential this job uses is set", "The replace token is set (replace-test)") \
                or s.get("id") == "replace", s.get("name")


FIXTURE_NOTE = "the --replace test's fixture (hack/lab/template.sh replace, #291), marked as another node disk's"


def _replace_test(tmp_path, cmd="replace_test", **env):
    """template.sh's replace test with a fake Proxmox (VM 9099's state in a file: absent, fixture,
    made, half or other), a fake dciab that answers as dciab templates does for each token, and
    the real token_exact.py."""
    import json
    tmp_path.mkdir(parents=True, exist_ok=True)
    work = tmp_path / "root"
    (work / "hack" / "lab").mkdir(parents=True)
    (work / "hack" / "lab" / "token_exact.py").symlink_to(ROOT / "hack" / "lab" / "token_exact.py")
    (work / "lib").symlink_to(ROOT / "lib")
    states = tmp_path / "states"
    states.mkdir()
    state = states / "9099"
    state.write_text(env.pop("START", "absent"))
    (states / "9098").write_text(env.pop("START2", "fixture"))
    (tmp_path / "digest").write_text("1")
    payload = tmp_path / "payload"
    (payload / "nodes").mkdir(parents=True)
    sha = "ab" * 32
    (payload / "nodes" / "nodes.yaml").write_text(yaml.safe_dump({"disks": [{"sha256": sha}]}))
    px = dict(PX, templateID=9099)
    tree = {g.path: {p: int(g.propagate) for p in g.privileges} for g in _token_exact().template_grants(px)}
    if env.pop("NO_VM_ACL", ""):
        del tree["/vms/9099"]
    (tmp_path / "tree.json").write_text(json.dumps(tree))
    (work / "dciab").write_text(r"""#!/bin/bash
cfg="$2"; replace=""; [[ " $* " == *" --replace "* ]] && replace=1
id="$(sed -n 's/.*templateID: //p' "$cfg")"; sf="$STATES/$id"; st="$(cat "$sf")"
tok="$(sed -n 's/.*tokenID: //p' "$cfg" | tail -1)"
echo "DCIAB $tok $id${replace:+ --replace}" >> "$LOG"
if [[ -z "$replace" ]]; then
  case "$st" in absent) echo "${PUBLISH_AS:-made}" > "$sf"; echo "template $id on pve: published";;
                *) echo "dciab templates: VM $id is a template of another DCiaB node disk. Nothing was changed." >&2; exit 1;; esac
  exit 0
fi
if [[ "$tok" == *exact && -z "${EXACT_REPLACES:-}" ]]; then
  echo "dciab templates: VM $id (x) on pve is a template of another DCiaB node disk, and would be deleted, but this login couldn't create the new template there afterwards: it holds ... Nothing was changed." >&2; exit 1
fi
[[ -z "${REPLACE_FAILS:-}" ]] || { echo half > "$sf"; echo "dciab templates: converting failed" >&2; exit 1; }
echo "  --replace: deleting VM $id (x) on pve (a template of another DCiaB node disk)"
echo made > "$sf"; echo $(( $(cat "$DIGEST") + 1 )) > "$DIGEST"
echo "template $id on pve: published"
""")
    (work / "dciab").chmod(0o755)
    fakes = r"""set -euo pipefail
. hack/lab/pve.sh
PVE_NODE=pve; Q=/nodes/pve/qemu
sudo() { if [[ "$1" == --preserve-env=* ]]; then shift; fi; "$@"; }
ssh-keygen() { : > "${*: -1}"; : > "${*: -1}.pub"; }
task() { :; }
pve_init() { :; }
lab_site_config() { printf 'spec:\n  platform:\n    proxmox:\n      storage: pool0\n      bridge: vmbr0\n      templateID: %s\n      templateImport:\n        credentials:\n          tokenID: %s\n' "$2" "$PVE_TOKEN_ID"; }
pve() {
  local st d id; d="$(cat "$DIGEST")"
  id="$(sed -n 's|^/nodes/pve/qemu/\([0-9]*\).*|\1|p' <<<"$2")"
  [[ -z "$id" ]] || st="$(cat "$STATES/$id")"
  case "$1 $2" in
    "GET /access/permissions") cat "$TREE";;
    "GET /nodes/pve/qemu") [[ -z "${LIST_FAILS:-}" ]] || return 22
      printf '[{"vmid":100}'; for f in "$STATES"/*; do [[ "$(cat "$f")" == absent ]] || printf ',{"vmid":%s}' "${f##*/}"; done; echo ']';;
    "GET $Q/$id/config")
      [[ "${CONFIG_FAILS:-}" != "$id" ]] || return 22
      case "$st" in
        absent) return 22;;
        fixture) printf '{"template":1,"name":"dciab-replace-fixture","digest":"d%s","description":"DCiaB node template (dciab templates). Do not edit.\\nsha256: 000\\nfrom: %s"}\n' "$d" "$NOTE";;
        made) printf '{"template":1,"name":"dciab-node-abab","digest":"d%s","description":"DCiaB node template (dciab templates). Do not edit.\\nsha256: %s\\n"}\n' "$d" "$SHA";;
        half) printf '{"template":0,"name":"dciab-node-abab","digest":"d%s","description":"DCiaB node template (dciab templates). Do not edit.\\nsha256: %s\\n"}\n' "$d" "$SHA";;
        other) echo '{"template":0,"name":"someones-vm","description":"mine"}';;
      esac;;
    "PUT $Q/$id/config") echo fixture > "$STATES/$id"; echo $(( d + 1 )) > "$DIGEST"; echo "MARKED $id" >> "$LOG";;
    "DELETE $Q/$id?purge=1&destroy-unreferenced-disks=1") [[ "${DELETE_FAILS:-}" != "$id" ]] || return 22; echo absent > "$STATES/$id"; echo "DELETED $id" >> "$LOG"; echo UPID;;
    *) echo "unexpected pve $*" >&2; return 1;;
  esac
}
""" + f'HERE="{work}/hack/lab"\n' + _functions("payload_sha", "replace_test", "replace_with_replace_token", "regrant_line",
                                              "replace_vm_state", "make_fixture", "run_templates", "template_holds") \
        + _functions_in("template.sh", "replace_finish") \
        + "exact_token_tree() (\n" + (ROOT / "hack/lab/template.sh").read_text().split("\nexact_token_tree() (\n", 1)[1].split("\n)\n", 1)[0] + "\n)\n" \
        + f'FIXTURE_NAME=dciab-replace-fixture\nFIXTURE_NOTE="{FIXTURE_NOTE}"\nREPLACE_WORK=""\n{cmd}\n'
    log = tmp_path / "log"
    log.touch()
    base = {"STATES": str(states), "LAB_NETWORK": LAB_NETWORK, "DIGEST": str(tmp_path / "digest"), "TREE": str(tmp_path / "tree.json"), "SHA": sha,
            "NOTE": FIXTURE_NOTE, "LOG": str(log), "TEMPLATE_PAYLOAD": str(payload), "PVE_TOKEN_ID": "pub@pve!ci",
            "TEMPLATE_EXACT_TOKEN_ID": "dciab-template@pve!exact", "TEMPLATE_EXACT_TOKEN_SECRET": "e"}
    if env.get("REPLACE_TEST"):
        base.update(TEMPLATE_REPLACE_TOKEN_ID="dciab-template@pve!replace", TEMPLATE_REPLACE_TOKEN_SECRET="r")
    r = _run_lab(fakes, **{**base, **env})
    return r, log.read_text().splitlines(), state.read_text().strip()


def test_replace_test_routine_runs_keep_the_fixture_and_its_acl(tmp_path):
    # First run: nothing there, so the exact token publishes it, and it becomes the fixture.
    r, log, state = _replace_test(tmp_path / "first")
    assert r.returncode == 0, r.stdout + r.stderr
    assert log == ["DCIAB dciab-template@pve!exact 9099", "MARKED 9099",
                   "DCIAB dciab-template@pve!exact 9099 --replace"], log
    assert state == "fixture" and "the exact token stopped before deleting" in r.stdout
    assert "replace-test is off" in r.stdout
    # Later runs: the fixture is there; nothing is published, marked or deleted.
    r, log, state = _replace_test(tmp_path / "later", START="fixture")
    assert r.returncode == 0, r.stdout + r.stderr
    assert log == ["DCIAB dciab-template@pve!exact 9099 --replace"] and state == "fixture", log
    assert not any("DELETED" in line for line in log)


def test_replace_test_replaces_its_own_fixture_and_never_the_exact_tokens(tmp_path):
    # The replace token works at vmid.templateReplaceTest (9098): 9099, whose ACL the exact token
    # needs, is never deleted or changed, so there is nothing to re-grant afterwards.
    r, log, state = _replace_test(tmp_path, START="fixture", REPLACE_TEST="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert log == ["DCIAB dciab-template@pve!exact 9099 --replace", "DCIAB dciab-template@pve!replace 9098 --replace",
                   "MARKED 9098"], log
    assert state == "fixture" and (tmp_path / "states" / "9098").read_text().strip() == "fixture"
    assert "VM 9098 is a new template holding sha256" in r.stdout
    assert "pveum" not in r.stdout + r.stderr and "::warning::" not in r.stdout
    # No fixture at 9098 yet: the replace token publishes one there first, then replaces it.
    r, log, _ = _replace_test(tmp_path / "first", START="fixture", START2="absent", REPLACE_TEST="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert log == ["DCIAB dciab-template@pve!exact 9099 --replace", "DCIAB dciab-template@pve!replace 9098",
                   "MARKED 9098", "DCIAB dciab-template@pve!replace 9098 --replace", "MARKED 9098"], log
    # Something else at 9098 stops it, untouched.
    r, log, _ = _replace_test(tmp_path / "other", START="fixture", START2="other", REPLACE_TEST="1")
    assert r.returncode == 1 and "VM 9098 is someones-vm (template 0), not the --replace test's fixture" in r.stderr
    assert not any(line.startswith(("DELETED", "MARKED")) for line in log), log
    # Without its credentials it doesn't start.
    r, _, _ = _replace_test(tmp_path / "nocreds", START="fixture", REPLACE_TEST="1", TEMPLATE_REPLACE_TOKEN_ID="")
    assert r.returncode != 0


@pytest.mark.parametrize("env,why,end", [
    ({"START": "fixture", "NO_VM_ACL": "1"}, "pveum acl modify /vms/9099 --users dciab-template@pve --tokens "
     "'dciab-template@pve!exact,dciab-template@pve!replace' --roles DCiaBTemplateVM --propagate 0", "fixture"),
    ({"START": "fixture", "EXACT_REPLACES": "1"}, "--replace with the exact token succeeded", "made"),
    ({"START": "other"}, "VM 9099 is someones-vm (template 0), not the --replace test's fixture", "other"),
    ({"START": "half"}, "VM 9099 is half, not the --replace test's fixture", "half"),
    ({"START": "fixture", "LIST_FAILS": "1"}, "can't tell what VM 9099 is", "fixture"),
])
def test_replace_test_fails_saying_why_and_touches_only_its_own(tmp_path, env, why, end):
    r, log, state = _replace_test(tmp_path, **env)
    assert r.returncode == 1 and why in r.stderr, r.stdout + r.stderr
    if end == "made":
        assert state == "fixture" and "MARKED 9099" in log           # made from this payload: back to the fixture
    else:
        assert state == end and "DELETED 9099" not in log and "MARKED 9099" not in log, log


def test_a_failed_replace_leaves_the_exact_tokens_fixture_alone(tmp_path):
    r, log, state = _replace_test(tmp_path, START="fixture", REPLACE_TEST="1", REPLACE_FAILS="1")
    assert r.returncode == 1 and "--replace with the replace token failed" in r.stderr
    assert state == "fixture" and "DELETED 9098" in log and "DELETED 9099" not in log, log   # half-made at 9098: deleted
    assert "pveum" not in r.stdout                                    # the replace token's grant is on /vms


def test_routine_runs_never_touch_the_replace_tokens_fixture(tmp_path):
    for start2 in ("other", "half", "made", "absent"):
        r, log, _ = _replace_test(tmp_path / start2, START="fixture", START2=start2)
        assert r.returncode == 0, (start2, r.stdout + r.stderr)
        assert not any("9098" in line and line.startswith("DCIAB") for line in log), log
        if start2 == "other":
            assert log == ["DCIAB dciab-template@pve!exact 9099 --replace"]
            assert "::warning::VM 9098 is someones-vm (template 0), not the --replace test's: left alone" in r.stdout


def test_step5_puts_right_what_its_first_publish_left(tmp_path):
    # The replace token's first publish at an empty 9098 stops part-way: the trap deletes it, with
    # nothing to re-grant (that token's grant is on /vms).
    r, log, state = _replace_test(tmp_path, START="fixture", START2="absent", REPLACE_TEST="1", PUBLISH_AS="half")
    assert r.returncode == 1 and "isn't a template holding this disk" in r.stderr, r.stdout + r.stderr
    assert "DELETED 9098" in log and "DELETED 9099" not in log and "pveum" not in r.stdout, log
    assert state == "fixture"
    # A template already made there from this payload (a stopped run) becomes the fixture first.
    r, log, _ = _replace_test(tmp_path / "made", START="fixture", START2="made", REPLACE_TEST="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert log == ["DCIAB dciab-template@pve!exact 9099 --replace", "MARKED 9098",
                   "DCIAB dciab-template@pve!replace 9098 --replace", "MARKED 9098"], log


def test_replace_cleanup_handles_both_fixtures_and_goes_on_past_a_failure(tmp_path):
    r, log, state = _replace_test(tmp_path / "both", cmd="replace_finish", START="half", START2="half")
    assert r.returncode == 0 and log == ["DELETED 9099", "DELETED 9098"], log
    assert r.stdout.count("pveum acl modify") == 1 and "/vms/9099" in r.stdout
    # 9099 can't be read: 9098 is still put right, and the cleanup fails.
    r, log, _ = _replace_test(tmp_path / "fail", cmd="replace_finish", START="half", START2="made", CONFIG_FAILS="9099")
    assert r.returncode == 1 and "can't tell what VM 9099 is" in r.stderr and log == ["MARKED 9098"], (log, r.stderr)
    # Deleting 9099 fails: 9098 is still deleted, and the cleanup fails.
    r, log, _ = _replace_test(tmp_path / "delfail", cmd="replace_finish", START="half", START2="half", DELETE_FAILS="9099")
    assert r.returncode == 1 and log == ["DELETED 9098"], (log, r.stderr)


def test_replace_cleanup_puts_right_only_what_the_test_made(tmp_path):
    for start, end, line in [("made", "fixture", "MARKED 9099"), ("half", "absent", "DELETED 9099"),
                             ("fixture", "fixture", None), ("absent", "absent", None), ("other", "other", None)]:
        r, log, state = _replace_test(tmp_path / start, cmd="replace_finish", START=start)
        assert r.returncode == 0 and state == end, (start, r.stdout, r.stderr)
        assert (line in log) if line else log == [], (start, log)
        if start == "other":
            assert "::warning::VM 9099 is someones-vm (template 0), not the --replace test's: left alone" in r.stdout
        if start == "half":
            assert "pveum acl modify /vms/9099" in r.stdout         # the exact token's grant went with it
    # The same at the replace token's fixture, with nothing to re-grant.
    r, log, state2 = _replace_test(tmp_path / "half2", cmd="replace_finish", START="fixture", START2="half")
    assert r.returncode == 0 and log == ["DELETED 9098"] and "pveum" not in r.stdout, (log, r.stdout)
    r, log, _ = _replace_test(tmp_path / "made2", cmd="replace_finish", START="fixture", START2="made")
    assert r.returncode == 0 and log == ["MARKED 9098"], log
    # A VM list that can't be read fails the cleanup, never reads as "nothing there".
    r, log, _ = _replace_test(tmp_path / "fails", cmd="replace_finish", START="half", LIST_FAILS="1")
    assert r.returncode == 1 and "can't tell what VM 9099 is" in r.stderr and log == []


# --- #247: the bootstrap appliance on a Secure Boot VM ------------------------------------------

def _appliance_site(tmp_path, *extra):
    key = tmp_path / "admin-key.pub"
    key.write_text(ADMIN_KEY + "\n")
    args = [sys.executable, str(ROOT / "hack/lab/site_config.py"), "appliance", "--address", "198.51.100.210",
            "--interface", "02:dc:1a:00:00:01", "--admin-key", ADMIN_KEY, *extra]
    return subprocess.run(args, capture_output=True, text=True, cwd=ROOT, env={"PATH": "/usr/bin:/bin", "LAB_NETWORK": LAB_NETWORK})


def test_the_appliance_site_config_runs_the_full_pod_and_validates(tmp_path):
    r = _appliance_site(tmp_path, "--recipient", AGE[0], "--recipient", AGE[1], "--work-disk-serial", "dciab-work")
    assert r.returncode == 0, r.stderr
    c = yaml.safe_load(r.stdout)
    s, n = c["spec"], yaml.safe_load(Path(LAB_NETWORK).read_text())
    assert s["bootstrap"]["interface"] == "02:dc:1a:00:00:01" and s["bootstrap"]["address"] == "198.51.100.210"
    assert s["bootstrap"]["workDisk"] == {"disk": {"serialNumber": "dciab-work"}}
    assert s["bootstrap"]["recipients"] == AGE and s["pki"]["mode"] == "generate-root"
    assert s["network"]["dnsServiceIPs"] == n["site"]["dnsServiceIPs"] and s["network"]["domain"] == n["site"]["domain"]
    # The full pod: spec.hypervisors, NTP served from the local clock; never DHCP on the lab network.
    assert s["time"] == {"servedBy": "dciab", "upstream": [], "serveLocalClock": True}
    assert "dhcp" not in s and "ipam" not in s
    hosts = s["hypervisors"]["hosts"]
    assert len(hosts) == 1 and "192.0.2." in hosts[0]["bmc"]["address"]   # TEST-NET-1: never contacted
    assert s["platform"]["proxmox"]["url"] == f"https://{hosts[0]['name']}.{n['site']['domain']}:8006"
    site = tmp_path / "site"
    (site / "secrets" / "bmc").mkdir(parents=True)
    (site / "dciab.yaml").write_text(r.stdout)
    (site / "secrets" / "bmc" / "pve01").write_text("placeholder\n")
    (site / "secrets" / "bmc" / "pve01").chmod(0o600)
    v = subprocess.run([str(ROOT / "dciab"), "validate", str(site / "dciab.yaml")], capture_output=True, text=True, cwd=ROOT)
    assert v.returncode == 0, v.stdout + v.stderr


def test_the_appliance_site_config_refuses_what_it_cant_use(tmp_path):
    r = _appliance_site(tmp_path, "--work-disk-serial", "dciab-work")
    assert r.returncode != 0 and "appliance needs at least one --recipient" in r.stderr
    r = _appliance_site(tmp_path, "--recipient", AGE[0])
    assert r.returncode != 0 and "--work-disk-serial" in r.stderr


def test_free_node_address_avoids_every_claimed_field():
    spec = importlib.util.spec_from_file_location("site_config", ROOT / "hack" / "lab" / "site_config.py")
    sc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sc)
    s = {"network": {"nodes": {"cidr": "10.0.0.0/29", "gateway": "10.0.0.1"}, "dnsServiceIPs": ["10.0.0.6"]},
         "bootstrap": {"address": "10.0.0.5"}, "clusters": {"mgmt": {"apiVIP": "10.0.0.2", "nodeIPRange": "10.0.0.3-10.0.0.4"}}}
    with pytest.raises(SystemExit):
        sc.free_node_address(s)
    s["network"]["dnsServiceIPs"] = []
    assert sc.free_node_address(s) == "10.0.0.6"


def test_appliance_workflow_steps_and_cleanup():
    wf = load("lab-appliance-boot.yml")
    job = wf["jobs"]["appliance"]
    steps = job["steps"]
    runs = [s.get("run", "") for s in steps]
    order = ["sudo images/bootstrap-bootc/build.sh", "hack/lab/appliance.sh archive", "hack/lab/appliance.sh site",
             "hack/lab/appliance.sh stick", "hack/lab/appliance.sh vars", "hack/lab/appliance.sh up",
             "hack/lab/appliance.sh checks", "hack/lab/appliance.sh reboot", "hack/lab/appliance.sh unplug",
             "hack/lab/appliance.sh report"]
    assert [r for r in runs if r in order] == order
    # The installer ISO, not just the image (lab-appliance.yml builds --image-only).
    assert "--image-only" not in "\n".join(runs)
    # The checks run after a failed check, but never when the VM wasn't made.
    for r in ("checks", "reboot", "unplug"):
        s = next(s for s in steps if s.get("run") == f"hack/lab/appliance.sh {r}")
        assert s["if"] == "${{ !cancelled() && steps.up.outcome != 'skipped' }}"
    upload = next(s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact@"))
    assert upload["if"] == "always()" and upload["with"]["path"].endswith("/dciab-appliance/report.json")
    assert steps.index(upload) < len(steps) - 1
    assert steps[-1]["name"] == "Clean up" and steps[-1]["if"] == "always()"
    assert steps[-1]["run"] == "hack/lab/appliance.sh down"
    assert job["permissions"] == {"contents": "read"}
    # The appliance token is the only Proxmox credential, and only the steps that call the API
    # get it: lab-pve (as inputs), the credential check, up, reboot, unplug and Clean up.
    lab_pve = next(s for s in steps if s.get("uses") == "./.github/actions/lab-pve")
    assert lab_pve["with"]["token-id"] == "${{ secrets.APPLIANCE_TOKEN_ID }}"
    assert not any(k.startswith(("CAPMOX_", "JANITOR_", "PVE_TOKEN", "APPLIANCE_")) for k in job["env"])
    with_token = {s.get("run", "").split()[-1] for s in steps if "APPLIANCE_TOKEN_SECRET" in s.get("env", {})}
    assert with_token == {"APPLIANCE_TOKEN_SECRET", "up", "reboot", "unplug", "down"}, with_token


def test_appliance_script_pins_its_tools_and_names_what_it_makes():
    text = (ROOT / "hack/lab/appliance.sh").read_text()
    lock = yaml.safe_load((ROOT / "bundle.lock").read_text())["labTools"]
    assert re.fullmatch(r"docker\.io/rockylinux/rockylinux:10@sha256:[0-9a-f]{64}", lock["usbBuilder"])
    assert re.fullmatch(r"[0-9a-f]{64}", lock["pveOvmf"]["sha256"]) and lock["pveOvmf"]["url"].startswith("https://")
    assert lock["pveOvmf"]["version"] in lock["pveOvmf"]["url"]
    reqs = (ROOT / lock["requirements"]).read_text()
    block = re.search(r"^virt-firmware==(\S+) \\\n((?:\s+--hash=sha256:[0-9a-f]{64}(?: \\)?\n)+)", reqs, re.M)
    assert block and block.group(1) == lock["virtFirmware"]["version"]
    assert f"sha256:{lock['virtFirmware']['sha256']}" in block.group(2)
    for pkg in re.findall(r"^([A-Za-z0-9_.-]+)==", reqs, re.M):
        assert re.search(rf"^{re.escape(pkg)}==\S+.*\\\n\s+--hash=sha256:", reqs, re.M), pkg
    assert "--require-hashes --only-binary :all:" in text and "sha256sum -c" in text
    # The stick is built in the pinned container (the runner image has no parted), never by hand.
    assert "lock labTools/usbBuilder" in text and "images/usb/build.sh --size" in text
    # Secure Boot: method a of handoff 0015, through the API only.
    assert "--add-db" in text and "pre-enrolled-keys=0,import-from=" in text and "cpu=x86-64-v3" in text
    assert "/sendkey" in text and "pool=$POOL" in text and "scsihw=virtio-scsi-single" in text
    # One prefix for the VM and the uploads, which sweep and down look for.
    assert "PREFIX=dciab-appliance-ci" in text and 'pve_vms_named "$PREFIX-"' in text
    assert 'name=$PREFIX-$VMID"' in text and '"$PREFIX-vars.raw"' in text and '"$PREFIX-stick.qcow2"' in text
    assert "lab_get testVM.ip" in text
    # No VM.Audit on /vms: the free VMID comes from /cluster/nextid, not /cluster/resources.
    assert "/cluster/nextid?vmid=" in text and "pve_free_vmid" not in re.sub(r"#.*", "", text)
    assert "/pools?poolid=" in text and 'GET "/pools/' not in text
    # The USB build container is named per run, and down removes it and any loop device left.
    assert '--name "$(stick_container)"' in text and 'podman rm -f "$(stick_container)"' in text
    assert "losetup -l -n -O NAME,BACK-FILE" in text
    # The admin key and the age identities never leave LAB_DIR; down removes them.
    assert 'LAB_DIR="${LAB_DIR:-${RUNNER_TEMP:-$HOME}/dciab-appliance}"' in text


def _appliance_function(name):
    text = (ROOT / "hack/lab/appliance.sh").read_text()
    start = text.index(f"\n{name}() {{")
    return text[start:text.index("\n}\n", start)]


def test_appliance_storage_move_always_undoes_and_checks_the_undo():
    text = (ROOT / "hack/lab/appliance.sh").read_text()   # the undo's own } would end checks() early
    move = text[text.index("check storage-move-165"):text.index("# dciab media for real")]
    assert "trap undo EXIT" in move and move.index("trap undo EXIT") < move.index("dciab media")
    undo = move[move.index("undo() {"):move.index("trap undo EXIT")]
    for step in ("rm -f \"$dropin\"", "semanage fcontext -d", "umount", "GraphRoot"):
        assert step in undo, step
    # The undo checks itself, rather than hiding a failure.
    assert "semanage fcontext -l -C" in undo and "(( ok )) || exit 1" in undo
    assert "|| true" not in undo.replace("ausearch", "")


def test_appliance_setup_journal_checks_read_the_whole_journal():
    """validate's report follows setup's copy line; a tail of the journal missed it (lab run
    48439384719: site-copied-again and setup-used-the-copy)."""
    for step, needle in (("reboot_vm", "copied dciab.yaml and secrets/"),
                         ("unplug", "using the copy in /var/lib/dciab/site")):
        body = _appliance_function(step)
        part = body[:body.index(needle)]
        part = part[part.rindex("journalctl"):]
        assert "tail" not in part, step


def test_appliance_storage_move_loop_is_sized_from_the_archive():
    """dciab media needs room for the archive, the Day 0 images it preloads and its margin."""
    text = (ROOT / "hack/lab/appliance.sh").read_text()
    move = text[text.index("check storage-move-165"):text.index("# dciab media for real")]
    assert "size=$(( 2 * arch + (6 << 30) ))" in move


def test_appliance_seed_checks_show_seeds_message():
    """Under set -e, out="$(seed ...)" exits on a failure before echoing it: seed-pki failed with
    no output in lab run 48439384719."""
    text = (ROOT / "hack/lab/appliance.sh").read_text()
    for name in ("seed-pki", "seed-pki-unchanged"):
        start = text.index(f"check {name} on")
        block = text[start:text.index("\nEOF\n", start)]
        assert "set -euo pipefail" in block
        assert 'out="$(sudo "$1" seed "$2" --until pki 2>&1)" || rc=$?; echo "$out"' in block, name
    assert "sudo test -s /var/lib/dciab/work/state/pki/ca.key.age" in _appliance_function("ca_key_opens")


def test_appliance_checks_setup_left_the_network_alone():
    """#81: an unchanged config doesn't re-activate the node connection after a reboot."""
    body = _appliance_function("network_left_alone")
    assert "unchanged, connection dciab-node left up" in body and "dciab-node-new" in body
    for step in ("reboot_vm", "unplug"):
        assert " network_left_alone" in _appliance_function(step), step


def test_appliance_post_boot_checks_wait_for_readiness():
    sc = _appliance_function("services_checks")
    assert "READY_SECONDS" in sc and "grep -qw failed" in sc and "deadline" in sc
    assert "time.monotonic() - start > ready" in sc
    for step in ("reboot_vm", "unplug"):
        assert "services_checks " in _appliance_function(step), step


def test_appliance_never_passes_on_a_missing_reading():
    text = (ROOT / "hack/lab/appliance.sh").read_text()
    assert 'before="$(boot_id)" || {' in _appliance_function("api_reboot")
    link = _appliance_function("site_link_moved")
    assert '[[ -s "$before" && -s "$after" ]] ||' in link
    assert "check state-recorded-before state_record before" in text
    assert "check state-recorded-after state_record after" in text
    # The copy's executables (#442) is a check that must pass: no modes are put back.
    assert "check media-copy-executables" in text and "chmod 0755" not in text


def test_appliance_runs_the_services_teardown():
    unplug = _appliance_function("unplug")
    down = unplug[unplug.index("check services-down"):]
    assert "services \"$site\" --down" in down and "still open" in down and "units left" in down


def _run_appliance_functions(tmp_path, names, stubs, call):
    """Runs functions of appliance.sh with stubs in place, as check would (errexit off)."""
    body = "\n".join(_appliance_function(n) + "\n}" for n in names)
    script = f'. hack/lab/pve.sh\nLAB_DIR="{tmp_path}"\n{stubs}\n{body}\n{call}\n'
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, cwd=ROOT,
                          env={"PATH": "/usr/bin:/bin"})


def test_appliance_state_record_fails_on_a_failed_read(tmp_path):
    ok_on = "on() { cat >/dev/null; echo 'ca: sha256 Fingerprint=AB'; echo 'x  /s/pki/ca.crt'; }"
    link = "vm_ssh() { echo /var/lib/dciab/site.v2; }"
    r = _run_appliance_functions(tmp_path, ["state_record"], ok_on + "\n" + link, "state_record before")
    assert r.returncode == 0 and (tmp_path / "state-before.txt").exists(), r.stdout + r.stderr
    # The appliance's script fails: no record, and the step says so.
    r = _run_appliance_functions(tmp_path, ["state_record"], "on() { cat >/dev/null; echo partial; return 1; }\n" + link,
                                 "state_record after")
    assert r.returncode == 1 and "can't read the state" in r.stdout and not (tmp_path / "state-after.txt").exists()
    # The site link can't be read.
    r = _run_appliance_functions(tmp_path, ["state_record"], ok_on + "\nvm_ssh() { return 255; }", "state_record seed")
    assert r.returncode == 1 and "can't read the site link" in r.stdout
    # Comparisons need both records.
    r = _run_appliance_functions(tmp_path, ["same_state"], "", "same_state before after")
    assert r.returncode == 1 and "wasn't recorded" in r.stdout


def test_appliance_free_vmid_tells_taken_from_refused(tmp_path):
    taken = """nextid() { if [[ $1 == 9100 ]]; then printf '{"errors":{"vmid":"VM 9100 already exists"},"data":null}\\n400'; \
else printf '{"data":"%s"}\\n200' "$1"; fi; }"""
    r = _run_appliance_functions(tmp_path, ["free_vmid"], taken, "free_vmid 9100 9101")
    assert r.returncode == 0 and r.stdout.strip() == "9101", r.stdout + r.stderr
    # pve-manager 9.2.31 and later word it "guest ID N is already in use".
    r = _run_appliance_functions(tmp_path, ["free_vmid"], taken.replace("VM 9100 already exists",
                                 "guest ID 9100 is already in use"), "free_vmid 9100 9101")
    assert r.returncode == 0 and r.stdout.strip() == "9101", r.stdout + r.stderr
    refused = """nextid() { printf '{"data":null}\\n403'; }"""
    r = _run_appliance_functions(tmp_path, ["free_vmid"], refused, "free_vmid 9100 9101")
    assert r.returncode == 1 and "HTTP 403" in r.stderr


def test_appliance_units_wait_keeps_polling_until_failed(tmp_path):
    text = (ROOT / "hack/lab/appliance.sh").read_text()
    wait = text[text.index('check "$tag-units" on "$ready" <<\'EOF\'\n') :].split("\n", 1)[1].split("\nEOF\n", 1)[0]
    def run(states, deadline):
        stub = tmp_path / "systemctl"
        stub.write_text("#!/bin/bash\n[[ $1 == is-active ]] && { printf '%s\\n' " + states + "; exit 3; }\necho status\n")
        stub.chmod(0o755)
        return subprocess.run(["bash", "-c", wait, "bash", str(deadline)], capture_output=True, text=True,
                              env={"PATH": f"{tmp_path}:/usr/bin:/bin"}, timeout=30)
    assert run("active active", 5).returncode == 0
    for queued in ("inactive active", "activating inactive"):
        r = run(queued, 6)
        assert r.returncode == 1 and "after waiting" in r.stdout   # only at the deadline
    import time
    t0 = time.monotonic()
    assert run("failed active", 20).returncode == 1 and time.monotonic() - t0 < 5   # failed is final at once


def test_appliance_report_and_probes_dont_pass_falsely():
    """CodeRabbit on #441: a run that stopped before its last phase isn't a pass; the chrony
    image's own entrypoint (chronyd) doesn't run in the storage-move probe; each ISO request is
    bounded so the readiness deadline holds."""
    text = (ROOT / "hack" / "lab" / "appliance.sh").read_text()
    assert 'if not any(c["name"] == "services-down" for c in checks):' in text
    assert '"run-incomplete"' in text
    assert '--pull never --entrypoint /usr/bin/true "$2"' in text
    assert "curl -s --connect-timeout 5 --max-time 10" in text


def test_appliance_down_without_a_token_cleans_the_runner_only():
    """Run 47678460998: the token wasn't set yet, so up never ran; Clean up mustn't fail for want
    of a token it has nothing to do with on Proxmox, while every run with one still sweeps."""
    down = _functions_in("appliance.sh", "down")
    assert down.count('if [[ -z "${APPLIANCE_TOKEN_ID:-}" ]]') == 2
    assert "elif ( api_init && sweep )" in down and "elif ( api_init\n" in down


def test_appliance_tags_its_vm_after_create():
    """Lab run 47898534831: "Permission check failed (/vms/9100, VM.Config.Options)". At create,
    Proxmox VE checks every option on the pool but tags on /vms/<vmid> alone (the VM isn't a
    member yet), so the tag goes on in a second call, once /vms/<vmid> inherits the pool's grant."""
    up = _functions_in("appliance.sh", "up")
    create = up.split('task "$(pve POST "$Q" ', 1)[1].split(')" 1800', 1)[0]
    assert "pool=$POOL" in create and "name=$PREFIX-$VMID" in create and "tags=" not in create
    assert up.index('pve PUT "$Q/$VMID/config" --data-urlencode "tags=dciab-ci"') > up.index('pve POST "$Q" ')


def test_appliance_takes_ventoys_normal_mode():
    """Run 48240426336's screens: Ventoy's normal mode boots Anaconda, so Enter all the way; the
    stop at about 320 MiB was the kickstart's %pre, not Ventoy."""
    fn = _functions_in("appliance.sh", "choose_installer")
    assert "down" not in fn and 'key=${keys[i-1]}' in fn and 'echo "poll $i:' in fn


def test_appliance_ausearch_reads_the_logs_not_the_piped_script():
    """Checks run as a script on stdin; ausearch reads records from a piped stdin, so it swallowed
    the rest of no_denials and its exit status became the check's (lab run 48456633371)."""
    text = (ROOT / "hack/lab/appliance.sh").read_text()
    calls = [line for line in text.splitlines() if re.search(r"\bsudo ausearch\b", line)]
    assert calls
    for line in calls:
        assert "--input-logs" in line and "</dev/null" in line, line
    body = _appliance_function("no_denials")
    assert "<no matches>" in body and "systemctl is-active --quiet auditd" in body
    assert "|| true" not in body.split("journal=")[0]


def test_lab_mgmt_prints_diagnostics_before_clean_up():
    """A failed mgmt run must show where the clusters stood before down deletes them (lab run
    48952003959: ControlPlaneInitialized timed out with nothing to show why)."""
    steps = yaml.safe_load((ROOT / ".github/workflows/lab-mgmt.yml").read_text())["jobs"]["mgmt"]["steps"]
    runs = [s.get("run", "") for s in steps]
    diag = runs.index("hack/lab/mgmt.sh diagnostics")
    assert steps[diag]["if"] == "failure()" and steps[diag]["timeout-minutes"] <= 20
    assert diag < runs.index("hack/lab/mgmt.sh down")
    text = (ROOT / "hack/lab/mgmt.sh").read_text()
    assert "diagnostics) diagnostics ;;" in text
    body = text[text.index("\ndiagnostics() {"):]
    body = body[:body.index("\n}\n")]
    # It can't fail the job or hang it: every cluster call is bounded and tolerated.
    for line in body.splitlines():
        if re.search(r"(^|[\s(])(sk|kubectl) ", line):
            assert "--request-timeout" in line, line
    assert "curl -sk --connect-timeout" in body and "--max-time" in body
    assert 'mktemp -p "$LAB_DIR"' in body and 'rm -f "$tmp"' in body


def _node_diagnostics(tmp_path, rows, agent='{"pid":7}', status='{"exited":1,"out-data":"status: running\\n"}'):
    """node_diagnostics with the cluster, the Proxmox API and SSH stubbed."""
    text = (ROOT / "hack/lab/mgmt.sh").read_text()
    script = text[text.index("NODE_SCRIPT='"):text.index("'\n", text.index("NODE_SCRIPT='") + 13) + 2]
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "ssh").write_text("#!/bin/bash\ncat >/dev/null\necho \"ssh $*\"\necho 'kubeadm join x --token abc.def --certificate-key 123'\necho '[bootstrap-token] Using token: zzz.yyy'\n")
    (stub / "sleep").write_text("#!/bin/bash\necho \"sleep $*\" >&2\n")
    for f in ("ssh", "sleep"):
        (stub / f).chmod(0o755)
    body = f"""set -euo pipefail
LAB_DIR={tmp_path}; STATE={tmp_path}
{script}
lab_get() {{ echo pve1; }}
pve_init() {{ :; }}
sudo() {{ if [[ "$1" == test ]]; then [[ "$3" == *bootstrap.kubeconfig ]]; else "$@"; fi; }}
sk() {{ printf '%s' "$ROWS_JSON"; }}
pve() {{ case "$1" in POST) printf '%s' "$AGENT";; GET) printf '%s' "$STATUS";; esac; }}
{_functions_in("mgmt.sh", "guest_run", "node_ssh", "node_rows", "node_diagnostics")}
node_diagnostics
echo "rc=$?"
"""
    env = {"PATH": f"{stub}:/usr/bin:/bin", "ROWS_JSON": json.dumps({"items": rows}), "AGENT": agent, "STATUS": status}
    return subprocess.run(["bash", "-c", body], env=env, capture_output=True, text=True)


def test_node_diagnostics_asks_each_machine_and_masks_join_secrets(tmp_path):
    old = "2020-01-01T00:00:00Z"
    rows = [{"metadata": {"name": "mgmt-a", "creationTimestamp": old}, "spec": {"virtualMachineID": 9101},
             "status": {"addresses": [{"type": "InternalIP", "address": "10.186.0.11"}]}},
            {"metadata": {"name": "mgmt-b", "creationTimestamp": old}, "spec": {}}]
    r = _node_diagnostics(tmp_path, rows)
    assert r.returncode == 0 and "rc=0" in r.stdout, r.stderr
    assert "== mgmt-a (VM 9101, 10.186.0.11" in r.stdout and "status: running" in r.stdout
    assert "dciab@10.186.0.11 sudo bash -s" in r.stdout
    assert "zzz.yyy" not in r.stdout and "Using token: <masked>" in r.stdout
    assert "abc.def" not in r.stdout and "--token <masked>" in r.stdout and "--certificate-key <masked>" in r.stdout
    assert "== mgmt-b (VM none yet, no address yet" in r.stdout
    assert "sleep" not in r.stderr   # old machines: no wait


def test_node_diagnostics_waits_for_a_young_machine_and_never_fails(tmp_path):
    import datetime
    young = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [{"metadata": {"name": "mgmt-c", "creationTimestamp": young}, "spec": {"virtualMachineID": 9102}}]
    r = _node_diagnostics(tmp_path, rows, agent="QEMU guest agent is not running")
    assert r.returncode == 0 and "rc=0" in r.stdout, r.stderr
    assert "waiting 4" in r.stdout and "sleep 4" in r.stderr
    assert "guest agent on 9102: QEMU guest agent is not running" in r.stdout
    (tmp_path / "none").mkdir()
    assert "MGMT's machines: none to ask" in _node_diagnostics(tmp_path / "none", []).stdout
