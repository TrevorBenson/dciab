"""The bootstrap appliance's setup plans, from the shipped examples."""
import json

import pytest
import yaml

from conftest import ROOT, load_example
from dciab_bootstrap_host import setup
from dciab_bootstrap_host.setup import ConfigError, main, plan_admins, plan_network


def _doc(**bootstrap):
    doc = load_example("proxmox-bare")
    doc["spec"]["bootstrap"].update(bootstrap)
    return doc


def test_network_by_name_untagged():
    p = plan_network(_doc(interface="enp3s0f1", managementVLAN="untagged"))
    assert p == {
        "match": {"name": "enp3s0f1"},
        "vlan": None,
        "address": "10.30.110.5/24",
        "gateway": "10.30.110.1",
        "dns": [],                          # isolated site
        "dnsSearch": "dc3.example.com",
    }


def test_network_by_mac_tagged():
    p = plan_network(_doc(interface="B8:CA:3A:00:00:05", managementVLAN="tagged"))
    assert p["match"] == {"mac": "b8:ca:3a:00:00:05"}
    assert p["vlan"] == 110


def test_network_needs_vlan_mode():
    doc = _doc()
    doc["spec"]["bootstrap"].pop("managementVLAN", None)
    with pytest.raises(ConfigError, match="managementVLAN"):
        plan_network(doc)


def test_network_rejects_address_outside_node_network():
    with pytest.raises(ConfigError, match="outside"):
        plan_network(_doc(managementVLAN="untagged", address="10.99.0.5"))


def test_admins_merge_keys_per_user():
    doc = _doc()
    first = doc["spec"]["identity"]["initialAdmins"][0]
    doc["spec"]["identity"]["initialAdmins"].append(dict(first, sshPublicKey="ssh-ed25519 AAAAsecond second"))
    [a] = plan_admins(doc)
    assert a["username"] == "tparker"
    assert len(a["sshPublicKeys"]) == 2


def test_admins_reject_root():
    doc = _doc()
    doc["spec"]["identity"]["initialAdmins"][0]["username"] = "root"
    with pytest.raises(ConfigError, match="root"):
        plan_admins(doc)


