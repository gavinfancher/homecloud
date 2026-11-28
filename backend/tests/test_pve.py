from app import pve


def test_new_vms_start_at_boot(monkeypatch):
    """Every VM homecloud makes comes back by itself when the node does (after a power cut)."""
    sent = []

    class Qemu:
        def post(self, **kwargs):
            sent.append(kwargs)
            return "UPID:fake"

    class Node:
        qemu = Qemu()

    monkeypatch.setattr(pve, "node", lambda: Node())
    monkeypatch.setattr(pve, "wait_task", lambda *a, **k: None)
    pve.create_ubuntu(800, "web1", 2, 4096, 40, "homecloud:iso/seed.iso", "homecloud:import/ubuntu.qcow2")
    pve.create_windows(801, "ws9", 4, 8192, 64, "local:iso/win.iso", "homecloud:iso/answer.iso", "homecloud:iso/virtio.iso")
    assert [s["onboot"] for s in sent] == [1, 1]
