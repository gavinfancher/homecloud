"""homecloud: make VMs on Proxmox from templates, and see and power every VM on the node.

One image: this app serves the API under /api and the pages (frontend/static) at everything
else, on homecloud.ui.gavinf.com (LAN and tailnet only: Caddy -> Traefik -> here). Every /api
call except signing in needs a session token (auth.py). Creating and deleting VMs is done by the worker
(provision.py), in the background; the API only records what was asked for.
"""

import logging
import re
from contextlib import asynccontextmanager

import psycopg

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import auth, config, db, provision, pve

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

if config.FAKE_PROXMOX:
    from app import fake_pve as pve  # noqa: F811

    provision.pve = pve

if not config.LOCAL and not config.ADMIN_PASSWORD_HASH:
    raise RuntimeError("Set HOMECLOUD_ADMIN_PASSWORD_HASH (make one with: uv run python -m app.auth)")

# Lowercase letters, digits and hyphens, starting with a letter. 15 characters at most, the
# limit on a Windows computer name, so one rule works for both.
NAME = re.compile(r"[a-z]([a-z0-9-]{0,13}[a-z0-9])?")
# The least each kind of template will install on.
MINIMUMS = {"ubuntu": {"memory_gb": 1, "disk_gb": 10}, "windows": {"memory_gb": 4, "disk_gb": 64}}
LIMITS = {"cores": 16, "memory_gb": 64, "disk_gb": 1000}

@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_schema()
    stop = provision.start_thread()
    yield
    stop.set()


