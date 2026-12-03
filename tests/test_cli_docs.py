"""docs/CLI.md is rendered from the commands (hack/gen_cli_docs.py), and `dciab help` and each
command's usage name the same options (#271)."""

import argparse
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "hack" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gen = _load("gen_cli_docs")
COMMANDS = gen.STEPS + gen.OTHERS
PYTHON = [c for c in COMMANDS if c.source.startswith("module:")]
SHELL = [c for c in COMMANDS if c.source.startswith("script:")]

# An option in a usage line, with what follows it: --state DIR, --output text|json, -o FILE.
USAGE_OPTION = re.compile(r"(?<![\w-])(--?[a-z][\w-]*)(?: ([A-Z]+|[a-z]+(?:\|[a-z]+)+))?")


def usage_options(forms):
    """{option: its argument or None} for every option the usage lines name."""
    out = {}
    for form in forms:
        for opt, arg in USAGE_OPTION.findall(form):
            out[opt] = arg or None
    return out


def test_cli_reference_is_up_to_date():
    have = (ROOT / "docs" / "CLI.md").read_text(encoding="utf-8")
    assert have == gen.render(), "docs/CLI.md is out of date: run python3 hack/gen_cli_docs.py"


def test_render_is_deterministic():
    assert gen.render() == gen.render()


def test_render_ignores_terminal_width(monkeypatch):
    """argparse wraps --help to COLUMNS; the page never uses argparse's formatting."""
    monkeypatch.setenv("COLUMNS", "40")
    narrow = gen.render()
    monkeypatch.setenv("COLUMNS", "300")
    assert gen.render() == narrow


def test_check_mode_exit_codes(tmp_path, monkeypatch):
    assert gen.main(["--check"]) == 0
    stale = tmp_path / "CLI.md"
    stale.write_text("stale\n", encoding="utf-8")
    monkeypatch.setattr(gen, "OUT", stale)
    assert gen.main(["--check"]) == 1
    assert stale.read_text(encoding="utf-8") == "stale\n"


@pytest.mark.parametrize("cmd", PYTHON, ids=lambda c: c.name)
def test_parser_usage_names_every_option(cmd):
    """The usage= line each parser sets (what --help, docs/CLI.md and dciab help show) names
    every option the parser takes, with its metavar, and no option it doesn't take."""
    p = gen.parser_of(cmd.source.split(":", 1)[1])
    assert p.prog == f"dciab {cmd.name}"
    forms = gen.from_parser(p).forms
    assert forms and all(f.startswith(f"dciab {cmd.name} ") for f in forms), forms
    named = usage_options(forms)
    actions = gen.documented(p)
    want = {}
    for a in actions:
        if a.option_strings:
            assert any(s in named for s in a.option_strings), f"usage doesn't name {a.option_strings}"
            for s in a.option_strings:
                if s in named:
                    want[s] = gen.arg_text(a)
        else:
            assert re.search(rf"<{a.metavar or a.dest}>", " ".join(forms)), f"usage doesn't name <{a.dest}>"
    assert named == want, "the usage's options or their arguments don't match the parser's"


@pytest.mark.parametrize("cmd", PYTHON, ids=lambda c: c.name)
def test_every_option_has_help(cmd):
    p = gen.parser_of(cmd.source.split(":", 1)[1])
    missing = [a.dest for a in gen.documented(p) if not (a.help or "").strip()]
    assert not missing, f"dciab {cmd.name}: give these options help: {missing}"


def _case_options(script: Path):
    """The options a shell step's argument loop accepts."""
    text = script.read_text(encoding="utf-8")
    loop = text[text.index('while (( $# )); do'):]
    loop = loop[:loop.index("done")]
    return {o for arm in re.findall(r"^\s+((?:-[\w-]+\|?)+)\)", loop, re.M) for o in arm.split("|")}


@pytest.mark.parametrize("cmd", SHELL, ids=lambda c: c.name)
def test_shell_step_header_matches_its_arguments(cmd):
    """A shell step's usage lines and Options block (its --help) name exactly the options its
    argument loop takes, with the same argument in both."""
    script = ROOT / cmd.source.split(":", 1)[1]
    usage = gen.from_script(script)
    accepted = _case_options(script)
    block = {}
    lines = script.read_text(encoding="utf-8").splitlines()
    start = lines.index("# Options:") + 1
    for ln in lines[start:lines.index("#", start)]:
        m = gen.OPTION_LINE.match(ln)
        if m:
            for written in m.group(1).split(", "):
                opt, _, arg = written.partition(" ")
                block[opt] = arg or None
    assert set(block) == accepted, f"Options block {sorted(block)} vs accepted {sorted(accepted)}"
    named = usage_options(usage.forms)
    assert named == {o: a for o, a in block.items() if o not in ("-h", "--help")}
    assert all(f.startswith(f"dciab {cmd.name} <config>") for f in usage.forms)


