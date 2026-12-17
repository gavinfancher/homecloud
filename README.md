# homecloud

My own little EC2 console for the Proxmox host. Pick a template (**Ubuntu 26.04**,
**Windows 11 Enterprise** or **Windows Server 2025**), name it, and a few minutes later it's running
with an address on my LAN. It also lists **every** VM on the node, whoever made it, with its IP
and buttons to start, shut down, reboot or delete it. Everything goes through the Proxmox API
with one token. No SSH, no clicking through installers.

homecloud makes base machines: reachable and nothing more. What a machine is *for* (a domain
controller, a file server, a domain-joined workstation) is set up afterwards, in the AD-at-home
repo. Organizing VMs (pools, tags) is left to the Proxmox UI; homecloud doesn't use either.

At https://homecloud.ui.gavinf.com, on the LAN and tailnet only (sign-in required). Nothing about
it is reachable from the internet.

```
 browser (LAN / tailnet) ──► homecloud.ui.gavinf.com ──► Caddy (10.0.4.61) ──► Traefik ──► homecloud
                                                                       k8s, namespace homecloud │
                                                       one container: API + worker + the pages  │
                                                                                                 ├──► Proxmox API (10.0.4.10:8006)
                                                                                                 └──► Postgres "homecloud" on postgres.ad.gavinf.com
```

One image, the app standard from homek8s (`docs/app-standard.md`): FastAPI serves the API under
`/api` and the pages at everything else, so the browser talks to one origin (no CORS). One
replica, `Recreate` deploys, secrets from Infisical, deploys by Argo CD from git.

The UI is a dashboard: an **Overview** (counts of running, stopped and in-progress VMs, the node's
CPU, a tile per VM, one-click launch per template, and vCPUs and memory given out against the
node's size), **Instances** (the full list, with power buttons and each VM's log), **Templates**, and
**New VM**. The sidebar shows the node's live CPU and memory, and whether Proxmox is answering.

Each VM's OS name ("Ubuntu 26.04.1 LTS", "Windows Server 2025 Standard") comes from its guest agent.
A VM homecloud made and you then delete in the Proxmox UI drops out of homecloud within about ten
seconds: the worker forgets a `ready` VM once it's missing from Proxmox on two checks in a row.

## What happens when you click Create

The API writes a row to Postgres and returns. A worker in the same process moves each VM through
its steps, checking every few seconds:

| Step | Ubuntu 26.04 | Windows 11 / Server 2025 |
| --- | --- | --- |
| **create** | Upload a cloud-init seed ISO (hostname, my SSH keys, `qemu-guest-agent`, DHCP with IPv6 off). Create the VM with the Ubuntu cloud image imported as its disk, then grow it to the size asked for. | Upload an ISO holding `autounattend.xml` (disk layout, edition, computer name, admin password, RDP on) and `homecloud-setup.ps1`. Create a UEFI + Secure Boot + TPM 2.0 VM with the template's install ISO, the answer ISO and the VirtIO tools ISO in its CD drives. |
| **start** | Power on. | Power on, and press Enter through the API for "Press any key to boot from CD". |
| **wait** | Until the guest agent reports a LAN IP (a minute or two). | Windows installs itself and signs in once to run `homecloud-setup.ps1`: ping allowed, IPv6 off, sound off, OpenSSH Server on with my keys (lands in PowerShell), and last the VirtIO guest tools; then the agent reports its IP (20–40 minutes). |
| **cleanup** | Eject the seed ISO and delete it. | Eject the discs and delete the answer ISO, which holds the admin password. |

Every step lands in the VM's log, stored in Postgres and opened with **Log** in the UI. It records
what the worker is doing, how long each piece took, and, when a Proxmox task fails, the end of
Proxmox's own task log, which is usually where the real reason is. While a VM is busy, its latest
log line shows under its status.

Then it's **ready**: `ssh ubuntu@<ip>` with my key (no passwords), or for Windows, RDP to `<ip>`
as `Administrator` or `ssh Administrator@<ip>` with the same key. Time zone is always Central,
and every VM is on `vmbr0`.

## Templates

