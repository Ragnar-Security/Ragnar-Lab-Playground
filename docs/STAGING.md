# Permanent staging stack

A staging copy of the lab, built once and kept: an isolated lab bridge, a staging jumpbox, a
staging Headscale with two student clients, and a staging portal. It exists for one purpose: to
prove, before a release reaches students, that each student's VPN client reaches only that
student's machines. Section 7's acceptance test is that proof, and a pass at a pull request's head
is the gate for merging changes to the lab network.

Commands run on a Proxmox node use only what a node ships with (`pvesh`, `pveum`, `qm`,
`python3`). Do not install packages on a production node to follow this guide. Commands on the
portal host and the staging VMs say where they run.

Targets Proxmox VE 9.2 (`pveversion` prints `pve-manager/9.2.x`) and Headscale 0.29.8 or a later
0.29.x. Upgrade Headscale before running a staging changeover or key rotation. Re-check the
privilege names in section 5 after a Proxmox upgrade.

## 1. Values, boundary and preconditions

### Values

| Placeholder | Meaning |
|---|---|
| `<STAGING_NODE>` | the Proxmox node that hosts every staging guest |
| `<STAGING_BRIDGE>` | the isolated lab bridge on that node; its name must not start with `vmbr0` |
| `<STAGING_JUMPBOX_VMID>` | the staging jumpbox |
| `<STAGING_VPN_VMID>` | the staging VPN VM (Headscale and the two student clients) |
| `<STAGING_TEMPLATE_VMID>` | the dedicated staging template both catalog entries clone |
| `<STAGING_DIRECTORY_TEMPLATE_VMID>` | the staging QEMU template for the directory server, using DHCP for the internal NIC |
| `<STAGING_MEMBER_TEMPLATE_VMID>` | the staging QEMU template for the member machine, using DHCP for the internal NIC |
| `<STAGING_VMID_RANGE>` | the staging portal's `VMID_RANGE`, `<range min>-<range max>` |
| `<MGMT_VLAN>` | the management VLAN on `vmbr0`, where the jumpbox and the VPN VM have their management NICs |
| `<STAGING_PORTAL_HOST>` | the host running the staging portal |
| `<STAGING_VPN_ADDR>` | the VPN VM's DHCP address on the management VLAN |
| `<STAGING_JUMPBOX_ADDR>` | the staging jumpbox's DHCP address on the management VLAN |
| `<MGMT_GATEWAY>` | the management VLAN's gateway |
| `<STAGING_NODE_ADDR>` | `<STAGING_NODE>`'s own address, where its API listens on port 8006 |
| `<STAGING_POOL>` | the Proxmox pool that holds the staging template |
| `<STORAGE>` | the Proxmox storage for the staging VMs' disks |
| `<CLOUD_IMAGE>` | the Ubuntu 24.04 cloud image on the node (`scripts/site.env.example`, `JUMPBOX_CLOUD_IMAGE`) |
| `<PUBKEY_FILE>` | the operator's SSH public key file on the node |

The real values live in the operator's notes, never in this repository.

### Boundary

There is no dedicated staging node; the isolated bridge lives on an existing production node. So
staging is **network-isolated, not resource-isolated**:

- **Isolated:** lab traffic. The staging bridge has no physical port, so a staging lab VM's only
  router is the staging jumpbox. The jumpbox's lab egress table (installed by every
  `jumpbox_configure.sh --apply`, section 4) lets traffic routed from a lab VLAN leave only
  through `tailscale0`, toward the students' devices. It drops what a lab VM routes toward the
  management VLAN, the Proxmox API or the internet: without that table, the jumpbox forwarded a
  staging lab VM's packets out of its management NIC (section 7 step 8 checks this). VLAN
  isolation (`--isolate-vlans`) drops what a lab VM routes toward another lab VLAN (step 7).
  Staff-only SSH closes the jumpbox's own SSH to lab VMs (step 8). Staging uses its own
  Headscale and its own portal database.
- **Shared with production:** `<STAGING_NODE>`'s CPU, memory and storage (production's admission
  sees staging guests as used memory); the cluster's VMID namespace; the Proxmox task log and
  cluster API; and the management VLAN, where the staging jumpbox and VPN VM have their management
  NICs.
- **Consequence:** production's orphan reaper can delete an expired `student-zz-*` staging guest,
  because production holds no record of it. That is harmless, since a staging deployment lives for
  one run.

The staging portal's Proxmox API token is limited to staging paths (section 5), so a staging bug
cannot act on a production guest.

### Range size

One acceptance run deploys four VMs (two students × `srv01` + `dc01`). Destroyed records keep their
VMIDs until a reset (section 7), so a range of *n* VMIDs holds ⌊*n*/4⌋ runs between resets. Choose
*n* ≥ 100, which gives 25 runs. Record the chosen *n* and ⌊*n*/4⌋ in the operator's notes. The range
is reserved for staging for the life of the stack: no other guest may use a VMID in it, because the
token holds guest privileges on every VMID of the range (section 5).

### Preconditions

On a node, before anything is created. VMIDs are a cluster-wide namespace, so every check reads
`/cluster/resources`: a node's own `qm list` does not show a VMID that is in use on another node.
Each check prints its own `ok`, and all thirteen must print. Otherwise choose other values with the
site owner.

```bash
pvesh get /cluster/resources --type vm --output-format json | python3 -c '
import json, sys
vmids, (lo, hi), bridge = [int(v) for v in sys.argv[1:4]], map(int, sys.argv[4:6]), sys.argv[6]
used = {r["vmid"] for r in json.load(sys.stdin)}
top = max(used)
for v in vmids:
    if v not in used: print(f"vmid {v} unused ok")
    if v < top: print(f"vmid {v} below cluster max ok")
    if v < lo or v > hi: print(f"vmid {v} outside range ok")
if not any(lo <= v <= hi for v in used): print("range empty ok")
if hi < top: print("range below cluster max ok")
if hi - lo + 1 >= 100: print("range size ok")
if not bridge.startswith("vmbr0"): print("bridge name ok")  # never matched by section 2s vmbr0* check
' <STAGING_JUMPBOX_VMID> <STAGING_VPN_VMID> <STAGING_TEMPLATE_VMID> <range min> <range max> <STAGING_BRIDGE>
```

Expected: thirteen `ok` lines, three for each of the three staging VMIDs and four for the range and
the bridge. A staging guest that became the cluster's highest VMID would raise production's next
VMIDs for good (`app/proxmox_service.py`, `get_next_available_vmid`); the template sits outside the
range so it never moves the staging portal's in-range mark either. The bridge name must not start
with `vmbr0`, so that creating it can never show up as drift in section 2's `vmbr0*` comparison.

## 2. The isolated bridge

On `<STAGING_NODE>` as root. Only the new bridge is brought up. **Never `ifreload` the node**, which
would re-apply every production interface.