@pytest.mark.parametrize("cmd", SHELL, ids=lambda c: c.name)
def test_shell_step_help(cmd):
    script = ROOT / cmd.source.split(":", 1)[1]
    r = subprocess.run([str(script), "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "Options:" in r.stdout
    out = " ".join(r.stdout.split())
    for form in gen.from_script(script).forms:
        assert form in out
    bad = subprocess.run([str(script)], capture_output=True, text=True)
    assert bad.returncode == 2 and f"dciab {cmd.name} <config>" in bad.stderr and "Options:" not in bad.stderr


def _help_forms():
    """{command: [usage forms]} from `dciab help`: a form starts at "  <command> "; lines indented
    less than the description column (43) continue it."""
    out = subprocess.run([str(ROOT / "dciab"), "help"], capture_output=True, text=True, check=True).stdout
    forms = {}
    for ln in out.splitlines():
        indent = len(ln) - len(ln.lstrip())
        if indent == 2 and re.match(r"  [a-z][\w-]* ", ln):
            name = ln.split()[0]
            # A short form has its description on the same line, from column 43.
            if len(ln) > 43 and ln[41:43] == "  " and ln[43] != " ":
                ln = ln[:43]
            forms.setdefault(name, []).append(ln.strip())
        elif 2 < indent < 43 and forms:
            name = list(forms)[-1]
            forms[name][-1] += " " + ln.strip()
    return out, forms


def test_dciab_help_matches_the_commands():
    """`dciab help` gives each command exactly the usage lines its parser (or shell header) does,
    so the three places options are written can't drift apart."""
    out, forms = _help_forms()
    for cmd in COMMANDS:
        assert cmd.name in forms, f"dciab help doesn't list {cmd.name}"
        want = [f[len("dciab "):] for f in gen.usage_of(cmd).forms]
        have = [" ".join(f.split()) for f in forms[cmd.name]]
        assert have == want, f"dciab help's {cmd.name} usage differs from its parser:\n{have}\n{want}"
    # The run order: hypervisors, templates, seed, mgmt.
    assert out.index("  hypervisors ") < out.index("  templates ") < out.index("  seed ") < out.index("  mgmt ")


def test_page_lists_every_command_the_entrypoint_runs():
    """Every command the dciab entrypoint dispatches to a module or step has a section."""
    entry = (ROOT / "dciab").read_text(encoding="utf-8")
    dispatched = set()
    start = entry.index('case "$cmd" in') + len('case "$cmd" in')
    for arm in entry[start:].split(";;"):
        m = re.match(r"\s*([a-z][\w-]*)\)", arm)
        if m and ("python3 -m dciab_" in arm or "lib/steps/" in arm):
            dispatched.add(m.group(1))
    assert dispatched == {c.name for c in COMMANDS}


def test_anchors_and_links():
    """Every #anchor docs/ links to in CLI.md is a heading there."""
    text = (ROOT / "docs" / "CLI.md").read_text(encoding="utf-8")
    anchors = {gen._slug(re.sub(r"`", "", h)) for h in re.findall(r"^#+ (.+)$", text, re.M)}
    for page in list((ROOT / "docs").rglob("*.md")) + [ROOT / "README.md"]:
        for anchor in re.findall(r"CLI\.md#([\w-]+)", page.read_text(encoding="utf-8")):
            assert anchor in anchors, f"{page.relative_to(ROOT)} links to CLI.md#{anchor}, which isn't a heading"
        if page.name == "CLI.md":
            for anchor in re.findall(r"\]\(#([\w-]+)\)", text):
                assert anchor in anchors, f"CLI.md links to #{anchor}, which isn't a heading"


def test_suppressed_root_is_set_by_the_entrypoint():
    """--root is hidden from --help and the page because the entrypoint always passes it."""
    entry = (ROOT / "dciab").read_text(encoding="utf-8")
    for cmd in PYTHON:
        module = cmd.source.split(":", 1)[1].split(".")[0]
        assert re.search(rf"python3 -m {module} --root \"\$ROOT\"", entry), module
        p = gen.parser_of(cmd.source.split(":", 1)[1])
        root = next(a for a in p._actions if "--root" in a.option_strings)
        assert root.help == argparse.SUPPRESS


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
