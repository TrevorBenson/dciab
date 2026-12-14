"""Whose DNS a site uses on Day 0 (ADR 0001, amendment 4).

spec.dns.servedBy is dciab (the default, also when spec.dns is absent) or site. With dciab, DCiaB
serves DNS on network.dnsServiceIPs and forwards other names to network.upstreamResolvers. With
site, spec.dns.servers are the site's resolvers, and DCiaB serves no DNS; the site's DNS holds the
few names DCiaB needs (dciab_services.render.records, without dns1 and dns2).

    resolvers(spec)            what nodes, hypervisors and DHCP clients point at
    bootstrap_resolvers(spec)  what the bootstrap host itself resolves through
"""

from __future__ import annotations

from typing import List


def site_dns(spec: dict) -> bool:
    """True when the site serves its own DNS (spec.dns.servedBy: site)."""
    return (spec.get("dns") or {}).get("servedBy") == "site"


def resolvers(spec: dict) -> List[str]:
    """The DNS servers every DNS client on the site uses: the site's, or DCiaB's service addresses."""
    if site_dns(spec):
        return list(spec["dns"]["servers"])
    return list(spec["network"]["dnsServiceIPs"])


def bootstrap_resolvers(spec: dict) -> List[str]:
    """The bootstrap host's own resolvers: the site's, or the upstream ones DCiaB's DNS forwards to."""
    if site_dns(spec):
        return list(spec["dns"]["servers"])
    return [str(d) for d in spec["network"].get("upstreamResolvers", [])]
