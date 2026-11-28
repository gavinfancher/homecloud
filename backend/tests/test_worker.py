from app import db, provision
from app.pve import PveError


def run_until_settled(fake_pve, ticks=10):
    for _ in range(ticks):
        provision.tick()


def test_ubuntu_goes_to_ready(anon, fake_pve):
    db.add_vm("web1", "ubuntu", 2, 4096, 40)
    provision.tick()  # create
    vm = db.get_vm("web1")
    assert vm["vmid"] == 700 and vm["step"] == "start"
    assert fake_pve.isos == {"homecloud:iso/homecloud-700-seed.iso"}
    assert fake_pve.vms[700]["grown_to"] == 40

    provision.tick()  # start
    provision.tick()  # wait: no IP yet
    assert db.get_vm("web1")["step"] == "wait"

    fake_pve.agent_ip = "10.0.4.77"
    provision.tick()  # wait: IP
    provision.tick()  # cleanup
    vm = db.get_vm("web1")
    assert (vm["state"], vm["ip"]) == ("ready", "10.0.4.77")
    assert fake_pve.isos == set()  # seed deleted
    assert fake_pve.vms[700]["cds"] == {}  # and ejected


def test_windows_uses_its_template(anon, fake_pve):
    db.update_template("server2025", iso="local:iso/Server-new.iso", image_index=4)
    db.add_vm("dc02", "server2025", 4, 8192, 80)
    assert db.get_vm("dc02")["os"] == "windows"
    provision.tick()  # create
    assert fake_pve.vms[700]["cds"]["ide2"] == "local:iso/Server-new.iso"
    assert "edition 4" in "\n".join(e["message"] for e in db.events("dc02"))


def test_create_is_resumable(anon, fake_pve):
    """A restart after the VM was made, but before the step was recorded, doesn't make another."""
    db.add_vm("web1", "ubuntu", 2, 4096, 40)
    provision.tick()
    db.update_vm("web1", step="create")  # pretend the step change was lost
    provision.tick()
    assert list(fake_pve.vms) == [700]


def test_vmids_skip_taken(anon, fake_pve):
    fake_pve.vms[700] = {"name": "other", "status": "running"}
    db.add_vm("web1", "ubuntu", 1, 2048, 20)
    provision.tick()
    assert db.get_vm("web1")["vmid"] == 701


def test_delete(anon, fake_pve):
    db.add_vm("web1", "ubuntu", 2, 4096, 40)
    run_until_settled(fake_pve, 2)
    db.update_vm("web1", state="deleting")
    provision.tick()
    assert db.get_vm("web1") is None
    assert fake_pve.vms == {}


def test_delete_mid_create_wins(anon, fake_pve):
    db.add_vm("web1", "ubuntu", 2, 4096, 40)
    provision.tick()
    db.update_vm("web1", state="deleting")
    provision.tick()
    assert db.get_vm("web1") is None and fake_pve.vms == {}


def test_never_deletes_protected_vm(anon, fake_pve):
    db.add_vm("web1", "ubuntu", 2, 4096, 40)
    run_until_settled(fake_pve, 2)
    fake_pve.vms[700]["protected"] = True
    db.update_vm("web1", state="deleting")
    provision.tick()
    assert fake_pve.vms[700]["status"] == "running"  # not even stopped
    assert "Protection" in db.get_vm("web1")["error"]


def test_failure_is_recorded(anon, fake_pve, monkeypatch):
    def boom(*a):
        raise RuntimeError("no space left")
    monkeypatch.setattr(fake_pve, "create_ubuntu", boom)
    db.add_vm("web1", "ubuntu", 2, 4096, 40)
    provision.tick()
    vm = db.get_vm("web1")
    assert vm["state"] == "failed" and "no space left" in vm["error"]


