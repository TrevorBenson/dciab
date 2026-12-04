#!/usr/bin/env python3
"""One DHCPv4 exchange (discover, offer, request, ack) on an interface, with the Python standard
library alone: for hosts without a DHCP client to script, such as the lab runner (Rocky Linux
10, no busybox). Test tooling: never part of the archive.

    dhcp_lease.py IFACE [--timeout SECONDS]

Run as root (a raw packet socket), on an interface without an address, usually inside a
network namespace. Sends from the interface's own MAC with the broadcast flag set, so the
server answers to the broadcast address. On an ACK prints one line, as the hosted services
job's udhcpc script does:

    ip=<address> router=<router> dns=<server> [<server>...] domain=<domain> hostname=<name>

Exit codes: 0 a lease, 1 a NAK or no answer, 2 could not run.
"""

from __future__ import annotations

import argparse
import ipaddress
import random
import socket
import struct
import sys
import time
from typing import Dict, Optional, Tuple

ETH_P_IP = 0x0800
PACKET_OUTGOING = 4
MAGIC = b"\x63\x82\x53\x63"
DISCOVER, OFFER, REQUEST, ACK, NAK = 1, 2, 3, 5, 6
# Subnet mask, router, DNS servers, host name, domain name, lease time, server ID.
PARAMS = bytes([1, 3, 6, 12, 15, 51, 54])


def checksum(data: bytes) -> int:
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    while total >> 16:
        total = (total & 0xFFFF) + (total >> 16)
    return ~total & 0xFFFF


def bootp(mac: bytes, xid: int, kind: int, extra: bytes = b"") -> bytes:
    """A BOOTREQUEST with the broadcast flag and these options after the message type."""
    head = struct.pack("!BBBBIHH4s4s4s4s16s64s128s", 1, 1, 6, 0, xid, 0, 0x8000,
                       b"\0" * 4, b"\0" * 4, b"\0" * 4, b"\0" * 4, mac.ljust(16, b"\0"), b"", b"")
    opts = bytes([53, 1, kind]) + bytes([61, 7, 1]) + mac + bytes([55, len(PARAMS)]) + PARAMS + extra
    return head + MAGIC + opts + b"\xff"


def frame(mac: bytes, payload: bytes) -> bytes:
    """Ethernet broadcast, IPv4 0.0.0.0 -> 255.255.255.255, UDP 68 -> 67 (no UDP checksum)."""
    udp = struct.pack("!HHHH", 68, 67, 8 + len(payload), 0) + payload
    ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0,
                     b"\0" * 4, b"\xff" * 4)
    ip = ip[:10] + struct.pack("!H", checksum(ip)) + ip[12:]
    return b"\xff" * 6 + mac + struct.pack("!H", ETH_P_IP) + ip + udp


def options(raw: bytes) -> Dict[int, bytes]:
    out: Dict[int, bytes] = {}
    i = 0
    while i < len(raw):
        code = raw[i]
        if code == 255:
            break
        if code == 0:
            i += 1
            continue
        if i + 1 >= len(raw):
            break
        size = raw[i + 1]
        out[code] = out.get(code, b"") + raw[i + 2:i + 2 + size]
        i += 2 + size
    return out


def parse(pkt: bytes, xid: int) -> Optional[Tuple[int, str, Dict[int, bytes]]]:
    """(message type, yiaddr, options) of a BOOTREPLY for xid in an Ethernet frame, else None."""
    if len(pkt) < 14 + 20 + 8 + 240 or struct.unpack("!H", pkt[12:14])[0] != ETH_P_IP:
        return None
    ihl = (pkt[14] & 0x0F) * 4
    if pkt[14 + 9] != 17:
        return None
    udp = 14 + ihl
    if struct.unpack("!H", pkt[udp + 2:udp + 4])[0] != 68:
        return None
    b = pkt[udp + 8:]
    if len(b) < 240 or b[0] != 2 or struct.unpack("!I", b[4:8])[0] != xid or b[236:240] != MAGIC:
        return None
    opts = options(b[240:])
    if 53 not in opts:
        return None
    return opts[53][0], str(ipaddress.IPv4Address(b[16:20])), opts


def addrs(raw: bytes) -> str:
    return " ".join(str(ipaddress.IPv4Address(raw[i:i + 4])) for i in range(0, len(raw) - 3, 4))


def summary(yiaddr: str, opts: Dict[int, bytes]) -> str:
    def text(code: int) -> str:
        return opts.get(code, b"").decode(errors="replace").rstrip("\0")
    return (f"ip={yiaddr} router={addrs(opts.get(3, b''))} dns={addrs(opts.get(6, b''))} "
            f"domain={text(15)} hostname={text(12)}")


def exchange(sock: socket.socket, mac: bytes, kind: int, extra: bytes, want: Tuple[int, ...],
             timeout: float, tries: int = 3, xid: Optional[int] = None):
    """Send, then wait for a reply of a wanted type; resend up to tries times. Returns
    (message type, yiaddr, options, xid). A REQUEST passes the OFFER's xid (RFC 2131 4.4.1)."""
    for _ in range(tries):
        xid = random.getrandbits(32) if xid is None else xid
        sock.send(frame(mac, bootp(mac, xid, kind, extra)))
        deadline = time.monotonic() + timeout
        while (left := deadline - time.monotonic()) > 0:
            sock.settimeout(left)
            try:
                pkt, where = sock.recvfrom(4096)
            except socket.timeout:
                break
            if where[2] == PACKET_OUTGOING:
                continue
            got = parse(pkt, xid)
            if got and got[0] in want:
                return (*got, xid)
    return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="dhcp_lease.py")
    ap.add_argument("iface")
    ap.add_argument("--timeout", type=float, default=4.0, help="seconds to wait for each answer")
    args = ap.parse_args(argv)
    try:
        with open(f"/sys/class/net/{args.iface}/address", encoding="ascii") as fh:
            mac = bytes.fromhex(fh.read().strip().replace(":", ""))
        sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_IP))
        sock.bind((args.iface, ETH_P_IP))
    except (OSError, ValueError) as exc:
        print(f"dhcp_lease.py: {args.iface}: {exc}", file=sys.stderr)
        return 2
    with sock:
        offer = exchange(sock, mac, DISCOVER, b"", (OFFER,), args.timeout)
        if offer is None:
            print(f"dhcp_lease.py: no offer on {args.iface}", file=sys.stderr)
            return 1
        _, yiaddr, opts, offer_xid = offer
        server = opts.get(54, b"")
        extra = bytes([50, 4]) + ipaddress.IPv4Address(yiaddr).packed
        if len(server) == 4:
            extra += bytes([54, 4]) + server
        ack = exchange(sock, mac, REQUEST, extra, (ACK, NAK), args.timeout, xid=offer_xid)
    if ack is None:
        print(f"dhcp_lease.py: no answer to the request for {yiaddr}", file=sys.stderr)
        return 1
    if ack[0] == NAK:
        print(f"dhcp_lease.py: the server refused {yiaddr} (NAK)", file=sys.stderr)
        return 1
    print(summary(ack[1], ack[2]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
