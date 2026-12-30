#!/usr/bin/env python3
"""Render docs/CLI.md, the command reference, from the commands themselves.

    python3 hack/gen_cli_docs.py           # write docs/CLI.md
    python3 hack/gen_cli_docs.py --check   # exit 1 when docs/CLI.md is out of date

The commands are the source: each Python command's usage, options and help come from its
argparse parser (the parser() function next to its main()), and each shell step's from the
usage lines and Options block at the top of its script, which its --help prints. Only the
page's prose lives here: the introduction, a sentence or two per command, the link to its
page, and the exit codes.

The output is the same on every machine and Python version: the options are read from the
parsers' actions, not from argparse's formatted --help, so terminal width (COLUMNS) and the
help layout that changes between Python releases (3.13 prints "-o, --output FILE" where 3.12
printed "-o FILE, --output FILE"; 3.14 adds colour) never reach the page. CI runs --check.
"""

from __future__ import annotations

import argparse
import importlib
import re
import sys
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "CLI.md"


class Command(NamedTuple):
    name: str
    source: str        # "module:dciab_x.cli" (its parser()) or "script:lib/steps/x.sh"
    page: Optional[Tuple[str, str]]  # (link relative to docs/, title)
    prose: str         # a sentence or two before the usage; options belong in the parser


STEPS = [
    Command("validate", "module:dciab_validate.cli", ("VALIDATE.md", "VALIDATE.md"),
            "Checks a site config and changes nothing. `--live` also asks the site's services. "
            "On the appliance, run it with `sudo`: the site copy of the config is root-only."),
    Command("media", "module:dciab_media.cli", ("MEDIA.md", "MEDIA.md"),
            "Copies the archive to `spec.bootstrap.workDisk` and puts container storage there. "
            "It prints the later commands, with `--state` and `--isos` on the work disk. Runs as root."),
    Command("services", "script:lib/steps/services.sh", ("SERVICES.md", "SERVICES.md"),
            "Day 0 services on the bootstrap host: for sites that start from bare servers, HTTP and the "
            "NTP, DNS, DHCP and IPAM the site lacks; DNS only for the others, or nothing when the site "
            "serves its own. `--down` undoes what it added. Runs as root."),
    Command("hypervisors", "module:dciab_hypervisors.cli", ("HYPERVISORS.md", "HYPERVISORS.md"),
            "Day 0: installs Proxmox VE on `spec.hypervisors.hosts` over Redfish. Runs as root."),
    Command("templates", "module:dciab_templates.cli", ("TEMPLATES.md", "TEMPLATES.md"),
            "Publishes the Proxmox VE node template from the archive's node disk. Runs as root."),
    Command("seed", "module:dciab_seed.cli", ("SEED.md", "SEED.md"),
            "Starts the seed registry and the bootstrap (kind) cluster from the archive's payload. "
            "`--remove` undoes what it did to the host. Runs as root."),
    Command("mgmt", "script:lib/steps/mgmt.sh", ("MGMT.md", "MGMT.md"),
            "Builds MGMT from the bootstrap cluster, then moves Cluster API to it so MGMT manages itself."),
]

OTHERS = [
    Command("up", "module:dciab_up.cli", ("QUICKSTART.md", "QUICKSTART.md"),
            "Runs every Day 0 step the config needs, in order: `validate` (offline), then `services` and "
            "`hypervisors` (bare servers), `templates` (Proxmox VE, when DCiaB has credentials for `templateNode`), "
            "`seed` and `mgmt`. Each step prints its own checks; the first that fails stops the run with its "
            "message. Fix it and run `up` again: finished steps go by quickly. Run `validate --live` before it, "
            "as its own command. It runs from the copy `media` made, and implies nothing destructive: a held host "
            "stops it, and `dciab hypervisors --reinstall` is yours to run. Runs as root."),
    Command("status", "module:dciab_status.cli", ("STATE.md", "STATE.md"),
            "Where the bootstrap stands, read-only: the Day 0 pod, the platform CA and registry certificate, "
            "the seed registry, the bootstrap cluster, and where MGMT's Cluster lives. On Proxmox it also lists "
            "the PVE node of each MGMT control plane machine. In `r1` the Proxmox control plane isn't spread, so "
            "it notes any node that holds more than one etcd member ([ADR 0010](adr/0010-failure-domains.md), "
            "decision 2). Run it as root: the state folder is root-only, and without root it can't read it. "
            "Exit code `0` when every check that applies is ok, `1` otherwise, `2` when it can't read the config, "
            "the state folder or a file in it."),
    Command("cluster-values", "module:dciab_cluster.cli", ("VALIDATE.md", "VALIDATE.md"),
            "Prints a cluster's `capi-cluster` chart values, generated from the config: `mgmt`, `infra` or a "
            "workload cluster. With `pki.mode: generate-root`, pass `--trust-bundle <state>/pki/trust-bundle.pem` "
            "once `seed` has created the platform CA. It validates the config first, so `--state` matters on a "
            "bare Proxmox VE site, whose install records that check reads. `dciab mgmt` runs it for MGMT with "
            "its own `--state`."),
    Command("verify-archive", "module:dciab_archive.verify", ("RELEASING.md", "RELEASING.md"),
            "Checks an archive against its signed `MANIFEST`: the signature, every listed file, and nothing "
            "unlisted added. `--checksums-only` is for unsigned builds only. `dciab media` runs it on its copy; "
            "[RELEASING.md](RELEASING.md) shows how to check a downloaded release."),
]

