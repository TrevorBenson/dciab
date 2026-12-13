"""dciab up [<config>] [--age-identity FILE] [--reinstall NAME ...] [--state DIR] [--until STEP] [--print]

Runs each Day 0 step the config needs, in order, as if typed one after another:

  validate --live   always: the config, and the site's services, before anything changes
  services          sites with spec.hypervisors (bare servers): Day 0 DNS, NTP, HTTP, DHCP, IPAM
  hypervisors       sites with spec.hypervisors: Proxmox VE through the BMCs
  templates         Proxmox VE sites: the node template, kept when it's there already
  seed              the platform CA, the seed registry and the bootstrap cluster
  mgmt              MGMT, which then manages itself

Each step prints its own checks, as it does when run alone. The first step that fails stops
the run, with the step's own message and its page. Fix what it reported (most often a value
in the config) and run `dciab up` again: every step is idempotent, so the finished ones go by
quickly and nothing is redone. There is no resume state to keep.

It doesn't run `dciab media`, which makes the copy of the archive `up` runs from: with
spec.bootstrap.workDisk set it refuses to run from anything else. Nothing that destroys data is
implied: a host held on signs of an existing install stays held unless --reinstall names it.

Exit codes: the failed step's (1 a check failed, 2 could not run), 0 when every step passed.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import List, Optional

import dciab_state

import yaml

PROG = "dciab up"
STEPS = ["validate", "services", "hypervisors", "templates", "seed", "mgmt"]
PAGES = {"validate": "VALIDATE.md", "services": "SERVICES.md", "hypervisors": "HYPERVISORS.md",
         "templates": "TEMPLATES.md", "seed": "SEED.md", "mgmt": "MGMT.md"}
PRINTS = {"services", "hypervisors", "templates"}   # the steps with a --print of their own
APPLIANCE_WORK = Path("/var/lib/dciab/work")


def needed(doc: dict) -> List[str]:
    """The steps this config needs, in order."""
    spec = doc.get("spec") or {}
    bare = bool(spec.get("hypervisors"))
    proxmox = (spec.get("platform") or {}).get("type") == "proxmox"
    return [s for s in STEPS if s in ("validate", "seed", "mgmt")
            or (s in ("services", "hypervisors") and bare) or (s == "templates" and proxmox)]


def work_dir(doc: dict) -> Optional[Path]:
    """Where dciab media puts the copy: workDisk.path, or the appliance's work folder."""
    work = ((doc.get("spec") or {}).get("bootstrap") or {}).get("workDisk")
    if not work:
        return None
    return Path(work["path"]) if work.get("path") else APPLIANCE_WORK


def from_the_copy(root: Path, work: Path) -> bool:
    """Is this dciab the copy dciab media made on the work disk?"""
    root = Path(os.path.realpath(root))
    return root.parent == Path(os.path.realpath(work)) and root.name.startswith("dciab-")


def step_args(step: str, config: str, args: argparse.Namespace) -> List[str]:
    out = [config]
    if args.state:
        out += ["--state", args.state]
    if step == "validate":
        out.append("--live")
    if args.print_only and step in PRINTS:
        out.append("--print")
    if args.age_identity and step in ("hypervisors", "templates", "seed"):
        out += ["--age-identity", args.age_identity]
    if step == "hypervisors":
        for name in args.reinstall:
            out += ["--reinstall", name]
    return out


def parser() -> argparse.ArgumentParser:
    """The command's options. hack/gen_cli_docs.py renders docs/CLI.md from them."""
    p = argparse.ArgumentParser(
        prog=PROG, description="Every Day 0 step the config needs, in order; stops at the first problem.",
        usage="dciab up <config> [--age-identity FILE] [--reinstall NAME ...] [--state DIR] [--until STEP] "
              "[--print]")
    p.add_argument("config", nargs="?", help="path to the site config (default: the site copy, "
                                              "/var/lib/dciab/site/dciab.yaml, on the bootstrap appliance only)")
    p.add_argument("--root", required=True, help=argparse.SUPPRESS)  # set by the dciab entrypoint
    p.add_argument("--age-identity", metavar="FILE",
                   help="one recipient's age identity, for the steps that open generated secrets "
                        "(hypervisors, templates, seed)")
    p.add_argument("--reinstall", action="append", default=[], metavar="NAME",
                   help="passed to dciab hypervisors: wipe and reinstall this held host (see the reinstall guard)")
    p.add_argument("--state", metavar="DIR", help="the state folder, passed to every step (default: .dciab/state next to the config; "
                        "/var/lib/dciab/work/state on the bootstrap appliance)")
    p.add_argument("--until", choices=STEPS, metavar="STEP", help="stop after this step: %(choices)s")
    p.add_argument("--print", dest="print_only", action="store_true",
                   help="show each step's plan; change nothing (validate, and services, hypervisors and "
                        "templates' own --print)")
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
        print(f"{PROG}: run dciab media first: it copies the archive to {work} and verifies it, and dciab up "
              f"runs from that copy (on the appliance, dciab does that by itself once media has passed)",
              file=sys.stderr)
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
            continue
        rc = subprocess.run([str(root / "dciab"), step, *step_args(step, args.config, args)]).returncode
        if rc:
            print(f"\n{PROG}: stopped at {step} (exit {rc}). Fix what it reported above, often a value in the "
                  f"config, then run dciab up again: the finished steps go by quickly. "
                  f"Details: docs/{PAGES[step]}", file=sys.stderr)
            return rc
    print(f"\n{PROG}: {'planned' if args.print_only else 'done'}: {', '.join(steps)}"
          + ("" if args.print_only or args.until else ". MGMT manages itself; dciab status shows where it stands"))
    return 0