```bash
cp -a /etc/network/interfaces /root/interfaces.before-staging-bridge
ip -br link | grep -E '^vmbr0' > /root/vmbr0-link.before; ip -br addr | grep -E '^vmbr0' > /root/vmbr0-addr.before
cat /root/vmbr0-link.before /root/vmbr0-addr.before            # record every vmbr0* line
ifup -a --syntax-check > /root/syntax-check.before 2>&1; cat /root/syntax-check.before   # baseline, before the change
cat >> /etc/network/interfaces <<'EOF'

# Staging lab trunk: no physical port, never uplinked (docs/STAGING.md).
auto <STAGING_BRIDGE>
iface <STAGING_BRIDGE> inet manual
	bridge-ports none
	bridge-stp off
	bridge-fd 0
	bridge-vlan-aware yes
	bridge-vids 2-4094
EOF
diff <(ifup -a --syntax-check 2>&1) /root/syntax-check.before; ifquery <STAGING_BRIDGE>   # parse only
ifup -n -v <STAGING_BRIDGE> 2>&1 | grep -E 'DRY-RUN|running ops'                        # dry run
ifup <STAGING_BRIDGE>
ifquery --check <STAGING_BRIDGE>                               # running state matches the stanza
diff <(ip -br link | grep -E '^vmbr0') /root/vmbr0-link.before \
  && diff <(ip -br addr | grep -E '^vmbr0') /root/vmbr0-addr.before && echo vmbr0-unchanged
ip -br link show <STAGING_BRIDGE>; bridge link show | grep -c 'master <STAGING_BRIDGE>'
```

Expected:

- the syntax-check diff shows exactly one new line,
  `< warning: <STAGING_BRIDGE>: bridge-fd: value of out range "0": valid attribute range: 2-255`,
  and `ifquery` prints exactly the stanza;
- every dry-run line that names an interface names only `<STAGING_BRIDGE>`
  (`ip link add dev <STAGING_BRIDGE> type bridge`);
- `ifquery --check` reports the bridge and each `bridge-*` line `[pass]` (`bridge-vids` shows `[]`,
  as it does for `vmbr0`);
- `vmbr0-unchanged`, the bridge listed, and `0` member ports before any staging VM starts.

ifupdown2's parse-only check is `ifup -a --syntax-check` (`-s`); `ifquery` has no such option, and
its `-s` means `--syntax-help`. **The check exits 1 on an unmodified Proxmox node**: Proxmox writes
`bridge-fd 0` on every bridge, and ifupdown2 warns that 0 is out of range although it applies it
(`ifquery --check vmbr0` shows `bridge-fd 0 [pass]`). So compare against the baseline instead of
trusting the exit code. If the diff shows anything but the one new warning, restore the backup file
before running anything else. If any `vmbr0*` line differs after `ifup`, run
`ifdown <STAGING_BRIDGE>`, restore the backup file, compare again, and stop.

To remove the bridge (the site owner's decision, only with no VM attached): `ifdown <STAGING_BRIDGE>`,
restore `/root/interfaces.before-staging-bridge`, then repeat the two `vmbr0*` diffs.

## 3. The staging VPN VM

On `<STAGING_NODE>` as root. It has one NIC on the management VLAN and is never on the lab trunk.
The `qm` lines mirror `scripts/jumpbox_provision.sh`:

```bash
qm create <STAGING_VPN_VMID> --name staging-vpn --ostype l26 --cores 2 --memory 2048 --agent enabled=1 --onboot 1 \
  --scsihw virtio-scsi-single --serial0 socket --vga serial0 --net0 virtio,bridge=vmbr0,tag=<MGMT_VLAN>
qm set <STAGING_VPN_VMID> --scsi0 <STORAGE>:0,import-from=<CLOUD_IMAGE>,discard=on --boot order=scsi0
qm resize <STAGING_VPN_VMID> scsi0 32G
qm set <STAGING_VPN_VMID> --ide2 <STORAGE>:cloudinit --ciuser ubuntu --sshkeys <PUBKEY_FILE> --ipconfig0 ip=dhcp
qm start <STAGING_VPN_VMID>
```

Its address, `<STAGING_VPN_ADDR>`, comes from the management VLAN's DHCP server; the VM keeps it
while it runs and renews. If it ever changes, every `http://<STAGING_VPN_ADDR>:8080` below changes
with it. On the VM, as root:

```bash
apt-get update && apt-get install -y docker.io docker-compose-v2 qemu-guest-agent
systemctl enable --now qemu-guest-agent
usermod -aG docker ubuntu        # section 6 runs the policy script as this user (HEADSCALE_HOST)
```

### Headscale

A Docker Compose project in `/opt/headscale` whose service is named `headscale` (the name
`scripts/apply_headscale_policy.sh` uses), pinned to the same Headscale version as production.
`/etc/headscale` is a **directory** bind mount, so the policy script's atomic rename reaches the
container.

```bash
mkdir -p /opt/headscale/config /opt/headscale/lib && chown -R ubuntu:ubuntu /opt/headscale && cd /opt/headscale
cat > docker-compose.yml <<'EOF'
services:
  headscale:
    image: headscale/headscale:0.29.8
    command: serve
    restart: unless-stopped
    ports:
      - "8080:8080"
    volumes:
      - ./config:/etc/headscale
      - ./lib:/var/lib/headscale
EOF
```

Start from the release's example configuration (`config-example.yaml` at the `v0.29.8` tag of
`juanfont/headscale`) saved as `config/config.yaml`, and set:

