"""The records the site's DNS must hold (spec.dns.servedBy site; ADR 0001, amendment 4), checked
on each of its servers. One check for every step that asks: seed and the services' ready step
(before anything needs a name), status, and validate --live (which formats its own findings).

A records are required: nodes reach the seed registry, and the steps reach the hypervisors, by
name. PTRs are reported, never required: nothing in Day 0 needs them.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

import dciab_dns

from . import probe, render


@dataclass
class Server:
    server: str
    answered: bool = True
    missing: List[str] = field(default_factory=list)   # "fqdn (what it gave, not addr)"
    no_ptr: List[str] = field(default_factory=list)    # "addr -> fqdn"


Resolve = Callable[[str, str, str], Optional[List[str]]]   # (server, name, type) -> answers or None


def check_server(doc: dict, server: str, timeout: float = 2.0, resolve: Optional[Resolve] = None) -> Server:
    ask = resolve or (lambda srv, name, qtype: probe.dns(srv, name, qtype, timeout))
    domain = doc["spec"]["network"]["domain"].rstrip(".")
    out = Server(server)
    for name, addr, ptr in render.records(doc):
        fqdn = f"{name}.{domain}"
        got = ask(server, fqdn, "A")
        if got is None:
            return Server(server, answered=False)
        if got != [addr]:
            out.missing.append(f"{fqdn} ({', '.join(got) or 'no address'}, not {addr})")
        elif ptr and render.in_node_network(doc, addr) \
                and ask(server, probe.reverse_name(addr), "PTR") != [fqdn]:
            out.no_ptr.append(f"{addr} -> {fqdn}")
    return out


def check(doc: dict, timeout: float = 2.0, servers: Optional[List[str]] = None,
          resolve: Optional[Resolve] = None) -> List[Server]:
    return [check_server(doc, s, timeout, resolve) for s in (servers or dciab_dns.resolvers(doc["spec"]))]


def wait(doc: dict, timeout: float) -> List[Server]:
    """check, retried with backoff while a server doesn't answer at all (a missing record
    won't appear by itself, so that is final at once)."""
    deadline = time.monotonic() + timeout
    delays = probe.backoff()
    while True:
        results = check(doc)
        if all(r.answered for r in results) or not probe.wait(deadline, delays):
            return results


def failures(results: List[Server]) -> List[str]:
    """One line per server that doesn't answer or lacks an A record; PTRs aren't failures."""
    out = []
    for r in results:
        if not r.answered:
            out.append(f"{r.server} doesn't answer DNS")
        elif r.missing:
            out.append(f"{r.server} doesn't hold {'; '.join(r.missing)}")
    return out


def records_text(doc: dict, indent: str = "  ") -> str:
    """The records as zone-file lines, for the site's DNS team."""
    return "\n".join(indent + line for line in render.site_zone(doc))
