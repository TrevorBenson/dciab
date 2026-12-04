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
    fresh = tmp_path / "fresh.md"
    monkeypatch.setattr(gen, "OUT", fresh)
    assert gen.main([]) == 0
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
    """Every #anchor docs/, the READMEs and handoff/ link to in CLI.md is a heading there."""
    text = (ROOT / "docs" / "CLI.md").read_text(encoding="utf-8")
    anchors = {gen._slug(re.sub(r"`", "", h)) for h in re.findall(r"^#+ (.+)$", text, re.M)}
    pages = [ROOT / "README.md", ROOT / "CONTRIBUTING.md"]
    for folder in ("docs", "hack", "images", "charts", "addons", "build", "handoff"):
        pages += sorted((ROOT / folder).rglob("*.md"))
    for page in pages:
        if not page.is_file():
            continue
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


STATE_DEFAULT = ("(default: .dciab/state next to the config; "
                 "/var/lib/dciab/work/state on the bootstrap appliance)")


def _parser_actions():
    for cmd in PYTHON:
        p = gen.parser_of(cmd.source.split(":", 1)[1])
        for a in gen.documented(p):
            yield cmd, a


def _shell_options(cmd):
    """{option: its help, joined onto one line} from a shell step's Options block."""
    script = ROOT / cmd.source.split(":", 1)[1]
    lines = script.read_text(encoding="utf-8").splitlines()
    start = lines.index("# Options:") + 1
    out, last = {}, None
    for ln in lines[start:lines.index("#", start)]:
        m = gen.OPTION_LINE.match(ln)
        if m:
            last = m.group(1).split()[0]
            out[last] = m.group(2) or ""
        else:
            out[last] = (out[last] + " " + ln[1:].strip()).strip()
    return out


def test_defaults_come_from_the_parser():
    """A help that gives a default the parser holds says %(default)s, so --help and the page
    can't go stale; no help writes a number as a default by hand, and every default is written
    "(default: ...)"."""
    for cmd, a in _parser_actions():
        text = a.help or ""
        where = f"dciab {cmd.name} {a.option_strings or a.dest}"
        assert not re.search(r"default:? *\d", text), f"{where}: write the default as %(default)s: {text!r}"
        assert "Default:" not in text and "default " not in text.replace("by default", ""), \
            f"{where}: write a default as '(default: ...)': {text!r}"
        if a.default not in (None, False, []) and "default" in text:
            assert "%(default)s" in text, f"{where}: its default is {a.default!r}; say %(default)s"
    for cmd in SHELL:
        for opt, text in _shell_options(cmd).items():
            assert "Default:" not in text and not re.search(r"default(?!:)", text.replace("by default", "")), \
                f"dciab {cmd.name} {opt}: write a default as '(default: ...)': {text!r}"


def test_until_help_lists_the_steps():
    """Every --until help names its steps: the parsers through %(choices)s, the shell steps on
    their Options line, exactly as STEPS=(...) has them."""
    for cmd, a in _parser_actions():
        if "--until" in a.option_strings:
            assert a.choices and "%(choices)s" in a.help, f"dciab {cmd.name} --until"
    for cmd in SHELL:
        script = ROOT / cmd.source.split(":", 1)[1]
        steps = re.search(r"^STEPS=\(([^)]*)\)", script.read_text(encoding="utf-8"), re.M).group(1).split()
        assert gen.until_steps(_shell_options(cmd)["--until"]) == steps, f"dciab {cmd.name} --until vs STEPS"


def test_until_out_of_sync_with_steps_fails(tmp_path):
    script = tmp_path / "x.sh"
    script.write_text("#!/bin/bash\n#\n#   dciab x <config> [--until STEP]\n#\n# Options:\n"
                      "#   --until STEP    stop after this step: one, two\n#\nSTEPS=(one two three)\n")
    with pytest.raises(ValueError, match="STEPS"):
        gen.from_script(script)


