"""hack/e2e/dhcp_lease.py, the DHCP client the lab services job uses, and that job (#413)."""

import importlib.util
import ipaddress
import struct

import yaml

from conftest import ROOT

spec = importlib.util.spec_from_file_location("dhcp_lease", ROOT / "hack" / "e2e" / "dhcp_lease.py")
dl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dl)

MAC = bytes.fromhex("020000000042")


def reply(xid, kind, yiaddr="10.30.110.60", opts=b""):
    """A server's BOOTREPLY in an Ethernet frame, as Kea sends it (broadcast)."""
    b = struct.pack("!BBBBIHH4s4s4s4s16s64s128s", 2, 1, 6, 0, xid, 0, 0x8000, b"\0" * 4,
                    ipaddress.IPv4Address(yiaddr).packed, b"\0" * 4, b"\0" * 4, MAC.ljust(16, b"\0"), b"", b"")
    b += dl.MAGIC + bytes([53, 1, kind]) + opts + b"\xff"
    udp = struct.pack("!HHHH", 67, 68, 8 + len(b), 0) + b
    ip = struct.pack("!BBHHHBBH4s4s", 0x45, 0, 20 + len(udp), 0, 0, 64, 17, 0,
                     ipaddress.IPv4Address("10.30.110.5").packed, b"\xff" * 4)
    return b"\xff" * 6 + bytes.fromhex("b8ca3a000005") + struct.pack("!H", dl.ETH_P_IP) + ip + udp


def test_the_request_is_a_broadcast_bootrequest_from_the_interfaces_mac():
    f = dl.frame(MAC, dl.bootp(MAC, 0x1234, dl.DISCOVER))
    assert f[:6] == b"\xff" * 6 and f[6:12] == MAC
    ip = f[14:34]
    assert ip[9] == 17 and ip[12:16] == b"\0" * 4 and ip[16:20] == b"\xff" * 4
    assert dl.checksum(ip) == 0                                       # the header checksum holds
    assert struct.unpack("!HH", f[34:38]) == (68, 67)
    b = f[42:]
    assert b[0] == 1 and struct.unpack("!I", b[4:8])[0] == 0x1234 and struct.unpack("!H", b[10:12])[0] == 0x8000
    assert b[28:34] == MAC and b[236:240] == dl.MAGIC
    opts = dl.options(b[240:])
    assert opts[53] == bytes([dl.DISCOVER]) and opts[61] == b"\x01" + MAC and 6 in opts[55]


def test_a_reply_is_read_only_for_its_own_transaction():
    opts = (bytes([3, 4]) + bytes([10, 30, 110, 1]) + bytes([6, 8, 10, 30, 110, 53, 10, 30, 110, 54])
            + bytes([15, 15]) + b"dc3.example.com" + bytes([12, 9]) + b"console01" + bytes([54, 4, 10, 30, 110, 5]))
    got = dl.parse(reply(7, dl.ACK, opts=opts), 7)
    assert got is not None and got[0] == dl.ACK and got[1] == "10.30.110.60"
    assert dl.summary(got[1], got[2]) == ("ip=10.30.110.60 router=10.30.110.1 dns=10.30.110.53 10.30.110.54 "
                                          "domain=dc3.example.com hostname=console01")
    assert dl.parse(reply(8, dl.ACK, opts=opts), 7) is None           # another client's
    request = dl.frame(MAC, dl.bootp(MAC, 7, dl.REQUEST))
    assert dl.parse(request, 7) is None                               # our own request, looped back
    assert dl.parse(b"\0" * 40, 7) is None


def test_options_survive_padding_and_truncation():
    assert dl.options(bytes([0, 0, 53, 1, 2, 255, 53, 1, 5])) == {53: b"\x02"}
    assert dl.options(bytes([53])) == {}


def test_the_lab_job_runs_dhcp_under_selinux_enforcing_and_cleans_up():
    wf = yaml.safe_load((ROOT / ".github/workflows/lab-services.yml").read_text())
    steps = wf["jobs"]["services"]["steps"]
    runs = "\n".join(s.get("run", "") for s in steps)
    assert 'test "$mode" = Enforcing' in runs
    assert "hack/e2e/dhcp_lease.py dhcpc" in runs and ":container_t:" in runs
    assert steps[-1]["if"] == "always()" and "--down" in steps[-1]["run"] and "ip link del dciab0" in steps[-1]["run"]
    paths = wf[True]["push"]["paths"] if True in wf else wf["on"]["push"]["paths"]
    assert {"lib/steps/services.sh", "lib/dciab_services/**", "hack/e2e/dhcp_lease.py",
            "examples/proxmox-bare.yaml"} <= set(paths)


def test_the_lab_job_runs_day0_ipam_confined_and_removes_its_data():
    """ADR 0012 under SELinux: the example's ipam block uncommented, NetBox confined and seeded, a
    unit restart and a clean rerun, before the denial check; --down and the clean-ups remove it."""
    wf = yaml.safe_load((ROOT / ".github/workflows/lab-services.yml").read_text())
    job = wf["jobs"]["services"]
    assert job["timeout-minutes"] == 30
    steps = job["steps"]
    names = [s.get("name", "") for s in steps]
    i = next(n for n, name in enumerate(names) if name.startswith("Day 0 IPAM"))
    assert names.index("Kea runs confined (container_t) and hands out leases") < i < names.index("No SELinux denials for the pods")
    run = steps[i]["run"]
    for proof in ('r"^  # ipam:', "dciab-ipam-netbox --format '{{.ProcessLabel}}'", ":container_t:",
                  "api/dcim/sites/?slug=dc3", "systemctl restart dciab-ipam.service", "^ipam: NetBox unchanged"):
        assert proof in run, proof
    assert run.index("systemctl restart dciab-ipam.service") < run.index("^ipam: NetBox unchanged")
    down = steps[names.index("--down removes it all")]["run"]
    assert "dciab-ipam" in down and "dciab-ipam.kube" in down and "8000/tcp" in down
    for n in (2, len(steps) - 1):   # the leftover clean-up at the start, and the last step
        assert ".dciab/state/services/ipam-data" in steps[n]["run"], names[n]
    # Build-only still: nothing in it reaches the lab (tests/test_lab_runner.py).
    assert "LAB_NETWORK" not in (ROOT / ".github/workflows/lab-services.yml").read_text()


def test_the_request_reuses_the_offers_xid(monkeypatch, tmp_path):
    """RFC 2131 4.4.1: the selecting REQUEST carries the OFFER's xid (CodeRabbit on #420)."""
    calls = []

    def fake_exchange(sock, mac, kind, extra, want, timeout, tries=3, xid=None):
        calls.append((kind, xid))
        if kind == dl.DISCOVER:
            return (dl.OFFER, "10.30.110.100", {54: bytes([10, 30, 110, 5])}, 0xABCD)
        return (dl.ACK, "10.30.110.100", {}, xid)

    class FakeSock:
        def __init__(self, *a): pass
        def bind(self, *a): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass

    sysfs = tmp_path / "address"
    sysfs.write_text("b8:ca:3a:00:00:99\n")
    real_open = open
    monkeypatch.setattr(dl, "exchange", fake_exchange)
    monkeypatch.setattr(dl.socket, "socket", FakeSock)
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: real_open(sysfs, *a, **k)
                        if str(p).startswith("/sys/class/net/") else real_open(p, *a, **k))
    assert dl.main(["dhcpc"]) == 0
    assert calls == [(dl.DISCOVER, None), (dl.REQUEST, 0xABCD)]