Three of them, seeded by `backend/app/db.py`, edited under **Templates** in the UI: the name,
the default size (each VM can still pick its own), and for Windows the install ISO on the node
and the edition (the image index inside `install.wim`; for the Server eval, 1 is Core and 2 is
Desktop Experience). Credentials aren't in templates: the Windows Administrator password and
the SSH keys are secrets in Infisical, the same for every VM.

A few decisions worth calling out:

- **It can delete anything, except what's protected.** The token has VM rights on all of
  `/vms`, so homecloud can manage every VM. The important ones (the DC, Postgres, the k8s
  nodes) get `infra/proxmox/protect.sh`: Proxmox's Protection flag, which makes Proxmox refuse to
  delete them, plus a weaker role for the token on just those VMs, so it can power them and read
  their IP but can't delete them or turn Protection off. homecloud checks Protection before it
  stops anything, and shows **Protected** instead of Delete.
- **IPs come from the guest agent.** Every pod refreshes a small in-memory cache of each VM's IP
  and Protection flag every 30 s, on its own thread, since a guest agent that isn't answering
  can take seconds. VMs without the agent show no IP.
- **Every step is safe to repeat.** The VMID is saved before anything is created, and each step
  checks what Proxmox already has. If the pod restarts mid-create (a deploy, a node reboot),
  the next pod picks up where it stopped. A Postgres advisory lock keeps it to one worker,
  even while two pods overlap during a rolling update.
- **The answers ride in ISOs.** Proxmox's API can't upload cloud-init snippets, but it can
  upload ISOs, so homecloud builds the seed and answer discs itself (`backend/app/media.py`).
- **Images are pinned and verified.** The Ubuntu image URL is pinned to one build; Proxmox
  downloads it once and checks it against Ubuntu's `SHA256SUMS`.
- **No VM networking magic.** VMs get a DHCP address on `10.0.4.0/24`. I reach them over
  Tailscale through the Proxmox host's subnet route.

## Layout

```
Dockerfile  the one image: the backend plus frontend/static (no build step for the pages)
backend/    the API and worker (FastAPI): app/, tests/, compose.yml for local dev
frontend/   the pages: plain HTML, CSS and JS in static/ (pixels.js draws the pixel icons)
deploy/     Kubernetes (k8s/) and the Argo CD Application (argocd/)
infra/      the database setup (sql/) and Proxmox host tweaks (proxmox/)
```

| Piece | Where |
| --- | --- |
| API routes, validation | `backend/app/main.py` |
| The worker and its steps | `backend/app/provision.py` |
| Every Proxmox call | `backend/app/pve.py` |
| cloud-init seed, `autounattend.xml` | `backend/app/media.py` |
| Sign-in and sessions | `backend/app/auth.py` |
| Settings (all env vars, with defaults) | `backend/app/config.py` |
| Page routes (`/`, `/instances`, `/templates`, `/new`, `/login`) | end of `backend/app/main.py` |
| The dashboard | `frontend/static/index.html`, `app.js`, `app.css` |

## Deploying

Push to `main`. CI runs the tests, pushes `ghcr.io/gavinfancher/homecloud:<sha>` (API and pages
together) and commits that tag to `deploy/k8s/kustomization.yaml`. Argo CD sees the commit and
replaces the pod. Roll back by reverting the `deploy: homecloud <sha>` commit.

```sh
make -C backend logs                              # tail the app
kubectl -n homecloud get pods                     # 1 homecloud
curl https://homecloud.ui.gavinf.com/readyz       # {"status":"ready"}, from the LAN or tailnet
```

## Secrets

All in Infisical (project `homecloud`, env `prod`, at the root). The Infisical operator copies
them into the `homecloud` Secret and restarts the pods when one changes.

