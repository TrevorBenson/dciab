"""The emulated bare server workflow (hack/e2e/hypervisors): hosted, pinned, and its scripts
checked. The scenarios themselves run in .github/workflows/hypervisors-emulated.yml."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml
from conftest import shellchecked

ROOT = Path(__file__).resolve().parent.parent
HERE = ROOT / "hack" / "e2e" / "hypervisors"
WF = ROOT / ".github" / "workflows" / "hypervisors-emulated.yml"
LOCK = yaml.safe_load((ROOT / "bundle.lock").read_text())


def test_runs_on_hosted_runners_only():
    wf = yaml.safe_load(WF.read_text())
    assert wf["permissions"] == {"contents": "read"}
    for job in wf["jobs"].values():
        assert job["runs-on"] == "ubuntu-24.04"
        assert "timeout-minutes" in job
    legs = wf["jobs"]["emulated"]["strategy"]["matrix"]["include"]
    assert {leg["mode"] for leg in legs} == {"untagged", "tagged"}


def test_only_pr_runs_share_a_concurrency_group():
    """A PR's newer push cancels its older run; every other run (main, a dispatch) gets its own
    group, so post-merge runs never queue behind or cancel each other. Same rule in ci.yml."""
    for path in (WF, ROOT / ".github" / "workflows" / "ci.yml"):
        conc = yaml.safe_load(path.read_text())["concurrency"]
        assert "github.event_name == 'pull_request' && github.ref || github.run_id" in conc["group"], path
        assert conc["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}", path


def test_each_leg_uploads_its_own_artifact():
    steps = yaml.safe_load(WF.read_text())["jobs"]["emulated"]["steps"]
    names = [s["with"]["name"] for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact")]
    assert names and all("matrix.leg" in n for n in names)


def test_legs_cover_every_scenario_once_with_their_own_install():
    """The untagged mode runs as two parallel legs: together they run every scenario of the full
    untagged list, and each leg that needs an installed host installs it itself."""
    import ast
    wf = yaml.safe_load(WF.read_text())
    legs = {leg["leg"]: leg["mode"] for leg in wf["jobs"]["emulated"]["strategy"]["matrix"]["include"]}
    tree = ast.parse((HERE / "run.py").read_text())
    table, full = {}, {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "SCENARIOS":
            table = {k.value: [e.id for e in v.elts] for k, v in zip(node.value.keys, node.value.values)}
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Subscript):
            full[node.targets[0].slice.value] = [e.id for e in node.value.elts]
    assert set(legs) <= set(table), "a CI leg has no scenario list in run.py"
    for leg, mode in legs.items():
        assert leg == mode or leg.startswith(mode + "-")
    untagged = [s for leg, mode in legs.items() if mode == "untagged" for s in table[leg]]
    assert sorted(set(untagged)) == sorted(set(full["untagged"]))
    # The scenarios run.py marks @needs_installed_host, so a new one is checked without editing this test.
    needs_install = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)
                     and any(isinstance(d, ast.Name) and d.id == "needs_installed_host" for d in n.decorator_list)}
    assert {"rerun", "reinstall", "reboot"} <= needs_install
    for leg, names in table.items():
        if needs_install & set(names):
            assert "first_install" in names and names.index("first_install") < min(
                names.index(n) for n in needs_install & set(names)), leg


def test_sushy_tools_is_pinned_with_its_checksum():
    s = LOCK["hypervisorEmulator"]["sushyTools"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", s["version"])
    assert re.fullmatch(r"[0-9a-f]{64}", s["sha256"])
    setup = (HERE / "setup.sh").read_text()
    assert "hypervisorEmulator/sushyTools/version" in setup and "--require-hashes" in setup


def test_sushy_tools_and_its_dependencies_are_hashed():
    e = LOCK["hypervisorEmulator"]
    text = (ROOT / e["requirements"]).read_text()
    block = re.search(r"^sushy-tools==(\S+) \\\n((?:\s+--hash=sha256:[0-9a-f]{64}(?: \\)?\n)+)", text, re.M)
    assert block and block.group(1) == e["sushyTools"]["version"]
    assert f"sha256:{e['sushyTools']['sha256']}" in block.group(2)
    entries = re.split(r"\n(?=[A-Za-z0-9])", "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#")).strip())
    assert len(entries) > 5 and all("--hash=sha256:" in x for x in entries)
    assert not re.search(r"^libvirt", text, re.M)     # python3-libvirt comes from the distro


def test_path_filters_cover_what_the_emulator_runs():
    wf = yaml.safe_load(WF.read_text())
    on = wf.get("on") or wf.get(True)
    need = {"bundle.lock", "lib/dciab_hypervisors/**", "lib/dciab_validate/**", "lib/dciab_services/**",
            "lib/steps/services.sh", "examples/proxmox-bare.yaml", "schema/**", "dciab", "hack/e2e/hypervisors/**"}
    for event in ("pull_request", "push"):
        assert need <= set(on[event]["paths"]), (event, need - set(on[event]["paths"]))
    assert "cancel-in-progress: ${{ github.event_name == 'pull_request' }}" in WF.read_text()


def test_scripts_are_executable_and_shellchecked_by_ci():
    for name in ("setup.sh", "run.py", "patch_sushy.py"):
        assert os.access(HERE / name, os.X_OK), name
    assert "hack/e2e/hypervisors/setup.sh" in shellchecked()


def test_never_part_of_the_archive():
    sys.path.insert(0, str(ROOT / "build"))
    try:
        import package
    finally:
        sys.path.pop(0)
    assert not any(s.startswith("hack/e2e") for s in package.SOURCES)


def test_the_vm_port_modes_match_the_scenarios():
    setup = (HERE / "setup.sh").read_text()
    # access port: the node VLAN untagged; tagged: the node VLAN tagged, nothing untagged
    assert 'bridge vlan add dev "$tap" vid "$vid" pvid untagged' in setup
    assert 'bridge vlan add dev "$tap" vid "$vid"\n' in setup
    assert "vlan_default_pvid 0" in setup
    assert "<on_reboot>destroy</on_reboot>" in setup


def test_patch_sushy_applies_once(tmp_path):
    driver = tmp_path / "libvirtdriver.py"
    anchor = ("        os_element = os_elements[0]\n\n        if self._is_firmware_autoselection(tree):\n"
              "            self._build_os_element_fw_autoselection(boot_mode, secure,")
    driver.write_text("x = 1\n" + anchor + "\n")
    for _ in range(2):
        r = subprocess.run([sys.executable, str(HERE / "patch_sushy.py"), str(driver)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    assert driver.read_text().count("dciab-emulator: keep the current Secure Boot setting") == 1
    driver.write_text("something else\n")
    assert subprocess.run([sys.executable, str(HERE / "patch_sushy.py"), str(driver)], capture_output=True).returncode == 1


def test_run_writes_a_valid_site(tmp_path):
    """run.py's site config passes dciab validate (offline), in both modes."""
    if subprocess.run(["which", "openssl"], capture_output=True).returncode != 0:
        return
    sys.path.insert(0, str(HERE))
    try:
        import run
    finally:
        sys.path.pop(0)
    crt = tmp_path / "bmc.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=x",
                    "-keyout", "/dev/null", "-out", str(crt)], check=True, capture_output=True)
    (tmp_path / "bin").mkdir()
    keygen = tmp_path / "bin" / "age-keygen"
    keys = {"id1.txt": "age1j5xfcwdps86qjrrxvv8uresmxqessnxskgml6p7x7xw8az4th6mpns0acs",
            "id2.txt": "age1skgjkfxj3tkldtdnkd9cwuhennz9uuvg4q058rte5yhwk2vypq0g0u2207"}
    keygen.write_text("#!/bin/sh\ncase \"$1\" in -y) case \"$2\" in "
                      + " ".join(f"*{k}) echo {v};;" for k, v in keys.items()) + " esac;; *) : > \"$2\";; esac\n")
    keygen.chmod(0o755)
    for mode in ("untagged", "tagged"):
        (tmp_path / "env").write_text(
            f"MODE={mode}\nVM=pve01\nVM_UUID=7f3e9a5c-1d2b-4c6e-9f80-dc1ab0000001\nVM_MAC=52:54:00:dc:1a:01\n"
            "TAP=hv-pve01\nVLAN=110\nBOOT_MAC=b8:ca:3a:00:00:05\nBMC_URL=https://10.30.0.21:8000\nDISK_SERIAL=1234570\n"
            "OVMF_VARS_MS=/usr/share/OVMF/OVMF_VARS_4M.ms.fd\n")
        lab = run.Lab(tmp_path)
        config = lab.write_site(tmp_path / f"site-{mode}", "1234570")
        doc = yaml.safe_load(config.read_text())
        hv = doc["spec"]["hypervisors"]
        assert "dhcp" not in doc["spec"]   # the emulator's network gets no Day 0 DHCP
        assert hv["managementVLAN"] == mode
        assert hv["bootMode"] == ("UEFI" if mode == "untagged" else "UEFISecureBoot")
        assert hv["hosts"][0]["bmc"]["address"].startswith("redfish-virtualmedia+https://10.30.0.21:8000/redfish/v1/Systems/")
        r = subprocess.run([str(ROOT / "dciab"), "validate", str(config)], capture_output=True, text=True,
                           env=dict(os.environ, DCIAB_PVE_TOKEN="x", DCIAB_PVE_CSI_TOKEN="x"))
        assert r.returncode == 0, r.stdout + r.stderr