INTRO = [
    "Every `dciab` command, with its options. Each step's own page explains what it does; this page is "
    "the index. `dciab help` prints a short form, and `dciab <command> --help` prints one command's options.",
    "",
    "Steps that change the host run as root. `services`, `hypervisors`, `templates`, `seed`, `mgmt` and "
    "`status` take `--state DIR` (and `validate` reads it) ([STATE.md](STATE.md)): give them all the same one. "
    "`media` takes none: it moves the state to `<work>/state` and prints the later commands with it. "
    "`--print` shows a step's plan and changes nothing; `--until STEP` stops after one of its stages.",
]

EXIT_CODES = [
    "The Python commands (`validate`, `media`, `hypervisors`, `templates`, `seed`, `status`, `verify-archive`, "
    "`cluster-values`) use the same codes. `0` done (valid, matching, every check ok). `1` a step or check "
    "failed, including a config that doesn't parse or isn't valid. `2` could not run: bad arguments or an "
    "unreadable config. For `templates`, also an unreadable payload file. Run without root, `media`, "
    "`hypervisors`, `templates` and `seed` exit `2`. `--print` needs no root, except for `services`, `hypervisors` "
    "and `templates` on a site with `spec.hypervisors` once the state folder is root-only: they read the install records "
    "there, and say so with exit `2`. The shell steps (`services`, `mgmt`) exit "
    "non-zero on any failure.",
]


# -- reading the commands ----------------------------------------------------------------------

class Option(NamedTuple):
    names: List[str]      # how the option is written, each with its argument: ["-o FILE", "--output FILE"]
    help: str             # one sentence or more, as the page prints it


class Usage(NamedTuple):
    forms: List[str]      # one line per way to run it, starting "dciab <command>"
    options: List[Option]
    lines: List[str]      # the forms as the page prints them: a long form wraps as in --help


def parser_of(module: str) -> argparse.ArgumentParser:
    sys.path.insert(0, str(ROOT / "lib"))
    try:
        return importlib.import_module(module).parser()
    finally:
        sys.path.remove(str(ROOT / "lib"))


def arg_text(action: argparse.Action) -> Optional[str]:
    """What follows an option in the usage: its metavar, else its choices (text|json), else
    argparse's default (the dest in capitals). None for a flag."""
    if action.nargs == 0:
        return None
    if action.metavar is not None:
        return str(action.metavar)
    if action.choices:
        return "|".join(str(c) for c in action.choices)
    return action.dest.upper()


def documented(p: argparse.ArgumentParser) -> List[argparse.Action]:
    """The parser's actions a user gives: not --help, not the ones help=SUPPRESS hides
    (--root, which the entrypoint sets)."""
    return [a for a in p._actions
            if not isinstance(a, argparse._HelpAction) and a.help != argparse.SUPPRESS]


def _forms(raw: List[str]) -> Tuple[List[str], List[str]]:
    """(forms, lines) from a command's usage lines. A line that doesn't start with "dciab "
    continues the form before it (a long form wraps in --help, as in `dciab help`). forms joins
    each form onto one line, for comparing; lines keeps the wrapping for the page, each
    continuation indented under the form's first argument, as --help aligns it under "usage: "."""
    forms: List[str] = []
    lines: List[str] = []
    for line in raw:
        text = line.strip()
        if not text:
            continue
        if text.startswith("dciab ") or not forms:
            forms.append(text)
            lines.append(text)
        else:
            forms[-1] += " " + text
            lead = len(" ".join(forms[-1].split(" ", 2)[:2])) + 1     # "dciab <command> "
            lines.append(" " * lead + text)
    return forms, lines