| Key | What |
| --- | --- |
| `HOMECLOUD_DATABASE_URL` | `postgresql://homecloud:<pw>@postgres.ad.gavinf.com:5432/homecloud` (step 2) |
| `HOMECLOUD_ADMIN_PASSWORD_HASH` | `make -C backend password-hash`. Change the password by pasting a new hash |
| `HOMECLOUD_PROXMOX_TOKEN_ID` | `homecloud@pve!homecloud` (step 1) |
| `HOMECLOUD_PROXMOX_TOKEN_SECRET` | the token's secret (step 1) |
| `HOMECLOUD_WINDOWS_ADMIN_PASSWORD` | the local Administrator password on every Windows VM |
| `HOMECLOUD_SSH_KEYS` | public keys, one per line: for `ubuntu` on Ubuntu VMs, `Administrator` on Windows VMs |

## Setting it up (once)

1. **Proxmox: a storage and a token.** On the node:
   ```sh
   # Its own directory storage for the seed/answer ISOs and downloaded images. Deleting a file
   # no VM owns needs Datastore.Allocate, and that's only safe on a storage that's all homecloud's.
   mkdir -p /var/lib/vz/homecloud
   pvesm add dir homecloud --path /var/lib/vz/homecloud --content iso,import --create-subdirs 1

   pveum role add HomecloudVM --privs "VM.Allocate VM.Audit VM.Config.CDROM VM.Config.CPU VM.Config.Disk VM.Config.HWType VM.Config.Memory VM.Config.Network VM.Config.Options VM.Console VM.PowerMgmt VM.GuestAgent.Audit"
   pveum role add HomecloudFiles --privs "Datastore.Allocate Datastore.AllocateSpace Datastore.AllocateTemplate Datastore.Audit"
   pveum role add HomecloudStorage --privs "Datastore.Audit Datastore.AllocateSpace Datastore.AllocateTemplate"
   pveum role add HomecloudRead --privs "Datastore.Audit"
   # download-url needs Sys.AccessNetwork on the node (or Sys.Modify on /, the whole datacenter)
   pveum role add HomecloudDownload --privs "Sys.AccessNetwork"

   pveum user add homecloud@pve --comment "homecloud API"
   pveum acl modify /vms               --users homecloud@pve --roles HomecloudVM
   pveum acl modify /storage/homecloud --users homecloud@pve --roles HomecloudFiles
   pveum acl modify /storage/local-lvm --users homecloud@pve --roles HomecloudStorage   # VM disks
   pveum acl modify /storage/local     --users homecloud@pve --roles HomecloudRead      # the Windows ISOs
   pveum acl modify /sdn/zones/localnetwork --users homecloud@pve --roles PVESDNUser
   pveum acl modify /nodes/pve --users homecloud@pve --roles PVEAuditor,HomecloudDownload
   pveum user token add homecloud@pve homecloud --privsep 0   # prints the secret once
   ```
   The Windows ISOs go at `local:iso/Win11-Enterprise-eval.iso` and
   `local:iso/WinServer2025-eval.iso` (or wherever the templates say). Then protect the VMs that
   matter: `infra/proxmox/protect.sh 600 505 504 700`.

   The token is never given `Datastore.Allocate` on `local`, where it would let it delete
   backups and other ISOs.

   *Moving from the old pool-scoped token* (before templates): `pveum acl delete /pool/homecloud
   --users homecloud@pve --roles HomecloudVM`, the `/vms` line above, `protect.sh`, then
   `pveum pool delete homecloud` once it's empty.
2. **Postgres**: run `infra/sql/roles.sql` once against `postgres.ad.gavinf.com` (the commands
   are at the top of the file) and put the URL it prints in Infisical.
3. **DNS**: nothing. DC01's `ui.gavinf.com` zone already sends every name to Caddy, which hands
   `homecloud.ui.gavinf.com` to Traefik (homelab `caddy/`).
4. **Infisical**: make the `homecloud` project, put every key above in `prod`, and make a machine
   identity (universal auth) a Viewer on it. Store its login in the cluster yourself:
   ```sh
   read "CID?Client ID: "; read -s "CSEC?Client secret: "; echo
   kubectl -n infisical-operator-system create secret generic infisical-homecloud-identity \
     --from-literal=clientId="$CID" --from-literal=clientSecret="$CSEC"; unset CID CSEC
   ```
   Put the project's slug in `deploy/k8s/infisical-secret.yaml` (`projectSlug`).
