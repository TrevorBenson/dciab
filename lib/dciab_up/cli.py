"""dciab up [<config>] [--age-identity FILE] [--state DIR] [--until STEP] [--print]

Runs each Day 0 step the config needs, in order, as if typed one after another:

  validate          always: the config (offline), so an edit that broke it stops here
  services          sites with spec.hypervisors (bare servers): Day 0 DNS, NTP, HTTP, DHCP, IPAM
  hypervisors       sites with spec.hypervisors: Proxmox VE through the BMCs
  templates         Proxmox VE sites where DCiaB has credentials for templateNode (it installed
                    the host, or templateImport gives a token): the node template, kept when it's
                    there already. Elsewhere the site publishes it (docs/TEMPLATES.md)
  seed              the platform CA, the seed registry and the bootstrap cluster; with the
                    site's DNS (spec.dns.servedBy site), it first checks registry.<domain> there
  mgmt              MGMT, which then manages itself

`dciab validate --live`, which asks the site's services, is a command of its own, run before
up: its checks of free addresses and the missing template describe a site before the steps,
so a rerun of up halfway through would trip on them.

Each step prints its own checks, as it does when run alone. The first step that fails stops
the run, with the step's own message and its page. Fix what it reported (most often a value
in the config) and run `dciab up` again: every step is idempotent, so the finished ones go by
quickly and nothing is redone. There is no resume state to keep.

It doesn't run `dciab media`, which makes the copy of the archive `up` runs from: with
spec.bootstrap.workDisk set it refuses to run from anything else. Nothing that destroys data is
implied: a host held on signs of an existing install stops the run at hypervisors; to wipe it,
run `dciab hypervisors --reinstall <host>` yourself, then up again.

Exit codes: the failed step's (1 a check failed, 2 could not run), 0 when every step passed.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

import dciab_dns
import dciab_state

import yaml
from dciab_services.render import site_zone

PROG = "dciab up"
STEPS = ["validate", "services", "hypervisors", "templates", "seed", "mgmt"]
PAGES = {"validate": "VALIDATE.md", "services": "SERVICES.md", "hypervisors": "HYPERVISORS.md",
         "templates": "TEMPLATES.md", "seed": "SEED.md", "mgmt": "MGMT.md"}
# The steps whose own --print works before anything is installed. templates' needs the
# hypervisors' install records (its login), so --print only names it.
PRINTS = {"services", "hypervisors"}
APPLIANCE_WORK = Path("/var/lib/dciab/work")


def templates_has_credentials(spec: dict) -> bool:
    """Can dciab templates log in: a templateImport token, or templateNode is a host dciab
    hypervisors installs (its root password)? Without either it refuses (dciab_templates.cli)."""
    px = (spec.get("platform") or {}).get("proxmox") or {}
    hosts = [h.get("name") for h in (spec.get("hypervisors") or {}).get("hosts") or []]
    return bool((px.get("templateImport") or {}).get("credentials")) or px.get("templateNode") in hosts


def needed(doc: dict) -> List[str]:
    """The steps this config needs, in order."""
    spec = doc.get("spec") or {}
    bare = bool(spec.get("hypervisors"))
    proxmox = (spec.get("platform") or {}).get("type") == "proxmox"
    return [s for s in STEPS if s in ("validate", "seed", "mgmt")
            or (s in ("services", "hypervisors") and bare)
            or (s == "templates" and proxmox and templates_has_credentials(spec))]


def work_dir(doc: dict) -> Optional[Path]:
    """Where dciab media puts the copy: workDisk.path, or the appliance's work folder."""
    work = ((doc.get("spec") or {}).get("bootstrap") or {}).get("workDisk")
    if not isinstance(work, dict):
        return None   # none, or malformed: validate says which
    return Path(work["path"]) if work.get("path") else APPLIANCE_WORK


def from_the_copy(root: Path, work: Path) -> bool:
    """Is this dciab the copy dciab media made on the work disk?"""
    root = Path(os.path.realpath(root))
    return root.parent == Path(os.path.realpath(work)) and root.name.startswith("dciab-")


