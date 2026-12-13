"""Print the default state folder for a config: python3 -m dciab_state [--no-migrate] CONFIG
Or the appliance's site config, for a step given none: python3 -m dciab_state --site-config PROG"""
import argparse
import sys

from dciab_state import StateMigrationError, default_config, default_state

ap = argparse.ArgumentParser(prog="python3 -m dciab_state", description=__doc__)
ap.add_argument("config", nargs="?")
ap.add_argument("--no-migrate", action="store_true", help="change nothing; state inside the site is used where it is")
ap.add_argument("--site-config", metavar="PROG", help="print the appliance's site config, or say what to do (exit 2)")
args = ap.parse_args()
if args.site_config:
    print(default_config(args.site_config))
    sys.exit(0)
if not args.config:
    ap.error("give the config")
try:
    print(default_state(args.config, migrate=not args.no_migrate))
except StateMigrationError as exc:
    print(f"dciab: {exc}", file=sys.stderr)
    sys.exit(1)