def from_parser(p: argparse.ArgumentParser) -> Usage:
    forms, lines = _forms((p.usage or "").splitlines())
    used = " ".join(forms)
    actions = documented(p)
    positionals = [a for a in actions if not a.option_strings]
    optionals = [a for a in actions if a.option_strings]
    # Options in the order the usage names them, then any it doesn't (the tests require none).
    optionals.sort(key=lambda a: min((m.start() for s in a.option_strings
                                      for m in re.finditer(rf"(?<![\w-]){re.escape(s)}(?![\w-])", used)),
                                     default=len(used)))

    out = []
    for a in positionals:
        name = f"<{a.metavar or a.dest}>"
        out.append(Option([name], _help(p, a)))
    for a in optionals:
        arg = arg_text(a)
        out.append(Option([s + (f" {arg}" if arg else "") for s in a.option_strings], _help(p, a)))
    return Usage(forms, out, lines)


def _help(p: argparse.ArgumentParser, a: argparse.Action) -> str:
    """An option's help as the page prints it. %(default)s and %(choices)s expand as argparse
    expands them for --help (the choices joined with ", "), each value as code."""
    text = a.help or ""
    has_default = a.default not in (None, False, [], argparse.SUPPRESS)
    if "%" in text:
        params = dict(vars(a), prog=p.prog, default=f"`{a.default}`")
        if a.choices:
            params["choices"] = ", ".join(f"`{c}`" for c in a.choices)
        text = text % params
    if has_default and "default" not in text.lower():
        text += f" (default: `{a.default}`)"
    text = _sentence(text)
    if a.choices and not all(str(c) in text for c in a.choices):
        text += " One of " + ", ".join(f"`{c}`" for c in a.choices) + "."
    if isinstance(a, argparse._AppendAction) and "repeatable" not in text.lower():
        text += " Repeatable."
    return text


OPTION_LINE = re.compile(r"^#   (-\S+(?: [^\s-]\S*)?(?:, -\S+(?: [^\s-]\S*)?)*)(?:\s{2,}(.*))?$")


def from_script(path: Path) -> Usage:
    """A shell step's header: the usage lines from "#   dciab <command>" to the first bare "#",
    then "# Options:" and one entry per option (its help may wrap onto lines indented further)
    up to the next bare "#". The step's --help prints the same lines."""
    lines = path.read_text(encoding="utf-8").splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith("#   dciab ")), None)
    if start is None:
        raise ValueError(f"{path}: no usage line ('#   dciab <command> ...') in the header")
    if "#" not in lines[start:]:
        raise ValueError(f"{path}: the usage lines must end with a bare '#' line")
    i = start
    while lines[i] != "#":
        i += 1
    forms, wrapped = _forms([ln[1:] for ln in lines[start:i]])
    i += 1
    if lines[i] != "# Options:":
        raise ValueError(f"{path}: the usage lines must be followed by a blank '#' and '# Options:'")
    i += 1
    if "#" not in lines[i:]:
        raise ValueError(f"{path}: the Options block must end with a bare '#' line")
    entries: List[Tuple[str, List[str]]] = []
    while lines[i] != "#":
        m = OPTION_LINE.match(lines[i])
        if m:
            entries.append((m.group(1), [m.group(2)] if m.group(2) else []))
        elif entries and re.match(r"^#\s{5,}\S", lines[i]):
            entries[-1][1].append(lines[i][1:].strip())
        else:
            raise ValueError(f"{path}:{i + 1}: not an option or its help: {lines[i]!r}")
        i += 1
    steps = re.search(r"^STEPS=\(([^)]*)\)", path.read_text(encoding="utf-8"), re.M)

    out = [Option(["<config>"], "Path to the site config.")]
    for names, help_lines in entries:
        written = [n.strip() for n in names.split(",")]
        if "--help" in [w.split()[0] for w in written]:
            continue
        raw = " ".join(help_lines)
        text = _sentence(raw)
        if written[0].split()[0] == "--until" and steps:
            # Its help names the steps, as STEPS=(...) has them (the tests hold it to that).
            listed = until_steps(raw)
            want = steps.group(1).split()
            if listed != want:
                raise ValueError(f"{path}: --until's help lists {listed}, but STEPS=({' '.join(want)})")
            text = text.replace(", ".join(want), ", ".join(f"`{s}`" for s in want), 1)
        out.append(Option(written, text))
    return Usage(forms, out, wrapped)


def until_steps(help_text: str) -> List[str]:
    """The steps a shell step's --until help names: "stop after this step: a, b, c"."""
    m = re.search(r"stop after this step: ([\w-]+(?:, [\w-]+)*)", help_text)
    return m.group(1).split(", ") if m else []


def usage_of(cmd: Command) -> Usage:
    kind, _, where = cmd.source.partition(":")
    if kind == "module":
        return from_parser(parser_of(where))
    return from_script(ROOT / where)