def test_curl_diagnostics_never_show_the_root_password_and_always_end(monkeypatch, tmp_path):
    """PR #280 review: the ticket request put password=<root password> in curl's arguments, which
    a failed sh() printed, and neither curl call had a time limit."""
    import types
    sys.path.insert(0, str(HERE))
    try:
        import run
    finally:
        sys.path.pop(0)
    secret = "R00t-Pa55-w0rd"
    calls = []

    def fake_run(args, **kw):
        calls.append((list(args), kw))
        if args[0].endswith("age"):
            return types.SimpleNamespace(returncode=0, stdout=secret + "\n", stderr="")
        if behaviour == "timeout":
            raise subprocess.TimeoutExpired(args, kw.get("timeout"))
        if "/access/ticket" in args[-1]:
            return types.SimpleNamespace(returncode=behaviour == "ticket-fails" and 7 or 0,
                                         stdout='{"data": {"ticket": "T", "CSRFPreventionToken": "C"}}', stderr="")
        return types.SimpleNamespace(returncode=0, stdout="HTTP/1.1 400 bad\r\n", stderr="")

    monkeypatch.setattr(run.subprocess, "run", fake_run)
    lab = types.SimpleNamespace(state=tmp_path, vm="pve01", work=tmp_path)
    for behaviour in ("ticket-fails", "timeout", "ok"):
        calls.clear()
        out = run.curl_upload(lab, tmp_path / "disk.qcow2")
        assert secret not in out, behaviour
        assert all(secret not in " ".join(a) for a, _ in calls), behaviour
        for args, kw in calls:
            assert kw.get("timeout"), args
            if args[0] == "curl":
                assert "--max-time" in args
        if behaviour == "ticket-fails":
            assert "curl exit 7" in out
        elif behaviour == "timeout":
            assert "didn't finish within" in out
        else:
            assert "HTTP/1.1 400" in out
            ticket = next(kw for a, kw in calls if "/access/ticket" in a[-1])
            assert ticket["input"] == secret


