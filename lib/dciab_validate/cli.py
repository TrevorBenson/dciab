"""dciab validate: check a site config before anything is touched.

Exit codes: 0 valid (warnings allowed), 1 not valid, 2 could not run.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path as FsPath
from typing import List, Optional

import dciab_state

from .findings import ERROR, Finding, attach_lines, render_json, render_text

LIVE_NOTE = ("live checks (hypervisor credentials and templates, BMC Redfish, NTP, upstream DNS, "
             "unused-address probes) were not run; this run checked the file only (add --live on the site network)")


def parser() -> argparse.ArgumentParser:
    """The command's options. hack/gen_cli_docs.py renders docs/CLI.md from them."""
    parser = argparse.ArgumentParser(
        prog="dciab validate", description="Check a site config; changes nothing.",
        usage="dciab validate <config> [--output text|json] [--state DIR] [--live [--timeout SECONDS]]")
    parser.add_argument("config", nargs="?", help="path to the site config, for example ./dciab.yaml (default: the site copy, "
                        "/var/lib/dciab/site/dciab.yaml, on the bootstrap appliance only)")
    parser.add_argument("--root", required=True, help=argparse.SUPPRESS)  # set by the dciab entrypoint
    parser.add_argument("--output", choices=["text", "json"], default="text", metavar="text|json",
                        help="report format: %(choices)s (default: %(default)s)")
    parser.add_argument("--live", action="store_true",
                        help="also check the site's services over the network (hypervisor API, BMCs, NTP, DNS, "
                             "unused addresses); off by default so review works offline")
    parser.add_argument("--timeout", type=float, default=5, metavar="SECONDS",
                        help="timeout for each live request (default: %(default)s)")
    parser.add_argument("--state", metavar="DIR",
                        help="the state folder the steps use, whose install records say whether a bare site's "
                             "Proxmox VE is set up yet (default: .dciab/state next to the config; "
                             "/var/lib/dciab/work/state on the bootstrap appliance)")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser_ = parser()
    args = parser_.parse_args(argv)
    if not args.config:
        args.config = dciab_state.default_config("dciab validate")
    if args.timeout <= 0:
        parser_.error("--timeout must be more than 0")

    try:
        import jsonschema  # noqa: F401
        import yaml  # noqa: F401
    except ImportError as exc:
        print(f"dciab validate: missing Python module '{exc.name}'. Install python3-jsonschema and "
              "python3-pyyaml (the archive's rpms/ folder has them).", file=sys.stderr)
        return 2

    from . import checks, schema_check
    from .loader import LoadError, load

    root = FsPath(args.root).resolve()
    config_path = FsPath(args.config)
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"dciab validate: cannot read {config_path}: {exc.strerror}", file=sys.stderr)
        return 2

    notes: List[str] = []
    try:
        doc, lines = load(text)
    except LoadError as exc:
        findings = [Finding(ERROR, exc.path, exc.message, "fix the YAML at the line shown", exc.line)]
        print(_render(args.output, str(config_path), findings, notes))
        return 1

    findings = schema_check.check(doc, schema_check.load_schema(root))
    if findings:
        notes.append("the semantic checks (addresses, references, secrets) run once the schema errors are fixed")
    else:
        state = FsPath(args.state) if args.state else None
        more, check_notes = checks.run(doc, config_path, root, state)
        findings.extend(more)
        notes.extend(check_notes)
    if not args.live:
        notes.append(LIVE_NOTE)
    elif any(f.severity == ERROR for f in findings):
        notes.append("live checks run once the errors above are fixed")
    else:
        from . import live

        more, live_notes = live.run(doc, config_path, args.timeout, FsPath(args.state) if args.state else None, root)
        findings.extend(more)
        notes.extend(live_notes)

    findings = attach_lines(findings, lines)
    print(_render(args.output, str(config_path), findings, notes))
    return 1 if any(f.severity == ERROR for f in findings) else 0


def _render(fmt: str, name: str, findings, notes) -> str:
    return render_json(name, findings, notes) if fmt == "json" else render_text(name, findings, notes)