5. **Image**: push to `main`. The `homecloud` package on GHCR is already public, so the cluster
   pulls it without credentials.
6. **Cluster**: `kubectl apply -f deploy/argocd/homecloud.yaml`, wait for the pod, then
   `curl https://homecloud.ui.gavinf.com/readyz`.

## When something fails

| Failure | What happens |
| --- | --- |
| A step hangs (Proxmox slow, guest agent never reports) | Each step has a timeout (15 min by default; Ubuntu wait 20 min, Windows wait 90 min, first create 60 min for the image download). Past it, the VM is marked **failed** with the step and the error. |
| A Proxmox task fails | The VM is marked **failed**, and the tail of Proxmox's own task log goes into the VM's log, so the real reason is one click away. |
| A delete fails | It stays **deleting** and retries every 5 s until it works, logging each new error once. |
| The pod restarts mid-create (deploy, node reboot) | The next pod picks up at the same step. Every step checks what Proxmox already has, so nothing is created twice. |
| Two pods overlap (a node cut off but not dead) | A Postgres advisory lock keeps it to one worker. Deploys use `Recreate`, so they never overlap. |
| Postgres down | `/readyz` returns 503 and the pod leaves the Service. The worker logs the error and retries. |
| The cluster or the Caddy VM is down | The site doesn't load. VMs already made keep running: they live on Proxmox, not in homecloud. |
| The token can't read node status | The sidebar's node usage says "No data" and Capacity shows only what's given out. Needs `PVEAuditor` on `/nodes/pve` (step 1). |

## What broke and how I fixed it

**Every clone got the same IP address** (v1). VMs were cloned from a template, and two of them
sat on the same IP, ARP-fighting so that one was unreachable. systemd-networkd builds its DHCP
client ID from `/etc/machine-id`, and every clone had the template's. The template prep *did*
clear machine-id, but it ran through the guest agent's fire-and-forget exec, and the build then
hard-stopped the VM with no `sync`, so the change died in the page cache. Fixed three ways: wait
for the command and `sync` before stopping, refuse to make a template that still has a
machine-id, and set `dhcp-identifier: mac` so DHCP identity follows each clone's own MAC
(`d76dbd9`).

**The locked-down token couldn't create VMs with tags.** Proxmox checks the tag permission on
`/vms/<id>` during create, before the VM has joined the pool the token is scoped to. Giving the
token wider rights would have defeated the point, so homecloud now creates untagged and tags
right after, in a step that's safe to repeat (`fbceb9e`). Later replaced: homecloud now manages
every VM, so the token has rights on `/vms` and doesn't tag at all, and Protection keeps the
important VMs safe instead.

**Deleting an ISO needed a dangerous permission.** Removing the seed ISO needs
`Datastore.Allocate`. On the shared `local` storage, that would let the token delete backups
and every other ISO. homecloud got its own `homecloud` storage instead, and the token is
read-only on `local`.

## Known gaps

- **One replica.** If its worker node dies, the site is down until the pod is rescheduled (about
  70 seconds: 40 for the node to be marked unreachable, 30 of toleration). A deploy is a few
  seconds of downtime. Nothing in flight is lost: the worker resumes.
- **One database box.** Postgres (`postgres.ad.gavinf.com`) is shared with wishly and easydocs.
  It's backed up every hour to Cloudflare R2 (homelab `postgres/backup/`), but there's no standby,
  so if the box is down, so is homecloud.
- **No alerting.** A VM stuck in **failed** is only seen in the UI.
- **One Windows admin password** for every Windows VM. Fine for throwaway lab VMs, but it should
  be generated per VM and shown once.
- **One Proxmox host.** If it's down, there's nothing to create VMs on.

## Local dev

```sh
make -C backend test   # starts a throwaway postgres:18.4 on 127.0.0.1:5434 the first time
make -C backend dev    # http://localhost:8000, no sign-in; talks to the real Proxmox
make -C backend demo   # http://localhost:8010, no sign-in, a pretend Proxmox: for working on the UI
```

`make dev` needs the Proxmox settings in your shell, e.g. `infisical run --env=dev -- make -C backend dev`.