def _report_script() -> str:
    """The Report step's Python, as the workflow runs it (a heredoc in its run:)."""
    wf = yaml.safe_load(WF.read_text())
    step = next(s for job in wf["jobs"].values() for s in job["steps"] if s.get("name") == "Report")
    body = step["run"].split("<<'PY'", 1)[1].split("\n", 1)[1]
    return body[:body.index("\nPY\n")]


def test_report_escapes_workflow_commands(tmp_path):
    """#249: the workflow-command escape helpers (esc for data, prop for properties such as title)."""
    report = tmp_path / "report.json"
    report.write_text(json.dumps({
        "mode": "uefi", "leg": "a:b,c", "passed": False,
        "scenarios": [{"name": "boot, then: reinstall", "result": "fail", "seconds": 3,
                       "error": "100% done\r\n::warning::injected\nnext"},
                      {"name": "ok", "result": "pass", "seconds": 1}],
        "error": "setup: 50%\nline two",
    }))
    r = subprocess.run([sys.executable, "-c", _report_script(), str(report)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    lines = r.stderr.splitlines()
    # One annotation per failure, each on one line: no newline in the data starts a new command.
    assert lines == [
        "::error title=emulated a%3Ab%2Cc%3A boot%2C then%3A reinstall::100%25 done%0D%0A::warning::injected%0Anext",
        "::error title=emulated a%3Ab%2Cc%3A setup::setup: 50%25%0Aline two",
    ]
    # The summary table is markdown, not a workflow command: one row per scenario, no raw line break.
    assert "| boot, then: reinstall | **FAIL** | 3 | 100% done  ::warning::injected next |" in r.stdout
    assert "| ok | pass | 1 |" in r.stdout
    missing = subprocess.run([sys.executable, "-c", _report_script(), str(tmp_path / "none.json")],
                             capture_output=True, text=True)
    assert missing.returncode == 0 and "no report.json" in missing.stdout