@pytest.mark.parametrize("text, problem", [
    ("#!/bin/bash\n# no usage here\n", "no usage line"),
    ("#!/bin/bash\n#   dciab x <config>\n", "usage lines must end"),
    ("#!/bin/bash\n#   dciab x <config>\n#\n# Options:\n#   --print  show\n", "Options block must end"),
])
def test_malformed_header_names_the_file(tmp_path, text, problem):
    script = tmp_path / "bad.sh"
    script.write_text(text)
    with pytest.raises(ValueError, match=rf"bad\.sh.*{problem}"):
        gen.from_script(script)


def test_state_help_is_the_same_everywhere():
    """Every --state help starts "the state folder" and gives the default the steps use
    (dciab_state.find_state)."""
    seen = 0
    for cmd, a in _parser_actions():
        if "--state" in a.option_strings:
            seen += 1
            text = " ".join(a.help.split())
            assert text.startswith("the state folder") and STATE_DEFAULT in text, f"dciab {cmd.name}: {text!r}"
    for cmd in SHELL:
        text = _shell_options(cmd)["--state"]
        seen += 1
        assert text.startswith("the state folder") and STATE_DEFAULT in text, f"dciab {cmd.name}: {text!r}"
    assert seen >= 8


def test_long_usage_wraps_onto_one_form():
    """A usage line that doesn't start with "dciab " continues the form before it. The page keeps
    the wrapping (#385), the continuation under the form's first argument."""
    p = argparse.ArgumentParser(prog="dciab x", usage="dciab x <config> [--a A]\n         [--b B]\n"
                                                      "       dciab x <config> --c")
    usage = gen.from_parser(p)
    assert usage.forms == ["dciab x <config> [--a A] [--b B]", "dciab x <config> --c"]
    assert usage.lines == ["dciab x <config> [--a A]", "        [--b B]", "dciab x <config> --c"]


def _page_usage(name):
    text = (ROOT / "docs" / "CLI.md").read_text(encoding="utf-8")
    block = text.split(f"### `dciab {name}`", 1)[1].split("```text\n", 1)[1].split("\n```", 1)[0]
    return block.splitlines()


def test_page_keeps_long_usage_forms_wrapped():
    """#385: the page prints a usage form wrapped as --help does, never joined into one long line;
    joined again, its lines are the parser's forms."""
    for cmd in COMMANDS:
        lines = _page_usage(cmd.name)
        assert lines == gen.usage_of(cmd).lines
        joined = []
        for ln in lines:
            if ln.startswith("dciab "):
                joined.append(ln)
            else:
                joined[-1] += " " + ln.strip()
        assert joined == gen.usage_of(cmd).forms
    assert len(_page_usage("hypervisors")) > 1
    assert max(len(ln) for c in COMMANDS for ln in _page_usage(c.name)) <= 120


def test_whole_number_defaults_are_ints():
    """#385: a whole-number default is written as one, so --help and the page both show 3600, not
    3600.0 (argparse prints the default as str() gives it; the page takes it from the same value)."""
    for cmd, a in _parser_actions():
        if isinstance(a.default, float):
            assert not a.default.is_integer(), \
                f"dciab {cmd.name} {a.option_strings}: write the default {a.default} as {int(a.default)}"
    page = (ROOT / "docs" / "CLI.md").read_text(encoding="utf-8")
    assert not re.search(r"\(default: `\d+\.0`\)", page)


STEP_PAGES = {c.name: c.page[0] for c in gen.STEPS}


@pytest.mark.parametrize("name", sorted(STEP_PAGES))
def test_step_pages_link_to_the_reference_instead_of_repeating_it(name):
    """#383: a step's own page links to its CLI.md section for the options and their defaults,
    and repeats neither an options table nor a usage form, which nothing would keep in sync."""
    page = ROOT / "docs" / STEP_PAGES[name]
    text = page.read_text(encoding="utf-8")
    assert f"CLI.md#dciab-{name}" in text, f"{page.name}: link the options to CLI.md#dciab-{name}"
    assert not re.search(r"^\| Option \|", text, re.M), f"{page.name}: options table; link CLI.md instead"
    assert not re.search(r"^Options: `", text, re.M), f"{page.name}: options list; link CLI.md instead"
    for ln in text.splitlines():
        if re.match(r"^\$ (sudo )?\./dciab ", ln):
            assert not re.search(r"\[--[\w-]+", ln), f"{page.name}: a usage form in an example: {ln!r}"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
