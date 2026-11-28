#!/usr/bin/env bash
# Keep VMs safe from deletion, by homecloud and by a stray click in Proxmox.
#
#   infra/proxmox/protect.sh 600 505 504 700      # dc01, postgres, k8s-cp, caddy
#
# For each VM ID, on the node (host "pve" from ~/.ssh/config, or set PVE=root@10.0.4.10):
#   1. Turns Protection on (VM -> Options -> Protection). Proxmox then refuses to delete the VM
#      or its disks, and homecloud shows "Protected" instead of Delete.
#   2. Gives the homecloud token only the HomecloudProtected role on that VM: see it, power it,
#      read its IP. A role on /vms/<id> replaces the one inherited from /vms, so the token can't
#      delete the VM or turn Protection back off.
# Safe to run again.
#
# To undo for one VM:  ssh pve 'qm set 600 --protection 0 && pveum acl delete /vms/600 --users homecloud@pve --roles HomecloudProtected'
set -euo pipefail

[ $# -gt 0 ] || { echo "usage: $0 <vmid>..." >&2; exit 1; }

ssh "${PVE:-pve}" 'bash -s' -- "$@" <<'REMOTE'
set -euo pipefail
pveum role list --noborder | grep -qw HomecloudProtected ||
  pveum role add HomecloudProtected --privs "VM.Audit VM.PowerMgmt VM.Console VM.GuestAgent.Audit"
for vmid in "$@"; do
  qm set "$vmid" --protection 1 >/dev/null
  pveum acl modify "/vms/$vmid" --users homecloud@pve --roles HomecloudProtected
  echo "VM $vmid ($(qm config "$vmid" | sed -n 's/^name: //p')): protected"
done
REMOTE