def test_print_shows_both_plans(tmp_path, capsys):
    path = tmp_path / "dciab.yaml"
    path.write_text(yaml.safe_dump(_doc(interface="eno1", managementVLAN="tagged")))
    assert main([str(path), "--print"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["network"]["match"] == {"name": "eno1"}
    assert out["network"]["vlan"] == 110
    assert out["network"]["address"] == "10.30.110.5/24"
    assert [a["username"] for a in out["admins"]] == ["tparker"]


def test_admins_still_planned_when_network_is_not(tmp_path, capsys):
    doc = _doc()
    doc["spec"]["bootstrap"].pop("managementVLAN", None)
    path = tmp_path / "dciab.yaml"
    path.write_text(yaml.safe_dump(doc))
    assert main([str(path), "--print"]) == 1
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert out["network"] is None and out["admins"]
    assert "managementVLAN" in captured.err


def test_blocking_errors_only_cover_network_and_identity(site, monkeypatch):
    monkeypatch.setenv("DCIAB_ROOT", str(ROOT))
    doc = _doc(managementVLAN="untagged")
    doc["spec"]["hypervisors"]["hosts"][0]["bmc"]["credentials"]["password"] = {"file": "./secrets/bmc/missing"}  # not blocking
    path = site.dir / "dciab.yaml"
    path.write_text(yaml.safe_dump(doc))
    assert setup.blocking_errors(str(path)) == []
    doc["spec"]["time"]["servers"] = ["10.30.0.123"]                                # blocking
    path.write_text(yaml.safe_dump(doc))
    [err] = setup.blocking_errors(str(path))
    assert err.startswith("spec.time.servers")


def test_sync_copies_config_and_secrets_privately(tmp_path):
    usb, site = tmp_path / "usb", tmp_path / "site"
    (usb / "secrets" / "bmc").mkdir(parents=True)
    (usb / "dciab.yaml").write_text("spec: {}\n")
    (usb / "secrets" / "bmc" / "pve01").write_text("pw\n")
    (usb / "isos").mkdir()
    (usb / "isos" / "big.iso").write_text("not copied")
    assert setup.sync_site(str(usb), str(site)) is True
    assert (site / "dciab.yaml").read_text() == "spec: {}\n"
    assert (site / "dciab.yaml").stat().st_mode & 0o777 == 0o600
    assert (site / "secrets" / "bmc" / "pve01").stat().st_mode & 0o777 == 0o600
    assert site.is_symlink() and site.resolve().stat().st_mode & 0o777 == 0o700
    assert not (site / "isos").exists()
    # A second sync replaces the copy as a whole.
    (usb / "secrets" / "bmc" / "pve01").unlink()
    first = site.resolve()
    assert setup.sync_site(str(usb), str(site)) is True
    assert not (site / "secrets" / "bmc" / "pve01").exists()
    assert not first.exists()                      # the previous copy is cleaned up
    assert sorted(p.name for p in tmp_path.iterdir() if not p.name.startswith(".")) == ["site", "usb"]
    assert [p for p in tmp_path.glob(".site-*")] == [site.resolve()]   # only the current copy


def test_sync_replaces_an_old_plain_directory(tmp_path):
    usb, site = tmp_path / "usb", tmp_path / "site"
    usb.mkdir()
    (usb / "dciab.yaml").write_text("new\n")
    site.mkdir()
    (site / "dciab.yaml").write_text("old\n")
    assert setup.sync_site(str(usb), str(site)) is True
    assert site.is_symlink() and (site / "dciab.yaml").read_text() == "new\n"


def test_failed_copy_stops_setup(tmp_path, monkeypatch, capsys):
    usb = tmp_path / "usb"
    usb.mkdir()
    (usb / "dciab.yaml").write_text("spec: {}\n")

    def boom(*a, **k):
        raise OSError("read error")

    monkeypatch.setattr(setup, "sync_site", boom)
    assert main(["--usb", str(usb), "--site", str(tmp_path / "site")]) == 1
    assert "nothing changed" in capsys.readouterr().err


def test_sync_without_stick_keeps_the_copy(tmp_path):
    site = tmp_path / "site"
    site.mkdir()
    (site / "dciab.yaml").write_text("kept\n")
    assert setup.sync_site(str(tmp_path / "no-stick"), str(site)) is False
    assert (site / "dciab.yaml").read_text() == "kept\n"


def test_appliance_local_secrets_survive_a_sync(tmp_path, capsys):
    # #279: a secret DCiaB generated on the appliance (the CAPMOX token) lives in
    # <site>-local/secrets/, never on the stick, and every sync puts it over the stick's file.
    usb, site = tmp_path / "usb", tmp_path / "site"
    (usb / "secrets" / "pve").mkdir(parents=True)
    (usb / "dciab.yaml").write_text("spec: {}\n")
    (usb / "secrets" / "pve" / "token").write_text("PLACEHOLDER\n")
    assert setup.sync_site(str(usb), str(site)) is True
    local = tmp_path / "site-local" / "secrets" / "pve"
    local.mkdir(parents=True)
    (local / "token").write_text("real-secret\n")
    (local / "link").symlink_to(local / "token")            # never followed into the copy
    assert setup.sync_site(str(usb), str(site)) is True
    assert (site / "secrets" / "pve" / "token").read_text() == "real-secret\n"
    assert (site / "secrets" / "pve" / "token").stat().st_mode & 0o777 == 0o600
    assert not (site / "secrets" / "pve" / "link").exists()
    assert "kept the appliance-local secrets/pve/token" in capsys.readouterr().err
    # Without the stick's file too, and the stick is never written.
    (usb / "secrets" / "pve" / "token").unlink()
    assert setup.sync_site(str(usb), str(site)) is True
    assert (site / "secrets" / "pve" / "token").read_text() == "real-secret\n"
    assert not (usb / "secrets" / "pve" / "token").exists()


def test_a_stick_file_where_the_overlay_needs_a_folder_is_replaced(tmp_path, monkeypatch):
    # PR #280 review: the stick's secrets/pve was a file and the overlay's secrets/pve/token
    # aborted the sync (FileExistsError), so bootstrap setup stopped. The overlay wins.
    usb, site = tmp_path / "usb", tmp_path / "site"
    (usb / "secrets").mkdir(parents=True)
    (usb / "dciab.yaml").write_text("spec: {}\n")
    (usb / "secrets" / "pve").write_text("a file on the stick\n")
    (usb / "secrets" / "other").write_text("kept\n")
    assert setup.sync_site(str(usb), str(site)) is True
    first = site.resolve()
    local = tmp_path / "site-local" / "secrets" / "pve"
    local.mkdir(parents=True)
    (local / "token").write_text("real-secret\n")
    assert setup.sync_site(str(usb), str(site)) is True
    assert (site / "secrets" / "pve" / "token").read_text() == "real-secret\n"
    assert (site / "secrets" / "other").read_text() == "kept\n"
    assert (usb / "secrets" / "pve").read_text() == "a file on the stick\n"     # the stick is never written
    assert not first.exists()
    # A failure while staging still leaves the previous copy in place (the rollback).
    current = site.resolve()

    def broken(*a, **kw):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(setup.shutil, "copyfile", broken)
    with pytest.raises(OSError):
        setup.sync_site(str(usb), str(site))
    monkeypatch.undo()
    assert site.resolve() == current and (site / "secrets" / "pve" / "token").read_text() == "real-secret\n"
    assert sorted(p.name for p in tmp_path.glob(".site*")) == sorted([current.name, ".site.lock"])


def test_no_local_secrets_changes_nothing(tmp_path):
    usb, site = tmp_path / "usb", tmp_path / "site"
    usb.mkdir()
    (usb / "dciab.yaml").write_text("spec: {}\n")
    assert setup.sync_site(str(usb), str(site)) is True
    assert not (site / "secrets").exists() and not (tmp_path / "site-local").exists()


def test_a_local_secret_the_config_no_longer_names_is_warned_about(tmp_path, capsys):
    # #284: warn at sync (don't fail, don't delete) when an appliance-local secret has no source.
    usb, site = tmp_path / "usb", tmp_path / "site"
    usb.mkdir()
    (usb / "dciab.yaml").write_text(yaml.safe_dump({"spec": {"platform": {"proxmox": {"credentials": {
        "tokenSecret": {"file": "./secrets/pve/token"}}}}, "x": [{"password": {"file": f"{site}/secrets/bmc/a"}}]}}))
    local = tmp_path / "site-local" / "secrets"
    for rel in ("pve/token", "bmc/a", "old/token"):
        (local / rel).parent.mkdir(parents=True, exist_ok=True)
        (local / rel).write_text("s\n")
    assert setup.sync_site(str(usb), str(site)) is True
    err = capsys.readouterr().err
    warned = [line for line in err.splitlines() if "warning:" in line]
    assert len(warned) == 1 and "secrets/old/token has no source in dciab.yaml" in warned[0]
    assert str(local / "old" / "token") in warned[0]
    assert (local / "old" / "token").exists() and (site / "secrets" / "old" / "token").exists()
    # A config that can't be read: nothing to compare with, no warning, the sync goes on.
    (usb / "dciab.yaml").write_text("spec: [unclosed\n")
    assert setup.sync_site(str(usb), str(site)) is True
    assert "warning:" not in capsys.readouterr().err


def test_a_config_that_isnt_utf8_doesnt_stop_the_sync(tmp_path, capsys, monkeypatch):
    # PR #384 review m1: a non-UTF-8 dciab.yaml raised UnicodeDecodeError out of the boot sync.
    usb, site = tmp_path / "usb", tmp_path / "site"
    usb.mkdir()
    (usb / "dciab.yaml").write_bytes(b"spec: {name: \xff\xfe}\n")
    local = tmp_path / "site-local" / "secrets" / "pve"
    local.mkdir(parents=True)
    (local / "token").write_text("s\n")
    assert setup.sync_site(str(usb), str(site)) is True
    assert "warning:" not in capsys.readouterr().err and (site / "secrets" / "pve" / "token").exists()
    # Nothing kept: the config isn't even read.
    (usb / "dciab.yaml").write_text("spec: {}\n")
    monkeypatch.setattr(setup, "file_refs", lambda doc: pytest.fail("read the config with nothing kept"))
    assert setup.unreferenced(str(usb), str(site), []) == []