def test_log_tells_the_story(anon, fake_pve):
    db.add_vm("web1", "ubuntu", 2, 4096, 40)
    for _ in range(3):
        provision.tick()  # create, start, wait (no IP yet)
    fake_pve.agent_ip = "10.0.4.77"
    provision.tick()  # wait: IP
    provision.tick()  # cleanup
    text = "\n".join(e["message"] for e in db.events("web1"))
    for expected in ("Reserved VM ID 700", "Creating VM 700", "Growing the disk", "Powering on",
                     "Waiting for the guest agent", "Guest agent reports 10.0.4.77", "Ejecting", "Ready"):
        assert expected in text
    assert db.list_vms()[0]["last_event"].startswith("Ready")


def test_failed_task_log_is_kept(anon, fake_pve):
    """When a Proxmox task fails, the end of its own log (usually the real reason) is saved too."""
    def broken(*args):
        raise PveError("Proxmox task failed: unable to create VM 700", log=["line 1", "TASK ERROR: no space"])

    fake_pve.create_ubuntu = broken
    db.add_vm("web1", "ubuntu", 2, 4096, 40)
    provision.tick()
    events = db.events("web1")
    assert db.get_vm("web1")["state"] == "failed"
    assert events[-2]["level"] == "error" and "unable to create VM 700" in events[-2]["message"]
    assert "TASK ERROR: no space" in events[-1]["message"]


def test_failed_delete_logged_once(anon, fake_pve):
    db.add_vm("web1", "ubuntu", 2, 4096, 40)
    provision.tick()
    fake_pve.destroy = lambda vmid, wait=True: (_ for _ in ()).throw(RuntimeError("403 Forbidden"))
    db.update_vm("web1", state="deleting")
    for _ in range(3):
        provision.tick()
    assert sum("Delete failed" in e["message"] for e in db.events("web1")) == 1


def test_facts_cover_every_vm(anon, fake_pve):
    fake_pve.vms[600] = {"name": "dc01", "status": "running", "protected": True, "windows": True}
    fake_pve.vms[504] = {"name": "k8s-cp", "status": "stopped"}
    fake_pve.agent_ip = "10.0.4.200"
    fake_pve.os_name = lambda vmid: "Windows Server 2025 Standard"
    provision.refresh_facts()
    assert provision.facts[600] == {"ip": "10.0.4.200", "os_name": "Windows Server 2025 Standard",
                                    "protected": True, "windows": True}
    assert provision.facts[504]["ip"] is None  # stopped: the agent isn't asked

    # Stopped later: the agent can't answer, but the OS name it gave is kept.
    fake_pve.vms[600]["status"] = "stopped"
    provision.refresh_facts()
    assert provision.facts[600]["os_name"] == "Windows Server 2025 Standard"


def test_forgets_vms_deleted_in_proxmox(anon, fake_pve):
    """Deleted in the Proxmox UI, not homecloud: the row goes, but only on the second check."""
    db.add_vm("gone", "ubuntu", 2, 4096, 40, vmid=710)
    db.update_vm("gone", state="ready", step="done")
    db.add_vm("here", "ubuntu", 2, 4096, 40, vmid=711)
    db.update_vm("here", state="ready", step="done")
    fake_pve.vms[711] = {"name": "here", "status": "running"}
    db.add_vm("making", "ubuntu", 2, 4096, 40)  # no VM yet: must be left alone

    provision.forget_deleted()
    assert db.get_vm("gone") is not None  # one miss isn't enough
    provision.forget_deleted()
    assert db.get_vm("gone") is None
    assert db.get_vm("here") is not None and db.get_vm("making") is not None


def test_forgets_nothing_when_proxmox_is_down(anon, fake_pve, monkeypatch):
    db.add_vm("web1", "ubuntu", 2, 4096, 40, vmid=710)
    db.update_vm("web1", state="ready", step="done")

    def down():
        raise RuntimeError("no route to host")

    monkeypatch.setattr(fake_pve, "status_by_vmid", down)
    for _ in range(3):
        provision.tick()
    assert db.get_vm("web1") is not None