app = FastAPI(title="homecloud", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


def bearer(request: Request) -> str | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else None


OPEN_API = {"/api/login", "/api/session"}


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    if (not config.LOCAL and path.startswith("/api/") and path not in OPEN_API
            and request.method != "OPTIONS"):
        if not await run_in_threadpool(auth.valid_session, bearer(request)):
            return JSONResponse({"detail": "Sign in first"}, status_code=401)
    response = await call_next(request)
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    else:
        # The pages aren't fingerprinted, so the browser checks for a newer copy every time
        # (a cheap 304 when nothing changed). A deploy shows up on the next load.
        response.headers.setdefault("Cache-Control", "no-cache")
    return response


# ---------- health ----------

@app.get("/healthz")
def healthz():
    """Is the process up. Never touches the database, so a database blip doesn't restart it."""
    return {"status": "ok"}


@app.get("/readyz")
def readyz():
    try:
        db.ping()
    except Exception:
        raise HTTPException(503, "database unreachable") from None
    return {"status": "ready"}


# ---------- sign-in ----------

class LoginBody(BaseModel):
    password: str


def client_ip(request: Request) -> str:
    # uvicorn's --proxy-headers fills this in from Traefik's X-Forwarded-For.
    return request.client.host if request.client else ""


@app.post("/api/login")
def login(request: Request, body: LoginBody):
    ip = client_ip(request)
    if auth.throttled(ip):
        raise HTTPException(429, "Too many wrong passwords. Try again in 15 minutes.")
    if not auth.check_password(body.password):
        auth.record_failure(ip)
        raise HTTPException(401, "Wrong password")
    return {"token": auth.start_session(), "days": auth.SESSION_DAYS}


@app.post("/api/logout")
def logout(request: Request):
    auth.end_session(bearer(request))
    return {"ok": True}


@app.get("/api/session")
def session(request: Request):
    signed_in = config.LOCAL or auth.valid_session(bearer(request))
    return {"signed_in": signed_in}


# ---------- templates ----------

def _template_view(t: dict) -> dict:
    return {**t, "min_memory_gb": MINIMUMS[t["kind"]]["memory_gb"], "min_disk_gb": MINIMUMS[t["kind"]]["disk_gb"]}


@app.get("/api/config")
def get_config():
    return {"templates": [_template_view(t) for t in db.templates()], "limits": LIMITS,
            "proxmox_ui": config.PROXMOX_UI, "proxmox_node": config.PROXMOX_NODE,
            "windows_ready": bool(config.WINDOWS_ADMIN_PASSWORD), "ubuntu_ready": bool(config.SSH_KEYS)}


def _check_size(kind: str, label: str, cores: int, memory_gb: int, disk_gb: int) -> None:
    low = MINIMUMS[kind]
    if not 1 <= cores <= LIMITS["cores"]:
        raise HTTPException(400, f"Cores must be 1-{LIMITS['cores']}")
    if not low["memory_gb"] <= memory_gb <= LIMITS["memory_gb"]:
        raise HTTPException(400, f"Memory must be {low['memory_gb']}-{LIMITS['memory_gb']} GB for {label}")
    if not low["disk_gb"] <= disk_gb <= LIMITS["disk_gb"]:
        raise HTTPException(400, f"Disk must be {low['disk_gb']}-{LIMITS['disk_gb']} GB for {label}")


class TemplateBody(BaseModel):
    label: str
    cores: int
    memory_gb: int
    disk_gb: int
    iso: str | None = None
    image_index: int | None = None


ISO = re.compile(r"[a-z0-9][a-z0-9_.-]*:iso/[^/\s]+\.iso", re.IGNORECASE)


@app.put("/api/templates/{id}")
def update_template(id: str, body: TemplateBody):
    t = db.get_template(id)
    if not t:
        raise HTTPException(404, "No such template")
    label = body.label.strip()
    if not 1 <= len(label) <= 40:
        raise HTTPException(400, "Give it a name, 40 characters at most")
    _check_size(t["kind"], label, body.cores, body.memory_gb, body.disk_gb)
    fields = {"label": label, "cores": body.cores, "memory_gb": body.memory_gb, "disk_gb": body.disk_gb}
    if t["kind"] == "windows":
        iso = (body.iso or "").strip()
        if not ISO.fullmatch(iso):
            raise HTTPException(400, "ISO looks like local:iso/WinServer2025-eval.iso")
        if not body.image_index or not 1 <= body.image_index <= 20:
            raise HTTPException(400, "Edition is the image index in install.wim, 1-20")
        fields |= {"iso": iso, "image_index": body.image_index}
    db.update_template(id, **fields)
    return _template_view(db.get_template(id))


# ---------- the node ----------

@app.get("/api/node")
def get_node():
    """CPU and memory in use on the Proxmox node, for the sidebar. None when Proxmox can't be
    reached, or the token can't read node status (it needs Sys.Audit on /nodes)."""
    try:
        return {"node": config.PROXMOX_NODE, "usage": pve.node_usage()}
    except Exception:
        logging.getLogger("homecloud").info("Node status unavailable", exc_info=True)
        return {"node": config.PROXMOX_NODE, "usage": None}


# ---------- VMs ----------
#
# The list is every VM on the node, whoever made it. The ones homecloud made (a row in `vms`)
# also carry where their create or delete is up to, and a log.

GB = 1024 ** 3


def _view(vmid: int | None, live: dict | None, row: dict | None, names: dict[str, str]) -> dict:
    live, f = live or {}, provision.facts.get(vmid, {}) if vmid else {}
    view = {
        "vmid": vmid, "name": live.get("name") or (row or {}).get("name"),
        "power": live.get("status"), "uptime": live.get("uptime", 0),
        "cores": live.get("maxcpu"), "memory_gb": round(live.get("maxmem", 0) / GB) or None,
        "disk_gb": round(live.get("maxdisk", 0) / GB) or None,
        "ip": f.get("ip"), "protected": f.get("protected", False), "windows": f.get("windows"),
        "homecloud": row is not None, "state": "ready", "label": f.get("os_name"),
    }
    if row:
        view |= {
            "state": row["state"], "step": row["step"], "error": row["error"],
            "os": row["os"], "windows": row["os"] == "windows",
            "label": f.get("os_name") or names.get(row["template"]),
            "ip": view["ip"] or row["ip"], "created_at": row["created_at"].isoformat(),
            "last_event": row.get("last_event"), "last_level": row.get("last_level"),
        }
        if not live:  # not made yet, or already gone: what was asked for
            view |= {"name": row["name"], "cores": row["cores"], "memory_gb": row["memory_mb"] // 1024,
                     "disk_gb": row["disk_gb"]}
    return view


@app.get("/api/vms")
def list_vms():
    rows = {r["vmid"]: r for r in db.list_vms()}
    names = {t["id"]: t["label"] for t in db.templates()}
    try:
        live = pve.status_by_vmid()
        reachable = True
    except Exception:
        logging.getLogger("homecloud").warning("Proxmox unreachable", exc_info=True)
        live, reachable = {}, False
    vms = [_view(vmid, info, rows.get(vmid), names) for vmid, info in live.items()]
    # Ours, but not (or no longer) on Proxmox: being made, failed early, or being deleted.
    vms += [_view(vmid, None, row, names) for vmid, row in rows.items() if vmid not in live]
    vms.sort(key=lambda v: v["vmid"] or 0)
    return {"proxmox": reachable, "vms": vms}


class NewVM(BaseModel):
    name: str
    template: str
    cores: int
    memory_gb: int
    disk_gb: int


@app.post("/api/vms", status_code=201)
def create_vm(body: NewVM):
    name = body.name.strip().lower()
    if not NAME.fullmatch(name):
        raise HTTPException(400, "Names are 1-15 lowercase letters, digits or hyphens, starting with a letter")
    t = db.get_template(body.template)
    if not t:
        raise HTTPException(400, "No such template")
    _check_size(t["kind"], t["label"], body.cores, body.memory_gb, body.disk_gb)
    if t["kind"] == "windows" and not config.WINDOWS_ADMIN_PASSWORD:
        raise HTTPException(400, "Set HOMECLOUD_WINDOWS_ADMIN_PASSWORD first")
    if t["kind"] == "ubuntu" and not config.SSH_KEYS:
        raise HTTPException(400, "Set HOMECLOUD_SSH_KEYS first, or you couldn't sign in to it")
    if db.get_vm(name):
        raise HTTPException(409, f"There's already a VM called {name}")
    # The VM ID is picked now, so the VM can be found by it from the start.
    try:
        vmid = pve.free_vmid(config.VMID_START, db.used_vmids())
        db.add_vm(name, t["id"], body.cores, body.memory_gb * 1024, body.disk_gb, vmid)
    except db.Exists:
        raise HTTPException(409, f"There's already a VM called {name}") from None
    except psycopg.errors.UniqueViolation:
        raise HTTPException(409, "Another VM just took that VM ID; try again") from None
    db.add_event(name, f"Asked for: {t['label']}, {body.cores} vCPU, {body.memory_gb} GB memory, "
                       f"{body.disk_gb} GB disk; VM ID {vmid}")
    return {"vmid": vmid, "name": name}


def _power(vmid: int, verb: str, fn) -> dict:
    row = db.get_vm_by_vmid(vmid)
    if row and row["state"] != "ready":
        raise HTTPException(409, f"{row['name']} is {row['state']}")
    if not row and vmid not in pve.status_by_vmid():
        raise HTTPException(404, "No such VM")
    try:
        fn(vmid)
    except Exception as e:
        if row:
            db.add_event(row["name"], f"{verb} failed: {e}", "error")
        raise HTTPException(502, f"{verb} failed: {e}") from None
    if row:
        db.add_event(row["name"], f"{verb}: done")
    return {"ok": True}


@app.post("/api/vms/{vmid}/start")
def start_vm(vmid: int):
    return _power(vmid, "Start", pve.start)


@app.post("/api/vms/{vmid}/shutdown")
def shutdown_vm(vmid: int):
    return _power(vmid, "Shut down", pve.shutdown)


@app.post("/api/vms/{vmid}/reboot")
def reboot_vm(vmid: int):
    return _power(vmid, "Reboot", pve.reboot)


@app.delete("/api/vms/{vmid}", status_code=202)
def delete_vm(vmid: int):
    """Any VM, unless it has Protection on in Proxmox.

    One homecloud made goes to the worker, which also cleans up its install ISO and log. Any
    other is stopped and handed to Proxmox to delete, here and now.
    """
    row = db.get_vm_by_vmid(vmid)
    exists = vmid in pve.status_by_vmid()
    if not row and not exists:
        raise HTTPException(404, "No such VM")
    if exists and pve.protected(vmid):
        raise HTTPException(409, f"VM {vmid} has Protection on in Proxmox (Options → Protection)")
    if row:
        db.update_vm(row["name"], state="deleting", error=None)
        db.add_event(row["name"], "Delete asked for")
        return {"ok": True}
    try:
        pve.stop(vmid)
        pve.destroy(vmid, wait=False)
    except Exception as e:
        raise HTTPException(502, f"Delete failed: {e}") from None
    provision.facts.pop(vmid, None)
    return {"ok": True}


@app.get("/api/vms/{vmid}/events")
def vm_events(vmid: int, after: int = 0):
    """A homecloud VM's log, oldest first. With *after* (the last id you have), only what's new."""
    row = db.get_vm_by_vmid(vmid)
    if not row:
        raise HTTPException(404, "No log: homecloud didn't make this VM")
    return {"events": [{"id": e["id"], "at": e["at"].isoformat(), "level": e["level"], "message": e["message"]}
                       for e in db.events(row["name"], after)]}


# ---------- the pages ----------
#
# One page app (index.html) at its own paths, plus the sign-in page. Everything else the pages
# need is under /static. Unset STATIC_DIR (the tests) serves the API alone.

PAGES = ["/", "/instances", "/templates", "/new"]

if config.STATIC_DIR:
    app.mount("/static", StaticFiles(directory=config.STATIC_DIR), name="static")

    def _page(name: str):
        return lambda: FileResponse(f"{config.STATIC_DIR}/{name}")

    for _path in PAGES:
        app.add_api_route(_path, _page("index.html"), methods=["GET"], include_in_schema=False)
    app.add_api_route("/login", _page("login.html"), methods=["GET"], include_in_schema=False)
