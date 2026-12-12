"""dciab services holds its lock on fd 9; podman's helpers must not inherit it (lab run
48500493270: SELinux denied pasta_t append on /run/dciab-services.lock after "pasta --version")."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "lib/steps/services.sh"


def test_every_podman_call_closes_the_lock_fd():
    text = SCRIPT.read_text()
    wrapper = text.index('podman() { command podman "$@" 9>&-; }')
    assert wrapper < text.index("exec 9>>/run/dciab-services.lock")
    # Nothing bypasses the wrapper: podman only as a command word the function catches.
    body = text[wrapper + len('podman() { command podman "$@" 9>&-; }'):]
    for bypass in (r"\bcommand\s+podman", r"/podman(?![/\w])", r"\\podman", r"\b(exec|env|xargs|timeout|sudo|nice)\s+podman",
                   r"type -P podman\)"):
        assert not re.search(bypass, body), bypass


def _wrapper():
    lines = SCRIPT.read_text().splitlines()
    return next(line for line in lines if line.startswith("podman() "))


def _fd9(tmp_path, call):
    fake = tmp_path / "bin"
    fake.mkdir(exist_ok=True)
    (fake / "podman").write_text("#!/bin/bash\n[[ -e /proc/self/fd/9 ]] && echo open || echo closed\n")
    (fake / "podman").chmod(0o755)
    script = f'{_wrapper()}\nexec 9>>"$1"\n{call}\n'
    return subprocess.run(["bash", "-c", script, "x", str(tmp_path / "lock")], capture_output=True, text=True,
                          env={"PATH": f"{fake}:/usr/bin:/bin"}, check=True).stdout.strip()


def test_the_scripts_wrapper_closes_fd_9(tmp_path):
    assert _fd9(tmp_path, "command podman") == "open"    # the control: the fake can see fd 9
    assert _fd9(tmp_path, "podman") == "closed"
    assert _fd9(tmp_path, 'x="$(podman)"; echo "$x"') == "closed"


def test_tool_checks_need_the_binary_not_the_wrapper():
    text = SCRIPT.read_text()
    assert 'command -v "$tool"' not in text and "command -v podman" not in text
