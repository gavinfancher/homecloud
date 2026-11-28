"""A pretend Proxmox, in memory, for trying the UI locally (HOMECLOUD_FAKE_PROXMOX=1, `make demo`).

Same functions as pve.py, the ones the API and worker use. VMs move through the real worker
steps, just faster: an Ubuntu VM gets its IP about 10 seconds after it starts, Windows about 30.
Two VMs homecloud didn't make are there from the start, like on the real node: a protected
"dc01" and a "k8s-cp". Nothing here touches the network, and it all resets when the process
restarts.
"""

import itertools
import threading
import time

from app import config

GB = 1024 ** 3
BOOT_SECONDS = {"ubuntu": 10, "windows": 30}


class PveError(Exception):
    pass


_lock = threading.Lock()
_vms: dict[int, dict] = {
    600: {"name": "dc01", "os": "windows", "status": "running", "started": time.time() - 86400 * 3,
          "ip": "10.0.4.200", "protected": True, "cores": 4, "memory_mb": 8192, "disk_gb": 80},
    504: {"name": "k8s-cp", "os": "ubuntu", "status": "running", "started": time.time() - 3600,
          "ip": "10.0.4.20", "protected": False, "cores": 4, "memory_mb": 4096, "disk_gb": 32},
}
_ips = (f"10.0.4.{n}" for n in itertools.count(150))


def status_by_vmid() -> dict[int, dict]:
    with _lock:
        now = time.time()
        return {vmid: {"vmid": vmid, "name": v["name"], "status": v["status"],
                       "uptime": int(now - v["started"]) if v["status"] == "running" else 0,
                       "maxcpu": v["cores"], "maxmem": v["memory_mb"] * 1024 ** 2, "maxdisk": v["disk_gb"] * GB}
                for vmid, v in _vms.items()}


def node_usage() -> dict:
    with _lock:
        running = [v for v in _vms.values() if v["status"] == "running"]
        used = sum(v["memory_mb"] for v in running) * 1024 ** 2
    return {"cpu": min(0.9, 0.04 + 0.06 * len(running)), "cpus": 32, "mem_used": used + 6 * GB,
            "mem_total": 128 * GB, "uptime": 86400 * 12}


def facts(vmid: int) -> dict:
    v = _vms[vmid]
    return {"protected": v["protected"], "windows": v["os"] == "windows", "agent": True}


def protected(vmid: int) -> bool:
    return _vms[vmid]["protected"]


def exists(vmid: int) -> bool:
    return vmid in _vms


def free_vmid(start: int, also_taken: set[int]) -> int:
    vmid = start
    while vmid in _vms or vmid in also_taken:
        vmid += 1
    return vmid


def upload_iso(filename: str, data: bytes) -> str:
    return f"{config.PROXMOX_FILE_STORAGE}:iso/{filename}"


def delete_volume(volid: str) -> None:
    pass


def _create(os: str, vmid: int, name: str, cores: int, memory_mb: int, disk_gb: int) -> None:
    time.sleep(2)  # creating takes a moment
    with _lock:
        _vms[vmid] = {"name": name, "os": os, "status": "stopped", "started": 0, "ip": None, "protected": False,
                      "cores": cores, "memory_mb": memory_mb, "disk_gb": disk_gb}


def ubuntu_image(progress=None) -> str:
    return "local:import/fake-ubuntu.qcow2"


def virtio_iso(progress=None) -> str:
    return "local:iso/fake-virtio.iso"


def create_ubuntu(vmid, name, cores, memory_mb, disk_gb, seed, image):
    _create("ubuntu", vmid, name, cores, memory_mb, disk_gb)


def create_windows(vmid, name, cores, memory_mb, disk_gb, iso, answer, virtio):
    _create("windows", vmid, name, cores, memory_mb, disk_gb)


def grow_disk(vmid: int, disk_gb: int) -> None:
    pass


def status(vmid: int) -> str:
    return _vms[vmid]["status"]


def start(vmid: int) -> None:
    with _lock:
        vm = _vms[vmid]
        if vm["status"] != "running":
            vm["status"], vm["started"] = "running", time.time()


def press_enter(vmid: int, times: int = 15) -> None:
    pass


def stop(vmid: int) -> None:
    with _lock:
        _vms[vmid]["status"] = "stopped"


shutdown = stop


def reboot(vmid: int) -> None:
    with _lock:
        _vms[vmid]["started"] = time.time()


def os_name(vmid: int) -> str | None:
    v = _vms.get(vmid)
    if not v or v["status"] != "running":
        return None
    return "Windows Server 2025 Standard" if v["os"] == "windows" else "Ubuntu 26.04.1 LTS"


def lan_ip(vmid: int) -> str | None:
    with _lock:
        vm = _vms.get(vmid)
        if not vm or vm["status"] != "running" or (not vm["ip"] and time.time() - vm["started"] < BOOT_SECONDS[vm["os"]]):
            return None
        vm["ip"] = vm["ip"] or next(_ips)
        return vm["ip"]


def eject(vmid: int, *drives: str) -> None:
    pass


def destroy(vmid: int, wait: bool = True) -> None:
    if _vms[vmid]["protected"]:
        raise PveError("can't remove VM - protection mode enabled")
    time.sleep(1)
    with _lock:
        _vms.pop(vmid, None)
