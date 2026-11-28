"""The worker: moves each VM through its steps until it's up, or deleted.

It's a loop, not a queue. Every few seconds it looks at the VMs that are `creating` or
`deleting` and does the next step for each. Every step is safe to repeat: it checks what
Proxmox already has before acting. So if the pod restarts halfway (a deploy, a node reboot),
the new one picks up where the old one stopped.

Creating:

  create      reserve a VMID, upload the seed/answer ISO, create the VM
  start       power on (Windows: press Enter at "boot from CD")
  wait        until the guest agent reports an IP: Ubuntu in a few minutes, Windows in ~20-40
  cleanup     eject the install discs and delete the uploaded ISO, then `ready`

Only one worker runs at a time, even with two pods during a rolling update: it holds a
Postgres advisory lock for as long as it runs.

Separately, every pod keeps a small cache of facts about every VM on the node (its IP, whether
it's protected), refreshed in the background, for the list in the UI. See `facts`.
"""

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime

import psycopg

from app import config, db, media, pve

log = logging.getLogger("homecloud.worker")

LOCK_ID = 0x686F6D65  # "home"
TICK = 5
FACTS_EVERY = 30
# How long a VM may sit on one step before it's marked failed.
TIMEOUTS = {
    ("ubuntu", "create"): 60 * 60,  # the first one downloads the cloud image
    ("ubuntu", "wait"): 20 * 60,
    ("windows", "create"): 60 * 60,  # the first one downloads the VirtIO ISO
    ("windows", "wait"): 90 * 60,
}
DEFAULT_TIMEOUT = 15 * 60


def _seed_volid(vmid: int) -> str:
    return f"{config.PROXMOX_FILE_STORAGE}:iso/{media.seed_iso_name(vmid)}"


# ---------- the VM's log ----------

_LEVELS = {"info": logging.INFO, "warn": logging.WARNING, "error": logging.ERROR}


def note(vm: dict, message: str, level: str = "info") -> None:
    """One line in the VM's log (the Log panel in the UI), and in the pod's log."""
    log.log(_LEVELS[level], "%s: %s", vm["name"], message)
    try:
        db.add_event(vm["name"], message[:4000], level)
    except Exception:
        log.exception("couldn't save a log line for %s", vm["name"])


