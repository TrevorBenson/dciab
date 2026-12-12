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
    # Nothing bypasses the wrapper.
    assert not re.search(r"\bcommand podman\b(?!.*9>&-)", text)
    assert "/usr/bin/podman" not in text


def test_the_wrapper_closes_fd_9_and_tool_checks_need_the_binary(tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "podman").write_text("#!/bin/bash\n[[ -e /proc/self/fd/9 ]] && echo open || echo closed\n")
    (fake / "podman").chmod(0o755)
    script = 'podman() { command podman "$@" 9>&-; }\nexec 9>>"$1"\npodman\n'
    out = subprocess.run(["bash", "-c", script, "x", str(tmp_path / "lock")], capture_output=True, text=True,
                         env={"PATH": f"{fake}:/usr/bin:/bin"}, check=True).stdout
    assert out.strip() == "closed"
    text = SCRIPT.read_text()
    assert 'command -v "$tool"' not in text and "command -v podman" not in text