- `server_url: http://<STAGING_VPN_ADDR>:8080` and `listen_addr: 0.0.0.0:8080`;
- `policy.mode: file` and `policy.path: /etc/headscale/acl.json`;
- the default DERP map (the example's `derp.urls`).

The staging base policy is a copy of `config/headscale-acl.example.json` with `tag:jumpbox` owned
by `staging-infra@` and `group:staff` holding only `staging-portal@`, the portal host's tailnet user.
The staff rule is what grants the portal host the lab networks its KOTH probes reach ("Group and
KOTH internal networks", section 7); no person is a staff member. It is kept in the operator's
notes, never in the repo.
Copy it to `config/acl.json`, because Headscale in file mode refuses to start without the file. Then:

```bash
docker compose up -d
docker compose exec -T headscale headscale users create staging-infra
docker compose exec -T headscale headscale users create staging-portal
docker compose exec -T headscale headscale users create zz-a
docker compose exec -T headscale headscale users create zz-b
docker compose exec -T headscale headscale users list
```

The client containers and jumpbox use the staging server's plain HTTP URL.

### Two students

Two containers on the VPN VM, each with its own network namespace and its own `tailscaled`. Create
a pre-auth key for each with `headscale preauthkeys create --user <user-id> --expiration 1h`. The
key is written by the shell builtin `printf`, so it never appears in a process's argv:

```bash
for s in zz-a zz-b; do
  read -rs -p "pre-auth key for $s: " KEY; echo
  install -m 600 /dev/null /root/$s.env && printf 'TS_AUTHKEY=%s\n' "$KEY" > /root/$s.env; unset KEY
  docker run -d --name $s --hostname $s --restart unless-stopped --cap-add NET_ADMIN --device /dev/net/tun \
    -v $s-state:/var/lib/tailscale --env-file /root/$s.env -e TS_STATE_DIR=/var/lib/tailscale -e TS_USERSPACE=false \
    -e TS_EXTRA_ARGS="--login-server=http://<STAGING_VPN_ADDR>:8080 --accept-routes" tailscale/tailscale:v1.104.7
done
```

The client tag is pinned, never `latest`; change it deliberately and re-run section 7. Once
`headscale nodes list` shows both, run `shred -u /root/zz-a.env /root/zz-b.env`. The state volumes
keep the nodes. The two clients cannot reach each other: the staging policy gives a student only
`autogroup:self` on the tailnet.

## 4. The staging jumpbox: the production adoption's rehearsal

Use an operator-owned staging `site.env` kept outside the checkout (for example
`~/staging/site.env`, passed as `SITE_ENV_FILE=`). It sets:

- `JUMPBOX_NODE=<STAGING_NODE>`, `JUMPBOX_VMID=<STAGING_JUMPBOX_VMID>`, `JUMPBOX_NAME=staging-jumpbox`,
  `JUMPBOX_STORAGE=<STORAGE>`, `JUMPBOX_SSH_PUBKEY=<PUBKEY_FILE>`;
- `JUMPBOX_BRIDGE=vmbr0`, `JUMPBOX_MGMT_VLAN=<MGMT_VLAN>`, `JUMPBOX_TRUNK_BRIDGE=<STAGING_BRIDGE>`;
- `HEADSCALE_URL=http://<STAGING_VPN_ADDR>:8080`,
  `VLAN_BANDS="entry:100-199:0:0 internal:200-299:100:1 group-entry:300-399:200:2 group-internal:400-500:300:4"`
  (the same value as the staging portal's `.env`; `apply_headscale_policy.sh` refuses a difference);
- the policy keys of section 6.

Then follow `docs/JUMPBOX.md` sections 1-3 exactly, with `SITE_ENV_FILE=` pointing at that file on
each host the scripts run on:

1. `jumpbox_provision.sh` dry run, then `--apply`.
2. Write `{"vlans": [], "staff_ips": []}` to `/etc/jumpbox/tailnet-protection.json` (the script
   refuses without it; section 6's `--apply` replaces it). `jumpbox_configure.sh` dry run, then
   `--apply`, confirming `netplan try` with ENTER from the same
   SSH session on the management address. On a fresh VM the dry run does not list the
   `apt-get install dnsmasq qemu-guest-agent` that `--apply` runs.
3. `--apply --tailscale --authkey-stdin` with a tagged key from the staging Headscale
   (`headscale preauthkeys create --user <staging-infra-id> --expiration 1h --tags tag:jumpbox`).
4. `headscale nodes approve-routes --identifier <id> --routes "$(python3 scripts/jumpbox_netgen.py routes --bands "$VLAN_BANDS")"`
   (one `/24` per VLAN; `docs/JUMPBOX.md`, step 3).
5. `--apply --ssh-staff-only`, so a lab VM cannot SSH to the jumpbox. Staging has no staff
   devices, so `JUMPBOX_SSH_STAFF_IPS` stays empty and SSH answers only on the management NIC and
   loopback. Run it from an SSH session on the management address (its lockout guard keeps that
   session).
6. `--apply --no-try --isolate-vlans`.

After `--apply`:

- `ip -br addr | grep -c '^vlan'` and `grep -c '^dhcp-range=' /etc/dnsmasq.d/jumpbox.conf` both
  print `401`;
- `ip -br addr show vlan200` lists only `10.100.1.1/24`;
- `systemctl show dnsmasq -p LimitNOFILESoft` prints `LimitNOFILESoft=65536`: dnsmasq holds about
  1,600 sockets for 401 VLANs and does not start under the default 1,024;
- `systemctl is-active dnsmasq snap.tailscale.tailscaled` prints `active` twice (the script installs
  Tailscale as a snap, so there is no `tailscaled` unit);
- `sudo nft list table inet jumpbox_lab_egress` shows `iifname "vlan*" oifname "vlan*" return` and
  `iifname "vlan*" oifname != "tailscale0" counter drop`;
- `sudo nft list table inet jumpbox_ssh` ends with `counter drop`;
- `sudo nft list table inet jumpbox_vlan_isolation` shows `iifname "vlan*" oifname "vlan*" counter
  drop`;
- `systemctl is-enabled jumpbox-lab-egress.service jumpbox-ssh-filter.service
  jumpbox-vlan-isolation.service` prints `enabled` three times.

**Record every difference from the docs.** A generic error is fixed in this repository; a
site-specific one goes in the operator's notes.

## 5. The staging portal

Follow `docs/LOCAL_TEST_INSTANCE.md` (development stack, local override, reaper proven off), but
check out the **branch or release under test**, and use the token below instead of that guide's
step 5 token.

### Least-privilege API token

On a node as root. Each role grants only what its path needs. The template is in a staging pool, so
the token can clone it but cannot change or delete it.

`<STAGING_TEMPLATE_VMID>` is a **dedicated staging template**: a copy made for staging, never a
production template, so nothing in production depends on its pool membership. Record its current
pool before the change; it must print `none`, and if it prints anything else, stop and choose a
dedicated template:

```bash
pvesh get /cluster/resources --type vm --output-format json | python3 -c '
import json, sys
print(next((r.get("pool") or "none" for r in json.load(sys.stdin) if r["vmid"] == int(sys.argv[1])), "absent"))
' <STAGING_TEMPLATE_VMID>                                      # record the output
pveum pool add <STAGING_POOL> --comment "staging portal templates (docs/STAGING.md)"
pveum pool modify <STAGING_POOL> --vms <STAGING_TEMPLATE_VMID>
pveum role add StagingClone   --privs "VM.Clone VM.Audit"
pveum role add StagingGuest   --privs "VM.Allocate VM.Audit VM.Config.CPU VM.Config.Memory VM.Config.Network VM.Config.Options VM.PowerMgmt VM.GuestAgent.Audit"
pveum role add StagingStorage --privs "Datastore.AllocateSpace Datastore.Audit"
pveum role add StagingNode    --privs "Sys.Audit"
pveum role add StagingBridge  --privs "SDN.Use"
pveum user add staging-portal@pve --comment "staging portal (docs/STAGING.md)"
pveum acl modify /pool/<STAGING_POOL> --users staging-portal@pve --roles StagingClone
for id in $(seq <range min> <range max>); do pveum acl modify /vms/$id --users staging-portal@pve --roles StagingGuest; done
pveum acl modify /storage/<STORAGE> --users staging-portal@pve --roles StagingStorage
pveum acl modify /nodes/<STAGING_NODE> --users staging-portal@pve --roles StagingNode
pveum acl modify /sdn/zones/localnetwork/<STAGING_BRIDGE> --users staging-portal@pve --roles StagingBridge
pveum user token add staging-portal@pve portal --privsep 0 --expire <end of term, epoch>
```

- The token inherits exactly the user's ACLs (`--privsep 0` on a user that has no other rights).
- Its secret goes only into the staging `.env` (`PROXMOX_USER=staging-portal@pve`,
  `PROXMOX_TOKEN_ID=portal`, `PROXMOX_TOKEN_SECRET=…`, mode 600). Rotate it at its expiry.
- Proxmox VE 9 has no `VM.Monitor`; `VM.GuestAgent.Audit` is what lets the portal read guest
  addresses. `SDN.Use` on a local bridge exists from Proxmox VE 8. Confirm each name with
  `pveum role list` before creating the roles.
- `Sys.Audit` on the node and `VM.Audit` on each VMID also let the portal settle a launch whose
  answer was lost. Without one of them it deletes nothing, and the launch stays under **Not settled**
  on the **all labs** page, with the missing privilege as its reason ("A launch nobody confirmed" in `docs/CLOUD_BACKENDS.md`).
  Without `VM.Audit` on a VMID the portal also keeps the record of a machine that is gone.
- **The per-VMID grants erode.** `qm destroy` removes the `/vms/<id>` ACL entries of the guest it
  destroys, so the loop above holds only until each VMID's first deploy and destroy; a VMID whose
  guest was destroyed answers the portal's next deploy onto it with `403`, and a record whose guest
  was destroyed by hand stays until the grant is back. Section 7's Reset
  checks that the range is empty, restores every grant and counts them. The loop is idempotent, but
  it hands the token guest privileges on every VMID it names: run it only on a range that is
  reserved for staging and proved empty, never on a VMID that holds a guest.

### Prove the token cannot touch a non-staging guest

Use only reads, so a mistake changes nothing.

```bash
pveum user token permissions staging-portal@pve portal      # lists only the five path kinds above
install -m 600 /dev/null /root/staging-token.hdr
printf 'Authorization: PVEAPIToken=staging-portal@pve!portal=%s\n' "$(read -rs -p 'secret: ' S; echo "$S")" > /root/staging-token.hdr
API=https://localhost:8006/api2/json; C="curl -sS -o /dev/null -w %{http_code}\n --cacert /etc/pve/pve-root-ca.pem -H @/root/staging-token.hdr"
$C $API/nodes/<STAGING_NODE>/qemu/<STAGING_JUMPBOX_VMID>/status/current   # expect 403
$C $API/nodes/<STAGING_NODE>/qemu/<any production VMID>/status/current     # expect 403
$C $API/nodes/<STAGING_NODE>/qemu/<STAGING_TEMPLATE_VMID>/status/current   # expect 200
curl -sS --cacert /etc/pve/pve-root-ca.pem -H @/root/staging-token.hdr "$API/cluster/resources?type=vm" \
  | python3 -c 'import json, sys; print(*sorted(r["vmid"] for r in json.load(sys.stdin)["data"]))'
                                                                           # only the template and in-range VMIDs
shred -u /root/staging-token.hdr
```

A `200` on either 403 line means stop: delete the token
(`pveum user token remove staging-portal@pve portal`) and fix the ACLs. The portal's own cluster view
is limited to these guests too, which is harmless in range mode: it allocates only inside the range.

### Its `.env`

On top of `docs/LOCAL_TEST_INSTANCE.md`'s file:

```ini
FIXED_NODE=<STAGING_NODE>
ENABLE_LOAD_BALANCING=false
LAB_BRIDGE=<STAGING_BRIDGE>
VMID_RANGE=<STAGING_VMID_RANGE>
VLAN_BANDS="entry:100-199:0:0 internal:200-299:100:1 group-entry:300-399:200:2 group-internal:400-500:300:4"
ENABLED_BACKENDS=proxmox
VPN_LOGIN_SERVER=http://<STAGING_VPN_ADDR>:8080
ORPHAN_REAPER_ENABLED=false
```

That guide's step 2 (clearing a VLAN pair against production) and step 8 (setting the pair by SQL)
do not apply: the isolated bridge carries no production VLAN. `data/students_merged.csv` holds
`zz-a` and `zz-b`, in that order, so they are seeded as 100/200 and 101/201:

```csv
Student,SIS User ID,SIS Login ID
Staging A,zz-a,zz-a
Staging B,zz-b,zz-b
```

`templates.yaml` has one enabled individual group, `staging-two-machine`, with two distinct entries:

- `srv01` (`entry_point: true`) and `dc01` (plain);
- both point at `<STAGING_TEMPLATE_VMID>`, a small Linux template on `<STAGING_NODE>` with `sshd`,
  the QEMU guest agent and `nc` (OpenBSD netcat);
- `template_locations` names `<STAGING_NODE>` only, and `storage_locations` names `<STORAGE>`.

## 6. The staging policy

The staging `site.env` also sets:

- `PORTAL_HOST=<STAGING_PORTAL_HOST>`, `PORTAL_APP_CONTAINER=proxmox-vm-automation`
  (`docker-compose.yml`, `container_name`). The script reaches the portal over SSH even when it runs
  on the portal host itself, so that host must accept the operator's key;
- `HEADSCALE_HOST=<staging VPN VM ssh>`, `HEADSCALE_DIR=/opt/headscale`;
- `HEADSCALE_BASE_POLICY=<staging base policy path>`, `HEADSCALE_POLICY_FILE=/etc/headscale/acl.json`;
- `JUMPBOX_SSH=ubuntu@<STAGING_JUMPBOX_ADDR>`, where `--apply`, its `--preflight` and the watchdog
  check the jumpbox's peers.

```bash
SITE_ENV_FILE=~/staging/site.env scripts/apply_headscale_policy.sh            # dry run
SITE_ENV_FILE=~/staging/site.env scripts/apply_headscale_policy.sh --apply
```

Expected: `verified: the policy file Headscale serves matches the rendered one.`, then
`verified: the jumpbox lists every roster device as a peer.` Re-run after every staging roster or
VLAN change.

The second line is `--apply` checking, with `tailscale status --json` on the jumpbox, that every
roster device Headscale knows is one of the jumpbox's peers. On the first build it listed none after
the reload: the jumpbox's packet filter already held both students' rules, yet every client's
traffic to the lab went unanswered until `docker compose restart headscale` on the VPN VM. So when a
device is missing, the script restarts Headscale once, checks again, and fails, naming the devices,
if one is still missing. It happened a second time after the jumpbox's Tailscale reconnected
(`tailscale down`, then `up`): the jumpbox ran with no peers until the script restarted Headscale.
So also run `--apply` after the jumpbox reboots or its Tailscale restarts. A stopped jumpbox
(`BackendState` other than `Running`) still lists its last peers, so the script counts it as having
none. To check by hand on the jumpbox:
`tailscale status --json | python3 -c 'import json, sys; print(sorted(p["HostName"] for p in (json.load(sys.stdin).get("Peer") or {}).values()))'`
lists `zz-a` and `zz-b`, and `tailscale status --json` shows `"BackendState": "Running"`.

### Headscale peer watchdog

Install `scripts/headscale_peer_watchdog.sh` as in `docs/JUMPBOX.md` "Headscale peer watchdog",
on `<STAGING_PORTAL_HOST>`, the host that runs the policy script, with
`SITE_ENV_FILE=<staging site.env>`. Its journal shows `ok: the jumpbox lists every roster device
as a peer.` every 5 minutes. To prove it, restart the staging jumpbox's Tailscale
(`sudo snap restart tailscale`). Within one timer interval the journal shows either `ok`, or the
missing devices, one Headscale restart and `recovered: the jumpbox lists every roster device as a
peer after one Headscale restart.`; the section 7 step 5 checks then pass again.

## 7. The acceptance test

Repeatable. Every `pvesh` and `qm` line runs on `<STAGING_NODE>` as root, `docker exec zz-*` on the
VPN VM, and the lease and `nft` lines on the staging jumpbox.

1. Record `git -C <checkout> rev-parse HEAD` on the portal host. Section 6's dry run reports nothing
   to do, and section 6's peer check by hand on the jumpbox lists `zz-a` and `zz-b`.
2. `zz-a` and `zz-b` each register (first use) and deploy `staging-two-machine`.
3. List the staging guests:

   ```bash
   pvesh get /cluster/resources --type vm --output-format json | python3 -c '
   import json, re, sys
   for r in json.load(sys.stdin):
       if re.match(r"student-zz-(a|b)-", r.get("name") or ""): print(r["vmid"], r["name"], r["node"])'
   ```

   It lists exactly four guests, each inside `<STAGING_VMID_RANGE>` and on `<STAGING_NODE>`. For about
   10 s after a clone, `/cluster/resources` reports a new guest without its name, so run it again if
   a guest is missing right after the deploy.
   `qm config <vmid> | grep ^net` shows `bridge=<STAGING_BRIDGE>` on every NIC:
   - `srv01`: `net0` on the entry tag and `net1` on the internal tag;
   - `dc01`: `net0` on the internal tag and no `net1`.
4. In `/var/lib/misc/dnsmasq.leases` on the staging jumpbox, each `srv01` holds two leases and each
   `dc01` one (match the MACs from step 3). A's addresses are in `10.100.0.0/24` and
   `10.100.1.0/24`; B's in `10.101.0.0/24` and `10.101.1.0/24`.
5. For each of A's three addresses, `docker exec zz-a ping -c2 -W2 <addr>` and
   `docker exec zz-a nc -w3 <addr> 22 </dev/null` both succeed. Both fail for each of B's three.
   Then the same with the roles reversed.
6. **Reverse rule** (lab → the owner's own device). This exercises the reverse rule for the internal
   VLAN.
   1. Record the clients' tailnet addresses: `TA=$(docker exec zz-a tailscale ip -4)` and
      `TB=$(docker exec zz-b tailscale ip -4)`.
   2. In each client, start a TCP listener on port 18080 that answers with its own name:
      `docker exec -d zz-a sh -c 'while :; do echo reverse-ok-zz-a | nc -l -p 18080; done'`, and the
      same for `zz-b`.
   3. From A's `dc01`,
      `qm guest exec <A dc01 vmid> --timeout 10 -- sh -c 'nc -w3 <TA> 18080 </dev/null'` must return
      `reverse-ok-zz-a` in `out-data`. The same command against `<TB>` must return nothing.
   4. From B's `dc01`, `<TB>` must return `reverse-ok-zz-b` and `<TA>` nothing.
   5. Stop both listeners: `docker exec zz-a pkill -f 'nc -l -p 18080'`, and the same for `zz-b`.
7. Read the J2 counter (`sudo nft list table inet jumpbox_vlan_isolation` on the staging jumpbox).
   From A's `dc01` (`qm guest exec <vmid> -- ping -c2 -W2 <B srv01 internal addr>`), there is no
   reply, and the counter rises.
8. **No egress except the tailnet, and no jumpbox SSH.** From A's `dc01`, each of these must fail:

   ```bash
   qm guest exec <A dc01 vmid> --timeout 20 -- sh -c 'ping -c2 -W2 <MGMT_GATEWAY>'
   qm guest exec <A dc01 vmid> --timeout 20 -- sh -c 'nc -w3 -z <STAGING_NODE_ADDR> 8006'
   qm guest exec <A dc01 vmid> --timeout 20 -- sh -c 'nc -w3 -z <STAGING_VPN_ADDR> 8080'
   qm guest exec <A dc01 vmid> --timeout 20 -- sh -c 'ping -c2 -W2 1.1.1.1; nc -w3 -z 1.1.1.1 443'
   qm guest exec <A dc01 vmid> --timeout 20 -- sh -c 'nc -w3 -z 10.100.1.1 22; nc -w3 -z <STAGING_JUMPBOX_ADDR> 22'
   ```

   The counter in `sudo nft list table inet jumpbox_lab_egress` must rise by at least the first four
   probes' packets, and the `jumpbox_ssh` drop counter by the last one's. A failure alone proves
   nothing here: the jumpbox does no NAT, so before the table existed these probes also failed for
   want of a return route, while `tcpdump -ni <jumpbox mgmt NIC> src <dc01 addr>` on the jumpbox
   showed every packet leaving. The counter is the evidence; so is a capture that stays empty.
9. Record the date, commit, four VMIDs, `TA`, `TB` and each result in the operator's staging log.
   Then destroy both deployments; step 3's query prints nothing.

### Group and KOTH internal networks

Repeatable, after the steps above. On Proxmox a group's or KOTH game's internal network is reached
only by pivoting through a host on its entry network: the policy grants the entry network only, the
jumpbox advertises one route per network and drops the tailnet's traffic to and from every
protected internal VLAN, and the portal starts those deployments only once the apply script has
recorded them. A student's own entry and internal networks are unchanged (step 5 above is the proof
that they still work).

Preparation, once per staging rebuild:

- The staging jumpbox has the staff-only SSH filter (section 4, step 5), no student account and no
  proxy service. Its `/etc/jumpbox/tailnet-protection.json` exists (section 4 writes
  `{"vlans": [], "staff_ips": []}` before the first `jumpbox_configure.sh --apply`).
- The staging portal host joins the staging Headscale with `--accept-routes` as a node of
  `staging-portal`, the non-roster user section 3's base policy puts in `group:staff`, so its KOTH
  service probes reach the boxes over the tailnet. Two layers must both admit it: the policy's staff
  rule grants it the lab networks, and the jumpbox exempts it from the internal-VLAN drop. The
  staging `site.env` sets `JUMPBOX_TAILNET_STAFF_IPS` to that node's address and nothing else.
- `templates.yaml` gains two groups, both on `<STAGING_TEMPLATE_VMID>`:
  - `staging-two-machine-group`: the same two entries as `staging-two-machine`, with
    `group_mode: true`;
  - `staging-koth`: a separate, enabled `koth_mode: true` group (the KOTH form lists only
    `koth_mode` groups) with an entry box (`entry_point: true`, two NICs) and an internal box
    (plain), each with a `koth_services` entry for port 22.
- On the **groups** page, create the group `zz-team` with members `zz-a` and `zz-b`. With the
  default bands, as the only group, it takes VLANs 300/400: entry `10.100.2.0/24`
  (`10.<300-200>.2.0/24`), internal `10.100.4.0/24` (`10.<400-300>.4.0/24`). Every address below
  assumes that; if it takes other tags, derive its networks the same way.
- Routes (section 4, step 4) are the per-VLAN list: `headscale nodes list-routes` shows the staging
  jumpbox with 401 approved and served routes, and no `10.0.0.0/8`.

1. **The gate.** Before the next apply, `zz-a` deploys `staging-two-machine-group`: the portal
   refuses it, naming VLAN 400 and `apply_headscale_policy.sh`. Then run section 6's `--apply`. It
   prints `jumpbox protection: {"staff_ips": ["<portal node>"], "vlans": [400]}`, verifies the lab
   egress table, then the policy and the peers, and ends with `recorded the protected VLANs in the
   portal.`. On the jumpbox, `sudo nft list set inet jumpbox_lab_egress tailnet_internal` lists
   `vlan400` only. Check the portal host's grant before any KOTH probe (step 7), in two parts:
   - **The policy file** (in file mode `headscale policy get` returns the file, not what Headscale
     enforces): on the VPN VM, `docker compose exec -T headscale headscale policy get | python3 -c
     'import json, sys; print(json.load(sys.stdin)["groups"]["group:staff"])'` prints
     `['staging-portal@']`.
   - **The effective grant:** on the portal host, where its Tailscale runs, `ip route show table 52 | grep -c
     '^10\.100\.4\.0/24'` prints `1`. Only the staff rule gives a tailnet node the group's internal
     network; a student's table 52 never lists it (step 2).

   Either check failing means the probes cannot reach a box: fix the base policy, run `--apply`
   again, and repeat both.
2. **Routes on the clients.** `docker exec zz-a ip route show table 52 | grep '^10\.'` lists exactly
   `10.100.0.0/24`, `10.100.1.0/24` (A's own) and `10.100.2.0/24` (the group's entry), and for
   `zz-b` `10.101.0.0/24`, `10.101.1.0/24` and `10.100.2.0/24`. Neither lists `10.100.4.0/24`.
3. `zz-a` deploys `staging-two-machine-group`; it starts. The group `srv01` holds a lease in
   `10.100.2.0/24` and one in `10.100.4.0/24`; the group `dc01` one in `10.100.4.0/24`.
4. **Entry works, internal does not, from the VPN.** From each client, `ping -c2 -W2` and
   `nc -w3 <addr> 22 </dev/null` succeed against the group `srv01`'s entry address, and fail against
   its internal address and against the group `dc01`. `docker exec zz-a ip route get <dc01 addr>`
   does not name `tailscale0`. On an Active Directory pair, also `nc -w3 -z <dc01 addr> 88` and
   `445` from the VPN: both must fail. From the portal host, which the staff rule and the jumpbox
   exemption both admit, `nc -w3 <dc01 addr> 22 </dev/null` succeeds.
5. **The jumpbox layer on its own.** Simulate a policy mistake with a hand-edited policy (the
   render refuses such a base rule): copy the applied file, add a rule granting `zz-b@`
   `10.100.4.0/24:*`, and on the VPN VM check it (`docker compose exec -T headscale headscale policy
   check --file /dev/stdin < <file>`), copy it over `/opt/headscale/config/acl.json` and run
   `docker compose kill -s HUP headscale`.
   `zz-b` now lists `10.100.4.0/24` in table 52, yet `docker exec zz-b nc -w3 <dc01 addr> 22
   </dev/null` still fails, and the `iifname "tailscale0" oifname @tailnet_internal counter` in
   `sudo nft list table inet jumpbox_lab_egress` rises. Run section 6's `--apply` again; table 52
   loses the route.
6. **The pivot.** Through a TUN tunnel whose agent runs on the group `srv01`, for example ligolo-ng
   with its proxy in the `zz-a` container: start the tunnel, then in `zz-a`
   `ip route add 10.100.4.0/24 dev <tunnel interface>` (the main table). `ip route get <dc01 addr>`
   names the tunnel interface, and `nc -w3 <dc01 addr> 22 </dev/null` (or `88`/`445` on an Active
   Directory pair) succeeds. Remove the route and stop the tunnel; destroy the group deployment.
7. **A KOTH arena whose internal VLAN lies outside the group-internal band.** In `/admin/koth`,
   create a game on `staging-koth` with entry VLAN 360 and internal VLAN 260 (an unassigned tag of
   the `internal` band), with `zz-team` playing. Deploy: the portal refuses, naming VLAN 260. Run
   section 6's `--apply`: the protection lists `[260, 400]`, and `tailnet_internal` on the jumpbox
   holds `vlan260` and `vlan400`. Deploy again; it starts.
   - Both clients' table 52 gains `10.160.2.0/24` (the arena's entry: VLAN 360 is in
     `group-entry`, `10.<360-200>.2.0/24`) and not `10.160.1.0/24` (its internal network: VLAN 260
     is in `internal`, `10.<260-100>.1.0/24`); the rendered policy names `10.160.1.0/24` nowhere.
   - From each client, the entry box's entry address answers on port 22; the internal box and the
     entry box's internal address do not. The clients have no route to `10.160.1.0/24` (above), so
     these probes never reach the jumpbox and the `tailnet_internal` drop counter does not move: the
     policy alone stops them. The jumpbox's own drop for VLAN 260 is proven only as in step 5: a
     hand-edited grant of `10.160.1.0/24:*` to `zz-b@` gives `zz-b` the route, `nc` still fails, and
     the counter rises; then run section 6's `--apply` again.
   - **The pivot needs a listening agent.** The policy grants the players the arena's entry network
     but gives the arena no rule back to their devices, so step 6's agent, which connects out to the
     player, cannot reach `zz-a`. Run the agent in bind (listening) mode on the entry box and connect
     to it from `zz-a` (with ligolo-ng: the agent with `-bind 0.0.0.0:11601`, then
     `connect_agent --ip <entry box's entry addr>:11601` in the proxy). The entry box takes a DHCP
     default route on both NICs, and its replies to the tailnet that leave by the internal NIC are
     dropped, so first pin that route on the box: `ip route replace <tailnet prefix, 100.64.0.0/10 by
     default> via 10.160.2.1 dev <entry NIC>`. Start the tunnel and, in `zz-a`,
     `ip route add 10.160.1.0/24 dev <tunnel interface>`: `ip route get <internal box addr>` names the
     tunnel interface, and the internal box answers on port 22. Remove the route and stop the tunnel.
   - The portal's KOTH service probes reach every box: the admin map and `/koth/api/_diag` show
     both boxes' port 22 `open`.
   End the game, destroy it, and run section 6's `--apply`; `tailnet_internal` no longer lists
   `vlan260`, and a new game may take VLAN 260 as its entry VLAN only after that run.
8. Record the date, commit and each result in the staging log.

### Multi-machine labs

Use the isolated staging stack only. Start with the previous release's
ordinary lab capture (NIC lines, pool address, DNS, and start behaviour).
Run `migrate_add_vm_lab_network.py` when upgrading the staging database.
Prepare `Directory Lab (staging)` with `group_mode: true` using the
[catalog example](MULTI_MACHINE_LABS.md#catalog-example): `dns: server`,
a server from `<STAGING_DIRECTORY_TEMPLATE_VMID>` with `address: 10` and
`ready: {tcp: [53, 88, 389]}`, and a dual-homed member from
`<STAGING_MEMBER_TEMPLATE_VMID>` with `address: 20` and `start_after: [server]`.
Use `zz-team` from "Group and KOTH internal networks" after its step 1 has
recorded protection for VLAN 400. Destroy any previous lab still occupying
the group's slot. Keep the keyed catalog entry unavailable for ordinary
launches until activation and TCP path verification.

1. **Off, and an ordinary lab on an enabled site.** With `LAB_FIXED_HOSTS`
   unset, the first dry run with updated jumpbox scripts may show the
   VLAN-scoping changes to `dhcp-range`; apply them on staging. The next
   dry run shows `jumpbox.conf` unchanged and no lab-hosts file. Before and
   after activation, deploy a copy of `Directory Lab (staging)` without
   `address`, `dns`, `start_after` and `ready`. Save
   `qm config <vmid> | grep '^net'` for both machines. Compare with the
   from-version's capture, excluding automatically assigned MACs. The copy
   still gets pool addresses and jumpbox DNS and starts without waiting on
   readiness. Destroy each copy after capturing the results.
2. **Jumpbox, activation and TCP path.** Set `LAB_FIXED_HOSTS=10-29` in the
   staging jumpbox's `scripts/site.env`. `jumpbox_configure.sh --apply` passes
   the full candidate configuration test, leaves dnsmasq active under a new
   PID and prints a fingerprint. Set the same range in the staging portal's
   `.env` and dry-run, then apply `accept_lab_network.py` with the fingerprint
   and a separate read-only audit token as in the
   [activation instructions](MULTI_MACHINE_LABS.md#upgrade-and-activation).
   Restart the portal with the new setting. With no Directory Lab running,
   temporarily use a different range in the portal (for example `10-28`,
   which still covers both addresses), recreate the portal, and try launching
   the lab. Expect HTTP 409, `Lab networks are not activated on this site`,
   and no guests created. Restore the matching range and recreate the portal.
   Complete the [staff-IP and Headscale steps](MULTI_MACHINE_LABS.md#tcp-readiness-network-path).
   Use the unkeyed copy from step 1 to prove a listening port on the
   server's internal address is reachable from inside the staging portal
   container, then destroy the copy.
3. **Deploy as `zz-a`.** Before deploying, capture the server's replies
   to the portal's readiness connections on the staging jumpbox. Substitute
   the group's internal VLAN tag, the server's expected fixed address and
   the portal's tailnet IP.

   ```bash
   sudo tcpdump -nni 'vlan<internal-tag>' -tt \
     'src host <server address> and dst host <portal tailnet IP> and (src port 53 or src port 88 or src port 389) and (tcp[13] & 0x12 = 0x12)'
   ```

   Check `qm config` against the unkeyed copy from step 1. The NIC lines
   should be the same except for their MACs. `TH:TL` is the internal VLAN
   tag as two hex octets, most significant first:
   - server `net0` (internal): `02:4c:0a:TH:TL:0a`;
   - member `net1` (internal): `02:4c:0a:TH:TL:14`;
   - member `net0` (entry): `0a:4c:00:V2:V1:V0`, with its VMID as three hex
     octets, most significant first.

   The dnsmasq log shows the server's first internal `DHCPACK` at `.10`
   and the member's at `.20`. Each Proxmox `qmstart` must end OK. Compare
   the round showing SYN-ACK replies from all three server ports to the
   member's `qmstart` `starttime`:

   ```bash
   pvesh get '/nodes/<STAGING_NODE>/tasks' --vmid '<member vmid>' \
     --typefilter qmstart --output-format json
   ```

   The successful round precedes the member's start. Use synchronized
   clocks; a same-second tie in the task timestamps needs finer-grained
   evidence to establish order.
4. **DNS.** On the member, the internal NIC lists only the directory
   server as its DNS server; the entry NIC lists none. Confirm the member
   resolves the server's name through the directory server.
5. **Immediate reuse.** Hard-stop and destroy the lab without a
   DHCPRELEASE reaching the jumpbox. Redeploy at once: both machines get
   their fixed addresses on the first DHCPDISCOVER, as shown by the
   DHCP exchange for each internal NIC.
6. **Collision.** While `zz-a`'s group lab is running, deploy a staff
   `admin_only: true` copy with `group_mode: true` onto `zz-team` as an admin.
   Keep the same octets but use distinct machine names and update the `dns`
   and `start_after` references to match. Expect HTTP 409,
   `Another lab on this network already uses <address>; destroy it first`.
   No guests are created for the second deploy, and the first is untouched.
   Destroy the first lab before testing failure variants.
7. **Timeout and failed start.**
   - On a variant whose server checks `ready: {tcp: [9], timeout_seconds: 60}`,
     ensure port 9 is not listening. Once the readiness wait begins, it
     fails in about 60 seconds, plus cleanup. The message names the server
     and `tcp 9`; no guest or live record remains.
   - Start a disposable staging deployment with the normal readiness check.
     As soon as the member clone appears in `qm list`, and before the
     server becomes ready, run `qm set <member vmid> --lock backup` on
     `<STAGING_NODE>`. The final wave's start fails, the message names the
     member, and no live lab is committed. If the lock prevents automatic
     deletion, verify the guest is tracked for cleanup, then remove the
     test lock and confirm cleanup.
8. **Network boundaries.** Confirm the Headscale policy grants the lab
   subnet no ports on the staging portal's tailnet address. From a Linux
   guest on the protected staging VLAN, run
   `nmap -n -Pn -p- '<staging portal tailnet IP>'`: no TCP port is open.
   Validate on a different staging VLAN that DHCP cannot assign the
   directory server's reserved IP or advertise its DNS address even when
   a request's MAC matches that reservation. Any DNS option must belong
   to the request's own VLAN. Destroy the guest used with the matching MAC
   before reactivation; the audit refuses any existing lab-family MAC.
9. **Stale jumpbox.** With the correct jumpbox settings, verify that a
   60-second readiness variant passes using the normal listening ports,
   not port 9. Destroy it, remove `LAB_FIXED_HOSTS` from the staging
   jumpbox only, and apply. Leave the portal unchanged. Redeploy that
   variant: the TCP check times out in about 60 seconds from the start of
   the check, plus cleanup, and no guest or live record remains. If using
   an agent check on the addressed server instead, expect `address`.
   Restore the jumpbox setting, apply, and verify the fingerprint matches
   again before continuing.
10. **Legacy lease migration and rollback.** With no fixed-address lab
    running, temporarily unset `LAB_FIXED_HOSTS` on both sides. Add a
    legacy `group-internal` band reservation for host 10, apply the jumpbox
    and recreate the portal. Deploy the
    unkeyed group with `static_mac` on the server's internal `net0` and
    verify it obtained an infinite lease. Follow
    [the lease retirement order](MULTI_MACHINE_LABS.md#moving-from-a-static_mac-reservation)
    to destroy the old lab, migrate its catalog and reservation, restore
    the fixed range and reactivate. Verify the old lease was retired.
    Deploy with the keyed catalog from step 3 and verify the reserved
    addresses and lab DNS. While the lab is still running, remove the
    dependent groups from the catalog, drain deployments and reservations, stop the
    portal, and switch to the previous release's pinned digest. Keep the
    database (including the schema and activation row), `data/` and the
    lab-hosts file. Confirm the running lab keeps its addresses and DNS
    and that the catalog no longer offers it. Re-upgrade in order and
    deploy again after retiring the old lab.
11. **Existing images.** If using directory-server and member images that
    pin IP addresses in the guest, deploy them with the matching `address`
    octets. Confirm their addressing and DNS are unchanged and verify that
    the member's secure channel and computer policy work. Record image
    details only in the operator's staging log.

Record the commit, the fingerprint, guest IDs, and the results in the
operator's staging log. Destroy the staging guests when finished.

### Deploy order

Needs a cloud test site with its own `LAB_SITE_ID` and router, and
`VPN_MODE=headscale`. The steps use AWS; repeat them with Google Cloud if you
use it. Set `ENABLED_BACKENDS=proxmox,aws` and a small `AWS_MAX_VMS`, run
section 6's `--apply`, and check that a second dry run reports no difference.
Run the Headscale peer watchdog on its schedule. The catalog has one
individual lab with a Proxmox and an `aws:` spec, no `backend:`, and this
order:

```yaml
deploy_order:
  - backend: proxmox
    max_vms: 1
  - backend: aws
    max_vms: 2
```

Before each step, no test student has a lab. Compare the guests in Proxmox and
the instances in the cloud account (the inventory query in "Teardown" of
`docs/CLOUD_BACKENDS.md`) before and after it.

1. **In order.** `zz-a` deploys: the lab is on Proxmox. `zz-b` deploys the same
   lab: it is on AWS, and Proxmox has no new guest. **Where labs run** on the
   settings page shows `1 of 1 machines` and `1 of 2 machines`, and one event that names the
   skipped tier.
2. **Isolation.** `zz-b` reaches the AWS lab over the VPN. `zz-a` cannot open
   any port on it. `zz-b` cannot reach `zz-a`'s lab.
3. **Lifecycle.** With the lab's `uptime_minutes` below 60, extend the AWS lab,
   then destroy it.
   The instance, its security group and its slot subnet are gone, and the
   router stops after its idle minutes.
4. **Memory.** Replace `max_vms: 1` with a `max_memory_percent` just below the
   node's present use, as "Where labs run" shows it: a lab goes to AWS.
   Set it well above: the next one goes to Proxmox.
5. **Down.** On the portal host, block the portal's connection to the Proxmox
   API:

   ```bash
   sudo iptables -I DOCKER-USER -p tcp -d <proxmox-api-address> --dport 8006 -j DROP
   ```

   `zz-b` deploys and gets a lab on AWS; the first deploy takes about ten
   seconds longer, the next ones do not. One "Proxmox is
   down" alert arrives, however many labs are deployed. Restart the portal
   container: it starts, students can sign in, and their labs are listed.
6. **Replacement.** With `zz-a` holding a Proxmox lab, block the connection
   again. The card says that Proxmox is down. Deploying the lab again offers a
   replacement; without the second click nothing is created. After the click
   the replacement is on AWS and the old lab is marked as replaced. Remove the
   rule (`iptables -D` with the same arguments). Within a few minutes one
   "Proxmox is back" alert arrives and the old guest is destroyed; the AWS lab
   keeps running.
7. **The site offline.** Stop the staging jumpbox VM. After the watchdog's next
   run, a new lab goes to AWS and `zz-b` reaches it, so neither the tailnet nor
   the cloud router needs the jumpbox. Start the jumpbox again.
8. **Refused.** Put a wrong Proxmox token secret in the staging `.env` and
   recreate the portal. A deploy fails, no AWS instance appears, and one alert
   names the refusal. Restore the secret.
9. **Restored guest.** Repeat step 6, but while the connection is blocked, back
   up the old guest, delete it and restore it at the same VMID in Proxmox.
   After the rule is removed the restored guest keeps running, and one "Check VM
   ... by hand" alert arrives. Destroy it on the **all labs** page.
10. **Rollback gate.** During step 6, run the query in "Turn it off or roll back"
   of `docs/CLOUD_BACKENDS.md`: it lists the replaced lab, and returns no row
   once that has been removed.
11. **Stop.** Add `on_unavailable: stop` and repeat step 5: the deploy is refused
   and no AWS instance appears.

### Stop, start, reset, remove

Portal commands run in the staging checkout on `<STAGING_PORTAL_HOST>`.

- **Stop:** destroy staging deployments through the portal;
  `docker compose -f docker-compose.yml -f docker-compose.local.yml stop` on the portal host;
  `qm shutdown <STAGING_JUMPBOX_VMID>` and `qm shutdown <STAGING_VPN_VMID>`. The bridge stays.
- **Start:** `qm start` both VMs; `docker compose -f docker-compose.yml -f docker-compose.local.yml start`;
  section 6's dry run reports nothing to do.
- **Reset:**
  1. Destroy the staging deployments, and check that the step 3 query finds no `student-zz-*` guest.
  2. **Before the first reset**, record what `down -v` removes:

     ```bash
     docker compose -f docker-compose.yml -f docker-compose.local.yml config --volumes   # expect exactly: db_data
     docker volume inspect "$(docker compose -f docker-compose.yml -f docker-compose.local.yml config --format json | jq -r .name)_db_data" \
       --format '{{.Name}} {{.Mountpoint}}'
     ```

     Only the staging database volume goes. `./data` and `templates.yaml` are bind mounts and stay.
     Record both outputs in the staging log; if `config --volumes` lists anything else, stop and
     find out why first.
  3. Run `docker compose -f docker-compose.yml -f docker-compose.local.yml down -v`, which wipes the
     staging database and with it the in-range high-water mark. Reset whenever ⌊*n*/4⌋ runs have
     used the range; the next deploy would otherwise fail with `VMIDRangeExhausted`.
  4. **Restore the per-VMID ACLs** on `<STAGING_NODE>` as root, before the portal starts. The
     destroys in step 1 (and in every earlier run) removed the `/vms/<id>` entries of the VMIDs they
     destroyed, and the reset reopens those VMIDs, so the first deploys after it would get `403`
     without this step. `<STAGING_VMID_RANGE>` is reserved for staging for good: no other guest may
     ever be created in it. The loop below grants the token power over every VMID it names
     (`VM.PowerMgmt`, `VM.Config.Network`, `VM.Allocate`), so first prove that nothing of any name
     occupies the range, cluster-wide:

     ```bash
     pvesh get /cluster/resources --type vm --output-format json | python3 -c '
     import json, sys
     lo, hi = int(sys.argv[1]), int(sys.argv[2])
     held = sorted((r["vmid"], r.get("name") or "?", r.get("node") or "?") for r in json.load(sys.stdin)
                   if lo <= r["vmid"] <= hi)
     print(*held, sep="\n"); print(len(held), "occupied")
     sys.exit(1 if held else 0)' <range min> <range max>
     ```

     It must print `0 occupied` and exit 0. On any occupant, stop: do not grant. The guest does not
     belong to staging, so move it out of the range or choose another range (which changes
     `VMID_RANGE` and the section 5 grants); do not destroy it to make the check pass. For about 10 s
     after a clone, `/cluster/resources` can report a new guest without its name, so a guest
     of any name, even `?`, counts. Then grant and count:

     ```bash
     for v in $(seq <range min> <range max>); do
       pveum acl modify /vms/$v --users staging-portal@pve --roles StagingGuest
     done
     pvesh get /access/acl --output-format json | python3 -c '
     import json, sys
     lo, hi = int(sys.argv[1]), int(sys.argv[2])
     have = {int(a["path"][5:]) for a in json.load(sys.stdin)
             if a["path"].startswith("/vms/") and a["path"][5:].isdigit()
             and a["type"] == "user" and a["ugid"] == "staging-portal@pve" and a["roleid"] == "StagingGuest"}
     print(len([v for v in have if lo <= v <= hi]))' <range min> <range max>
     ```

     The count must equal *n*, the range size from section 1 (`<range max>` − `<range min>` + 1).
     A smaller count means some VMIDs still lack the grant: run the loop again and recount.
  5. Run `docker compose -f docker-compose.yml -f docker-compose.local.yml up -d` (`init_db.py`
     reseeds `zz-a`/`zz-b`), then section 6 again.
  6. On the jumpbox, `jumpbox_configure.sh --apply` must report every file unchanged.
- **Remove** (the site owner's decision only): `qm destroy` both VMs and the template; remove the token,
  user, roles and pool (`pveum user delete staging-portal@pve`, `pveum role delete Staging…`,
  `pveum pool delete <STAGING_POOL>` after removing the template from it); then remove the bridge as
  in section 2.