def took(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60}m {seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


@contextmanager
def doing(vm: dict, what: str):
    """Log *what* is starting, then that it finished and how long it took. (A failure is logged
    by tick(), with the error.)"""
    note(vm, f"{what}…")
    began = time.monotonic()
    yield
    note(vm, f"↳ done in {took(time.monotonic() - began)}")


# ---------- creating ----------

def step_create(vm: dict) -> bool:
    vmid = vm["vmid"]
    spec = f"{vm['cores']} vCPU, {vm['memory_mb'] // 1024} GB memory, {vm['disk_gb']} GB disk"
    if vmid is None:
        vmid = pve.free_vmid(config.VMID_START, db.used_vmids())
        # Saved before anything is made, so a retry (or a delete) finds the same VM.
        if not db.update_vm(vm["name"], only_if="creating", vmid=vmid):
            return False  # deleted meanwhile
        note(vm, f"Reserved VM ID {vmid}")
    progress = lambda line: note(vm, line)  # noqa: E731
    if pve.exists(vmid):
        note(vm, f"VM {vmid} already exists from an earlier try; finishing it")
    elif vm["os"] == "ubuntu":
        with doing(vm, "Getting the Ubuntu 26.04 cloud image"):
            image = pve.ubuntu_image(progress)
        with doing(vm, "Uploading the cloud-init seed ISO (hostname, SSH keys, guest agent)"):
            seed = pve.upload_iso(media.seed_iso_name(vmid), media.ubuntu_seed(vm["name"]))
        with doing(vm, f"Creating VM {vmid} ({spec}) with the cloud image as its disk"):
            pve.create_ubuntu(vmid, vm["name"], vm["cores"], vm["memory_mb"], vm["disk_gb"], seed, image)
    else:
        t = db.get_template(vm["template"])
        with doing(vm, "Getting the VirtIO drivers ISO"):
            virtio = pve.virtio_iso(progress)
        with doing(vm, f"Uploading the answer ISO (autounattend.xml, edition {t['image_index']}, setup script)"):
            answer = pve.upload_iso(media.seed_iso_name(vmid), media.windows_answer(vm["name"], t["image_index"]))
        with doing(vm, f"Creating VM {vmid} ({spec}; {t['iso']}; UEFI, Secure Boot, TPM 2.0)"):
            pve.create_windows(vmid, vm["name"], vm["cores"], vm["memory_mb"], vm["disk_gb"], t["iso"], answer, virtio)
    if vm["os"] == "ubuntu":
        with doing(vm, f"Growing the disk to {vm['disk_gb']} GB"):
            pve.grow_disk(vmid, vm["disk_gb"])
    return True


def step_start(vm: dict) -> bool:
    if pve.status(vm["vmid"]) == "running":
        note(vm, "Already running")
        return True
    with doing(vm, "Powering on"):
        pve.start(vm["vmid"])
    if vm["os"] == "windows":
        with doing(vm, "Pressing Enter for “Press any key to boot from CD or DVD”"):
            pve.press_enter(vm["vmid"])
    return True


WAIT_REPORT = 120  # seconds between "still waiting" lines
_wait_reported: dict[str, int] = {}


def step_wait(vm: dict) -> bool:
    name = vm["name"]
    waited = (datetime.now(UTC) - vm["step_started"]).total_seconds()
    if name not in _wait_reported:
        expect = "a minute or two" if vm["os"] == "ubuntu" else "20–40 minutes while Windows installs"
        resumed = " (resumed after a restart)" if waited > 30 else ""
        note(vm, f"Waiting for the guest agent to report an IP: usually {expect}{resumed}")
        _wait_reported[name] = int(waited // WAIT_REPORT)
    ip = pve.lan_ip(vm["vmid"])
    if ip:
        _wait_reported.pop(name, None)
        db.update_vm(name, only_if="creating", ip=ip)
        note(vm, f"Guest agent reports {ip} (after {took(waited)})")
        return True
    if int(waited // WAIT_REPORT) > _wait_reported[name]:
        _wait_reported[name] = int(waited // WAIT_REPORT)
        power = pve.status(vm["vmid"])
        why = "no answer from the guest agent yet" if power == "running" else f"the VM is {power}"
        note(vm, f"Still waiting for an IP after {took(waited)}: {why}", "info" if power == "running" else "warn")
    return False


def step_cleanup(vm: dict) -> bool:
    drives = ["ide2"] if vm["os"] == "ubuntu" else ["ide0", "ide1", "ide2"]
    with doing(vm, "Ejecting the install discs and deleting the uploaded ISO"):
        pve.eject(vm["vmid"], *drives)
        pve.delete_volume(_seed_volid(vm["vmid"]))
    return True


STEPS = {
    "create": (step_create, "start"),
    "start": (step_start, "wait"),
    "wait": (step_wait, "cleanup"),
    "cleanup": (step_cleanup, None),
}


def advance(vm: dict) -> None:
    """Do the VM's current step; on success move to the next one, or to `ready`."""
    fn, nxt = STEPS[vm["step"]]
    if fn(vm):
        if nxt:
            db.update_vm(vm["name"], only_if="creating", step=nxt)
        else:
            db.update_vm(vm["name"], only_if="creating", state="ready", step="done", error=None)
            age = (datetime.now(UTC) - vm["created_at"]).total_seconds()
            note(vm, f"Ready, {took(age)} after it was asked for")
        return
    limit = TIMEOUTS.get((vm["os"], vm["step"]), DEFAULT_TIMEOUT)
    if (datetime.now(UTC) - vm["step_started"]).total_seconds() > limit:
        raise TimeoutError(f"Still on '{vm['step']}' after {limit // 60} minutes")


# ---------- deleting ----------

def remove(vm: dict) -> None:
    vmid = vm["vmid"]
    if vmid is not None and pve.exists(vmid):
        # Checked before stopping it: Proxmox would refuse the delete anyway, but only after
        # the stop.
        if pve.protected(vmid):
            raise pve.PveError(f"VM {vmid} has Protection on in Proxmox; refusing to delete it")
        with doing(vm, f"Stopping and destroying VM {vmid} and its disks"):
            pve.stop(vmid)
            pve.destroy(vmid)
    if vmid is not None:
        pve.delete_volume(_seed_volid(vmid))
    db.delete_vm_row(vm["name"])  # its log goes with it
    log.info("%s: deleted", vm["name"])


# ---------- the loop ----------

def _record_failure(vm: dict, e: Exception) -> None:
    if vm["state"] == "creating":
        note(vm, f"Failed at '{vm['step']}': {e}", "error")
        db.update_vm(vm["name"], only_if="creating", state="failed", error=f"{vm['step']}: {e}"[:500])
    else:
        # A failed delete stays `deleting` and is retried every few seconds: log it once per
        # new error, not on every retry.
        error = f"delete: {e}"[:500]
        if error != vm["error"]:
            note(vm, f"Delete failed; retrying every {TICK}s until it works: {e}", "error")
        db.update_vm(vm["name"], error=error)
    task_log = getattr(e, "log", None)
    if task_log and (vm["state"] == "creating" or f"delete: {e}"[:500] != vm["error"]):
        note(vm, "Proxmox's task log ended with:\n" + "\n".join(task_log), "error")


# Ready VMs missing from Proxmox, and how many checks in a row they've been missing.
_missing: dict[str, int] = {}


def forget_deleted() -> None:
    """A VM homecloud made, then deleted in Proxmox (not through homecloud): drop its row, so the
    list matches Proxmox. Only `ready` ones (a VM being made may not exist yet, and a failed one is
    kept to show why), and only once it's missing on two checks in a row, so one odd answer from
    Proxmox can't wipe anything."""
    ready = db.vms_in("ready")
    if not ready:
        return
    live = pve.status_by_vmid()  # raises if Proxmox can't be reached: then nothing is dropped
    gone = {vm["name"] for vm in ready if vm["vmid"] and vm["vmid"] not in live}
    for name in list(_missing):
        if name not in gone:
            del _missing[name]
    for vm in ready:
        if vm["name"] not in gone:
            continue
        _missing[vm["name"]] = _missing.get(vm["name"], 0) + 1
        if _missing[vm["name"]] >= 2:
            log.info("%s: VM %s is gone from Proxmox; forgetting it", vm["name"], vm["vmid"])
            db.delete_vm_row(vm["name"])
            del _missing[vm["name"]]


def tick() -> None:
    try:
        forget_deleted()
    except Exception:
        log.warning("couldn't check for VMs deleted in Proxmox", exc_info=True)
    for vm in db.vms_in("creating", "deleting"):
        try:
            if vm["state"] == "deleting":
                remove(vm)
            else:
                advance(vm)
        except Exception as e:
            log.exception("%s: %s failed", vm["name"], vm["step"])
            _record_failure(vm, e)


def run(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            # A connection of its own, holding the lock for as long as this loop runs.
            with psycopg.connect(config.DATABASE_URL, autocommit=True) as lock_conn:
                if not lock_conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_ID,)).fetchone()[0]:
                    stop.wait(TICK)
                    continue
                log.info("worker running")
                while not stop.is_set():
                    tick()
                    lock_conn.execute("SELECT 1")  # notice a dropped connection (and lost lock)
                    stop.wait(TICK)
        except Exception:
            log.exception("worker loop error; retrying")
            stop.wait(TICK)


# ---------- facts about every VM, for the list ----------

# {vmid: {"ip", "os_name", "protected", "windows"}}, for every VM on the node. Kept in memory: it's only
# for showing, and rebuilt within FACTS_EVERY seconds of a pod starting. Asking a guest agent
# that isn't running can take several seconds, so this runs on its own thread, not in the
# request or the worker loop.
facts: dict[int, dict] = {}


def _facts_for(vmid: int, running: bool) -> dict:
    f = pve.facts(vmid)
    ask = running and f["agent"]
    return {"ip": pve.lan_ip(vmid) if ask else None, "os_name": pve.os_name(vmid) if ask else None,
            "protected": f["protected"], "windows": f["windows"]}


def refresh_facts() -> None:
    vms = pve.status_by_vmid()
    with ThreadPoolExecutor(8) as pool:
        found = dict(zip(vms, pool.map(lambda v: _safe_facts(v, vms[v].get("status") == "running"), vms)))
    for vmid, f in found.items():
        # A stopped VM's agent can't answer; keep the OS name from when it was running.
        if f is not None and not f.get("os_name"):
            f["os_name"] = facts.get(vmid, {}).get("os_name")
    facts.clear()
    facts.update({vmid: f for vmid, f in found.items() if f is not None})


def _safe_facts(vmid: int, running: bool) -> dict | None:
    try:
        return _facts_for(vmid, running)
    except Exception:
        log.warning("couldn't read VM %s", vmid, exc_info=True)
        return facts.get(vmid)


def run_facts(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            refresh_facts()
        except Exception:
            log.warning("couldn't refresh VM facts", exc_info=True)
        stop.wait(FACTS_EVERY)


def start_thread() -> threading.Event:
    stop = threading.Event()
    threading.Thread(target=run, args=(stop,), name="worker", daemon=True).start()
    threading.Thread(target=run_facts, args=(stop,), name="facts", daemon=True).start()
    return stop
