from app import auth, db
from tests.conftest import PASSWORD

UBUNTU = {"name": "web1", "template": "ubuntu", "cores": 2, "memory_gb": 4, "disk_gb": 40}


def test_health_needs_no_login(anon):
    assert anon.get("/healthz").json() == {"status": "ok"}
    assert anon.get("/readyz").json() == {"status": "ready"}


def test_pages_need_no_login(anon):
    """The pages are public files; the data behind them isn't (the API checks every call)."""
    for path in ["/", "/instances", "/templates", "/new"]:
        r = anon.get(path)
        assert r.status_code == 200 and 'id="app"' in r.text, path
        assert r.headers["cache-control"] == "no-cache"
    assert "Sign in" in anon.get("/login").text
    assert anon.get("/static/app.js").status_code == 200
    assert anon.get("/nope").status_code == 404


def test_node_usage(client, fake_pve):
    # The test stand-in has no node_usage, like a token without Sys.Audit: no numbers, no error.
    assert client.get("/api/node").json() == {"node": "pve", "usage": None}
    fake_pve.node_usage = lambda: {"cpu": 0.25, "cpus": 8, "mem_used": 1, "mem_total": 2, "uptime": 3}
    assert client.get("/api/node").json()["usage"]["cpus"] == 8


def test_api_needs_login(anon):
    assert anon.get("/api/vms").status_code == 401
    assert anon.get("/api/vms", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert anon.get("/api/session").json() == {"signed_in": False}


def test_wrong_password_then_throttle(anon):
    for _ in range(auth.MAX_FAILURES):
        assert anon.post("/api/login", json={"password": "nope"}).status_code == 401
    # Even the right password is refused while throttled.
    assert anon.post("/api/login", json={"password": PASSWORD}).status_code == 429


def test_logout_ends_session(client):
    assert client.get("/api/session").json() == {"signed_in": True}
    client.post("/api/logout")
    assert client.get("/api/vms").status_code == 401


def test_create_and_list(client, fake_pve):
    r = client.post("/api/vms", json=UBUNTU)
    assert r.status_code == 201, r.text
    assert r.json() == {"vmid": 700, "name": "web1"}  # the VM ID is picked right away
    vms = client.get("/api/vms").json()["vms"]
    assert [(v["vmid"], v["name"], v["state"], v["memory_gb"], v["label"]) for v in vms] == [
        (700, "web1", "creating", 4, "Ubuntu 26.04")]
    assert client.post("/api/vms", json=UBUNTU).status_code == 409


def test_list_shows_every_vm(client, fake_pve):
    """VMs homecloud didn't make are listed too, with what Proxmox and the facts cache know."""
    from app import provision

    fake_pve.vms[600] = {"name": "dc01", "status": "running", "uptime": 60, "maxcpu": 4,
                         "maxmem": 8 * 1024 ** 3, "maxdisk": 80 * 1024 ** 3}
    provision.facts[600] = {"ip": "10.0.4.200", "protected": True, "windows": True}
    client.post("/api/vms", json=UBUNTU)
    vms = {v["vmid"]: v for v in client.get("/api/vms").json()["vms"]}
    dc = vms[600]
    assert (dc["name"], dc["ip"], dc["protected"], dc["homecloud"], dc["cores"], dc["memory_gb"]) == (
        "dc01", "10.0.4.200", True, False, 4, 8)
    assert vms[700]["homecloud"] is True


def test_validation(client, fake_pve):
    bad = [
        {**UBUNTU, "name": "Has Spaces"},
        {**UBUNTU, "name": "a-name-thats-too-long"},
        {**UBUNTU, "name": "ends-"},
        {**UBUNTU, "template": "debian"},
        {**UBUNTU, "cores": 0},
        {**UBUNTU, "memory_gb": 999},
        {**UBUNTU, "template": "win11", "disk_gb": 40},  # Windows needs 64
        {**UBUNTU, "template": "server2025", "memory_gb": 2},  # and 4 GB
    ]
    for body in bad:
        assert client.post("/api/vms", json=body).status_code == 400, body


def test_edit_template(client, fake_pve):
    body = {"label": "Server 2025 Datacenter", "cores": 2, "memory_gb": 6, "disk_gb": 100,
            "iso": "local:iso/WinServer2025-eval.iso", "image_index": 4}
    r = client.put("/api/templates/server2025", json=body)
    assert r.status_code == 200, r.text
    t = {t["id"]: t for t in client.get("/api/config").json()["templates"]}["server2025"]
    assert (t["label"], t["image_index"], t["disk_gb"], t["min_disk_gb"]) == ("Server 2025 Datacenter", 4, 100, 64)
    assert client.put("/api/templates/server2025", json={**body, "disk_gb": 20}).status_code == 400
    assert client.put("/api/templates/server2025", json={**body, "iso": "../etc/passwd"}).status_code == 400
    assert client.put("/api/templates/nope", json=body).status_code == 404
    # Ubuntu has no ISO to set; one sent is ignored.
    r = client.put("/api/templates/ubuntu", json={"label": "Ubuntu", "cores": 1, "memory_gb": 2, "disk_gb": 20,
                                                  "iso": "local:iso/x.iso"})
    assert r.status_code == 200 and r.json()["iso"] is None


def test_delete_ours_goes_to_worker(client, fake_pve):
    client.post("/api/vms", json=UBUNTU)
    assert client.delete("/api/vms/700").status_code == 202
    assert db.get_vm("web1")["state"] == "deleting"
    assert client.delete("/api/vms/999").status_code == 404


def test_delete_any_vm_unless_protected(client, fake_pve):
    fake_pve.vms[504] = {"name": "scratch", "status": "running"}
    fake_pve.vms[600] = {"name": "dc01", "status": "running", "protected": True}
    assert client.delete("/api/vms/600").status_code == 409
    assert 600 in fake_pve.vms
    assert client.delete("/api/vms/504").status_code == 202
    assert 504 not in fake_pve.vms


def test_power_any_vm(client, fake_pve):
    fake_pve.vms[600] = {"name": "dc01", "status": "stopped"}
    assert client.post("/api/vms/600/start").status_code == 200
    assert fake_pve.vms[600]["status"] == "running"
    assert client.post("/api/vms/600/reboot").status_code == 200 and fake_pve.vms[600]["rebooted"]
    assert client.post("/api/vms/600/shutdown").status_code == 200
    assert client.post("/api/vms/999/start").status_code == 404


def test_power_waits_for_create(client, fake_pve):
    client.post("/api/vms", json=UBUNTU)
    assert client.post("/api/vms/700/start").status_code == 409


def test_events_endpoint(client, fake_pve):
    client.post("/api/vms", json={**UBUNTU, "cores": 1, "memory_gb": 2, "disk_gb": 20})
    r = client.get("/api/vms/700/events")
    assert r.status_code == 200
    first = r.json()["events"]
    assert first[0]["message"].startswith("Asked for: Ubuntu 26.04")
    assert client.get(f"/api/vms/700/events?after={first[-1]['id']}").json()["events"] == []
    assert client.get("/api/vms/999/events").status_code == 404
    assert client.get("/api/vms").json()["vms"][0]["last_event"].startswith("Asked for")