def step_args(step: str, config: str, args: argparse.Namespace) -> List[str]:
    out = [config]
    if args.state:
        out += ["--state", args.state]
    if args.print_only and step in PRINTS:
        out.append("--print")
    if args.age_identity and step in ("hypervisors", "templates", "seed"):
        out += ["--age-identity", args.age_identity]
    return out


def run_step(root: Path, step: str, argv: List[str]) -> int:
    """The step's exit code; a signal N as 128+N, as a shell reports it."""
    try:
        rc = subprocess.run([str(root / "dciab"), step, *argv]).returncode
    except KeyboardInterrupt:
        return 130
    return 128 - rc if rc < 0 else rc


def parser() -> argparse.ArgumentParser:
    """The command's options. hack/gen_cli_docs.py renders docs/CLI.md from them."""
    p = argparse.ArgumentParser(
        prog=PROG, description="Every Day 0 step the config needs, in order; stops at the first problem.",
        usage="dciab up <config> [--age-identity FILE] [--state DIR] [--until STEP] [--print]")
    p.add_argument("config", nargs="?", help="path to the site config (default: the site copy, "
                                              "/var/lib/dciab/site/dciab.yaml, on the bootstrap appliance only)")
    p.add_argument("--root", required=True, help=argparse.SUPPRESS)  # set by the dciab entrypoint
    p.add_argument("--age-identity", metavar="FILE",
                   help="one recipient's age identity, for the steps that open generated secrets "
                        "(hypervisors, templates, seed)")
    p.add_argument("--state", metavar="DIR", help="the state folder, passed to every step (default: .dciab/state next to the config; "
                        "/var/lib/dciab/work/state on the bootstrap appliance)")
    p.add_argument("--until", choices=STEPS, metavar="STEP", help="stop after this step: %(choices)s")
    p.add_argument("--print", dest="print_only", action="store_true",
                   help="show each step's plan; change nothing (validate, and the --print of services and "
                        "hypervisors; the other steps are named)")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = dciab_state.with_default_config(parser().parse_args(argv), PROG)
    root = Path(args.root)
    try:
        with open(args.config) as f:
            doc = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError) as exc:
        print(f"{PROG}: can't read {args.config}: {exc}", file=sys.stderr)
        return 2
    work = work_dir(doc)
    if work and not from_the_copy(root, work):
        print(f"{PROG}: this isn't the copy dciab media makes in {work}: run dciab media --key PUB first, then "
              f"the copy's dciab up. On the appliance, dciab runs the copy by itself once media has passed with "
              f"--key; if it already has, the copy isn't root's alone (dciab said so above)", file=sys.stderr)
        return 2
    steps = needed(doc)
    if args.until and args.until not in steps:
        print(f"{PROG}: this site doesn't run {args.until}; its steps: {', '.join(steps)}", file=sys.stderr)
        return 2
    if args.until:
        steps = steps[:steps.index(args.until) + 1]
    for n, step in enumerate(steps, 1):
        print(f"\n=== dciab up: {step} ({n}/{len(steps)})", flush=True)
        if args.print_only and step not in PRINTS and step != "validate":
            print(f"  would run: dciab {step} {' '.join(step_args(step, args.config, args))}")
            if step == "seed" and "services" not in steps and dciab_dns.site_dns(doc["spec"]):
                # A bare site's services --print shows them already.
                print("  first, the site's DNS must hold these records (seed checks registry.<domain>):")
                print("\n".join("    " + r for r in site_zone(doc)))
            continue
        rc = run_step(root, step, step_args(step, args.config, args))
        if rc:
            print(f"\n{PROG}: stopped at {step} (exit {rc}). Fix what it reported above, often a value in the "
                  f"config, then run dciab up again: the finished steps go by quickly. "
                  f"Details: docs/{PAGES[step]}", file=sys.stderr)
            return rc
    print(f"\n{PROG}: {'planned' if args.print_only else 'done'}: {', '.join(steps)}"
          + ("" if args.print_only or args.until else ". MGMT manages itself; dciab status shows where it stands"))
    return 0