# -- the page ----------------------------------------------------------------------------------

CODE_WORD = re.compile(
    r"--?[a-z][\w-]*"                      # an option
    r"|\S*<[^>\s]+>\S*"                    # a <placeholder>, or a path with one
    r"|\S*/\S*"                             # a path
    r"|[a-z][\w-]*\.[a-z][\w.-]*"           # a config key or a file: spec.bootstrap.recipients, bundle.lock
    r"|[a-z]+[A-Z]\w*"                      # a camelCase config key: templateNode
    r"|[A-Z][A-Z0-9]*_[A-Z0-9_]+"            # an environment variable
    r"|MANIFEST|PATH"                        # the archive's MANIFEST, the PATH variable
    r"|import-intermediate|generate-root"    # pki.mode values
    r"|mgmt|infra")                          # cluster names


def _sentence(text: str) -> str:
    """Help text as a sentence for a table cell: one line, a capital letter, a full stop, options,
    paths, config keys and variables as code, and the rest with | escaped and <, > kept visible."""
    text = " ".join(text.split())
    if text and not text.endswith("."):
        text += "."
    words = []
    for i, word in enumerate(text.split(" ")):
        m = re.fullmatch(r"(\(?)(.*?)((?:'s)?[),;:.]*)", word)
        lead, core, tail = m.groups()
        if core and CODE_WORD.fullmatch(core):
            words.append(lead + _code(core) + tail)
            continue
        if i == 0:
            word = word[:1].upper() + word[1:]
        words.append(word.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("|", "\\|"))
    return " ".join(words)


def _code(text: str) -> str:
    return "`" + text.replace("|", "\\|") + "`"


def _slug(heading: str) -> str:
    """GitHub's anchor for a heading."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def section(cmd: Command, usage: Usage) -> List[str]:
    lines = [f"### `dciab {cmd.name}`", "", cmd.prose]
    if cmd.page and cmd.page[0] not in cmd.prose:
        lines[-1] += f" See [{cmd.page[1]}]({cmd.page[0]})."
    lines += ["", "```text"] + usage.lines + ["```", ""]
    lines += ["| Option | What it does |", "| --- | --- |"]
    for opt in usage.options:
        lines.append(f"| {', '.join(_code(n) for n in opt.names)} | {opt.help} |")
    return lines + [""]


def render() -> str:
    usages: Dict[str, Usage] = {c.name: usage_of(c) for c in STEPS + OTHERS}
    out = [
        "# Commands",
        "",
        "<!-- Generated by hack/gen_cli_docs.py from each command's parser (lib/dciab_*) and the shell steps'",
        "     headers (lib/steps/*.sh). Don't edit this file: change the command or the prose in the script,",
        "     then run python3 hack/gen_cli_docs.py. CI fails when they differ. -->",
        "",
    ]
    out += INTRO + ["", "## Contents", "", "- [The steps, in run order](#the-steps-in-run-order)"]
    out += [f"  - [`dciab {c.name}`](#{_slug('dciab ' + c.name)})" for c in STEPS]
    out += ["- [Other commands](#other-commands)"]
    out += [f"  - [`dciab {c.name}`](#{_slug('dciab ' + c.name)})" for c in OTHERS]
    out += ["  - [`dciab help`](#dciab-help)", "- [Exit codes](#exit-codes)", ""]

    out += ["## The steps, in run order", "", "| Command | Page |", "| --- | --- |"]
    for c in STEPS:
        out.append(f"| [`dciab {c.name}`](#{_slug('dciab ' + c.name)}) | [{c.page[1]}]({c.page[0]}) |")
    out += ["| `dciab infra`, `dciab platform`, `dciab finalize` | Not built yet ([ROADMAP.md](ROADMAP.md)) |", ""]
    for c in STEPS:
        out += section(c, usages[c.name])

    out += ["## Other commands", ""]
    for c in OTHERS:
        out += section(c, usages[c.name])
    out += ["### `dciab help`", "", "Lists the commands and their main options.", "",
            "`dciab verify` (site checks) isn't built yet.", ""]

    out += ["## Exit codes", ""] + EXIT_CODES
    return "\n".join(out).rstrip("\n") + "\n"


def main(argv: List[str]) -> int:
    check = "--check" in argv
    text = render()
    if check:
        have = OUT.read_text(encoding="utf-8") if OUT.is_file() else ""
        if have != text:
            where = OUT.relative_to(ROOT) if OUT.is_relative_to(ROOT) else OUT
            print(f"{where} is out of date with the commands: "
                  "run python3 hack/gen_cli_docs.py and commit the result", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
